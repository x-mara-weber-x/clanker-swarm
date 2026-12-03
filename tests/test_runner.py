import json
import os
import shlex
import signal
import sys
import threading
import time
from pathlib import Path

import pytest
from fakes import FakeHerdr, FakeProvider, FlakyHerdr, HeldStartHerdr, write_fake_claude

from clankerswarm import cli, db, hosts, liveness, runner, telemetry
from clankerswarm.paths import state_dir
from clankerswarm.providers import get_provider

QUICK = "sh -c 'sleep 0.5'"


@pytest.fixture
def swarm(repo: Path, monkeypatch) -> Path:
    """The test repo with a one-coder `clankerswarm.yaml` and role files."""
    for key in list(os.environ):
        if key.startswith(("CLANKERSWARM_", "HERDR_")):
            monkeypatch.delenv(key, raising=False)
    roles = repo / "clankerswarm" / "roles"
    roles.mkdir(parents=True)
    (roles / "coder.md").write_text("You are a coder.\n")
    (roles / "orchestrator.md").write_text("You are the orchestrator.\n")
    (repo / "clankerswarm.yaml").write_text("base: main\nroles:\n  coder: { count: 1 }\n")
    return repo


@pytest.fixture
def ports(monkeypatch) -> list[int]:
    """The ports of the receivers `run` starts, in order."""
    started: list[int] = []

    class Recording(telemetry.Receiver):
        def start(self) -> int:
            port = super().start()
            started.append(port)
            return port

    monkeypatch.setattr(telemetry, "Receiver", Recording)
    return started


def herdr_env(**extra: str) -> dict[str, str]:
    return {"TERM_PROGRAM": "herdr", "HERDR_TAB_ID": "w0:t1", "PATH": os.environ["PATH"], **extra}


def start(
    root: Path,
    fake: FakeHerdr,
    cmd: str = QUICK,
    env: dict | None = None,
    provider: FakeProvider | None = None,
) -> int:
    return runner.run(
        root,
        env if env is not None else herdr_env(),
        host=fake,
        poll=0.05,
        orchestrator_cmd=cmd,
        provider_for=provider or FakeProvider(all_exist=True),
    )


def calls(fake: FakeHerdr, name: str) -> list[tuple]:
    return [c for c in fake.calls if c[0] == name]


def member(root: Path, agent_id: str):
    conn = db.connect(root)
    try:
        return conn.execute("SELECT * FROM members WHERE id = ?", (agent_id,)).fetchone()
    finally:
        conn.close()


def test_run_refuses_inside_agent(swarm, capsys):
    fake = FakeHerdr()
    assert start(swarm, fake, env=herdr_env(CLANKERSWARM_AGENT="1")) == 4
    assert fake.calls == []
    assert "agent" in capsys.readouterr().err


def test_run_needs_no_herdr_pane(swarm):
    """The herdr refusals are `hosts.choose_host`'s: `run` runs under the host it is given."""
    fake = FakeHerdr()
    assert start(swarm, fake, env={"PATH": os.environ["PATH"]}) == 0
    assert [s[1] for s in calls(fake, "agent_start")] == ["coder-1"]


def test_run_refuses_second_instance(swarm, capsys):
    fake = FakeHerdr()
    held = liveness.hold_run_lock(swarm)
    try:
        assert start(swarm, fake) == 4
    finally:
        held.close()
    assert fake.calls == []
    assert "already running" in capsys.readouterr().err


def test_run_starts_role_workspaces_and_agents(swarm, ports):
    (swarm / "clankerswarm.yaml").write_text("roles:\n  coder: { count: 2 }\n")
    fake = FakeHerdr()
    assert start(swarm, fake) == 0

    [ws_call] = calls(fake, "create_workspace")
    assert ws_call[1] == str(swarm)
    assert ws_call[2] == f"coder · {swarm.name}"
    tabs = list(fake.tab_rows.values())
    assert sorted(t["label"] for t in tabs) == ["coder-1 · idle", "coder-2 · idle"]
    [port] = ports
    for tab in tabs:
        agent_id = tab["label"].split(" ")[0]
        assert tab["env"] == {
            "CLANKERSWARM_AGENT": "1",
            "CLANKERSWARM_ROLE": "coder",
            "CLANKERSWARM_AGENT_ID": agent_id,
            **telemetry.otel_env(port, agent_id, "coder"),
        }
    starts = calls(fake, "agent_start")
    assert [s[1] for s in starts] == ["coder-1", "coder-2"]
    settings = str(state_dir(swarm) / "claude-settings.json")
    for _, name, kind, pane, args in starts:
        assert kind == "claude"
        sid = args[args.index("--session-id") + 1]
        assert member(swarm, name)["session_id"] == sid
        assert member(swarm, name)["herdr_pane"] == pane
        assert args[args.index("--settings") + 1] == settings
        role_file = args[args.index("--append-system-prompt-file") + 1]
        assert role_file == str(swarm / "clankerswarm" / "roles" / "coder.md")
        assert args[-1] == (
            f"You are {name}, a coder in the clankerswarm swarm of {swarm.name}. There is no "
            "user: you talk only through `clankerswarm send`. End your turn to receive work."
        )
    assert ("rename_tab", "w0:t1", f"orchestrator · {swarm.name}") in fake.calls


