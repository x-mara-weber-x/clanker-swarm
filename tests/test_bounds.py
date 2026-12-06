"""The bounds and the watchdog (record §6.4): the budget per tree, the side effects held on
resume, too many open calls, an idle call, a crash loop; each a question to the lead."""

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fakes import FakeHerdr, FakeProvider

from clankerswarm import bounds, calls, config, db, engine

# The engine stamps its own rows with the wall clock: the checks run at it too.
NOW = datetime.now(UTC).replace(microsecond=0)


def iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def ago(minutes: float) -> str:
    return iso(NOW - timedelta(minutes=minutes))


@pytest.fixture
def project(repo: Path, monkeypatch, tmp_path) -> Path:
    for key in list(os.environ):
        if key.startswith(("CLANKERSWARM_CALL", "CLAUDE", "OTEL_")):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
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


def _call(conn, project, skill="parent", parent=None, brief="the brief", budget=None):
    return calls.create_call(
        conn, skill=skill, inputs={"brief": brief}, context=[], parent=parent, lead="lead-1",
        worktree=project, tier="low", budget_usd=budget,
    )


def _row(conn, call_id):
    return conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()


def _spend(conn, call_id, usd, ts=None):
    conn.execute(
        "INSERT INTO usage(ts, kind, call, cost_usd) VALUES (?, 'api_request', ?, ?)",
        (ts or ago(1), call_id, usd),
    )


def _questions(conn):
    return conn.execute("SELECT * FROM questions ORDER BY id").fetchall()


def _running(conn, call_id, started=None):
    conn.execute(
        "UPDATE calls SET status = 'running', started_at = ? WHERE id = ?",
        (started or ago(1), call_id),
    )


def _check(conn, host, cfg=None):
    return bounds.check(conn, now=iso(NOW), host=host, config=cfg or config.Config())


def _engine(project, host):
    return engine.Engine(project, host, FakeProvider(), command="/bin/cs",
                         report=lambda line: None)


def _starts(herdr):
    return [c for c in herdr.calls if c[0] == "agent_start"]


# --- the budget -------------------------------------------------------------------------------


def test_budget_80_percent_asks_once(conn, project):
    root = _call(conn, project, budget=10.0)
    _running(conn, root.id)
    _spend(conn, root.id, 7.9)
    assert _check(conn, FakeHerdr()) == []

    _spend(conn, root.id, 0.1)
    created = _check(conn, FakeHerdr())
    assert len(created) == 1
    question = _questions(conn)[0]
    assert (question["id"], question["asker"], question["kind"]) == (created[0], root.id,
                                                                     "watchdog")
    assert question["lead"] == "lead-1"
    assert "80 %" in question["text"] and "$8.00 of $10.00" in question["text"]
    assert _row(conn, root.id)["status"] == "running"

    assert _check(conn, FakeHerdr()) == []
    assert len(_questions(conn)) == 1


def test_budget_100_percent_stops_tree_and_asks(conn, project):
    herdr = FakeHerdr()
    eng = _engine(project, herdr)
    root = _call(conn, project, budget=10.0)
    child = _call(conn, project, "child", parent=root.id)
    grandchild = _call(conn, project, "child", parent=child.id, brief="deeper")
    other = _call(conn, project, brief="another tree", budget=10.0)
    eng.tick()
    tabs = {c: _row(conn, c)["host_tab"] for c in (root.id, child.id, grandchild.id)}
    _spend(conn, child.id, 6.0)
    _spend(conn, grandchild.id, 4.0)

    created = _check(conn, herdr)

    for call_id, tab in tabs.items():
        row = _row(conn, call_id)
        assert row["status"] == "closed"
        assert json.loads(row["outcome"]) == {"outcome": "failed", "reason": "budget"}
        assert (row["host_tab"], row["host_pane"]) == (None, None)
        assert ("close_tab", tab) in herdr.calls and tab not in herdr.tab_rows
    assert _row(conn, other.id)["status"] == "running"
    questions = _questions(conn)
    assert [q["id"] for q in questions] == created
    assert len(questions) == 1
    assert (questions[0]["asker"], questions[0]["kind"]) == (root.id, "budget")
    assert "$10.00 of $10.00" in questions[0]["text"]

    assert _check(conn, herdr) == []


