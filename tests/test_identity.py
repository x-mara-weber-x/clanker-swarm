import subprocess
from pathlib import Path

import pytest

from clankerswarm import db, identity, providers
from clankerswarm.providers.base import Detected
from clankerswarm.providers.claude import ClaudeProvider

CLAUDE_ENV = {
    "CLAUDECODE": "1",
    "AI_AGENT": "claude-code_2-1-332_agent",
    "CLAUDE_CODE_SESSION_ID": "s1",
}


def test_detect_claude():
    assert providers.detect_any(CLAUDE_ENV) == Detected(
        "claude", "s1", "claude-code_2-1-332_agent"
    )


def test_detect_unknown_and_codex():
    assert providers.detect_any({}) == Detected("unknown", None, None)
    assert providers.detect_any({"CODEX_HOME": "/x"}).provider == "codex"


def test_get_provider():
    assert providers.get_provider("claude").name == "claude"
    assert providers.get_provider("claude").herdr_kind == "claude"
    with pytest.raises(providers.ProviderError, match="not supported yet"):
        providers.get_provider("codex")


def test_claude_session_exists(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    cwd = Path("/home/x/Projects/clanker-swarm.feature-a/.cache/w_1")
    p = ClaudeProvider()
    assert not p.session_exists(cwd, "abc")
    encoded = "-home-x-Projects-clanker-swarm-feature-a--cache-w-1"
    project = tmp_path / ".claude" / "projects" / encoded
    project.mkdir(parents=True)
    (project / "abc.jsonl").write_text("{}\n")
    assert p.session_exists(cwd, "abc")
    assert not p.session_exists(cwd, "other")


def test_claude_session_exists_honours_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "conf"))
    cwd = Path("/home/x/repo")
    p = ClaudeProvider()
    home_project = tmp_path / "home" / ".claude" / "projects" / "-home-x-repo"
    home_project.mkdir(parents=True)
    (home_project / "abc.jsonl").write_text("{}\n")
    assert not p.session_exists(cwd, "abc")
    project = tmp_path / "conf" / "projects" / "-home-x-repo"
    project.mkdir(parents=True)
    (project / "abc.jsonl").write_text("{}\n")
    assert p.session_exists(cwd, "abc")


def test_claude_launch_args():
    p = ClaudeProvider()
    args = p.launch_args(
        role_file=Path("/r/coder.md"),
        settings_file=Path("/s/settings.json"),
        session_id="abc",
        resume=False,
        model="opus",
        permission_mode="default",
        first_prompt="hello there",
    )
    assert args[args.index("--session-id") + 1] == "abc"
    assert args[args.index("--append-system-prompt-file") + 1] == "/r/coder.md"
    assert args[args.index("--settings") + 1] == "/s/settings.json"
    assert args[args.index("--model") + 1] == "opus"
    assert args[args.index("--permission-mode") + 1] == "default"
    assert "--resume" not in args
    assert args[-1] == "hello there"

    args = p.launch_args(
        role_file=Path("/r/coder.md"),
        settings_file=Path("/s/settings.json"),
        session_id="abc",
        resume=True,
        model=None,
        permission_mode=None,
        first_prompt="again",
    )
    assert args[args.index("--resume") + 1] == "abc"
    assert "--session-id" not in args
    assert "--model" not in args
    assert "--permission-mode" not in args
    assert args[-1] == "again"


def test_claude_one_shot_argv(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["timeout"] = kwargs.get("timeout")
        seen["env"] = kwargs.get("env")
        seen["stdin"] = kwargs.get("stdin")
        return subprocess.CompletedProcess(argv, 0, stdout="A Title\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    out = ClaudeProvider().one_shot("sonnet", "summarize this", 30)
    assert out == "A Title\n"
    assert seen["argv"] == [
        "claude", "-p", "--model", "sonnet", "--no-session-persistence", "summarize this"
    ]
    assert seen["timeout"] == 30
    assert seen["env"]["CLAUDE_CODE_DISABLE_TERMINAL_TITLE"] == "1"  # the caller's title stays
    assert seen["stdin"] is subprocess.DEVNULL


def test_guest_identity_stable(repo):
    conn = db.connect(repo)
    a = identity.resolve_member(conn, CLAUDE_ENV, repo, repo)
    b = identity.resolve_member(conn, CLAUDE_ENV, repo, repo)
    assert a == b
    assert a.kind == "guest"
    assert a.id.startswith("guest-") and len(a.id) == len("guest-") + 12
    subs = {
        r["topic"]
        for r in conn.execute("SELECT topic FROM subscriptions WHERE member=?", (a.id,))
    }
    assert {"topics", "global"} <= subs
    env2 = {**CLAUDE_ENV, "CLAUDE_CODE_SESSION_ID": "s2"}
    other = identity.resolve_member(conn, env2, repo, repo)
    assert other.id != a.id


def test_agent_identity_from_env(repo):
    conn = db.connect(repo)
    with db.write_tx(conn):
        conn.execute(
            "INSERT INTO members(id, kind, role, state, created_at) "
            "VALUES ('coder-2', 'agent', 'coder', 'active', '2026-12-02T00:00:00Z')"
        )
    env = {"CLANKERSWARM_AGENT": "1", "CLANKERSWARM_AGENT_ID": "coder-2"}
    assert identity.resolve_member(conn, env, repo, repo) == identity.Member(
        "coder-2", "agent", "coder"
    )


def test_unknown_agent_id_refused(repo):
    conn = db.connect(repo)
    with pytest.raises(identity.IdentityError):
        identity.resolve_member(conn, {"CLANKERSWARM_AGENT_ID": "coder-9"}, repo, repo)


def test_source_for(repo):
    env = {**CLAUDE_ENV, "HERDR_PANE_ID": "p7"}
    src = identity.source_for(env, repo, "guest-x")
    assert src.member == "guest-x"
    assert src.provider == "claude"
    assert src.provider_session == "s1"
    assert src.provider_version == "claude-code_2-1-332_agent"
    assert src.worktree == str(repo.resolve())
    assert src.branch == "main"
    assert src.cwd == str(repo)
    assert src.herdr_pane == "p7"
    assert src.created_at.endswith("Z")


def test_whoami_json(repo, monkeypatch, capsys):
    import json

    from clankerswarm import cli

    monkeypatch.chdir(repo)
    for key in ("CLANKERSWARM_AGENT_ID", "CLANKERSWARM_AGENT"):
        monkeypatch.delenv(key, raising=False)
    assert cli.main(["whoami", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["member"]["id"].startswith("guest-")
    assert out["source"]["worktree"] == str(repo.resolve())