def test_run_resumes_existing(swarm):
    fake = FakeHerdr()
    assert start(swarm, fake) == 0
    sid = member(swarm, "coder-1")["session_id"]
    fake.drop_tab(member(swarm, "coder-1")["herdr_tab"])
    fake.calls.clear()

    assert start(swarm, fake) == 0
    assert calls(fake, "create_workspace") == []
    [(_, name, _, pane, args)] = calls(fake, "agent_start")
    assert name == "coder-1"
    assert args[:2] == ["--resume", sid]
    assert "--session-id" not in args
    assert args[-1] == "The swarm resumed. End your turn to receive work."
    assert member(swarm, "coder-1")["herdr_pane"] == pane


def test_run_live_resize(swarm):
    fake = FakeHerdr()
    rewrite = shlex.join(
        [
            "sh",
            "-c",
            "sleep 0.3; printf 'roles:\\n  coder: { count: 2 }\\n' > clankerswarm.yaml; sleep 0.6",
        ]
    )
    assert start(swarm, fake, cmd=rewrite) == 0
    assert [s[1] for s in calls(fake, "agent_start")] == ["coder-1", "coder-2"]
    assert member(swarm, "coder-2")["state"] == "active"


def test_run_releases_lock_on_exit(swarm):
    assert start(swarm, FakeHerdr()) == 0
    assert not liveness.is_live(swarm)


def test_run_sigint_leaves_orchestrator_running(swarm, tmp_path):
    started, out = tmp_path / "started", tmp_path / "done.txt"
    cmd = shlex.join(["sh", "-c", f"touch {started}; sleep 0.6; echo done > {out}"])

    def interrupt_once_started() -> None:
        while not started.exists():
            time.sleep(0.01)
        os.kill(os.getpid(), signal.SIGINT)

    sender = threading.Thread(target=interrupt_once_started, daemon=True)
    sender.start()
    assert start(swarm, FakeHerdr(), cmd=cmd) == 0
    sender.join(timeout=5)
    assert out.read_text().strip() == "done"
    assert not liveness.is_live(swarm)


def test_run_releases_lock_when_db_fails(swarm, monkeypatch):
    def broken(root):
        raise RuntimeError("db down")

    monkeypatch.setattr(runner.db, "connect", broken)
    with pytest.raises(RuntimeError, match="db down") as raised:
        start(swarm, FakeHerdr())
    # the traceback keeps run's frame alive: the lock is released by run, not by GC
    assert raised.traceback
    assert not liveness.is_live(swarm)


def test_settings_file_written(swarm):
    assert start(swarm, FakeHerdr()) == 0
    written = json.loads((state_dir(swarm) / "claude-settings.json").read_text())
    command = runner.self_command()
    assert written == get_provider("claude").hook_settings(command)
    assert Path(shlex.split(command)[0]).is_absolute()


def test_orchestrator_gets_its_env(swarm, tmp_path):
    out = tmp_path / "env.txt"
    cmd = shlex.join(
        ["sh", "-c", f'echo "$CLANKERSWARM_AGENT_ID:${{CLANKERSWARM_AGENT-}}" > {out}']
    )
    assert start(swarm, FakeHerdr(), cmd=cmd, env=herdr_env()) == 0
    assert out.read_text().strip() == "orchestrator:"


def test_orchestrator_argv_stores_and_resumes_session(swarm):
    provider = FakeProvider()
    conn = db.connect(swarm)
    try:
        first = runner.orchestrator_argv(conn, swarm, provider)
        role_file = str(swarm / "clankerswarm" / "roles" / "orchestrator.md")
        assert first[:3] == ["claude", "--append-system-prompt-file", role_file]
        sid = first[first.index("--session-id") + 1]
        provider.sessions.add(sid)
        second = runner.orchestrator_argv(conn, swarm, provider)
        assert second[-2:] == ["--resume", sid]
        assert (str(swarm), sid) in provider.checked
    finally:
        conn.close()


