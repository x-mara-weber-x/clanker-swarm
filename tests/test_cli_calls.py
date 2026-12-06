"""The call verbs: `call`, `await`, `return`, `ask`, `answer`, `effect`."""

import json
import os
from pathlib import Path

import pytest

from clankerswarm import calls, cli, db


@pytest.fixture
def project(repo: Path, monkeypatch) -> Path:
    for key in list(os.environ):
        if key.startswith(("CLANKERSWARM_", "CLAUDE", "AI_AGENT", "CODEX_", "HERDR_")):
            monkeypatch.delenv(key, raising=False)
    for name in ("alpha", "beta"):
        path = repo / "clankerswarm" / "agents" / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nname: {name}\ndescription: test\n---\n")
    monkeypatch.chdir(repo)
    return repo


@pytest.fixture
def be(monkeypatch):
    """Switch the caller: the lead by its session id, or a worker by its call id."""

    def switch(*, lead: str | None = None, call: int | None = None):
        for key in ("CLAUDE_CODE_SESSION_ID", "CLANKERSWARM_CALL"):
            monkeypatch.delenv(key, raising=False)
        if lead:
            monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", lead)
        if call is not None:
            monkeypatch.setenv("CLANKERSWARM_CALL", str(call))
            monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", f"worker-of-{call}")

    return switch


