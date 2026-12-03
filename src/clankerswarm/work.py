"""Tasks, work items, the atomic claim and the sub-worktrees."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from clankerswarm import config, db, gitops, paths, titles
from clankerswarm.identity import Member
from clankerswarm.messaging import (
    TASKS_DIR,
    Delivery,
    MessagingError,
    Refused,
    _insert,
    create_topic,
    subscribe,
)

SUB_WORKTREES = paths.STATE_SUBDIR / "worktrees"
IDLE = "idle"

Titler = Callable[[str], str]


class WorkError(MessagingError):
    """An unknown task or item."""


@dataclass(frozen=True)
class Task:
    id: int
    slug: str
    description: str
    title: str | None
    worktree: str | None
    branch: str | None
    topic: str
    created_by: str | None
    status: str


def _task(row: sqlite3.Row) -> Task:
    return Task(
        row["id"], row["slug"], row["description"], row["title"], row["worktree"],
        row["branch"], row["topic"], row["created_by"], row["status"],
    )


def _log(root: Path, member_id: str, line: str) -> None:
    db.append_log(root, f"{member_id}.log", line)


def _announce(conn: sqlite3.Connection, topic: str, sender: str, text: str) -> None:
    _insert(conn, sender, text, topic=topic, to=None, reply_to=None, source=None)


def add_task(
    conn: sqlite3.Connection,
    root: Path,
    description: str,
    *,
    slug: str | None = None,
    creator: str | None,
    titler: Titler,
) -> Task:
    """A task: its worktree and branch cut from the local base, its topic announced."""
    root = Path(root).resolve()
    base = config.load_config(root).base
    title = titler(description)
    slug = titles.slugify(slug or title)
    with db.write_tx(conn):
        cursor = conn.execute(
            "INSERT INTO tasks(slug, description, title, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (slug, description, title, creator, db.now_iso()),
        )
        task_id = int(cursor.lastrowid)
        name = f"{slug}-{task_id}"
        worktree = root / TASKS_DIR / name
        branch = f"swarm/{name}"
        conn.execute(
            "UPDATE tasks SET worktree = ?, branch = ?, topic = ? WHERE id = ?",
            (str(worktree), branch, name, task_id),
        )
        gitops.add_worktree(root, worktree, branch, base)
        create_topic(conn, name, description, "task", creator)
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _task(row)


def _live_task(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise WorkError(f"unknown task {task_id}")
    if row["worktree"] is None:
        raise Refused(f"task {task_id} is removed")
    return row


def add_item(
    conn: sqlite3.Connection, task_id: int, role: str, text: str, creator: str | None
) -> int:
    """A queued work item, announced in the task's topic; returns its id."""
    with db.write_tx(conn):
        task = _live_task(conn, task_id)
        cursor = conn.execute(
            "INSERT INTO items(task, role, text, status, created_by, created_at) "
            "VALUES (?, ?, ?, 'queued', ?, ?)",
            (task_id, role, text, creator, db.now_iso()),
        )
        item_id = int(cursor.lastrowid)
        _announce(
            conn,
            task["topic"],
            creator or "clankerswarm",
            f"Work item {item_id} queued for {role}: {text}",
        )
    return item_id


_ITEM = (
    "SELECT i.*, t.description AS task_description, t.worktree AS task_worktree, "
    "t.branch AS task_branch, t.topic AS task_topic FROM items i JOIN tasks t ON t.id = i.task"
)


def claim_next(
    conn: sqlite3.Connection, member: Member, *, root: Path, titler: Titler
) -> Delivery | None:
    """An agent without an open item claims the oldest queued item of its role.

    The claim is one `BEGIN IMMEDIATE` transaction with the sub-worktree's creation, so
    exactly one agent gets the item.
    """
    if member.kind != "agent" or not member.role:
        return None
    root = Path(root).resolve()
    with db.write_tx(conn):
        if conn.execute(
            "SELECT 1 FROM items WHERE claimed_by = ? AND status = 'claimed'", (member.id,)
        ).fetchone():
            return None
        row = conn.execute(
            f"{_ITEM} WHERE i.role = ? AND i.status = 'queued' AND t.worktree IS NOT NULL "
            "ORDER BY i.id LIMIT 1",
            (member.role,),
        ).fetchone()
        if row is None:
            return None
        item_id = row["id"]
        sub = Path(row["task_worktree"]) / SUB_WORKTREES / f"{member.id}-item-{item_id}"
        branch = f"{row['task_branch']}--{member.id}-item-{item_id}"
        claimed_at = db.now_iso()
        conn.execute(
            "UPDATE items SET status = 'claimed', claimed_by = ?, claimed_at = ?, "
            "sub_worktree = ?, branch = ? WHERE id = ?",
            (member.id, claimed_at, str(sub), branch, item_id),
        )
        # The task's first claim starts it; a later claim leaves `started_at` as it is.
        conn.execute(
            "UPDATE tasks SET status = 'in_progress', started_at = ? "
            "WHERE id = ? AND status = 'open'",
            (claimed_at, row["task"]),
        )
        gitops.add_worktree(root, sub, branch, row["task_branch"])
    _log(root, member.id, f"claimed item {item_id} in {sub}")

    title = titler(row["text"])
    with db.write_tx(conn):
        conn.execute("UPDATE items SET title = ? WHERE id = ?", (title, item_id))
        conn.execute("UPDATE members SET title = ? WHERE id = ?", (title, member.id))
        subscribe(conn, member.id, row["task_topic"], from_start=True)

    creator = row["created_by"] or "clankerswarm"
    text = (
        f'Work item {item_id} (task {row["task"]} "{row["task_description"]}", from {creator}): '
        f"{row['text']}\n"
        f"Work only in {sub}. When done: commit, merge {row['task_branch']} into your branch, "
        f'resolve conflicts there, then clankerswarm item done {item_id} "<summary>".'
    )
    return Delivery(
        "work_item", text, None, row["task_topic"], sender=creator, created_at=claimed_at
    )


