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
    assert version["value"] == "1"
    tables = {
        r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {
        "meta", "members", "roles", "topics", "subscriptions", "messages",
        "direct_seen", "tasks", "items",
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