def test_budget_stop_asks_before_any_tab_closes(conn, project):
    """`StopTree` is one step: a lead that sees the tree closed already has the question, even
    while the host is still stopping the workers (a process host waits for them to exit)."""
    seen = []

    class Watching(FakeHerdr):
        def close_tab(self, tab):
            closed = conn.execute(
                "SELECT count(*) FROM calls WHERE status = 'closed' AND root = ?", (root.id,)
            ).fetchone()[0]
            asked = conn.execute(
                "SELECT count(*) FROM questions WHERE kind = 'budget' AND root = ?", (root.id,)
            ).fetchone()[0]
            seen.append((closed, asked))
            super().close_tab(tab)

    herdr = Watching()
    eng = _engine(project, herdr)
    root = _call(conn, project, budget=1.0)
    _call(conn, project, "child", parent=root.id)
    eng.tick()
    _spend(conn, root.id, 1.0)

    _check(conn, herdr)

    assert seen and all(s == (2, 1) for s in seen), seen


def test_root_budget_overrides_default(conn, project):
    cfg = config.Config(budget_usd=20.0)
    own = _call(conn, project, brief="its own budget", budget=50.0)
    default = _call(conn, project, brief="the default budget")
    small = _call(conn, project, brief="a small budget", budget=5.0)
    for call in (own, default, small):
        _running(conn, call.id)
        _spend(conn, call.id, 18.0 if call is not small else 5.0)

    _check(conn, FakeHerdr(), cfg)

    asked = {(q["asker"], q["kind"]) for q in _questions(conn)}
    assert asked == {(default.id, "watchdog"), (small.id, "budget")}
    assert _row(conn, own.id)["status"] == "running"
    assert _row(conn, default.id)["status"] == "running"
    assert _row(conn, small.id)["status"] == "closed"


# --- side effects -----------------------------------------------------------------------------


def test_effect_started_not_done_on_resume_asks_and_holds_resume(conn, project):
    herdr = FakeHerdr()
    eng = _engine(project, herdr)
    call = _call(conn, project)
    eng.tick()
    calls.mark_effect(conn, call.id, "push", "started")
    herdr.kill_agent(_row(conn, call.id)["host_pane"])

    eng.tick()
    eng.tick()
    assert len(_starts(herdr)) == 1  # no relaunch until answered
    questions = _questions(conn)
    assert len(questions) == 1
    question = questions[0]
    assert (question["asker"], question["kind"], question["lead"]) == (call.id, "effect",
                                                                        "lead-1")
    assert "push" in question["text"]
    assert _row(conn, call.id)["status"] == "running"

    calls.answer(conn, question["id"], "It happened: go on after it")
    eng.tick()
    starts = _starts(herdr)
    assert len(starts) == 2
    args = starts[1][4]
    assert args[args.index("--resume") + 1] == call.session_id
    assert "It happened: go on after it" in args[-1] and "push" in args[-1]
    assert conn.execute("SELECT delivered FROM questions WHERE id = ?",
                        (question["id"],)).fetchone()[0] == 1
    assert _row(conn, call.id)["restarts"] == 1


def _die_and_answer(conn, herdr, eng, call, answer):
    """Kill the call's worker; the one new effect question it holds on, answered; the resume."""
    herdr.kill_agent(_row(conn, call.id)["host_pane"])
    before = len(_starts(herdr))
    eng.tick()
    eng.tick()
    assert len(_starts(herdr)) == before  # held: no relaunch until answered
    unanswered = [q for q in _questions(conn) if not q["answered"]]
    assert len(unanswered) == 1 and unanswered[0]["kind"] == "effect"
    calls.answer(conn, unanswered[0]["id"], answer)
    eng.tick()
    assert len(_starts(herdr)) == before + 1
    return unanswered[0]


