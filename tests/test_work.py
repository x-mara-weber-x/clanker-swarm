import json
import multiprocessing
import shutil
from pathlib import Path

import pytest
from conftest import git

from clankerswarm import cli, db, identity, messaging, work
from clankerswarm.messaging import Refused


def titler(text: str) -> str:
    return "Some Title"


def add_agent(conn, member_id: str, role: str) -> identity.Member:
    with db.write_tx(conn):
        identity._register(conn, member_id, "agent")
        conn.execute(
            "UPDATE members SET kind = 'agent', role = ? WHERE id = ?", (role, member_id)
        )
    return identity.Member(member_id, "agent", role)


def commit(path: Path, name: str) -> None:
    (path / name).write_text(name + "\n")
    git(path, "add", name)
    git(path, "commit", "-q", "-m", name)


@pytest.fixture
def conn(repo: Path):
    connection = db.connect(repo)
    yield connection
    connection.close()


@pytest.fixture
def task(conn, repo: Path) -> work.Task:
    return work.add_task(
        conn, repo, "add the refresh endpoint", slug="refresh", creator="orchestrator",
        titler=titler,
    )


def claim(conn, repo: Path, member):
    return work.claim_next(conn, member, root=repo, titler=titler)


def test_add_task_creates_worktree_branch_topic(conn, repo: Path):
    reader = identity.resolve_member(conn, {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "r"},
                                     repo, repo)
    t = work.add_task(conn, repo, "add the refresh endpoint", creator="orchestrator",
                      titler=lambda text: "Refresh Token Endpoint")
    assert t.slug == "refresh-token-endpoint"
    assert t.branch == f"swarm/refresh-token-endpoint-{t.id}"
    assert t.topic == f"refresh-token-endpoint-{t.id}"
    wt = Path(t.worktree)
    assert wt == repo / ".cache" / "clankerswarm" / "tasks" / f"refresh-token-endpoint-{t.id}"
    assert git(wt, "rev-parse", "--abbrev-ref", "HEAD") == t.branch
    assert git(wt, "rev-parse", "HEAD") == git(repo, "rev-parse", "main")
    got = messaging.checkpoint(conn, reader, repo)
    assert [(d.topic, d.text) for d in got] == [
        ("topics", f"New topic #{t.topic} created with summary: add the refresh endpoint")
    ]
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (t.id,)).fetchone()
    assert row["title"] == "Refresh Token Endpoint"
    assert row["worktree"] == str(wt)


def test_add_item_announced_in_task_topic(conn, repo: Path, task):
    reader = add_agent(conn, "architect-1", "architect")
    messaging.subscribe(conn, reader.id, task.topic)
    item_id = work.add_item(conn, task.id, "coder", "write the endpoint", "architect-1")
    row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    assert (row["status"], row["role"], row["created_by"]) == ("queued", "coder", "architect-1")
    coder = add_agent(conn, "coder-1", "coder")
    messaging.subscribe(conn, coder.id, task.topic, from_start=True)
    texts = [d.text for d in messaging.checkpoint(conn, coder, repo) if d.topic == task.topic]
    assert any(f"Work item {item_id}" in text and "write the endpoint" in text for text in texts)


def test_claim_delivers_item_and_subworktree(conn, repo: Path, task):
    coder = add_agent(conn, "coder-1", "coder")
    item_id = work.add_item(conn, task.id, "coder", "write the endpoint", "architect-1")
    got = claim(conn, repo, coder)
    sub = Path(task.worktree) / ".cache" / "clankerswarm" / "worktrees" / f"coder-1-item-{item_id}"
    branch = f"{task.branch}--coder-1-item-{item_id}"
    assert got.kind == "work_item"
    assert got.text == (
        f'Work item {item_id} (task {task.id} "add the refresh endpoint", from architect-1): '
        "write the endpoint\n"
        f"Work only in {sub}. When done: commit, merge {task.branch} into your branch, resolve "
        f'conflicts there, then clankerswarm item done {item_id} "<summary>".'
    )
    assert git(sub, "rev-parse", "--abbrev-ref", "HEAD") == branch
    row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    assert (row["status"], row["claimed_by"], row["sub_worktree"], row["branch"]) == (
        "claimed", "coder-1", str(sub), branch
    )
    assert row["title"] == "Some Title"
    member = conn.execute("SELECT title FROM members WHERE id = 'coder-1'").fetchone()
    assert member["title"] == "Some Title"
    assert conn.execute(
        "SELECT 1 FROM subscriptions WHERE member = 'coder-1' AND topic = ?", (task.topic,)
    ).fetchone()


