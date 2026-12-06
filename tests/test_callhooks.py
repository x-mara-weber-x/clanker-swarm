"""The call worker's hooks: Stop holds the wait, SessionStart re-injects, PreCompact the note."""

import io
import json
from pathlib import Path

import pytest

from clankerswarm import callhooks, calls, cli, db
from clankerswarm.providers.claude import ClaudeProvider


@pytest.fixture
def project(repo: Path) -> Path:
    for name in ("parent", "child"):
        path = repo / "clankerswarm" / "agents" / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nname: {name}\n---\n")
    return repo


@pytest.fixture
def conn(project):
    conn = db.connect(project)
    yield conn
    conn.close()


def _call(conn, project, skill="parent", parent=None, inputs=None):
    return calls.create_call(
        conn, skill=skill, inputs=inputs or {"brief": "the brief"}, context=["file:README"],
        parent=parent, lead="lead-1", worktree=project, tier="low", budget_usd=None,
    )


def _env(call_id: int) -> dict[str, str]:
    return {"CLANKERSWARM_CALL": str(call_id)}


class Clock:
    def __init__(self, on_sleep=None):
        self.t = 0.0
        self.slept = 0
        self.on_sleep = on_sleep

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds
        self.slept += 1
        if self.on_sleep:
            self.on_sleep(self.slept)


def test_stop_holds_a_waiting_worker_and_delivers_what_arrived(conn, project):
    parent = _call(conn, project)
    child = _call(conn, project, "child", parent=parent.id)
    calls.register_wait(conn, waiter=parent.id, lead=None, on=[child.id], mode="all")

    def close_child(n):
        if n == 2:
            calls.return_call(conn, child.id, {"outcome": "found"})

    clock = Clock(close_child)
    out = callhooks.stop({"cwd": str(project)}, _env(parent.id), project,
                         now=clock.now, sleep=clock.sleep, give_up_after=60)
    reason = json.loads(out)
    assert reason["decision"] == "block"
    assert f'Call {child.id} closed: {{"outcome": "found"}}' in reason["reason"]
    assert clock.slept == 2
    assert calls.get_call(conn, parent.id).status == "running"
    assert calls.open_wait(conn, parent.id) is None


def test_stop_delivers_an_answer(conn, project):
    worker = _call(conn, project)
    question = calls.ask(conn, worker.id, "Which way?", ["left", "right"], 1)
    calls.answer(conn, question, "left")
    out = json.loads(callhooks.stop({}, _env(worker.id), project))
    assert f"Question {question} (Which way?) answered: left" in out["reason"]


def test_stop_gives_up_after_its_time_and_keeps_waiting(conn, project):
    parent = _call(conn, project)
    child = _call(conn, project, "child", parent=parent.id)
    calls.register_wait(conn, waiter=parent.id, lead=None, on=[child.id], mode="all")
    clock = Clock()
    out = callhooks.stop({}, _env(parent.id), project,
                         now=clock.now, sleep=clock.sleep, give_up_after=5)
    assert json.loads(out) == {"decision": "block", "reason": callhooks.STILL_WAITING_TEXT}
    assert calls.get_call(conn, parent.id).status == "waiting"


def test_stop_tells_an_open_call_to_return_first_once_then_fails_it(conn, project):
    worker = _call(conn, project)
    out = callhooks.stop({"stop_hook_active": False}, _env(worker.id), project)
    assert json.loads(out) == {"decision": "block", "reason": callhooks.RETURN_FIRST_TEXT}
    assert calls.get_call(conn, worker.id).status != "closed"

    assert callhooks.stop({"stop_hook_active": True}, _env(worker.id), project) == ""
    closed = calls.get_call(conn, worker.id)
    assert closed.status == "closed"
    assert closed.outcome == {"outcome": "failed", "reason": "no return"}
    asked = conn.execute("SELECT kind, lead FROM questions WHERE asker = ?",
                         (worker.id,)).fetchall()
    assert [(row["kind"], row["lead"]) for row in asked] == [("failed", "lead-1")]


def test_stop_after_a_wake_nudges_again(conn, project):
    parent = _call(conn, project)
    child = _call(conn, project, "child", parent=parent.id)
    callhooks.stop({}, _env(parent.id), project)  # nudged once
    calls.register_wait(conn, waiter=parent.id, lead=None, on=[child.id], mode="all")
    calls.return_call(conn, child.id, {"outcome": "ok"})
    assert "closed" in json.loads(callhooks.stop({}, _env(parent.id), project))["reason"]
    out = callhooks.stop({"stop_hook_active": True}, _env(parent.id), project)
    assert json.loads(out)["reason"] == callhooks.RETURN_FIRST_TEXT


