"""Topics, subscriptions, posting, and the checkpoint that delivers what a member has not seen."""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from clankerswarm import db, liveness, paths
from clankerswarm.identity import Member, Source

TOPIC_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")
ANNOUNCE_TOPIC = "topics"
RETIRED_TEXT = "You are retired. End your turn."
TASKS_DIR = paths.STATE_SUBDIR / "tasks"

Claim = Callable[[sqlite3.Connection, Member], "Delivery | None"]


class MessagingError(Exception):
    """A bad topic name, an unknown topic, member or message."""


class Refused(Exception):
    """A rule refuses the request (the CLI exits 4)."""


@dataclass(frozen=True)
class Delivery:
    kind: Literal["message", "work_item", "notice"]
    text: str
    message_id: int | None
    topic: str | None
    sender: str | None = None
    created_at: str | None = None
    to_member: str | None = None
    reply_to: int | None = None


@contextmanager
def _tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """A write transaction, or the caller's when one is already open."""
    if conn.in_transaction:
        yield conn
    else:
        with db.write_tx(conn):
            yield conn


def topic_name(name: str) -> str:
    """`#auth` or `auth` → `auth`; refuses names outside `[a-z0-9][a-z0-9._-]*`."""
    bare = name[1:] if name.startswith("#") else name
    if not TOPIC_RE.fullmatch(bare):
        raise MessagingError(f"bad topic name {name!r}: use [a-z0-9][a-z0-9._-]*")
    return bare


def _topic_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM topics WHERE name = ?", (name,)).fetchone() is not None


def _insert(
    conn: sqlite3.Connection,
    sender: str,
    text: str,
    *,
    topic: str | None,
    to: str | None,
    reply_to: int | None,
    source: Source | None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO messages(topic, to_member, reply_to, text, sender, provider, "
        "provider_session, provider_version, worktree, branch, cwd, herdr_pane, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            topic,
            to,
            reply_to,
            text,
            sender,
            source.provider if source else None,
            source.provider_session if source else None,
            source.provider_version if source else None,
            source.worktree if source else None,
            source.branch if source else None,
            source.cwd if source else None,
            source.herdr_pane if source else None,
            source.created_at if source else db.now_iso(),
        ),
    )
    return int(cursor.lastrowid)


def create_topic(
    conn: sqlite3.Connection, name: str, summary: str, kind: str, created_by: str | None
) -> None:
    """Create the topic and announce it in `#topics`; nothing when it exists."""
    name = topic_name(name)
    with _tx(conn):
        if _topic_exists(conn, name):
            return
        conn.execute(
            "INSERT INTO topics(name, summary, kind, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (name, summary, kind, created_by, db.now_iso()),
        )
        _insert(
            conn,
            created_by or "clankerswarm",
            f"New topic #{name} created with summary: {summary}",
            topic=ANNOUNCE_TOPIC,
            to=None,
            reply_to=None,
            source=None,
        )


def _folder_topic(folder: str) -> str:
    """A checkout's folder name as a topic name (lowercased, other characters as `-`)."""
    name = re.sub(r"[^a-z0-9._-]", "-", folder.lower()).lstrip("._-")
    return name or "worktree"


def ensure_worktree_topic(
    conn: sqlite3.Connection, member: Member, cwd: Path, root: Path
) -> str | None:
    """The topic of the checkout `cwd` is in, created and subscribed; None in the root.

    A task worktree and its sub-worktrees share the task's topic; any other checkout has
    its folder name as topic.
    """
    top = paths.checkout_root(cwd)
    root = Path(root).resolve()
    if top is None or top == root:
        return None
    tasks_dir = root / TASKS_DIR
    if top.is_relative_to(tasks_dir):
        task_wt = tasks_dir / top.relative_to(tasks_dir).parts[0]
        row = conn.execute(
            "SELECT topic FROM tasks WHERE worktree = ?", (str(task_wt),)
        ).fetchone()
        name = row["topic"] if row else _folder_topic(task_wt.name)
        kind, summary = "task", f"task {task_wt.name}"
    else:
        name = _folder_topic(top.name)
        kind, summary = "worktree", f"worktree {top.name}"
    with _tx(conn):
        create_topic(conn, name, summary, kind, member.id)
        subscribe(conn, member.id, name)
    return name


def subscribe(
    conn: sqlite3.Connection, member_id: str, topic: str, from_start: bool = False
) -> None:
    """Subscribe from now on, or from the topic's first message; an existing one is kept."""
    topic = topic_name(topic)
    with _tx(conn):
        if not _topic_exists(conn, topic):
            raise MessagingError(f"unknown topic #{topic}")
        start = 0
        if not from_start:
            start = conn.execute("SELECT coalesce(max(id), 0) FROM messages").fetchone()[0]
        conn.execute(
            "INSERT OR IGNORE INTO subscriptions(member, topic, last_seen_id) VALUES (?, ?, ?)",
            (member_id, topic, start),
        )


