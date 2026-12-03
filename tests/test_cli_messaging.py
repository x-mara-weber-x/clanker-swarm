import json
from pathlib import Path

import pytest
from conftest import git

from clankerswarm import cli, db, liveness


@pytest.fixture
def as_member(monkeypatch):
    """Switch the calling identity: a guest Claude session, or an agent by id."""
    for key in list(__import__("os").environ):
        if key.startswith(("CLANKERSWARM_", "CLAUDE", "AI_AGENT", "CODEX_", "HERDR_")):
            monkeypatch.delenv(key, raising=False)

    def switch(session: str | None = None, *, agent: str | None = None):
        for key in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLANKERSWARM_AGENT",
                    "CLANKERSWARM_AGENT_ID"):
            monkeypatch.delenv(key, raising=False)
        if session:
            monkeypatch.setenv("CLAUDECODE", "1")
            monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", session)
        if agent:
            monkeypatch.setenv("CLANKERSWARM_AGENT", "1")
            monkeypatch.setenv("CLANKERSWARM_AGENT_ID", agent)

    return switch


def run(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def test_bare_send_targets_worktree_topic(repo: Path, monkeypatch, capsys, as_member):
    sibling = repo.parent / "repo.feat"
    git(repo, "worktree", "add", "-q", "-b", "feat", str(sibling))
    monkeypatch.chdir(sibling)
    as_member("a")
    code, out, _ = run(capsys, "send", "hello worktree")
    assert code == 0
    conn = db.connect(repo)
    try:
        assert conn.execute("SELECT 1 FROM topics WHERE name = 'repo.feat'").fetchone()
        row = conn.execute("SELECT topic FROM messages WHERE text = 'hello worktree'").fetchone()
        assert row["topic"] == "repo.feat"
    finally:
        conn.close()


def test_bare_send_from_root_refused(repo: Path, monkeypatch, capsys, as_member):
    monkeypatch.chdir(repo)
    as_member("a")
    code, _, err = run(capsys, "send", "hello")
    assert code == 4
    assert "--topic" in err


def test_send_returns_unseen_not_own(repo: Path, monkeypatch, capsys, as_member):
    monkeypatch.chdir(repo)
    as_member("b")
    run(capsys, "whoami")  # b registers before a posts
    as_member("a")
    assert run(capsys, "send", "--global", "from a")[0] == 0
    as_member("b")
    code, out, _ = run(capsys, "send", "--global", "from b")
    assert code == 0
    assert "from a" in out
    assert ": from b" not in out


def test_send_refused_when_shut_down(repo: Path, monkeypatch, capsys, as_member):
    monkeypatch.chdir(repo)
    as_member(agent="coder-1")
    code, out, err = run(capsys, "send", "--global", "hello")
    assert code == 3
    assert err.strip() == "The swarm is shut down. End your turn."
    conn = db.connect(repo)
    try:
        assert conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
    finally:
        conn.close()


def test_agent_send_while_live(repo: Path, monkeypatch, capsys, as_member):
    monkeypatch.chdir(repo)
    conn = db.connect(repo)
    with db.write_tx(conn):
        conn.execute(
            "INSERT INTO members(id, kind, role, state, created_at) "
            "VALUES ('coder-1', 'agent', 'coder', 'active', 'now')"
        )
    conn.close()
    as_member(agent="coder-1")
    lock = liveness.hold_run_lock(repo)
    try:
        assert run(capsys, "send", "--global", "hello")[0] == 0
    finally:
        lock.close()


def test_topic_create_list_subscribe(repo: Path, monkeypatch, capsys, as_member):
    monkeypatch.chdir(repo)
    as_member("b")
    run(capsys, "whoami")
    as_member("a")
    assert run(capsys, "topic", "create", "#auth", "--summary", "auth work")[0] == 0
    code, out, _ = run(capsys, "topic", "list", "--json")
    names = {t["name"] for t in json.loads(out)["topics"]}
    assert {"topics", "global", "auth"} <= names
    assert run(capsys, "send", "--topic", "auth", "first")[0] == 0
    as_member("b")
    assert run(capsys, "subscribe", "auth", "--from-start")[0] == 0
    code, out, _ = run(capsys, "receive", "--timeout", "0")
    assert "New topic #auth created with summary: auth work" in out
    assert "[#auth]" in out and "first" in out
    assert run(capsys, "unsubscribe", "topics")[0] == 4
    assert run(capsys, "unsubscribe", "auth")[0] == 0


def test_json_round_trip(repo: Path, monkeypatch, capsys, as_member):
    monkeypatch.chdir(repo)
    as_member("b")
    run(capsys, "whoami")
    as_member("a")
    code, out, _ = run(capsys, "send", "--global", "--json", "hi b")
    assert code == 0
    sent = json.loads(out)
    assert isinstance(sent["message_id"], int)
    as_member("b")
    code, out, _ = run(capsys, "receive", "--timeout", "0", "--json")
    data = json.loads(out)
    assert [(d["kind"], d["text"], d["message_id"], d["topic"]) for d in data["deliveries"]] == [
        ("message", "hi b", sent["message_id"], "global")
    ]
    code, out, _ = run(capsys, "send", "--to", data["deliveries"][0]["sender"], "--reply-to",
                       str(sent["message_id"]), "--json", "hi a")
    assert code == 0
    as_member("a")
    code, out, _ = run(capsys, "receive", "--timeout", "0", "--json")
    got = json.loads(out)["deliveries"]
    assert [(d["text"], d["reply_to"]) for d in got] == [("hi a", sent["message_id"])]


@pytest.fixture
def sibling(repo: Path) -> Path:
    path = repo.parent / "repo.cache"
    git(repo, "worktree", "add", "-q", "-b", "cache", str(path))
    return path


def test_add_agent_creates_checkout_cache(sibling: Path, monkeypatch, capsys, as_member):
    monkeypatch.chdir(sibling)
    as_member()
    run(capsys, "add-agent", "--role", "nosuchrole")
    assert (sibling / ".cache" / "clankerswarm").is_dir()


def test_run_creates_checkout_cache(sibling: Path, monkeypatch, capsys, as_member):
    from clankerswarm import runner

    monkeypatch.chdir(sibling)
    as_member()
    monkeypatch.setattr(runner, "run", lambda root, env, host: 0)
    assert run(capsys, "run")[0] == 0
    assert (sibling / ".cache" / "clankerswarm").is_dir()


def test_run_host_choice(sibling: Path, monkeypatch, capsys, as_member):
    """Outside herdr `run` takes the process host; `--host herdr` there is refused."""
    from clankerswarm import hosts, runner

    monkeypatch.chdir(sibling)
    as_member()
    monkeypatch.delenv("TERM_PROGRAM", raising=False)
    given = []
    monkeypatch.setattr(runner, "run", lambda root, env, host: given.append(host) or 0)
    assert run(capsys, "run")[0] == 0
    assert isinstance(given[0], hosts.ProcessHost)
    code, _, err = run(capsys, "run", "--host", "herdr")
    assert code == 4
    assert "herdr" in err
    assert len(given) == 1


def test_hook_creates_checkout_cache_of_payload_cwd(
    sibling: Path, tmp_path: Path, monkeypatch, capsys, as_member
):
    from clankerswarm import hooks

    monkeypatch.chdir(tmp_path)
    as_member(agent="coder-1")
    monkeypatch.setattr(hooks, "ask_hook", lambda payload, env, root: "")
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"cwd": str(sibling)})))
    assert run(capsys, "hook", "ask")[0] == 0
    assert (sibling / ".cache" / "clankerswarm").is_dir()