def test_stop_allows_a_returned_call(conn, project):
    worker = _call(conn, project)
    calls.return_call(conn, worker.id, {"outcome": "done"})
    assert callhooks.stop({}, _env(worker.id), project) == ""


def test_session_start_injects_inputs_calls_answers_and_handoff(conn, project):
    parent = _call(conn, project, inputs={"brief": "the brief", "focus": "tests"})
    child = _call(conn, project, "child", parent=parent.id)
    calls.return_call(conn, child.id, {"outcome": "found"})
    other = _call(conn, project, "child", parent=parent.id, inputs={"x": "2"})
    question = calls.ask(conn, parent.id, "Which way?", ["left", "right"], None)
    calls.answer(conn, question, "right")
    conn.execute("UPDATE calls SET handoff = 'I was halfway' WHERE id = ?", (parent.id,))

    out = json.loads(callhooks.session_start({}, _env(parent.id), project))
    context = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert f"You are clankerswarm call {parent.id}: skill parent, depth 1" in context
    assert "- brief: the brief" in context and "- focus: tests" in context
    assert "- file:README" in context
    assert f'- call {child.id} (child): closed, {{"outcome": "found"}}' in context
    assert f"- call {other.id} (child): queued" in context
    assert f"- question {question} (Which way?): answered: right" in context
    assert "I was halfway" in context


def test_session_start_inlines_earlier_calls_outcomes(conn, project):
    done = _call(conn, project, "child", inputs={"x": "1"})
    calls.return_call(conn, done.id, {"outcome": "found"})
    worker = calls.create_call(
        conn, skill="parent", inputs={"brief": "b"}, context=[f"outcome:{done.id}"],
        parent=None, lead="lead-1", worktree=project, tier="low", budget_usd=None,
    )
    out = json.loads(callhooks.session_start({}, _env(worker.id), project))
    context = out["hookSpecificOutput"]["additionalContext"]
    assert f'- outcome:{done.id}: {{"outcome": "found"}}' in context


def test_pre_compact_stores_the_handoff_note(conn, project, tmp_path):
    worker = _call(conn, project)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(json.dumps({"type": "assistant", "message": {
        "content": [{"type": "text", "text": "Read the stories; next the rules."}]}}) + "\n")
    assert callhooks.pre_compact({"transcript_path": str(transcript)}, _env(worker.id),
                                 project) == ""
    note = conn.execute("SELECT handoff FROM calls WHERE id = ?", (worker.id,)).fetchone()[0]
    assert "Read the stories; next the rules." in note
    assert f"Call {worker.id} (parent)" in note
    context = json.loads(callhooks.session_start({}, _env(worker.id), project))
    assert "Read the stories" in context["hookSpecificOutput"]["additionalContext"]


def test_non_call_sessions_are_untouched(conn, project):
    worker = _call(conn, project)
    for hook in (callhooks.stop, callhooks.session_start, callhooks.pre_compact):
        assert hook({}, {}, project) == ""
    assert callhooks.deny_ask({}) == ""
    row = conn.execute("SELECT nudged, handoff, status FROM calls WHERE id = ?",
                       (worker.id,)).fetchone()
    assert tuple(row) == (0, None, "queued")


def test_cli_hooks(conn, project, monkeypatch, capsys):
    worker = _call(conn, project)
    monkeypatch.delenv("CLANKERSWARM_AGENT", raising=False)
    monkeypatch.setenv("CLANKERSWARM_CALL", str(worker.id))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"cwd": str(project)})))
    assert cli.main(["hook", "call-stop"]) == 0
    assert json.loads(capsys.readouterr().out)["reason"] == callhooks.RETURN_FIRST_TEXT

    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    assert cli.main(["hook", "ask"]) == 0
    denial = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert denial["permissionDecision"] == "deny"
    assert "clankerswarm ask" in denial["permissionDecisionReason"]

    monkeypatch.delenv("CLANKERSWARM_CALL")
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"cwd": str(project)})))
    assert cli.main(["hook", "call-stop"]) == 0
    assert capsys.readouterr().out == ""


def test_call_hook_settings_shape():
    settings = ClaudeProvider().call_hook_settings("/bin/cs")["hooks"]
    assert settings["Stop"][0]["hooks"][0] == {
        "type": "command", "command": "/bin/cs hook call-stop", "timeout": 3600}
    assert settings["SessionStart"][0]["hooks"][0]["command"] == "/bin/cs hook call-start"
    assert settings["PreCompact"][0]["hooks"][0]["command"] == "/bin/cs hook call-compact"
    assert settings["PreToolUse"][0]["matcher"] == "AskUserQuestion"
    assert settings["PreToolUse"][0]["hooks"][0]["command"] == "/bin/cs hook ask"
