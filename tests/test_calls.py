"""The call store: calls, waits, questions, side-effect marks and the tree's cost."""

import sqlite3
from pathlib import Path

import pytest

from clankerswarm import calls, db
from clankerswarm.calls import CallError


def agent(worktree: Path, name: str) -> Path:
    """A worktree agent `name`: `clankerswarm/agents/<name>/SKILL.md`."""
    path = worktree / "clankerswarm" / "agents" / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name}\ndescription: a test agent\n---\n")
    return path


@pytest.fixture
def conn(repo):
    for name in ("alpha", "beta", "gamma"):
        agent(repo, name)
    conn = db.connect(repo)
    yield conn
    conn.close()


def make(conn, repo, skill="alpha", *, parent=None, lead="lead-a", inputs=None, context=None,
         budget_usd=None):
    return calls.create_call(
        conn, skill=skill, inputs=inputs or {}, context=context or [], parent=parent, lead=lead,
        worktree=repo, tier="low", budget_usd=budget_usd,
    )


def test_create_call_stores_the_record(conn, repo):
    call = make(conn, repo, inputs={"focus": "tests"}, context=["file:README"], budget_usd=5.0)
    assert call.id == call.root
    assert call.parent is None
    assert call.depth == 1
    assert call.status == "queued"
    assert call.outcome is None
    assert call.restarts == 0
    assert call.inputs == {"focus": "tests"}
    assert call.context == ["file:README"]
    assert call.worktree == str(repo)
    assert call.lead == "lead-a"
    assert call.session_id
    assert calls.get_call(conn, call.id) == call
    row = conn.execute("SELECT budget_usd, key FROM calls WHERE id = ?", (call.id,)).fetchone()
    assert row["budget_usd"] == 5.0
    assert len(row["key"]) == 64


def test_identical_call_reattaches(conn, repo):
    parent = make(conn, repo)
    first = make(conn, repo, "beta", parent=parent.id, inputs={"a": "1", "b": "2"}, context=["x"])
    again = make(conn, repo, "beta", parent=parent.id, inputs={"b": "2", "a": "1"}, context=["x"])
    assert again.id == first.id
    other = make(conn, repo, "beta", parent=parent.id, inputs={"a": "1"}, context=["x"])
    assert other.id != first.id
    # the lead's own calls re-attach too
    assert make(conn, repo, "gamma").id == make(conn, repo, "gamma").id
    # another lead's identical call is its own
    assert make(conn, repo, "gamma", lead="lead-b").id != make(conn, repo, "gamma").id
    assert conn.execute("SELECT count(*) FROM calls").fetchone()[0] == 5


def test_closed_call_does_not_reattach(conn, repo):
    parent = make(conn, repo)
    first = make(conn, repo, "beta", parent=parent.id)
    calls.return_call(conn, first.id, {"done": True})
    again = make(conn, repo, "beta", parent=parent.id)
    assert again.id != first.id
    assert again.status == "queued"


def test_return_twice_refused(conn, repo):
    call = make(conn, repo)
    calls.return_call(conn, call.id, {"findings": [1]})
    with pytest.raises(CallError):
        calls.return_call(conn, call.id, {"findings": [2]})
    stored = calls.get_call(conn, call.id)
    assert stored.status == "closed"
    assert stored.outcome == {"findings": [1]}


def test_return_after_fail_refused(conn, repo):
    call = make(conn, repo)
    calls.fail_call(conn, call.id, "watchdog: idle")
    with pytest.raises(CallError):
        calls.return_call(conn, call.id, {"late": True})
    stored = calls.get_call(conn, call.id)
    assert stored.status == "closed"
    assert stored.outcome == {"outcome": "failed", "reason": "watchdog: idle"}
    with pytest.raises(CallError):
        calls.fail_call(conn, call.id, "again")


def test_fail_closes_every_open_call_below(conn, repo):
    root = make(conn, repo)
    child = make(conn, repo, "beta", parent=root.id)
    grandchild = make(conn, repo, "gamma", parent=child.id)
    calls.fail_call(conn, root.id, "host: tab creation failed")
    for call_id in (root.id, child.id, grandchild.id):
        stored = calls.get_call(conn, call_id)
        assert stored.status == "closed"
        assert stored.outcome["outcome"] == "failed"


def test_return_refused_while_a_child_is_open(conn, repo):
    root = make(conn, repo)
    child = make(conn, repo, "beta", parent=root.id)
    with pytest.raises(CallError):
        calls.return_call(conn, root.id, {})
    assert calls.get_call(conn, root.id).status == "queued"
    calls.return_call(conn, child.id, {})
    calls.return_call(conn, root.id, {})


def test_call_from_a_closed_parent_refused(conn, repo):
    root = make(conn, repo)
    calls.return_call(conn, root.id, {})
    with pytest.raises(CallError):
        make(conn, repo, "beta", parent=root.id)