def test_each_unfinished_effect_asks_and_holds_the_resume(conn, project):
    herdr = FakeHerdr()
    eng = _engine(project, herdr)
    call = _call(conn, project)
    eng.tick()
    calls.mark_effect(conn, call.id, "push", "started")
    first = _die_and_answer(conn, herdr, eng, call, "It happened: go on after it")
    assert "push" in first["text"]

    calls.mark_effect(conn, call.id, "push", "done")
    calls.mark_effect(conn, call.id, "commit", "started")
    second = _die_and_answer(conn, herdr, eng, call, "It did not happen: do it now")
    assert "commit" in second["text"] and "push" not in second["text"]
    assert "It did not happen: do it now" in _starts(herdr)[-1][4][-1]


def test_the_same_effect_dying_again_asks_again(conn, project):
    herdr = FakeHerdr()
    eng = _engine(project, herdr)
    call = _call(conn, project)
    eng.tick()
    calls.mark_effect(conn, call.id, "push", "started")
    first = _die_and_answer(conn, herdr, eng, call, "It did not happen: do it now")
    second = _die_and_answer(conn, herdr, eng, call, "It happened: go on after it")
    assert first["id"] != second["id"] and "push" in second["text"]
    assert "It happened: go on after it" in _starts(herdr)[-1][4][-1]


def test_effect_done_resumes_without_a_question(conn, project):
    herdr = FakeHerdr()
    eng = _engine(project, herdr)
    call = _call(conn, project)
    eng.tick()
    calls.mark_effect(conn, call.id, "push", "started")
    calls.mark_effect(conn, call.id, "push", "done")
    herdr.kill_agent(_row(conn, call.id)["host_pane"])
    eng.tick()
    assert len(_starts(herdr)) == 2
    assert _questions(conn) == []


# --- the watchdog -----------------------------------------------------------------------------


def test_open_calls_over_limit_asks(conn, project):
    cfg = config.Config(watchdog=config.Watchdog(max_open_per_tree=3))
    root = _call(conn, project)
    _running(conn, root.id)
    for n in range(2):
        _call(conn, project, "child", parent=root.id, brief=f"child {n}")
    assert _check(conn, FakeHerdr(), cfg) == []

    _call(conn, project, "child", parent=root.id, brief="one more")
    created = _check(conn, FakeHerdr(), cfg)
    assert len(created) == 1
    question = _questions(conn)[0]
    assert (question["asker"], question["kind"]) == (root.id, "watchdog")
    assert "4 open calls" in question["text"]
    assert _check(conn, FakeHerdr(), cfg) == []
    assert conn.execute("SELECT count(*) FROM calls WHERE status = 'closed'").fetchone()[0] == 0


def test_idle_call_asks(conn, project):
    idle = _call(conn, project, brief="idle")
    _running(conn, idle.id, started=ago(45))
    _spend(conn, idle.id, 0.01, ts=ago(25))
    busy = _call(conn, project, brief="busy")
    _running(conn, busy.id, started=ago(45))
    _spend(conn, busy.id, 0.01, ts=ago(5))
    fresh = _call(conn, project, brief="fresh")
    _running(conn, fresh.id, started=ago(3))
    waiting = _call(conn, project, brief="waiting")
    _running(conn, waiting.id, started=ago(45))
    conn.execute("UPDATE calls SET status = 'waiting' WHERE id = ?", (waiting.id,))

    created = _check(conn, FakeHerdr())

    questions = _questions(conn)
    assert [q["id"] for q in questions] == created
    assert [(q["asker"], q["kind"]) for q in questions] == [(idle.id, "watchdog")]
    assert "idle for 25 minutes" in questions[0]["text"]
    assert _check(conn, FakeHerdr()) == []  # asked once per idle stretch

    _spend(conn, idle.id, 0.01, ts=ago(1))
    assert _check(conn, FakeHerdr()) == []
    assert all(_row(conn, c.id)["status"] != "closed" for c in (idle, busy, fresh, waiting))