def test_hook_without_agent_env_creates_nothing(
    sibling: Path, tmp_path: Path, monkeypatch, capsys, as_member
):
    monkeypatch.chdir(tmp_path)
    as_member()
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"cwd": str(sibling)})))
    assert run(capsys, "hook", "ask") == (0, "", "")
    assert not (sibling / ".cache").exists()


def test_task_done_command(repo: Path, monkeypatch, capsys, as_member):
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli, "_titler", lambda root: lambda text: "Some Title")
    as_member("a")
    code, out, _ = run(capsys, "task", "add", "the refresh endpoint", "--slug", "refresh",
                       "--json")
    assert code == 0
    task = json.loads(out)["task"]
    assert task["status"] == "open"
    task_id = task["id"]
    code, out, _ = run(capsys, "item", "add", "--task", str(task_id), "--role", "coder",
                       "write it", "--json")
    item_id = json.loads(out)["item"]
    code, _, err = run(capsys, "task", "done", str(task_id), "--json")
    assert code == cli.EXIT_REFUSED
    assert str(item_id) in err
    conn = db.connect(repo)
    try:
        with db.write_tx(conn):
            conn.execute("UPDATE items SET status = 'done' WHERE id = ?", (item_id,))
    finally:
        conn.close()
    code, out, _ = run(capsys, "task", "done", str(task_id), "--json")
    assert code == 0
    assert json.loads(out) == {"task": task_id, "status": "done"}
    code, out, _ = run(capsys, "task", "done", str(task_id))
    assert code == 0
    assert f"Task {task_id} done." in out