def test_claim_via_checkpoint_comes_first(conn, repo: Path, task):
    coder = add_agent(conn, "coder-1", "coder")
    work.add_item(conn, task.id, "coder", "write the endpoint", "architect-1")
    got = messaging.checkpoint(
        conn, coder, repo, claim=lambda c, m: claim(c, repo, m)
    )
    assert got[0].kind == "work_item"
    # subscribed from the start: the item's announcement follows
    assert any(d.topic == task.topic for d in got[1:])


def test_claim_only_own_role(conn, repo: Path, task):
    reviewer = add_agent(conn, "code-reviewer-1", "code-reviewer")
    work.add_item(conn, task.id, "coder", "write the endpoint", "architect-1")
    assert claim(conn, repo, reviewer) is None
    guest = identity.Member("guest-x", "guest", None)
    assert claim(conn, repo, guest) is None


def test_no_second_claim_while_open(conn, repo: Path, task):
    coder = add_agent(conn, "coder-1", "coder")
    first = work.add_item(conn, task.id, "coder", "one", "architect-1")
    work.add_item(conn, task.id, "coder", "two", "architect-1")
    assert claim(conn, repo, coder).text.startswith(f"Work item {first} ")
    assert claim(conn, repo, coder) is None


def _claim_in_process(root: str, member_id: str, start, results) -> None:
    connection = db.connect(Path(root))
    try:
        start.wait(10)
        got = work.claim_next(
            connection, identity.Member(member_id, "agent", "coder"), root=Path(root),
            titler=titler,
        )
        results.put((member_id, got is not None))
    finally:
        connection.close()


def test_concurrent_claim_one_winner(conn, repo: Path, task):
    add_agent(conn, "coder-1", "coder")
    add_agent(conn, "coder-2", "coder")
    work.add_item(conn, task.id, "coder", "only one", "architect-1")
    ctx = multiprocessing.get_context("spawn")
    start = ctx.Event()
    results = ctx.Queue()
    procs = [
        ctx.Process(target=_claim_in_process, args=(str(repo), m, start, results))
        for m in ("coder-1", "coder-2")
    ]
    for proc in procs:
        proc.start()
    start.set()
    got = [results.get(timeout=60) for _ in procs]
    for proc in procs:
        proc.join(30)
        assert proc.exitcode == 0
    assert sorted(won for _, won in got) == [False, True]
    rows = conn.execute("SELECT claimed_by FROM items WHERE status = 'claimed'").fetchall()
    assert len(rows) == 1


def claimed(conn, repo, task, text="write the endpoint"):
    coder = add_agent(conn, "coder-1", "coder")
    item_id = work.add_item(conn, task.id, "coder", text, "architect-1")
    claim(conn, repo, coder)
    row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    return coder, item_id, Path(row["sub_worktree"]), row["branch"]


def test_item_done_fast_forwards_and_cleans(conn, repo: Path, task):
    coder, item_id, sub, branch = claimed(conn, repo, task)
    reader = add_agent(conn, "architect-1", "architect")
    messaging.subscribe(conn, reader.id, task.topic)
    commit(sub, "endpoint.py")
    head = git(sub, "rev-parse", "HEAD")
    work.item_done(conn, repo, coder, item_id, "endpoint written")
    assert git(repo, "rev-parse", task.branch) == head
    assert not sub.exists()
    assert git(repo, "branch", "--list", branch) == ""
    row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    assert (row["status"], row["summary"]) == ("done", "endpoint written")
    assert row["done_at"]
    member = conn.execute("SELECT title FROM members WHERE id = 'coder-1'").fetchone()
    assert member["title"] == "idle"
    texts = [d.text for d in messaging.checkpoint(conn, reader, repo) if d.topic == task.topic]
    assert any("endpoint written" in text for text in texts)


