"""The scripted agent (`tests/agent/claude`): a script becomes the real verbs, and `--resume`
continues mid-script."""

import json
import os
import re
import subprocess
import time
from pathlib import Path

import pytest
from fakes import SCRIPTED_CLAUDE, agent_log, clankerswarm_command, scripted_env

from clankerswarm import calls, db, engine
from clankerswarm.providers.claude import ClaudeProvider


@pytest.fixture
def project(repo: Path) -> Path:
    for name in ("parent", "child"):
        path = repo / "clankerswarm" / "agents" / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nname: {name}\n---\n")
    return repo


def _root_call(project: Path, skill: str = "parent") -> calls.Call:
    conn = db.connect(project)
    try:
        return calls.create_call(
            conn, skill=skill, inputs={"brief": "b"}, context=[], parent=None, lead="lead-1",
            worktree=project, tier="low", budget_usd=None,
        )
    finally:
        conn.close()


def _launch(project: Path, call: calls.Call, *, resume: bool = False, prompt: str = "go"):
    settings = engine.write_settings(project, clankerswarm_command(), ClaudeProvider())
    args = ClaudeProvider().launch_args(
        role_file=project / "clankerswarm" / "agents" / call.skill / "SKILL.md",
        settings_file=settings, session_id=call.session_id, resume=resume, model="sonnet",
        permission_mode="auto", first_prompt=prompt,
    )
    env = {**os.environ, "CLANKERSWARM_CALL": str(call.id)}
    return subprocess.Popen([SCRIPTED_CLAUDE, *args], cwd=project, env=env)


def _verbs(log: Path) -> list[list[str]]:
    return [line["verb"] for line in agent_log(log) if "verb" in line]


def _stored(project: Path, call_id: int) -> calls.Call:
    conn = db.connect(project)
    try:
        return calls.get_call(conn, call_id)
    finally:
        conn.close()


def test_script_runs_the_verbs_and_records_its_launch(project, monkeypatch, tmp_path):
    log = scripted_env(monkeypatch, tmp_path, {"parent": [
        {"effect": "start", "what": "commit"},
        {"effect": "done", "what": "commit"},
        {"return": {"outcome": "done", "n": 1}},
    ]})
    call = _root_call(project)
    assert _launch(project, call, prompt="the first message").wait(timeout=60) == 0

    assert _verbs(log) == [
        ["effect", "start", "commit", "--json"],
        ["effect", "done", "commit", "--json"],
        ["return", json.dumps({"outcome": "done", "n": 1}), "--json"],
    ]
    launch = agent_log(log)[0]
    assert launch["skill"] == "parent"
    assert launch["prompt"] == "the first message"
    assert launch["cwd"] == str(project)
    assert launch["env"]["CLANKERSWARM_CALL"] == str(call.id)
    assert ["--session-id", call.session_id] == launch["launch"][0:2]
    stored = _stored(project, call.id)
    assert stored.status == "closed"
    assert stored.outcome == {"outcome": "done", "n": 1}
    transcript = engine_transcript(tmp_path, project, call.session_id)
    entries = [json.loads(line) for line in transcript.read_text().splitlines()]
    assert entries[0]["type"] == "user"
    assert entries[0]["message"]["content"] == "the first message"
    assert [e.get("scriptedStep") for e in entries if e["type"] == "assistant"] == [0, 1, 2]


def engine_transcript(tmp_path: Path, cwd: Path, session: str) -> Path:
    project = re.sub(r"[^A-Za-z0-9]", "-", str(cwd.absolute()))
    return tmp_path / "claude-config" / "projects" / project / f"{session}.jsonl"


def test_await_is_held_by_the_stop_hook_until_the_child_closes(project, monkeypatch, tmp_path):
    log = scripted_env(monkeypatch, tmp_path, {"parent": [
        {"call": "child", "inputs": {"focus": "tests"}},
        {"await": "all"},
        {"return": {"outcome": "done"}},
    ]})
    call = _root_call(project)
    proc = _launch(project, call)
    try:
        deadline = time.monotonic() + 30
        child = None
        while child is None and time.monotonic() < deadline:
            conn = db.connect(project)
            row = conn.execute(
                "SELECT id FROM calls WHERE parent = ? AND status = 'queued'", (call.id,)
            ).fetchone()
            waiting = calls.get_call(conn, call.id).status == "waiting"
            conn.close()
            child = row["id"] if row and waiting else None
            time.sleep(0.1)
        assert child is not None
        assert proc.poll() is None  # held in its Stop hook
        conn = db.connect(project)
        calls.return_call(conn, child, {"outcome": "found", "files": ["a.py"]})
        conn.close()
        assert proc.wait(timeout=30) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
    verbs = _verbs(log)
    assert verbs[0] == ["call", "child", "--json", "--input", "focus=tests"]
    assert verbs[1] == ["await", str(child), "--json"]
    assert verbs[2][0] == "return"
    transcript = engine_transcript(tmp_path, project, call.session_id).read_text()
    assert f"Call {child} closed:" in transcript
    assert _stored(project, call.id).status == "closed"


def test_resume_continues_mid_script(project, monkeypatch, tmp_path):
    log = scripted_env(monkeypatch, tmp_path, {"parent": [
        {"effect": "start", "what": "push"},
        {"crash": True},
        {"effect": "done", "what": "push"},
        {"return": {"outcome": "done"}},
    ]})
    call = _root_call(project)
    assert _launch(project, call).wait(timeout=60) == 17
    assert _verbs(log) == [["effect", "start", "push", "--json"]]
    assert _stored(project, call.id).status != "closed"

    assert _launch(project, call, resume=True, prompt="resumed").wait(timeout=60) == 0
    assert _verbs(log)[1:] == [
        ["effect", "done", "push", "--json"],
        ["return", json.dumps({"outcome": "done"}), "--json"],
    ]
    resumed = [line for line in agent_log(log) if "launch" in line][1]
    assert resumed["resume"] is True
    assert resumed["launch"][0:2] == ["--resume", call.session_id]
    assert _stored(project, call.id).status == "closed"