def test_unknown_skill_refused_before_writing(conn, repo):
    with pytest.raises(CallError):
        make(conn, repo, "nowhere")
    assert conn.execute("SELECT count(*) FROM calls").fetchone()[0] == 0


def test_input_file_frozen(conn, repo, tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("the brief, first version\n")
    inputs = calls.parse_inputs([f"brief=@{brief.name}", "focus=tests=and=more"], cwd=tmp_path)
    assert inputs == {"brief": "the brief, first version\n", "focus": "tests=and=more"}
    call = make(conn, repo, inputs=inputs)
    brief.write_text("edited after the call\n")
    assert calls.get_call(conn, call.id).inputs["brief"] == "the brief, first version\n"
    with pytest.raises(CallError):
        calls.parse_inputs(["no-equals-sign"], cwd=tmp_path)
    with pytest.raises(CallError):
        calls.parse_inputs(["x=@missing.md"], cwd=tmp_path)


def test_question_routes_to_its_trees_lead(conn, repo):
    tree_a = make(conn, repo, lead="lead-a")
    tree_b = make(conn, repo, lead="lead-b")
    child_a = make(conn, repo, "beta", parent=tree_a.id)
    question = calls.ask(conn, child_a.id, "Which zone?", ["UTC", "local"], 2)
    assert calls.get_call(conn, child_a.id).status == "waiting"

    wait_b = calls.register_wait(conn, waiter=None, lead="lead-b", on=[tree_b.id], mode="any")
    assert calls.ready(conn, wait_b) is None
    wait_a = calls.register_wait(conn, waiter=None, lead="lead-a", on=[tree_a.id], mode="any")
    got = calls.ready(conn, wait_a)
    assert got["closed"] == []
    assert got["questions"] == [{
        "id": question, "text": "Which zone?", "options": ["UTC", "local"], "recommended": 2,
        "call": child_a.id, "kind": "ask",
    }]
    row = conn.execute("SELECT lead, root FROM questions WHERE id = ?", (question,)).fetchone()
    assert (row["lead"], row["root"]) == ("lead-a", tree_a.id)


def test_answer_wakes_the_asker_once(conn, repo):
    root = make(conn, repo)
    question = calls.ask(conn, root.id, "Go on?", [], None)
    wait = conn.execute("SELECT id FROM waits WHERE waiter = ?", (root.id,)).fetchone()["id"]
    assert calls.ready(conn, wait) is None
    calls.answer(conn, question, "yes")
    got = calls.ready(conn, wait)
    assert got["questions"][0]["id"] == question
    assert got["questions"][0]["answer"] == "yes"
    assert calls.get_call(conn, root.id).status == "running"
    assert calls.ready(conn, wait) is None
    with pytest.raises(CallError):
        calls.answer(conn, question, "again")
    with pytest.raises(CallError):
        calls.answer(conn, 999, "no such question")


def test_wait_any_and_all(conn, repo):
    root = make(conn, repo)
    one = make(conn, repo, "alpha", parent=root.id)
    two = make(conn, repo, "beta", parent=root.id)
    wait_all = calls.register_wait(conn, waiter=root.id, lead=None, on=[one.id, two.id], mode="all")
    assert calls.get_call(conn, root.id).status == "waiting"
    calls.return_call(conn, one.id, {"n": 1})
    assert calls.ready(conn, wait_all) is None
    calls.return_call(conn, two.id, {"n": 2})
    got = calls.ready(conn, wait_all)
    assert got["closed"] == [{"call": one.id, "outcome": {"n": 1}},
                             {"call": two.id, "outcome": {"n": 2}}]
    assert calls.ready(conn, wait_all) is None  # delivered once

    lead_root = make(conn, repo, "gamma")
    other = make(conn, repo, "alpha")
    wait_any = calls.register_wait(conn, waiter=None, lead="lead-a",
                                   on=[lead_root.id, other.id], mode="any")
    assert calls.ready(conn, wait_any) is None
    calls.fail_call(conn, other.id, "no return")
    got = calls.ready(conn, wait_any)
    assert got["closed"] == [{"call": other.id,
                              "outcome": {"outcome": "failed", "reason": "no return"}}]


def test_wait_on_already_closed_is_ready_at_once(conn, repo):
    root = make(conn, repo)
    child = make(conn, repo, "beta", parent=root.id)
    calls.return_call(conn, child.id, {"early": True})
    wait = calls.register_wait(conn, waiter=root.id, lead=None, on=[child.id], mode="all")
    row = conn.execute("SELECT satisfied FROM waits WHERE id = ?", (wait,)).fetchone()
    assert row["satisfied"] == 1
    assert calls.ready(conn, wait)["closed"] == [{"call": child.id, "outcome": {"early": True}}]


def test_wait_refused_on_a_call_not_ones_own(conn, repo):
    root = make(conn, repo)
    stranger = make(conn, repo, "beta")
    with pytest.raises(CallError):
        calls.register_wait(conn, waiter=root.id, lead=None, on=[stranger.id], mode="all")
    with pytest.raises(CallError):
        calls.register_wait(conn, waiter=None, lead="lead-b", on=[root.id], mode="all")
    with pytest.raises(CallError):
        calls.register_wait(conn, waiter=None, lead="lead-a", on=[root.id], mode="some")


def test_effect_marks(conn, repo):
    call = make(conn, repo)
    with pytest.raises(CallError):
        calls.mark_effect(conn, call.id, "commit", "done")
    calls.mark_effect(conn, call.id, "commit", "started")
    with pytest.raises(CallError):
        calls.mark_effect(conn, call.id, "commit", "started")
    calls.mark_effect(conn, call.id, "commit", "done")
    with pytest.raises(CallError):
        calls.mark_effect(conn, call.id, "commit", "started")
    row = conn.execute("SELECT state FROM effects WHERE call = ? AND what = 'commit'",
                       (call.id,)).fetchone()
    assert row["state"] == "done"


def test_tree_cost_sums_usage_of_every_call_in_tree(conn, repo):
    root = make(conn, repo)
    child = make(conn, repo, "beta", parent=root.id)
    grandchild = make(conn, repo, "gamma", parent=child.id)
    other = make(conn, repo, "beta")
    for call_id, cost in ((root.id, 1.0), (child.id, 0.5), (grandchild.id, 0.25),
                          (other.id, 9.0), (None, 3.0)):
        conn.execute("INSERT INTO usage(kind, call, cost_usd) VALUES ('api_request', ?, ?)",
                     (call_id, cost))
    assert calls.tree_cost(conn, root.id) == pytest.approx(1.75)
    assert calls.tree_cost(conn, other.id) == pytest.approx(9.0)


def test_depth_is_parent_depth_plus_one(conn, repo):
    root = make(conn, repo)
    child = make(conn, repo, "beta", parent=root.id)
    grandchild = make(conn, repo, "gamma", parent=child.id)
    assert (root.depth, child.depth, grandchild.depth) == (1, 2, 3)
    assert grandchild.root == root.id
    assert grandchild.lead == "lead-a"


# The schema as it stood at schema_version 2: the usage table without `call`, no call tables.
SCHEMA_2 = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE usage(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('api_request', 'tool_result')),
    member TEXT, role TEXT, task INTEGER, item INTEGER, model TEXT,
    input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
    cache_creation_tokens INTEGER, cost_usd REAL, duration_ms REAL, ttft_ms REAL,
    tool_name TEXT, success INTEGER, session_id TEXT
);
INSERT INTO meta(key, value) VALUES ('schema_version', '2');
INSERT INTO usage(kind, member, cost_usd) VALUES ('api_request', 'coder-1', 0.5);
"""


def test_schema_2_database_migrates_in_place(repo):
    path = db.db_path(repo)
    old = sqlite3.connect(path)
    old.executescript(SCHEMA_2)
    old.commit()
    old.close()

    conn = db.connect(repo)
    try:
        version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        assert version["value"] == "3"
        row = conn.execute("SELECT member, cost_usd, call FROM usage").fetchone()
        assert (row["member"], row["cost_usd"], row["call"]) == ("coder-1", 0.5, None)
        tables = {
            r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"calls", "waits", "questions", "effects"} <= tables
    finally:
        conn.close()


def test_fail_and_ask_closes_and_asks_in_one_transaction(conn, repo):
    """No reader sees the call closed without its `failed` question (record §6.4, the model's
    NoSilentKill): a second connection reads the committed state before every statement of
    `fail_and_ask`, and a failure of the question's insert leaves the call open."""
    root = make(conn, repo)
    child = make(conn, repo, "beta", parent=root.id)
    reader = db.connect(repo)
    seen = []

    def observe(_statement):
        closed = reader.execute(
            "SELECT COUNT(*) FROM calls WHERE id = ? AND status = 'closed'", (child.id,)
        ).fetchone()[0]
        asked = reader.execute(
            "SELECT COUNT(*) FROM questions WHERE asker = ? AND kind = 'failed'", (child.id,)
        ).fetchone()[0]
        seen.append((closed, asked))

    conn.set_trace_callback(observe)
    try:
        question = calls.fail_and_ask(conn, child.id, "no return")
    finally:
        conn.set_trace_callback(None)
    observe(None)
    assert question is not None
    assert seen[-1] == (1, 1)
    assert all(asked or not closed for closed, asked in seen), seen
    reader.close()


def test_fail_and_ask_rolls_back_the_close_when_the_ask_fails(conn, repo):
    """A crash before the question exists leaves the call open: never a silent kill."""
    call = make(conn, repo)
    conn.execute(
        "CREATE TEMP TRIGGER no_question BEFORE INSERT ON main.questions"
        " BEGIN SELECT RAISE(ABORT, 'crash before the question'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        calls.fail_and_ask(conn, call.id, "no return")
    conn.execute("DROP TRIGGER temp.no_question")
    assert calls.get_call(conn, call.id).status != "closed"
    assert conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0] == 0