def test_item_done_refuses_when_task_branch_moved(conn, repo: Path, task):
    coder, item_id, sub, branch = claimed(conn, repo, task)
    commit(sub, "endpoint.py")
    commit(Path(task.worktree), "other.py")  # another worker landed first
    task_head = git(repo, "rev-parse", task.branch)
    with pytest.raises(Refused, match="task branch moved: merge it again"):
        work.item_done(conn, repo, coder, item_id, "endpoint written")
    assert sub.exists()
    assert git(repo, "branch", "--list", branch) != ""
    assert git(repo, "rev-parse", task.branch) == task_head
    row = conn.execute("SELECT status FROM items WHERE id = ?", (item_id,)).fetchone()
    assert row["status"] == "claimed"


def test_item_done_refuses_dirty_subworktree(conn, repo: Path, task):
    coder, item_id, sub, _ = claimed(conn, repo, task)
    (sub / "wip.py").write_text("x\n")
    with pytest.raises(Refused, match="sub-worktree has uncommitted changes"):
        work.item_done(conn, repo, coder, item_id, "done")
    assert sub.exists()


def test_item_done_refuses_dirty_task_worktree(conn, repo: Path, task):
    coder, item_id, sub, _ = claimed(conn, repo, task)
    commit(sub, "endpoint.py")
    (Path(task.worktree) / "README").write_text("dirty\n")
    with pytest.raises(Refused, match="task worktree has uncommitted changes"):
        work.item_done(conn, repo, coder, item_id, "done")
    assert sub.exists()


def test_item_done_not_yours(conn, repo: Path, task):
    _, item_id, _, _ = claimed(conn, repo, task)
    other = add_agent(conn, "coder-2", "coder")
    with pytest.raises(Refused, match=f"item {item_id} is not yours"):
        work.item_done(conn, repo, other, item_id, "done")


def test_item_release_requeues(conn, repo: Path, task):
    coder, item_id, sub, branch = claimed(conn, repo, task)
    work.item_release(conn, repo, coder, item_id, "wrong role")
    assert not sub.exists()
    assert git(repo, "branch", "--list", branch) == ""
    row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    assert (row["status"], row["claimed_by"], row["sub_worktree"]) == ("queued", None, None)
    assert conn.execute(
        "SELECT 1 FROM messages WHERE topic = ? AND text LIKE '%wrong role%'", (task.topic,)
    ).fetchone()
    other = add_agent(conn, "coder-2", "coder")
    assert claim(conn, repo, other) is not None


def test_item_release_with_sub_worktree_gone(conn, repo: Path, task):
    coder, item_id, sub, branch = claimed(conn, repo, task)
    shutil.rmtree(sub)
    work.item_release(conn, repo, coder, item_id, "lost the worktree")
    assert git(repo, "branch", "--list", branch) == ""
    assert str(sub) not in git(repo, "worktree", "list")
    assert claim(conn, repo, coder) is not None


def test_remove_task_refused_while_claimed(conn, repo: Path, task):
    claimed(conn, repo, task)
    with pytest.raises(Refused, match=f"task {task.id} has claimed items"):
        work.remove_task(conn, repo, task.id)
    assert Path(task.worktree).exists()


def test_remove_task_removes_worktree_and_branch(conn, repo: Path, task):
    work.remove_task(conn, repo, task.id)
    assert not Path(task.worktree).exists()
    assert git(repo, "branch", "--list", task.branch) == ""
    assert conn.execute("SELECT 1 FROM topics WHERE name = ?", (task.topic,)).fetchone()


def test_remove_task_refused_when_dirty(conn, repo: Path, task):
    (Path(task.worktree) / "README").write_text("dirty\n")
    with pytest.raises(Refused, match="task worktree has uncommitted changes"):
        work.remove_task(conn, repo, task.id)