def test_orchestrator_argv_starts_fresh_without_transcript(swarm):
    """The owner quit before a message: no transcript, so no `--resume` of a missing session."""
    provider = FakeProvider()
    conn = db.connect(swarm)
    try:
        first = runner.orchestrator_argv(conn, swarm, provider)
        old = first[first.index("--session-id") + 1]
        second = runner.orchestrator_argv(conn, swarm, provider)
        assert "--resume" not in second
        new = second[second.index("--session-id") + 1]
        assert new != old
        assert member(swarm, "orchestrator")["session_id"] == new
    finally:
        conn.close()


def test_hire_failed_launch_starts_fresh_next_pass(swarm):
    """A hire whose launch failed never started its session: the retry is `--session-id`."""
    fake = FlakyHerdr(failures=1)
    provider = FakeProvider()
    assert start(swarm, fake, cmd="sh -c 'sleep 0.3'", provider=provider) == 0
    starts = [s for s in calls(fake, "agent_start") if s[1] == "coder-1"]
    assert len(starts) == 2
    retry = starts[1][4]
    assert "--resume" not in retry
    sid = retry[retry.index("--session-id") + 1]
    assert member(swarm, "coder-1")["session_id"] == sid
    assert retry[-1].startswith("You are coder-1, a coder")


def test_held_launch_keeps_session_and_does_not_relaunch(swarm):
    """A start herdr reports failed while the Claude runs in the pane, held at a startup dialog:
    the launch counts as done, its session id stored, no second start; the owner is notified."""
    fake = HeldStartHerdr(held=1)
    assert start(swarm, fake, cmd="sh -c 'sleep 0.3'") == 0
    starts = [s for s in calls(fake, "agent_start") if s[1] == "coder-1"]
    assert len(starts) == 1
    args = starts[0][4]
    sid = args[args.index("--session-id") + 1]
    assert member(swarm, "coder-1")["session_id"] == sid
    assert len(fake.notifications) == 1
    assert "coder-1" in fake.notifications[0][0]


def test_held_relaunch_keeps_resumed_session(swarm):
    """A resume held at a startup dialog keeps the stored session and is not started again."""
    fake = FakeHerdr()
    assert start(swarm, fake) == 0
    sid = member(swarm, "coder-1")["session_id"]
    held = HeldStartHerdr(held=1)
    held.__dict__.update({k: v for k, v in fake.__dict__.items() if k not in ("calls", "held")})
    held.drop_tab(member(swarm, "coder-1")["herdr_tab"])
    assert start(swarm, held, cmd="sh -c 'sleep 0.3'") == 0
    starts = [s for s in calls(held, "agent_start") if s[1] == "coder-1"]
    assert len(starts) == 1
    assert starts[0][4][:2] == ["--resume", sid]
    assert member(swarm, "coder-1")["session_id"] == sid


def test_relaunch_never_starts_into_a_pane_hosting_an_agent(swarm):
    """A relaunch whose tab still hosts an agent (herdr detected it late) starts nothing there."""
    fake = FakeHerdr()
    assert start(swarm, fake) == 0
    row = member(swarm, "coder-1")
    fake.agent_rows[row["herdr_pane"]]["session_id"] = row["session_id"]
    fake.calls.clear()
    conn = db.connect(swarm)
    try:
        runner.apply(
            [runner.Relaunch("coder-1")],
            conn=conn,
            root=swarm,
            host=fake,
            provider_for=FakeProvider(all_exist=True),
            settings_file=state_dir(swarm) / "claude-settings.json",
        )
    finally:
        conn.close()
    assert calls(fake, "agent_start") == []
    assert member(swarm, "coder-1")["session_id"] == row["session_id"]
    assert member(swarm, "coder-1")["herdr_pane"] == row["herdr_pane"]


def test_relaunch_without_transcript_starts_fresh(swarm):
    fake = FakeHerdr()
    assert start(swarm, fake) == 0
    old = member(swarm, "coder-1")["session_id"]
    fake.drop_tab(member(swarm, "coder-1")["herdr_tab"])
    fake.calls.clear()

    assert start(swarm, fake, provider=FakeProvider()) == 0
    [(_, name, _, _, args)] = calls(fake, "agent_start")
    assert name == "coder-1"
    assert "--resume" not in args
    new = args[args.index("--session-id") + 1]
    assert new != old
    assert member(swarm, "coder-1")["session_id"] == new
    assert args[-1].startswith("You are coder-1, a coder")


def test_relaunch_labels_idle_without_open_item(swarm):
    fake = FakeHerdr()
    assert start(swarm, fake) == 0
    conn = db.connect(swarm)
    try:
        with db.write_tx(conn):
            conn.execute("UPDATE members SET title = 'Old finished work' WHERE id = 'coder-1'")
    finally:
        conn.close()
    fake.drop_tab(member(swarm, "coder-1")["herdr_tab"])
    fake.calls.clear()

    assert start(swarm, fake) == 0
    [create] = calls(fake, "create_tab")
    assert create[3] == "coder-1 · idle"


