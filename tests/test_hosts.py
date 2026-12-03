import json
import time
from pathlib import Path

import pytest
from fakes import write_fake_claude

from clankerswarm import hosts
from clankerswarm.herdr import Herdr


def fake_herdr_on_path(directory: Path) -> str:
    bin_dir = directory / "bin"
    bin_dir.mkdir()
    herdr = bin_dir / "herdr"
    herdr.write_text("#!/bin/sh\nexit 0\n")
    herdr.chmod(0o755)
    return str(bin_dir)


def test_choose_host(tmp_path):
    path = fake_herdr_on_path(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()

    assert isinstance(hosts.choose_host({"TERM_PROGRAM": "herdr", "PATH": path}, None), Herdr)
    plain = hosts.choose_host({"PATH": path}, None, root=tmp_path)
    assert isinstance(plain, hosts.ProcessHost)
    assert plain.root == tmp_path
    forced = hosts.choose_host({"TERM_PROGRAM": "herdr", "PATH": path}, "process", root=tmp_path)
    assert isinstance(forced, hosts.ProcessHost)

    outside = hosts.choose_host({"PATH": path}, "herdr")
    assert isinstance(outside, str) and "herdr" in outside

    missing = hosts.choose_host({"TERM_PROGRAM": "herdr", "PATH": str(empty)}, "herdr")
    assert isinstance(missing, str) and "herdr" in missing and "PATH" in missing
    auto_missing = hosts.choose_host({"TERM_PROGRAM": "herdr", "PATH": str(empty)}, None)
    assert isinstance(auto_missing, str) and "PATH" in auto_missing

    assert isinstance(hosts.choose_host({"PATH": path}, "tmux"), str)


@pytest.fixture
def fake_claude(tmp_path, monkeypatch) -> tuple[str, Path]:
    argv_file = tmp_path / "argv.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_ARGV", str(argv_file))
    return write_fake_claude(tmp_path), argv_file


def agent_env(agent: str, role: str = "coder", **extra: str) -> dict[str, str]:
    return {
        "CLANKERSWARM_AGENT": "1",
        "CLANKERSWARM_ROLE": role,
        "CLANKERSWARM_AGENT_ID": agent,
        **extra,
    }


def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_process_host_spawn_and_gone(repo, fake_claude):
    claude, argv_file = fake_claude
    host = hosts.ProcessHost(repo, claude=claude)
    try:
        workspace, tab, pane = host.create_workspace(
            repo, "coder · repo", agent_env("coder-1", FAKE_CLAUDE_SLEEP="30")
        )
        assert workspace == "proc:coder"
        assert tab == pane == "proc:coder-1"
        assert host.workspaces() == {"proc:coder": "coder · repo"}
        assert [t["tab_id"] for t in host.tabs(workspace)] == [tab]
        tab2, pane2 = host.create_tab(
            workspace, repo, "coder-2 · idle", agent_env("coder-2", FAKE_CLAUDE_SLEEP="30")
        )
        assert tab2 == pane2 == "proc:coder-2"
        assert host.tabs("proc:other") == []

        host.agent_start("coder-1", "claude", pane, ["--session-id", "s1", "hi"])
        [agent] = host.agents()
        assert agent["pane_id"] == pane
        assert agent["name"] == "coder-1"
        assert agent["agent_status"] == "working"

        assert wait_for(lambda: argv_file.exists())
        log = repo / ".cache" / "clankerswarm" / "log"
        assert wait_for(lambda: (log / "coder-1.jsonl").exists())
        assert wait_for(lambda: "coder-1" in (log / "coder-1.jsonl").read_text())
        assert wait_for(lambda: "stderr" in (log / "coder-1.err").read_text())

        host._procs[pane].kill()
        assert wait_for(lambda: host.agents() == [])
        assert tab in {t["tab_id"] for t in host.tabs()}

        host.close_tab(tab)
        assert tab not in {t["tab_id"] for t in host.tabs()}
        with pytest.raises(hosts.HostError):
            host.agent_start("coder-1", "claude", pane, [])
    finally:
        host.shutdown()


def test_process_host_argv(repo, fake_claude):
    claude, argv_file = fake_claude
    host = hosts.ProcessHost(repo, claude=claude)
    try:
        _, _, pane = host.create_workspace(repo, "coder · repo", agent_env("coder-1"))
        host.agent_start("coder-1", "claude", pane, ["--session-id", "s1", "the prompt"])
        assert wait_for(lambda: argv_file.exists() and argv_file.read_text().strip())
        argv = json.loads(argv_file.read_text().splitlines()[0])
        assert argv[:4] == ["-p", "--output-format", "stream-json", "--verbose"]
        assert argv[4:] == ["--session-id", "s1", "the prompt"]
    finally:
        host.shutdown()


def test_process_host_rename_and_notify_log(repo, fake_claude):
    claude, _ = fake_claude
    host = hosts.ProcessHost(repo, claude=claude)
    _, tab, _ = host.create_workspace(repo, "coder · repo", agent_env("coder-1"))
    host.rename_tab(tab, "coder-1 · Fix it")
    host.notify("clankerswarm: coder-1 is blocked", "body")
    assert host.tabs()[0]["label"] == "coder-1 · Fix it"
    text = (repo / ".cache" / "clankerswarm" / "log" / "host.log").read_text()
    assert "coder-1 · Fix it" in text and "coder-1 is blocked" in text


def test_process_host_shutdown_kills(repo, fake_claude):
    claude, argv_file = fake_claude
    host = hosts.ProcessHost(repo, claude=claude)
    env = agent_env("coder-1", FAKE_CLAUDE_SLEEP="60", FAKE_CLAUDE_IGNORE_TERM="1")
    _, _, pane = host.create_workspace(repo, "coder · repo", env)
    host.agent_start("coder-1", "claude", pane, [])
    proc = host._procs[pane]
    assert wait_for(lambda: argv_file.exists())  # SIGTERM is ignored from here on
    started = time.monotonic()
    host.shutdown()
    assert time.monotonic() - started < 11
    assert proc.poll() is not None
    assert host.agents() == []