def test_send_from_subworktree_targets_task_topic(conn, repo: Path, task, monkeypatch, capsys):
    _, _, sub, _ = claimed(conn, repo, task)
    for key in ("CLANKERSWARM_AGENT", "CLANKERSWARM_AGENT_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "guest-session")
    monkeypatch.chdir(sub)
    assert cli.main(["send", "from the sub-worktree"]) == 0
    row = conn.execute(
        "SELECT topic FROM messages WHERE text = 'from the sub-worktree'"
    ).fetchone()
    assert row["topic"] == task.topic
    assert not conn.execute(
        "SELECT 1 FROM topics WHERE name LIKE 'coder-1-item-%'"
    ).fetchone()


def test_cli_task_and_item_commands(repo: Path, monkeypatch, capsys):
    for key in ("CLANKERSWARM_AGENT", "CLANKERSWARM_AGENT_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CLANKERSWARM_AGENT_ID", "orchestrator")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(cli, "_titler", lambda root: titler)  # never the real provider
    assert cli.main(["task", "add", "the refresh endpoint", "--slug", "refresh", "--json"]) == 0

    task_id = json.loads(capsys.readouterr().out)["task"]["id"]
    assert cli.main(["item", "add", "--task", str(task_id), "--role", "coder", "write it"]) == 0
    capsys.readouterr()
    assert cli.main(["item", "list", "--json"]) == 0
    items = json.loads(capsys.readouterr().out)["items"]
    assert [(i["role"], i["status"]) for i in items] == [("coder", "queued")]
    assert cli.main(["task", "list"]) == 0
    assert f"refresh-{task_id}" in capsys.readouterr().out
    assert cli.main(["item", "done", str(items[0]["id"]), "x"]) == 4
    assert "is not yours" in capsys.readouterr().err
    assert cli.main(["task", "remove", str(task_id)]) == 0


def test_add_item_sets_created_at(conn, repo: Path, task):
    item_id = work.add_item(conn, task.id, "coder", "write the endpoint", "architect-1")
    row = conn.execute("SELECT created_at FROM items WHERE id = ?", (item_id,)).fetchone()
    assert row["created_at"]


def test_new_task_is_open(conn, repo: Path, task):
    assert task.status == "open"
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task.id,)).fetchone()
    assert (row["status"], row["started_at"], row["done_at"]) == ("open", None, None)


def test_first_claim_starts_task(conn, repo: Path, task):
    _, item_id, _, _ = claimed(conn, repo, task)
    item = conn.execute("SELECT claimed_at FROM items WHERE id = ?", (item_id,)).fetchone()
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task.id,)).fetchone()
    assert row["status"] == "in_progress"
    assert row["started_at"] == item["claimed_at"]
    conn.execute("UPDATE tasks SET started_at = 'first' WHERE id = ?", (task.id,))
    work.add_item(conn, task.id, "coder", "another", "architect-1")
    second = add_agent(conn, "coder-2", "coder")
    assert claim(conn, repo, second) is not None
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task.id,)).fetchone()
    assert (row["status"], row["started_at"]) == ("in_progress", "first")


def test_task_done_refused_while_items_open(conn, repo: Path, task):
    _, claimed_id, _, _ = claimed(conn, repo, task)
    queued_id = work.add_item(conn, task.id, "code-reviewer", "review it", "architect-1")
    architect = add_agent(conn, "architect-1", "architect")
    with pytest.raises(Refused) as refused:
        work.task_done(conn, repo, architect, task.id)
    assert str(claimed_id) in str(refused.value)
    assert str(queued_id) in str(refused.value)
    row = conn.execute("SELECT status, done_at FROM tasks WHERE id = ?", (task.id,)).fetchone()
    assert (row["status"], row["done_at"]) == ("in_progress", None)


def test_task_done_sets_done(conn, repo: Path, task):
    coder, item_id, sub, _ = claimed(conn, repo, task)
    commit(sub, "endpoint.py")
    work.item_done(conn, repo, coder, item_id, "endpoint written")
    architect = add_agent(conn, "architect-1", "architect")
    work.task_done(conn, repo, architect, task.id)
    row = conn.execute("SELECT status, done_at FROM tasks WHERE id = ?", (task.id,)).fetchone()
    assert row["status"] == "done"
    assert row["done_at"]


def test_task_done_idempotent(conn, repo: Path, task):
    architect = add_agent(conn, "architect-1", "architect")
    work.task_done(conn, repo, architect, task.id)
    first = conn.execute("SELECT done_at FROM tasks WHERE id = ?", (task.id,)).fetchone()
    work.task_done(conn, repo, architect, task.id)
    row = conn.execute("SELECT status, done_at FROM tasks WHERE id = ?", (task.id,)).fetchone()
    assert (row["status"], row["done_at"]) == ("done", first["done_at"])


def test_task_done_unknown_task(conn, repo: Path):
    architect = add_agent(conn, "architect-1", "architect")
    with pytest.raises(work.WorkError, match="unknown task 99"):
        work.task_done(conn, repo, architect, 99)