def test_crash_loop_quarantined_and_asked(conn, project):
    herdr = FakeHerdr()
    looping = _call(conn, project, brief="looping")
    spread = _call(conn, project, brief="spread out")
    for call, minutes in ((looping, (8, 5, 2)), (spread, (50, 30, 12))):
        _running(conn, call.id, started=ago(60))
        for m in minutes:
            conn.execute("INSERT INTO restarts(call, at) VALUES (?, ?)", (call.id, ago(m)))
        conn.execute("UPDATE calls SET restarts = 3 WHERE id = ?", (call.id,))

    created = _check(conn, herdr)

    row = _row(conn, looping.id)
    assert row["status"] == "closed"
    reason = json.loads(row["outcome"])["reason"]
    assert reason.startswith("crash loop") and "3 restarts in 10 minutes" in reason
    question = _questions(conn)[0]
    assert [question["id"]] == created
    assert (question["asker"], question["kind"]) == (looping.id, "failed")
    assert _row(conn, spread.id)["status"] == "running"


def test_crash_loop_spares_a_live_worker(conn, project):
    herdr = FakeHerdr()
    eng = _engine(project, herdr)
    call = _call(conn, project)
    eng.tick()
    for m in (8, 5, 2):
        conn.execute("INSERT INTO restarts(call, at) VALUES (?, ?)", (call.id, ago(m)))
    assert _check(conn, herdr) == []
    assert _row(conn, call.id)["status"] == "running"


def test_watchdog_never_kills_without_a_question(conn, project):
    herdr = FakeHerdr()
    eng = _engine(project, herdr)
    cfg = config.Config(budget_usd=10.0, watchdog=config.Watchdog(max_open_per_tree=2))
    crowded = _call(conn, project, brief="crowded")
    for n in range(2):
        _call(conn, project, "child", parent=crowded.id, brief=f"child {n}")
    idle = _call(conn, project, brief="idle")
    spending = _call(conn, project, brief="spending")
    eng.tick()
    conn.execute("UPDATE calls SET started_at = ? WHERE id = ?", (ago(30), idle.id))
    _spend(conn, spending.id, 9.0)

    _check(conn, herdr, cfg)
    assert not [c for c in herdr.calls if c[0] == "close_tab"]
    assert conn.execute("SELECT count(*) FROM calls WHERE status = 'closed'").fetchone()[0] == 0
    assert len(_questions(conn)) == 3

    _spend(conn, spending.id, 1.0)
    herdr.kill_agent(_row(conn, idle.id)["host_pane"])
    for m in (6, 4, 2):
        conn.execute("INSERT INTO restarts(call, at) VALUES (?, ?)", (idle.id, ago(m)))
    _check(conn, herdr, cfg)

    closed = conn.execute("SELECT id, root FROM calls WHERE status = 'closed'").fetchall()
    assert {row["id"] for row in closed} == {idle.id, spending.id}
    for row in closed:
        assert conn.execute(
            "SELECT count(*) FROM questions WHERE asker IN (?, ?) AND kind IN ('failed', 'budget')",
            (row["id"], row["root"]),
        ).fetchone()[0] == 1


# --- the config -------------------------------------------------------------------------------


def test_watchdog_thresholds_from_config(tmp_path):
    assert config.load_config(tmp_path).watchdog == config.Watchdog(
        max_open_per_tree=12, idle_minutes=20.0, crash_restarts=3, crash_window_minutes=10.0
    )
    (tmp_path / "clankerswarm.yaml").write_text(
        "watchdog:\n  max_open_per_tree: 30\n  idle_minutes: 45\n"
        "  crash_loop: { restarts: 5, window_minutes: 15 }\n"
    )
    assert config.load_config(tmp_path).watchdog == config.Watchdog(
        max_open_per_tree=30, idle_minutes=45.0, crash_restarts=5, crash_window_minutes=15.0
    )


@pytest.mark.parametrize("text", [
    "watchdog: 3\n",
    "watchdog:\n  max_open_per_tree: 0\n",
    "watchdog:\n  idle_minutes: -1\n",
    "watchdog:\n  crash_loop: { restarts: two }\n",
])
def test_watchdog_thresholds_refused(tmp_path, text):
    (tmp_path / "clankerswarm.yaml").write_text(text)
    with pytest.raises(config.ConfigError):
        config.load_config(tmp_path)
