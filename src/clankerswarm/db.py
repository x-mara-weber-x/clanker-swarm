"""The one SQLite file that holds all of the swarm's state."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from clankerswarm.paths import state_dir

DB_FILE = "swarm.sqlite"
SCHEMA_VERSION = "1"
BUILTIN_TOPICS = {
    "topics": "new-topic announcements",
    "global": "every member",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS members(
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('agent', 'orchestrator', 'guest')),
    role TEXT,
    provider TEXT,
    session_id TEXT,
    guest_key TEXT UNIQUE,
    herdr_workspace TEXT,
    herdr_tab TEXT,
    herdr_pane TEXT,
    title TEXT,
    state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'retiring', 'retired')),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS roles(name TEXT PRIMARY KEY, herdr_workspace TEXT, next_n INTEGER);
CREATE TABLE IF NOT EXISTS topics(
    name TEXT PRIMARY KEY,
    summary TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('builtin', 'worktree', 'task', 'user')),
    created_by TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subscriptions(
    member TEXT NOT NULL,
    topic TEXT NOT NULL,
    last_seen_id INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(member, topic)
);
CREATE TABLE IF NOT EXISTS messages(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic TEXT,
    to_member TEXT,
    reply_to INTEGER,
    text TEXT NOT NULL,
    sender TEXT NOT NULL,
    provider TEXT,
    provider_session TEXT,
    provider_version TEXT,
    worktree TEXT,
    branch TEXT,
    cwd TEXT,
    herdr_pane TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_topic ON messages(topic, id);
CREATE INDEX IF NOT EXISTS messages_to ON messages(to_member, id);
CREATE TABLE IF NOT EXISTS direct_seen(
    member TEXT PRIMARY KEY,
    last_seen_id INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tasks(
    id INTEGER PRIMARY KEY,
    slug TEXT,
    description TEXT,
    title TEXT,
    worktree TEXT,
    branch TEXT,
    topic TEXT,
    created_by TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS items(
    id INTEGER PRIMARY KEY,
    task INTEGER NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'claimed', 'done')),
    created_by TEXT,
    claimed_by TEXT,
    claimed_at TEXT,
    sub_worktree TEXT,
    branch TEXT,
    title TEXT,
    summary TEXT,
    done_at TEXT
);
CREATE INDEX IF NOT EXISTS items_queue ON items(role, status, id);
"""


def now_iso() -> str:
    """The current UTC time, ISO 8601 with a `Z`."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def db_path(root: Path) -> Path:
    return state_dir(root) / DB_FILE


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """A `BEGIN IMMEDIATE` transaction: committed on success, rolled back on any error."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def connect(root: Path) -> sqlite3.Connection:
    """Open the swarm's DB (WAL, 10 s busy timeout, Row factory), creating the schema."""
    conn = sqlite3.connect(db_path(root), timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    with write_tx(conn):
        for statement in SCHEMA.split(";"):
            if statement.strip():
                conn.execute(statement)
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )
        created = now_iso()
        for name, summary in BUILTIN_TOPICS.items():
            conn.execute(
                "INSERT OR IGNORE INTO topics(name, summary, kind, created_by, created_at) "
                "VALUES (?, ?, 'builtin', NULL, ?)",
                (name, summary, created),
            )
    return conn