def test_run_notifies_blocked_once(swarm):
    fake = FakeHerdr()
    assert start(swarm, fake) == 0
    pane = member(swarm, "coder-1")["herdr_pane"]
    fake.agent_rows[pane]["agent_status"] = "blocked"
    assert start(swarm, fake, cmd="sh -c 'sleep 0.3'") == 0
    assert len(fake.notifications) == 1
    assert "coder-1" in fake.notifications[0][0]
    conn = db.connect(swarm)
    try:
        rows = conn.execute("SELECT * FROM messages WHERE to_member = 'orchestrator'").fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert rows[0]["sender"] == "coder-1"


def test_run_closes_retired_tab(swarm):
    fake = FakeHerdr()
    (swarm / "clankerswarm.yaml").write_text("roles:\n  coder: { count: 2 }\n")
    assert start(swarm, fake) == 0
    tab = member(swarm, "coder-2")["herdr_tab"]
    (swarm / "clankerswarm.yaml").write_text("roles:\n  coder: { count: 1 }\n")
    assert start(swarm, fake, cmd="sh -c 'sleep 0.3'") == 0
    assert member(swarm, "coder-2")["state"] == "retired"
    assert ("close_tab", tab) in fake.calls
    assert member(swarm, "coder-1")["state"] == "active"


def test_cli_run_refused_inside_agent(swarm, monkeypatch, capsys):
    monkeypatch.chdir(swarm)
    monkeypatch.setenv("CLANKERSWARM_AGENT", "1")
    assert cli.main(["run"]) == 4


def test_run_sets_otel_env(swarm, ports, tmp_path):
    """Every agent's tab and the orchestrator export their events to this run's receiver."""
    (swarm / "clankerswarm.yaml").write_text("roles:\n  coder: { count: 2 }\n")
    out = tmp_path / "env.json"
    dump = f"import json, os; json.dump(dict(os.environ), open({str(out)!r}, 'w'))"
    cmd = shlex.join([sys.executable, "-c", dump])
    fake = FakeHerdr()
    assert start(swarm, fake, cmd=cmd) == 0
    [port] = ports
    endpoint = f"http://127.0.0.1:{port}"
    [ws] = calls(fake, "create_workspace")
    [tab] = calls(fake, "create_tab")
    for env, agent in ((ws[3], "coder-1"), (tab[4], "coder-2")):
        assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == endpoint
        assert env["OTEL_RESOURCE_ATTRIBUTES"] == (
            f"clankerswarm.member={agent},clankerswarm.role=coder"
        )
        assert env["CLAUDE_CODE_ENABLE_TELEMETRY"] == "1"
    orchestrator = json.loads(out.read_text())
    assert orchestrator["OTEL_EXPORTER_OTLP_ENDPOINT"] == endpoint
    assert orchestrator["OTEL_RESOURCE_ATTRIBUTES"] == (
        "clankerswarm.member=orchestrator,clankerswarm.role=orchestrator"
    )
    assert orchestrator["OTEL_METRICS_EXPORTER"] == "none"


def test_run_process_host_relaunches_gone_agent(swarm, tmp_path, monkeypatch):
    """An agent whose process exited is gone: the next pass relaunches it, `--resume`."""
    argv_file = tmp_path / "argv.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_ARGV", str(argv_file))
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "0")
    host = hosts.ProcessHost(swarm, claude=write_fake_claude(tmp_path))
    assert start(swarm, host, cmd="sh -c 'sleep 1'", env={"PATH": os.environ["PATH"]}) == 0
    starts = [json.loads(line) for line in argv_file.read_text().splitlines()]
    assert len(starts) >= 2
    sid = member(swarm, "coder-1")["session_id"]
    assert "--session-id" in starts[0] and starts[0][starts[0].index("--session-id") + 1] == sid
    assert starts[1][4:6] == ["--resume", sid]
    row = member(swarm, "coder-1")
    assert row["herdr_tab"] == row["herdr_pane"] == "proc:coder-1"
    assert row["herdr_workspace"] == "proc:coder"


def test_run_process_host_closes_agents_on_exit(swarm, tmp_path, monkeypatch):
    """The process host's agents do not outlive `run`."""
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "60")
    host = hosts.ProcessHost(swarm, claude=write_fake_claude(tmp_path))
    assert start(swarm, host, env={"PATH": os.environ["PATH"]}) == 0
    assert host.agents() == []
    assert all(proc.poll() is not None for proc in host._procs.values())


def test_roles_dir_holds_role_files(tmp_path):
    assert runner.role_file(tmp_path, "coder").parent == runner.roles_dir(tmp_path)