def run(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def run_json(capsys, *argv: str) -> tuple[int, dict]:
    code, out, err = run(capsys, *argv, "--json")
    return code, (json.loads(out) if out.strip() else {"stderr": err})


def stored(repo: Path, call_id: int) -> calls.Call:
    conn = db.connect(repo)
    try:
        return calls.get_call(conn, call_id)
    finally:
        conn.close()


def test_call_json_shape_and_depth(project, be, capsys):
    be(lead="lead-a")
    (project / "brief.md").write_text("the brief\n")
    code, out = run_json(capsys, "call", "alpha", "--input", "brief=@brief.md",
                         "--input", "focus=tests", "--context", "file:README", "--tier", "low")
    assert code == 0
    assert out == {"call": out["call"], "root": out["call"], "depth": 1, "reattached": False}
    root = stored(project, out["call"])
    assert root.inputs == {"brief": "the brief\n", "focus": "tests"}
    assert root.context == ["file:README"]
    assert root.lead == "lead-a"
    assert root.tier == "low"
    assert root.parent is None

    be(call=root.id)
    code, child = run_json(capsys, "call", "beta")
    assert code == 0
    assert child == {"call": child["call"], "root": root.id, "depth": 2, "reattached": False}
    assert stored(project, child["call"]).lead == "lead-a"
    code, again = run_json(capsys, "call", "beta")
    assert again["call"] == child["call"]
    assert again["reattached"] is True


def test_call_text_output(project, be, capsys):
    be(lead="lead-a")
    code, out, _ = run(capsys, "call", "alpha")
    assert code == 0
    assert out.startswith("Call 1 queued: alpha")


def test_call_budget_default_and_override(project, be, capsys):
    (project / "clankerswarm.yaml").write_text("budget_usd: 12\n")
    be(lead="lead-a")
    _, first = run_json(capsys, "call", "alpha")
    _, second = run_json(capsys, "call", "beta", "--budget", "3.5")
    conn = db.connect(project)
    try:
        budgets = dict(conn.execute("SELECT id, budget_usd FROM calls").fetchall())
    finally:
        conn.close()
    assert budgets == {first["call"]: 12.0, second["call"]: 3.5}


def test_call_with_a_haiku_tier_refused(project, be, capsys):
    (project / "omc").mkdir()
    (project / "omc" / "config.yaml").write_text("models:\n  low: claude-haiku-4-5\n")
    be(lead="lead-a")
    code, _, err = run(capsys, "call", "alpha", "--tier", "low", "--json")
    assert code == 4
    assert "haiku" in err
    code, _, _ = run(capsys, "call", "alpha", "--tier", "haiku")
    assert code == 4
    conn = db.connect(project)
    try:
        assert conn.execute("SELECT count(*) FROM calls").fetchone()[0] == 0
    finally:
        conn.close()


def test_call_tier_from_agent_toml(project, be, capsys):
    (project / "clankerswarm" / "agents" / "alpha" / "agent.toml").write_text('tier = "max"\n')
    be(lead="lead-a")
    _, out = run_json(capsys, "call", "alpha")
    assert stored(project, out["call"]).tier == "max"
    _, out = run_json(capsys, "call", "beta")
    assert stored(project, out["call"]).tier == "medium"


def test_call_effort_from_agent_toml(project, be, capsys):
    (project / "clankerswarm" / "agents" / "alpha" / "agent.toml").write_text(
        'tier = "low"\neffort = "high"\n'
    )
    be(lead="lead-a")
    _, out = run_json(capsys, "call", "alpha")
    assert stored(project, out["call"]).effort == "high"
    _, out = run_json(capsys, "call", "beta")
    assert stored(project, out["call"]).effort is None


def test_call_with_an_unknown_effort_refused(project, be, capsys):
    (project / "clankerswarm" / "agents" / "alpha" / "agent.toml").write_text('effort = "huge"\n')
    be(lead="lead-a")
    code, _, err = run(capsys, "call", "alpha", "--json")
    assert code == 4
    assert "huge" in err


def test_call_without_a_caller_refused(project, be, capsys):
    be()
    code, _, err = run(capsys, "call", "alpha")
    assert code == 4
    assert "--lead" in err
    code, out = run_json(capsys, "call", "alpha", "--lead", "lead-x")
    assert code == 0
    assert stored(project, out["call"]).lead == "lead-x"


def test_lead_await_any_returns_when_one_closes(project, be, capsys):
    be(lead="lead-a")
    _, one = run_json(capsys, "call", "alpha")
    _, two = run_json(capsys, "call", "beta")
    be(call=one["call"])
    assert run_json(capsys, "return", '{"found": 3}')[0] == 0
    be(lead="lead-a")
    code, out = run_json(capsys, "await", str(one["call"]), str(two["call"]), "--any")
    assert code == 0
    assert out == {"closed": [{"call": one["call"], "outcome": {"found": 3}}], "questions": []}


def test_lead_await_polls_until_a_call_closes(project, be, capsys, monkeypatch):
    be(lead="lead-a")
    _, one = run_json(capsys, "call", "alpha")
    sleeps = []

    def close_on_sleep(seconds):
        sleeps.append(seconds)
        conn = db.connect(project)
        try:
            calls.return_call(conn, one["call"], {"late": True})
        finally:
            conn.close()

    monkeypatch.setattr(cli.time, "sleep", close_on_sleep)
    code, out = run_json(capsys, "await", str(one["call"]))
    assert code == 0
    assert sleeps == [1.0]
    assert out["closed"] == [{"call": one["call"], "outcome": {"late": True}}]


def test_lead_await_returns_when_a_question_arrives(project, be, capsys):
    be(lead="lead-a")
    _, root = run_json(capsys, "call", "alpha")
    be(call=root["call"])
    _, child = run_json(capsys, "call", "beta")
    be(call=child["call"])
    code, asked = run_json(capsys, "ask", "Which zone?", "--option", "UTC", "--option", "local",
                           "--recommended", "1")
    assert code == 0
    be(lead="lead-a")
    code, out = run_json(capsys, "await", str(root["call"]))
    assert code == 0
    assert out == {"closed": [], "questions": [{
        "id": asked["question"], "text": "Which zone?", "options": ["UTC", "local"],
        "recommended": 1, "call": child["call"], "kind": "ask",
    }]}


def test_lead_await_timeout(project, be, capsys, monkeypatch):
    be(lead="lead-a")
    _, one = run_json(capsys, "call", "alpha")
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    code, out = run_json(capsys, "await", str(one["call"]), "--timeout", "0")
    assert code == 0
    assert out == {"closed": [], "questions": [], "timeout": True}


def test_worker_await_registers_the_wait_and_ends_the_turn(project, be, capsys):
    be(lead="lead-a")
    _, root = run_json(capsys, "call", "alpha")
    be(call=root["call"])
    _, child = run_json(capsys, "call", "beta")
    code, out, _ = run(capsys, "await", str(child["call"]))
    assert code == 0
    assert out.strip() == cli.END_TURN_TEXT
    assert stored(project, root["call"]).status == "waiting"
    code, out = run_json(capsys, "await", str(child["call"]), "--any")
    assert code == 0
    assert out == {"wait": out["wait"], "on": [child["call"]], "mode": "any",
                   "next": cli.END_TURN_TEXT}


def test_await_on_a_stranger_refused(project, be, capsys):
    be(lead="lead-a")
    _, one = run_json(capsys, "call", "alpha")
    be(lead="lead-b")
    code, _, _ = run(capsys, "await", str(one["call"]))
    assert code == 4


def test_return_json_and_exit_codes(project, be, capsys):
    be(lead="lead-a")
    _, one = run_json(capsys, "call", "alpha")
    code, _, _ = run(capsys, "return", "{}")
    assert code == 4  # the lead never returns
    be(call=one["call"])
    assert run(capsys, "return", "not json")[0] == 2
    assert run(capsys, "return", "[1, 2]")[0] == 2
    code, out = run_json(capsys, "return", '{"ok": true}')
    assert code == 0
    assert out == {"call": one["call"], "status": "closed"}
    code, _, err = run(capsys, "return", '{"ok": false}')
    assert code == 4
    assert stored(project, one["call"]).outcome == {"ok": True}


def test_ask_and_answer(project, be, capsys):
    be(lead="lead-a")
    _, one = run_json(capsys, "call", "alpha")
    be(call=one["call"])
    assert run(capsys, "ask", "Go?", "--option", "yes", "--recommended", "2")[0] == 2
    code, out, _ = run(capsys, "ask", "Go?", "--option", "yes", "--option", "no")
    assert code == 0
    assert out.strip().endswith(cli.END_TURN_TEXT)
    question = 1
    be(lead="lead-b")
    assert run(capsys, "answer", str(question), "yes")[0] == 4
    be(lead="lead-a")
    code, out = run_json(capsys, "answer", str(question), "yes")
    assert code == 0
    assert out == {"question": question, "answered": True}
    assert run(capsys, "answer", str(question), "no")[0] == 4


def test_effect_marks(project, be, capsys):
    be(lead="lead-a")
    _, one = run_json(capsys, "call", "alpha")
    be(call=one["call"])
    assert run(capsys, "effect", "done", "commit")[0] == 4
    code, out = run_json(capsys, "effect", "start", "commit")
    assert code == 0
    assert out == {"call": one["call"], "what": "commit", "state": "started"}
    code, out = run_json(capsys, "effect", "done", "commit")
    assert out["state"] == "done"
    be(lead="lead-a")
    assert run(capsys, "effect", "start", "push")[0] == 4


# --- the engine started again (record §6.6) ---------------------------------------------------


def test_lead_await_starts_a_gone_engine_on_every_poll(project, be, capsys, monkeypatch, no_engine):
    """The engine dies while the lead blocks in `await`: the next poll starts it again."""
    be(lead="lead-a")
    _, one = run_json(capsys, "call", "alpha")
    no_engine.clear()
    polls = []

    def close_on_second_sleep(seconds):
        polls.append(seconds)
        if len(polls) == 2:
            conn = db.connect(project)
            try:
                calls.return_call(conn, one["call"], {"late": True})
            finally:
                conn.close()

    monkeypatch.setattr(cli.time, "sleep", close_on_second_sleep)
    code, _ = run_json(capsys, "await", str(one["call"]))
    assert code == 0
    assert len(no_engine) == 3  # at entry and on each of the two polls


def test_worker_await_starts_a_gone_engine(project, be, capsys, no_engine):
    be(lead="lead-a")
    _, root = run_json(capsys, "call", "alpha")
    be(call=root["call"])
    _, child = run_json(capsys, "call", "beta")
    no_engine.clear()
    assert run_json(capsys, "await", str(child["call"]))[0] == 0
    assert no_engine == [project.resolve()]


def test_answer_starts_a_gone_engine(project, be, capsys, no_engine):
    be(lead="lead-a")
    _, root = run_json(capsys, "call", "alpha")
    be(call=root["call"])
    _, asked = run_json(capsys, "ask", "Go on?", "--option", "yes", "--option", "no")
    be(lead="lead-a")
    no_engine.clear()
    assert run_json(capsys, "answer", str(asked["question"]), "yes")[0] == 0
    assert no_engine == [project.resolve()]