def unsubscribe(conn: sqlite3.Connection, member_id: str, topic: str) -> None:
    topic = topic_name(topic)
    if topic == ANNOUNCE_TOPIC:
        raise Refused("#topics cannot be unsubscribed")
    with _tx(conn):
        conn.execute(
            "DELETE FROM subscriptions WHERE member = ? AND topic = ?", (member_id, topic)
        )


def post(
    conn: sqlite3.Connection,
    source: Source,
    text: str,
    *,
    topic: str | None = None,
    to: str | None = None,
    reply_to: int | None = None,
) -> int:
    """Store a message to one topic or one member; returns its id."""
    if (topic is None) == (to is None):
        raise MessagingError("a message goes to exactly one topic or one member")
    if topic is not None:
        topic = topic_name(topic)
    with _tx(conn):
        if topic is not None and not _topic_exists(conn, topic):
            raise MessagingError(f"unknown topic #{topic}")
        if to is not None and not conn.execute(
            "SELECT 1 FROM members WHERE id = ?", (to,)
        ).fetchone():
            raise MessagingError(f"unknown member {to}")
        if reply_to is not None and not conn.execute(
            "SELECT 1 FROM messages WHERE id = ?", (reply_to,)
        ).fetchone():
            raise MessagingError(f"unknown message #msg {reply_to}")
        return _insert(
            conn, source.member, text, topic=topic, to=to, reply_to=reply_to, source=source
        )


def _state(conn: sqlite3.Connection, member_id: str) -> str | None:
    row = conn.execute("SELECT state FROM members WHERE id = ?", (member_id,)).fetchone()
    return row["state"] if row else None


def checkpoint(
    conn: sqlite3.Connection, member: Member, root: Path, *, claim: Claim | None = None
) -> list[Delivery]:
    """What the member has not seen: a claimed work item first (agents), then messages.

    Unseen messages of its subscriptions and its direct messages, not its own, oldest
    first, marked seen in the same write transaction.
    """
    deliveries: list[Delivery] = []
    if member.kind == "agent":
        state = _state(conn, member.id)
        if state == "retired":
            return [Delivery("notice", RETIRED_TEXT, None, None)]
        if claim is not None and state == "active":
            item = claim(conn, member)
            if item is not None:
                deliveries.append(item)
    with db.write_tx(conn):
        conn.execute(
            "INSERT OR IGNORE INTO direct_seen(member, last_seen_id) VALUES (?, 0)", (member.id,)
        )
        rows = conn.execute(
            "SELECT m.* FROM messages m JOIN subscriptions s "
            "ON s.member = :me AND s.topic = m.topic AND m.id > s.last_seen_id "
            "WHERE m.sender != :me "
            "UNION "
            "SELECT m.* FROM messages m JOIN direct_seen d "
            "ON d.member = :me AND m.to_member = :me AND m.id > d.last_seen_id "
            "WHERE m.sender != :me "
            "ORDER BY id",
            {"me": member.id},
        ).fetchall()
        latest = conn.execute("SELECT coalesce(max(id), 0) FROM messages").fetchone()[0]
        conn.execute(
            "UPDATE subscriptions SET last_seen_id = ? WHERE member = ? AND last_seen_id < ?",
            (latest, member.id, latest),
        )
        conn.execute(
            "UPDATE direct_seen SET last_seen_id = ? WHERE member = ? AND last_seen_id < ?",
            (latest, member.id, latest),
        )
    deliveries.extend(
        Delivery(
            "message",
            row["text"],
            row["id"],
            row["topic"],
            sender=row["sender"],
            created_at=row["created_at"],
            to_member=row["to_member"],
            reply_to=row["reply_to"],
        )
        for row in rows
    )
    return deliveries


def receive(
    conn: sqlite3.Connection,
    member: Member,
    root: Path,
    *,
    timeout: float | None = None,
    poll: float = 1.0,
    claim: Claim | None = None,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    is_live: Callable[[Path], bool] = liveness.is_live,
) -> list[Delivery]:
    """The checkpoint, blocking while the swarm is shut down or nothing is new; `[]` on timeout."""
    start = now()
    while True:
        if is_live(root):
            deliveries = checkpoint(conn, member, root, claim=claim)
            if deliveries:
                return deliveries
        if timeout is not None and now() - start >= timeout:
            return []
        sleep(poll)
