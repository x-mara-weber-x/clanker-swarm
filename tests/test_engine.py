"""The engine: workers launched in tabs, resumed, failed and their tabs closed; the lock."""

import json
import os
import time
from pathlib import Path

import pytest
from fakes import (
    SCRIPTED_CLAUDE,
    FakeHerdr,
    FakeProvider,
    FlakyHerdr,
    agent_log,
    clankerswarm_command,
    scripted_env,
)

from clankerswarm import calls, cli, config, db, engine, hosts
from clankerswarm.herdr import HerdrError
from clankerswarm.providers.claude import ClaudeProvider

# The real `_spawn`: the autouse `no_engine` fixture replaces it.
REAL_SPAWN = engine._spawn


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


def _call(conn, project, skill="parent", parent=None, inputs=None, lead="lead-1"):
    return calls.create_call(
        conn, skill=skill, inputs=inputs or {"brief": "the brief"}, context=["file:README"],
        parent=parent, lead=lead, worktree=project, tier="low", budget_usd=None,
    )


def _row(conn, call_id):
    return conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()


def _starts(herdr) -> list[tuple]:
    return [c for c in herdr.calls if c[0] == "agent_start"]


def _flag(args, flag):
    return args[args.index(flag) + 1]


def _engine(project, host, **kwargs) -> engine.Engine:
    return engine.Engine(project, host, kwargs.pop("provider", FakeProvider()),
                         command="/bin/cs", report=lambda line: None, **kwargs)


# --- the fake herdr ---------------------------------------------------------------------------


