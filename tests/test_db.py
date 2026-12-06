import sqlite3

import pytest

from clankerswarm import db


def test_connect_creates_schema_and_builtins(repo):
    conn = db.connect(repo)
    assert (repo / ".cache" / "clankerswarm" / "swarm.sqlite").is_file()
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    names = {r["name"] for r in conn.execute("SELECT name FROM topics")}
    assert names == {"topics", "global"}
    kinds = {r["kind"] for r in conn.execute("SELECT kind FROM topics")}
    assert kinds == {"builtin"}
    version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    assert version["value"] == "3"
    tables = {
        r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {
        "meta", "members", "roles", "topics", "subscriptions", "messages",
        "direct_seen", "tasks", "items", "usage",
    } <= tables
    conn.close()
    # idempotent
    conn = db.connect(repo)
    assert conn.execute("SELECT count(*) FROM topics").fetchone()[0] == 2
    conn.close()


def test_write_tx_rolls_back(repo):
    conn = db.connect(repo)
    with pytest.raises(RuntimeError):
        with db.write_tx(conn):
            conn.execute("INSERT INTO meta(key, value) VALUES ('x', 'y')")
            raise RuntimeError("boom")
    assert conn.execute("SELECT count(*) FROM meta WHERE key='x'").fetchone()[0] == 0
    with db.write_tx(conn):
        conn.execute("INSERT INTO meta(key, value) VALUES ('x', 'y')")
    assert conn.execute("SELECT count(*) FROM meta WHERE key='x'").fetchone()[0] == 1


# The schema as it stood before the usage table and the task status (schema_version 1).
OLD_SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE tasks(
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
CREATE TABLE items(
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
CREATE INDEX items_queue ON items(role, status, id);
INSERT INTO meta(key, value) VALUES ('schema_version', '1');
INSERT INTO tasks(id, slug, description, created_at) VALUES (1, 'old', 'an old task', 'then');
INSERT INTO items(id, task, role, text) VALUES (1, 1, 'coder', 'an old item');
"""

USAGE_COLUMNS = {
    "id", "ts", "kind", "member", "role", "task", "item", "model", "input_tokens",
    "output_tokens", "cache_read_tokens", "cache_creation_tokens", "cost_usd", "duration_ms",
    "ttft_ms", "tool_name", "success", "session_id", "call",
}


def _columns(conn, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def test_connect_migrates_old_db(repo):
    path = db.db_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    old = sqlite3.connect(path)
    old.executescript(OLD_SCHEMA)
    old.commit()
    old.close()

    conn = db.connect(repo)
    assert {"status", "started_at", "done_at"} <= _columns(conn, "tasks")
    assert "created_at" in _columns(conn, "items")
    assert _columns(conn, "usage") == USAGE_COLUMNS
    indexed = {
        r["name"]: {c[2] for c in conn.execute(f"PRAGMA index_info({r['name']})")}
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index' "
                              "AND tbl_name='usage'")
    }
    assert {"task"} in indexed.values()
    assert {"member"} in indexed.values()
    assert {"ts"} in indexed.values()
    task = conn.execute("SELECT * FROM tasks WHERE id = 1").fetchone()
    assert (task["status"], task["started_at"], task["done_at"]) == ("open", None, None)
    item = conn.execute("SELECT * FROM items WHERE id = 1").fetchone()
    assert item["created_at"] is None
    version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    assert version["value"] == "3"
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE tasks SET status = 'bogus' WHERE id = 1")
    conn.close()
    # idempotent on the migrated file
    conn = db.connect(repo)
    assert conn.execute("SELECT status FROM tasks WHERE id = 1").fetchone()[0] == "open"
    conn.close()


def test_new_db_has_task_status_and_usage(repo):
    conn = db.connect(repo)
    assert {"status", "started_at", "done_at"} <= _columns(conn, "tasks")
    assert "created_at" in _columns(conn, "items")
    assert _columns(conn, "usage") == USAGE_COLUMNS
    conn.close()


def test_open_skips_migration(repo):
    db.connect(repo).close()
    conn = db.open_db(repo)
    try:
        conn.execute("DELETE FROM topics WHERE kind = 'builtin'")
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        conn.close()
    conn = db.open_db(repo)
    try:
        assert conn.execute("SELECT count(*) FROM topics WHERE kind = 'builtin'").fetchone()[0] == 0
        assert isinstance(conn.execute("SELECT 1 AS one").fetchone(), sqlite3.Row)
    finally:
        conn.close()


def test_append_log_timestamps_each_line(repo):
    db.append_log(repo, "x.log", "one")
    db.append_log(repo, "x.log", "two")
    lines = (repo / ".cache" / "clankerswarm" / "log" / "x.log").read_text().splitlines()
    assert [line.split(" ", 1)[1] for line in lines] == ["one", "two"]
    assert all(line.split(" ", 1)[0].endswith("Z") for line in lines)