def _claimed_item(
    conn: sqlite3.Connection, member: Member, item_id: int, *, orchestrator_may: bool = False
) -> sqlite3.Row:
    row = conn.execute(f"{_ITEM} WHERE i.id = ?", (item_id,)).fetchone()
    if row is None:
        raise WorkError(f"unknown item {item_id}")
    mine = row["claimed_by"] == member.id or (orchestrator_may and member.kind == "orchestrator")
    if row["status"] != "claimed" or not mine:
        raise Refused(f"item {item_id} is not yours")
    return row


def item_done(
    conn: sqlite3.Connection, root: Path, member: Member, item_id: int, summary: str
) -> None:
    """Fast-forward the task branch to the item's branch, then clean up and report."""
    root = Path(root).resolve()
    with db.write_tx(conn):
        row = _claimed_item(conn, member, item_id)
        sub = Path(row["sub_worktree"])
        task_worktree = Path(row["task_worktree"])
        if not gitops.is_clean(sub):
            raise Refused("sub-worktree has uncommitted changes")
        if not gitops.is_ancestor(root, row["task_branch"], row["branch"]):
            raise Refused("task branch moved: merge it again")
        if not gitops.is_clean(task_worktree):
            raise Refused("task worktree has uncommitted changes")
        gitops.ff_merge(task_worktree, row["branch"])
        gitops.remove_worktree(root, sub, row["branch"])
        _announce(conn, row["task_topic"], member.id, f"Work item {item_id} done: {summary}")
        conn.execute(
            "UPDATE items SET status = 'done', summary = ?, done_at = ? WHERE id = ?",
            (summary, db.now_iso(), item_id),
        )
        conn.execute("UPDATE members SET title = ? WHERE id = ?", (IDLE, member.id))
    _log(root, member.id, f"item {item_id} done")


def item_release(
    conn: sqlite3.Connection, root: Path, member: Member, item_id: int, why: str
) -> None:
    """Give the item back to the queue: its sub-worktree and branch removed, the reason posted.

    The claimer releases it; the orchestrator may release any claimed item.
    """
    root = Path(root).resolve()
    with db.write_tx(conn):
        row = _claimed_item(conn, member, item_id, orchestrator_may=True)
        gitops.remove_worktree(root, Path(row["sub_worktree"]), row["branch"])
        _announce(
            conn,
            row["task_topic"],
            member.id,
            f"Work item {item_id} released by {member.id}: {why}",
        )
        conn.execute(
            "UPDATE items SET status = 'queued', claimed_by = NULL, claimed_at = NULL, "
            "sub_worktree = NULL, branch = NULL, title = NULL WHERE id = ?",
            (item_id,),
        )
        conn.execute("UPDATE members SET title = ? WHERE id = ?", (IDLE, row["claimed_by"]))
    _log(root, row["claimed_by"], f"item {item_id} released: {why}")


def remove_task(conn: sqlite3.Connection, root: Path, task_id: int) -> None:
    """Remove the task's worktree and branch; its topic, messages and done items stay."""
    root = Path(root).resolve()
    with db.write_tx(conn):
        task = _live_task(conn, task_id)
        if conn.execute(
            "SELECT 1 FROM items WHERE task = ? AND status = 'claimed'", (task_id,)
        ).fetchone():
            raise Refused(f"task {task_id} has claimed items")
        worktree = Path(task["worktree"])
        if not gitops.is_clean(worktree):
            raise Refused("task worktree has uncommitted changes")
        gitops.remove_worktree(root, worktree, task["branch"])
        conn.execute("DELETE FROM items WHERE task = ? AND status = 'queued'", (task_id,))
        # The row stays (worktree NULL marks it removed) so its id and topic are never reused.
        conn.execute("UPDATE tasks SET worktree = NULL WHERE id = ?", (task_id,))


def task_done(conn: sqlite3.Connection, root: Path, member: Member, task_id: int) -> None:
    """Mark the task done; refused while any of its items is queued or claimed.

    A task already done stays as it is (its `done_at` unchanged).
    """
    root = Path(root).resolve()
    with db.write_tx(conn):
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if task is None:
            raise WorkError(f"unknown task {task_id}")
        if task["status"] == "done":
            return
        open_items = conn.execute(
            "SELECT id, status FROM items WHERE task = ? AND status IN ('queued', 'claimed') "
            "ORDER BY id",
            (task_id,),
        ).fetchall()
        if open_items:
            names = ", ".join(f"{row['id']} ({row['status']})" for row in open_items)
            raise Refused(f"task {task_id} has open items: {names}")
        conn.execute(
            "UPDATE tasks SET status = 'done', done_at = ? WHERE id = ?",
            (db.now_iso(), task_id),
        )
    _log(root, member.id, f"task {task_id} done")


def list_tasks(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()
    return [dict(row) for row in rows]


def list_items(conn: sqlite3.Connection, task_id: int | None = None) -> list[dict]:
    query = "SELECT * FROM items"
    params: tuple = ()
    if task_id is not None:
        query += " WHERE task = ?"
        params = (task_id,)
    return [dict(row) for row in conn.execute(query + " ORDER BY id", params).fetchall()]
