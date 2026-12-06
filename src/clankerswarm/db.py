"""The one SQLite file that holds all of the swarm's state."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from clankerswarm.paths import state_dir

DB_FILE = "swarm.sqlite"
SCHEMA_VERSION = "3"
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
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'in_progress', 'done')),
    started_at TEXT,
    done_at TEXT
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
    done_at TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS items_queue ON items(role, status, id);
CREATE TABLE IF NOT EXISTS usage(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('api_request', 'tool_result')),
    member TEXT,
    role TEXT,
    task INTEGER,
    item INTEGER,
    model TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_creation_tokens INTEGER,
    cost_usd REAL,
    duration_ms REAL,
    ttft_ms REAL,
    tool_name TEXT,
    success INTEGER,
    session_id TEXT,
    call INTEGER
);
CREATE INDEX IF NOT EXISTS usage_task ON usage(task);
CREATE INDEX IF NOT EXISTS usage_member ON usage(member);
CREATE INDEX IF NOT EXISTS usage_ts ON usage(ts);
CREATE TABLE IF NOT EXISTS calls(
    id INTEGER PRIMARY KEY,
    root INTEGER NOT NULL,
    parent INTEGER REFERENCES calls(id),
    depth INTEGER NOT NULL,
    skill TEXT NOT NULL,
    inputs TEXT NOT NULL,
    context TEXT NOT NULL,
    worktree TEXT NOT NULL,
    tier TEXT NOT NULL,
    effort TEXT,
    lead TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'starting', 'running', 'waiting', 'closed')),
    outcome TEXT,
    session_id TEXT,
    restarts INTEGER NOT NULL DEFAULT 0,
    key TEXT NOT NULL,
    budget_usd REAL,
    handoff TEXT,
    host_tab TEXT,
    host_pane TEXT,
    nudged INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    closed_at TEXT
);
CREATE INDEX IF NOT EXISTS calls_root ON calls(root);
CREATE INDEX IF NOT EXISTS calls_parent ON calls(parent);
CREATE INDEX IF NOT EXISTS calls_status ON calls(status);
CREATE UNIQUE INDEX IF NOT EXISTS calls_open_key
    ON calls(IFNULL(parent, 0), lead, key) WHERE status != 'closed';
CREATE TABLE IF NOT EXISTS waits(
    id INTEGER PRIMARY KEY,
    waiter INTEGER REFERENCES calls(id),
    lead TEXT,
    on_calls TEXT NOT NULL,
    on_questions TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('all', 'any')),
    satisfied INTEGER NOT NULL DEFAULT 0,
    delivered INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    delivered_at TEXT
);
CREATE INDEX IF NOT EXISTS waits_open ON waits(delivered, waiter);
CREATE TABLE IF NOT EXISTS questions(
    id INTEGER PRIMARY KEY,
    asker INTEGER NOT NULL REFERENCES calls(id),
    root INTEGER NOT NULL,
    lead TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'ask'
        CHECK (kind IN ('ask', 'effect', 'failed', 'budget', 'watchdog')),
    text TEXT NOT NULL,
    options TEXT NOT NULL,
    recommended INTEGER,
    answer TEXT,
    answered INTEGER NOT NULL DEFAULT 0,
    delivered INTEGER NOT NULL DEFAULT 0,
    shown INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    answered_at TEXT
);
CREATE INDEX IF NOT EXISTS questions_lead ON questions(lead, answered);
CREATE TABLE IF NOT EXISTS effects(
    call INTEGER NOT NULL REFERENCES calls(id),
    what TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('started', 'done')),
    at TEXT NOT NULL,
    PRIMARY KEY(call, what)
);
CREATE TABLE IF NOT EXISTS restarts(
    call INTEGER NOT NULL REFERENCES calls(id),
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS restarts_call ON restarts(call, at);
CREATE TABLE IF NOT EXISTS alerts(
    call INTEGER NOT NULL REFERENCES calls(id),
    rule TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    question INTEGER REFERENCES questions(id),
    at TEXT NOT NULL,
    PRIMARY KEY(call, rule, detail)
);
"""

# Columns added since schema_version 1: (table, column, definition). A database created
# before them gains each missing one in place on `connect`; a new database gets them from
# `SCHEMA` itself.
ADDED_COLUMNS = (
    (
        "tasks",
        "status",
        "TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'in_progress', 'done'))",
    ),
    ("tasks", "started_at", "TEXT"),
    ("tasks", "done_at", "TEXT"),
    ("items", "created_at", "TEXT"),
    ("usage", "call", "INTEGER"),
    # The worker's pane (the engine's liveness check), and whether the Stop hook told its
    # open call to return first in this turn.
    ("calls", "host_pane", "TEXT"),
    ("calls", "nudged", "INTEGER NOT NULL DEFAULT 0"),
    # The worker's effort (`agent.toml`'s `effort`; NULL: Claude Code's default).
    ("calls", "effort", "TEXT"),
)
# Indexes on added columns: created after the columns, so an old database gains them too.
ADDED_INDEXES = ("CREATE INDEX IF NOT EXISTS usage_call ON usage(call)",)


def now_iso() -> str:
    """The current UTC time, ISO 8601 with a `Z`."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def append_log(root: Path, name: str, line: str) -> None:
    """Append `line`, timestamped, to `.cache/clankerswarm/log/<name>`."""
    log_dir = state_dir(root) / "log"
    log_dir.mkdir(exist_ok=True)
    with open(log_dir / name, "a") as handle:
        handle.write(f"{now_iso()} {line}\n")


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


def migrate(conn: sqlite3.Connection) -> None:
    """Bring the schema to `SCHEMA_VERSION`: create what is missing, add the missing columns.

    Run inside the caller's transaction (`connect` runs it in its own).
    """
    for statement in SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)
    for table, column, definition in ADDED_COLUMNS:
        present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in present:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    for statement in ADDED_INDEXES:
        conn.execute(statement)
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
        (SCHEMA_VERSION,),
    )


def open_db(root: Path, *, check_same_thread: bool = True) -> sqlite3.Connection:
    """Open the swarm's DB (WAL, 10 s busy timeout, Row factory) without migrating it.

    For a caller whose schema is already migrated (the OTLP receiver of `run`); every other
    caller uses `connect`.
    """
    conn = sqlite3.connect(
        db_path(root), timeout=10.0, isolation_level=None, check_same_thread=check_same_thread
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def connect(root: Path) -> sqlite3.Connection:
    """Open the swarm's DB (WAL, 10 s busy timeout, Row factory), migrating the schema."""
    conn = open_db(root)
    with write_tx(conn):
        migrate(conn)
        created = now_iso()
        for name, summary in BUILTIN_TOPICS.items():
            conn.execute(
                "INSERT OR IGNORE INTO topics(name, summary, kind, created_by, created_at) "
                "VALUES (?, ?, 'builtin', NULL, ?)",
                (name, summary, created),
            )
    return conn