def test_queued_call_launches_one_worker_in_a_tab(conn, project):
    herdr = FakeHerdr()
    eng = _engine(project, herdr, telemetry_port=4318)
    call = _call(conn, project, inputs={"brief": "the brief", "focus": "tests"})

    eng.tick()
    eng.tick()

    starts = _starts(herdr)
    assert len(starts) == 1
    _, name, kind, pane, args = starts[0]
    assert (name, kind) == (f"call-{call.id}", "claude")
    assert _flag(args, "--session-id") == call.session_id
    skill_file = project / "clankerswarm" / "agents" / "parent" / "SKILL.md"
    assert _flag(args, "--append-system-prompt-file") == str(skill_file)
    assert _flag(args, "--permission-mode") == "auto"
    assert _flag(args, "--model") == "sonnet"
    assert _flag(args, "--settings") == str(project / ".cache/clankerswarm/call-settings.json")
    assert "--dangerously-skip-permissions" not in args
    first = args[-1]
    assert f"clankerswarm call {call.id}" in first
    assert "## brief\nthe brief" in first and "## focus\ntests" in first
    assert "- file:README" in first

    row = _row(conn, call.id)
    assert row["status"] == "running"
    tab = herdr.tab_rows[row["host_tab"]]
    assert tab["pane_id"] == pane == row["host_pane"]
    assert tab["label"] == f"#{call.id} parent d1"
    assert tab["env"]["CLANKERSWARM_CALL"] == str(call.id)
    assert "clankerswarm.call=" + str(call.id) in tab["env"]["OTEL_RESOURCE_ATTRIBUTES"]
    assert tab["env"]["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://127.0.0.1:4318"
    assert list(herdr.workspace_labels.values()) == [f"clankerswarm calls · {project.name}"]
    settings = json.loads((project / ".cache/clankerswarm/call-settings.json").read_text())
    assert settings == ClaudeProvider().call_hook_settings("/bin/cs")


def test_worker_launched_and_resumed_with_its_calls_effort(conn, project):
    herdr = FakeHerdr()
    eng = _engine(project, herdr)
    call = calls.create_call(
        conn, skill="parent", inputs={"brief": "b"}, context=[], parent=None, lead="lead-1",
        worktree=project, tier="low", budget_usd=None, effort="high",
    )
    plain = _call(conn, project, inputs={"brief": "other"})
    eng.tick()
    by_name = {c[1]: c[4] for c in _starts(herdr)}
    assert _flag(by_name[f"call-{call.id}"], "--effort") == "high"
    assert "--effort" not in by_name[f"call-{plain.id}"]

    herdr.kill_agent(_row(conn, call.id)["host_pane"])
    eng.tick()
    resumed = _starts(herdr)[-1][4]
    assert _flag(resumed, "--resume") == call.session_id
    assert _flag(resumed, "--effort") == "high"


def test_first_message_inlines_earlier_calls_outcomes(conn, project):
    herdr = FakeHerdr()
    eng = _engine(project, herdr)
    done = _call(conn, project, "child", inputs={"brief": "first"})
    calls.return_call(conn, done.id, {"outcome": "found", "files": ["a.py"]})
    still_open = _call(conn, project, "child", inputs={"brief": "second"})
    other_lead = _call(conn, project, "child", inputs={"brief": "third"}, lead="lead-2")
    calls.return_call(conn, other_lead.id, {"outcome": "secret"})
    call = calls.create_call(
        conn, skill="parent", inputs={"brief": "b"},
        context=["file:README", f"outcome:{done.id}", f"outcome:{still_open.id}",
                 f"outcome:{other_lead.id}", "outcome:999"],
        parent=None, lead="lead-1", worktree=project, tier="low", budget_usd=None,
    )
    eng.tick()
    first = {c[1]: c[4] for c in _starts(herdr)}[f"call-{call.id}"][-1]
    assert "- file:README" in first
    assert f'- outcome:{done.id}: {{"outcome": "found", "files": ["a.py"]}}' in first
    assert f"- outcome:{still_open.id}: not closed yet" in first
    assert f"- outcome:{other_lead.id}: refused, another lead's call" in first
    assert "secret" not in first
    assert "- outcome:999: no such call" in first


def test_second_call_gets_its_own_tab_in_the_same_workspace(conn, project):
    herdr = FakeHerdr()
    eng = _engine(project, herdr)
    first = _call(conn, project)
    eng.tick()
    second = _call(conn, project, "child", parent=first.id)
    eng.tick()
    assert len(herdr.workspace_labels) == 1
    assert _row(conn, first.id)["host_tab"] != _row(conn, second.id)["host_tab"]
    assert _row(conn, second.id)["status"] == "running"


def test_ended_waiter_resumed_with_outcomes(conn, project):
    herdr = FakeHerdr()
    eng = _engine(project, herdr)
    parent = _call(conn, project)
    eng.tick()
    child = _call(conn, project, "child", parent=parent.id)
    calls.register_wait(conn, waiter=parent.id, lead=None, on=[child.id], mode="all")
    eng.tick()
    herdr.kill_agent(_row(conn, parent.id)["host_pane"])

    eng.tick()  # nothing arrived yet: not resumed
    assert [c[1] for c in _starts(herdr)] == [f"call-{parent.id}", f"call-{child.id}"]

    calls.return_call(conn, child.id, {"outcome": "found"})
    eng.tick()
    starts = _starts(herdr)
    assert len(starts) == 3
    _, name, _, pane, args = starts[2]
    assert name == f"call-{parent.id}"
    assert pane == _row(conn, parent.id)["host_pane"]
    assert _flag(args, "--resume") == parent.session_id
    assert "--session-id" not in args
    assert f'Call {child.id} closed: {{"outcome": "found"}}' in args[-1]
    row = _row(conn, parent.id)
    assert (row["status"], row["restarts"]) == ("running", 1)


def test_crashed_running_worker_is_resumed_then_failed_past_its_restarts(conn, project):
    herdr = FakeHerdr()
    eng = _engine(project, herdr)
    call = _call(conn, project)
    eng.tick()
    for restarts in range(1, config.Watchdog().crash_restarts + 1):
        herdr.kill_agent(_row(conn, call.id)["host_pane"])
        eng.tick()
        assert _flag(_starts(herdr)[-1][4], "--resume") == call.session_id
        assert _row(conn, call.id)["restarts"] == restarts
    herdr.kill_agent(_row(conn, call.id)["host_pane"])
    eng.tick()
    row = _row(conn, call.id)
    assert row["status"] == "closed"
    assert json.loads(row["outcome"])["reason"].startswith("crash loop")
    assert conn.execute("SELECT kind FROM questions WHERE asker = ?",
                        (call.id,)).fetchone()["kind"] == "failed"


def test_closed_call_closes_its_tab(conn, project):
    herdr = FakeHerdr()
    eng = _engine(project, herdr)
    call = _call(conn, project)
    eng.tick()
    tab = _row(conn, call.id)["host_tab"]
    calls.return_call(conn, call.id, {"outcome": "done"})
    eng.tick()
    assert ("close_tab", tab) in herdr.calls
    assert tab not in herdr.tab_rows
    row = _row(conn, call.id)
    assert (row["host_tab"], row["host_pane"]) == (None, None)
    eng.tick()
    assert herdr.calls.count(("close_tab", tab)) == 1


class NoTabHerdr(FakeHerdr):
    def create_workspace(self, cwd, label, env):
        raise HerdrError("workspace create: herdr is not running")


@pytest.mark.parametrize(
    ("herdr", "reason"),
    [(FlakyHerdr(failures=1), "agent start timed out"),
     (NoTabHerdr(), "workspace create: herdr is not running")],
    ids=["agent-start", "tab-create"],
)
def test_host_error_fails_call_and_asks_lead(conn, project, herdr, reason):
    eng = _engine(project, herdr)
    call = _call(conn, project)
    eng.tick()
    row = _row(conn, call.id)
    assert row["status"] == "closed"
    assert json.loads(row["outcome"]) == {"outcome": "failed", "reason": reason}
    question = conn.execute("SELECT * FROM questions WHERE asker = ?", (call.id,)).fetchone()
    assert (question["kind"], question["lead"]) == ("failed", "lead-1")
    assert reason in question["text"]
    assert row["host_tab"] is None
    assert herdr.tab_rows == {} or all(
        t["label"] != f"#{call.id} parent d1" for t in herdr.tab_rows.values()
    )
    assert conn.execute("SELECT count(*) FROM calls WHERE status = 'starting'").fetchone()[0] == 0


def test_engine_restart_resumes_from_store(conn, project):
    herdr = FakeHerdr()
    first = _engine(project, herdr)
    running = _call(conn, project)
    first.tick()
    queued = _call(conn, project, inputs={"brief": "another"})
    half = _call(conn, project, inputs={"brief": "a third"})
    conn.execute("UPDATE calls SET status = 'starting' WHERE id = ?", (half.id,))
    first.conn.close()

    second = _engine(project, herdr)
    second.tick()
    names = [c[1] for c in _starts(herdr)]
    assert names == [f"call-{running.id}", f"call-{queued.id}", f"call-{half.id}"]
    assert len(herdr.workspace_labels) == 1
    assert {_row(conn, c.id)["status"] for c in (running, queued, half)} == {"running"}


# --- the lock ---------------------------------------------------------------------------------


def test_second_engine_refused_by_lock(conn, project, monkeypatch, no_engine, capsys):
    monkeypatch.delenv("CLANKERSWARM_ENGINE")
    lock = engine.hold_lock(project)
    try:
        assert engine.running_pid(project) == os.getpid()
        with pytest.raises(engine.EngineLocked):
            _engine(project, FakeHerdr()).run(idle_exit=0, sleep=lambda s: None)
        assert engine.ensure_running(project) == os.getpid()
        assert no_engine == []
        monkeypatch.chdir(project)
        assert cli.main(["engine", "run", "--host", "process"]) == 4
        assert "already runs" in capsys.readouterr().err
    finally:
        lock.close()
    assert engine.running_pid(project) is None


PROBE = """
import fcntl, sys
f = open(sys.argv[1], "a")
fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
print("probing", flush=True)
sys.stdin.readline()
"""


def _probe(lock: Path):
    """Another command's probe of the engine's lock, mid-flight, until its stdin closes."""
    import subprocess
    import sys

    child = subprocess.Popen(
        [sys.executable, "-c", PROBE, str(lock)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    assert child.stdout.readline().strip() == "probing"
    return child


def test_a_probe_beside_another_probe_reads_no_engine(project):
    """Probes never exclude each other: a concurrent `engine status` or `ensure_running` does
    not read the stale pid of an engine long gone."""
    engine.lock_path(project).write_text("99999999\n")
    child = _probe(engine.lock_path(project))
    try:
        assert engine.running_pid(project) is None
    finally:
        child.stdin.close()
        child.wait(timeout=10)


def test_hold_lock_waits_out_a_probe(project):
    """A freshly spawned `engine run` is not refused by a probe's brief shared lock."""
    import threading

    child = _probe(engine.lock_path(project))
    threading.Timer(0.2, child.stdin.close).start()
    try:
        lock = engine.hold_lock(project)
    finally:
        child.wait(timeout=10)
    try:
        assert engine.running_pid(project) == os.getpid()
    finally:
        lock.close()


def test_run_holds_the_lock_and_exits_when_idle(conn, project):
    eng = _engine(project, FakeHerdr())
    seen = []
    eng.run(idle_exit=0, sleep=lambda s: seen.append(engine.running_pid(project)))
    assert seen in ([], [os.getpid()])
    assert eng.telemetry_port is not None
    assert engine.running_pid(project) is None


def test_ensure_running_spawns_when_no_engine_holds_the_lock(project, monkeypatch, no_engine):
    monkeypatch.delenv("CLANKERSWARM_ENGINE")
    engine.ensure_running(project)
    assert no_engine == [project]
    monkeypatch.setenv("CLANKERSWARM_ENGINE", "off")
    assert engine.ensure_running(project) == 0
    assert no_engine == [project]


def test_spawn_strips_the_worker_and_session_environment(project, monkeypatch):
    """An engine a worker's `call` starts is no call worker (`engine run` refuses one), and it
    carries none of the caller's telemetry or session (record §6.6)."""
    seen = {}

    class Proc:
        pid = 4242

    def fake_popen(argv, **kwargs):
        seen.update(argv=argv, **kwargs)
        return Proc()

    monkeypatch.setattr(engine.subprocess, "Popen", fake_popen)
    monkeypatch.setenv("CLANKERSWARM_CALL", "7")
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "clankerswarm.call=7")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:1")
    monkeypatch.setenv("CLAUDE_CODE_ENABLE_TELEMETRY", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "worker-session")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("TERM_PROGRAM", "herdr")
    assert REAL_SPAWN(project) == 4242
    env = seen["env"]
    for key in (
        "CLANKERSWARM_CALL", "OTEL_RESOURCE_ATTRIBUTES", "OTEL_EXPORTER_OTLP_ENDPOINT",
        "CLAUDE_CODE_ENABLE_TELEMETRY", "CLAUDE_CODE_SESSION_ID", "CLAUDECODE",
    ):
        assert key not in env
    assert env["TERM_PROGRAM"] == "herdr"
    assert env["CLAUDE_CONFIG_DIR"] == os.environ["CLAUDE_CONFIG_DIR"]
    assert seen["argv"][-2:] == ["engine", "run"]


def test_spawn_strips_the_roster_markers(project, monkeypatch):
    """An engine a roster agent's `call` starts carries none of its markers: the base strips
    them from anything not a roster agent."""
    for key, value in (("CLANKERSWARM_AGENT", "1"), ("CLANKERSWARM_ROLE", "coder"),
                       ("CLANKERSWARM_AGENT_ID", "coder-1")):
        monkeypatch.setenv(key, value)
    env = engine.engine_env(dict(os.environ))
    for key in ("CLANKERSWARM_AGENT", "CLANKERSWARM_ROLE", "CLANKERSWARM_AGENT_ID"):
        assert key not in env


def test_engine_run_refuses_a_roster_agent(project, monkeypatch, capsys):
    monkeypatch.chdir(project)
    monkeypatch.setenv("CLANKERSWARM_AGENT", "1")
    assert cli.main(["engine", "run", "--host", "process"]) == 4
    assert "agent never runs the engine" in capsys.readouterr().err
    assert engine.running_pid(project) is None


def test_spawned_engine_from_a_worker_is_not_refused(project, monkeypatch):
    """The environment `_spawn` gives `engine run` passes its worker check."""
    monkeypatch.setenv("CLANKERSWARM_CALL", "7")
    assert cli._worker_call(engine.engine_env(dict(os.environ))) is None


def test_call_starts_the_engine(project, monkeypatch, no_engine, capsys):
    monkeypatch.delenv("CLANKERSWARM_ENGINE")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "lead-1")
    monkeypatch.chdir(project)
    assert cli.main(["call", "parent", "--json"]) == 0
    assert no_engine == [project.resolve()]


def test_engine_status_json(conn, project, monkeypatch, capsys):
    _call(conn, project)
    monkeypatch.chdir(project)
    assert cli.main(["engine", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"running": False, "pid": None,
                                                   "open_calls": 1}


# --- the process host and the scripted agent --------------------------------------------------


def _drive(eng: engine.Engine, conn, until, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while not until():
        assert time.monotonic() < deadline, "timed out"
        eng.tick()
        time.sleep(0.1)


@pytest.fixture
def process_host(project):
    host = hosts.ProcessHost(project, claude=SCRIPTED_CLAUDE)
    yield host
    host.shutdown()


def _scripted_engine(project, host) -> engine.Engine:
    return engine.Engine(project, host, ClaudeProvider(), command=clankerswarm_command(),
                         report=lambda line: None)


def test_child_closed_before_wait_registered_still_wakes_parent(
    conn, project, monkeypatch, tmp_path, process_host
):
    log = scripted_env(monkeypatch, tmp_path, {
        "parent": [
            {"call": "child", "inputs": {"focus": "tests"}},
            {"stall": 4},
            {"await": "all"},
            {"return": {"outcome": "done"}},
        ],
        "child": [{"return": {"outcome": "child-done"}}],
    })
    eng = _scripted_engine(project, process_host)
    parent = _call(conn, project)
    _drive(eng, conn, lambda: _row(conn, parent.id)["status"] == "closed")

    child = conn.execute("SELECT * FROM calls WHERE parent = ?", (parent.id,)).fetchone()
    verbs = [(line["session"], line["verb"][0]) for line in agent_log(log) if "verb" in line]
    child_return = verbs.index((child["session_id"], "return"))
    parent_await = verbs.index((parent.session_id, "await"))
    assert child_return < parent_await  # the child closed before the wait was registered
    transcript = next((tmp_path / "claude-config").rglob(f"{parent.session_id}.jsonl"))
    inputs = [entry["message"]["content"] for entry in map(json.loads, transcript.read_text()
              .splitlines()) if entry["type"] == "user"]
    assert any(f'Call {child["id"]} closed: {{"outcome": "child-done"}}' in text
               for text in inputs)
    assert json.loads(_row(conn, parent.id)["outcome"]) == {"outcome": "done"}
    _drive(eng, conn, lambda: _row(conn, parent.id)["host_tab"] is None)


def test_ended_without_return_fails_call(conn, project, monkeypatch, tmp_path, process_host):
    scripted_env(monkeypatch, tmp_path, {"parent": [{"end": True}]})
    eng = _scripted_engine(project, process_host)
    call = _call(conn, project)
    _drive(eng, conn, lambda: _row(conn, call.id)["status"] == "closed")
    assert json.loads(_row(conn, call.id)["outcome"]) == {"outcome": "failed",
                                                         "reason": "no return"}
    question = conn.execute("SELECT * FROM questions WHERE asker = ?", (call.id,)).fetchone()
    assert (question["kind"], question["lead"]) == ("failed", "lead-1")
    _drive(eng, conn, lambda: _row(conn, call.id)["host_tab"] is None)
    assert process_host.tabs() == []
