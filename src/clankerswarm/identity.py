"""Who is calling: an agent, the orchestrator or a guest, and the source of its messages."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from clankerswarm import db, paths
from clankerswarm.providers import detect_any

ORCHESTRATOR = "orchestrator"
DEFAULT_TOPICS = ("topics", "global")
_SELECT = "SELECT id, kind, role FROM members"


class IdentityError(Exception):
    """The member named by the environment is not known to the swarm."""


@dataclass(frozen=True)
class Member:
    id: str
    kind: str
    role: str | None


@dataclass(frozen=True)
class Source:
    member: str
    provider: str
    provider_session: str | None
    provider_version: str | None
    worktree: str | None
    branch: str | None
    cwd: str
    herdr_pane: str | None
    created_at: str


def _branch(cwd: Path) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(cwd), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() or None if result.returncode == 0 else None


def source_for(env: Mapping[str, str], cwd: Path, member_id: str) -> Source:
    detected = detect_any(env)
    top = paths.checkout_root(cwd)
    return Source(
        member=member_id,
        provider=detected.provider,
        provider_session=detected.session_id,
        provider_version=detected.version,
        worktree=str(top) if top else None,
        branch=_branch(cwd) if top else None,
        cwd=str(cwd),
        herdr_pane=env.get("HERDR_PANE_ID") or None,
        created_at=db.now_iso(),
    )


def guest_key(env: Mapping[str, str], cwd: Path) -> str:
    """sha256(worktree root + provider + session id, or the parent pid without one)."""
    detected = detect_any(env)
    top = paths.checkout_root(cwd) or Path(cwd).resolve()
    session = detected.session_id or f"ppid:{os.getppid()}"
    return hashlib.sha256(f"{top}\n{detected.provider}\n{session}".encode()).hexdigest()


def _register(
    conn: sqlite3.Connection,
    member_id: str,
    kind: str,
    *,
    provider: str | None = None,
    session_id: str | None = None,
    key: str | None = None,
) -> None:
    """Insert the member and subscribe it to the builtin topics, from now on."""
    conn.execute(
        "INSERT OR IGNORE INTO members(id, kind, role, provider, session_id, guest_key, state, "
        "created_at) VALUES (?, ?, NULL, ?, ?, ?, 'active', ?)",
        (member_id, kind, provider, session_id, key, db.now_iso()),
    )
    latest = conn.execute("SELECT coalesce(max(id), 0) FROM messages").fetchone()[0]
    for topic in DEFAULT_TOPICS:
        conn.execute(
            "INSERT OR IGNORE INTO subscriptions(member, topic, last_seen_id) VALUES (?, ?, ?)",
            (member_id, topic, latest),
        )
    conn.execute(
        "INSERT OR IGNORE INTO direct_seen(member, last_seen_id) VALUES (?, 0)", (member_id,)
    )


def resolve_member(
    conn: sqlite3.Connection, env: Mapping[str, str], cwd: Path, root: Path
) -> Member:
    agent_id = env.get("CLANKERSWARM_AGENT_ID")
    if agent_id:
        if agent_id == ORCHESTRATOR:
            with db.write_tx(conn):
                _register(conn, ORCHESTRATOR, "orchestrator")
        row = conn.execute(f"{_SELECT} WHERE id = ?", (agent_id,)).fetchone()
        if row is None:
            raise IdentityError(f"unknown member {agent_id} (CLANKERSWARM_AGENT_ID)")
        return Member(row["id"], row["kind"], row["role"])

    key = guest_key(env, cwd)
    row = conn.execute(f"{_SELECT} WHERE guest_key = ?", (key,)).fetchone()
    if row is None:
        detected = detect_any(env)
        member_id = f"guest-{key[:12]}"
        with db.write_tx(conn):
            _register(
                conn,
                member_id,
                "guest",
                provider=detected.provider,
                session_id=detected.session_id,
                key=key,
            )
        row = conn.execute(f"{_SELECT} WHERE guest_key = ?", (key,)).fetchone()
    return Member(row["id"], row["kind"], row["role"])
