import json
import subprocess

import pytest
from fakes import FakeHerdr

from clankerswarm import herdr
from clankerswarm.herdr import Herdr, HerdrError

# Recorded by the spike (.cache/spike/herdr-claude/ws.json), herdr 0.9.5.
SPIKE_WORKSPACE_CREATE = (
    '{"id":"cli:workspace:create","result":{"root_pane":{"agent_status":"unknown",'
    '"cwd":"/x/ws","focused":false,"foreground_cwd":"/x/ws","pane_id":"wR:p1","revision":0,'
    '"scroll":{"max_offset_from_bottom":0,"offset_from_bottom":0,"viewport_rows":52},'
    '"tab_id":"wR:t1","terminal_id":"term_661ab683c0d1118","workspace_id":"wR"},'
    '"tab":{"agent_status":"unknown","focused":false,"label":"1","number":1,"pane_count":1,'
    '"tab_id":"wR:t1","workspace_id":"wR"},"type":"workspace_created",'
    '"workspace":{"active_tab_id":"wR:t1","agent_status":"unknown","focused":false,'
    '"label":"spike · clanker-swarm","number":9,"pane_count":1,"tab_count":1,'
    '"workspace_id":"wR"}}}'
)


class Recorder:
    """A stand-in for `subprocess.run`: records argv, answers with canned stdout."""

    def __init__(self, stdout: str, returncode: int = 0):
        self.stdout = stdout
        self.returncode = returncode
        self.argv: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.argv.append(list(argv))
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, "")


@pytest.fixture
def fake_run(monkeypatch):
    def install(stdout: str, returncode: int = 0) -> Recorder:
        recorder = Recorder(stdout, returncode)
        monkeypatch.setattr(herdr.subprocess, "run", recorder)
        return recorder

    return install


def test_herdr_parses_workspace_create(fake_run):
    rec = fake_run(SPIKE_WORKSPACE_CREATE)
    result = Herdr().create_workspace(
        "/root", "coder · clanker-swarm", {"CLANKERSWARM_AGENT": "1", "CLANKERSWARM_ROLE": "coder"}
    )
    assert result == ("wR", "wR:t1", "wR:p1")
    argv = rec.argv[0]
    assert argv[:3] == ["herdr", "workspace", "create"]
    assert argv[argv.index("--cwd") + 1] == "/root"
    assert argv[argv.index("--label") + 1] == "coder · clanker-swarm"
    envs = [argv[i + 1] for i, a in enumerate(argv) if a == "--env"]
    assert envs == ["CLANKERSWARM_AGENT=1", "CLANKERSWARM_ROLE=coder"]
    assert "--no-focus" in argv


def test_herdr_create_tab(fake_run):
    out = json.dumps(
        {
            "id": "cli:tab:create",
            "result": {
                "type": "tab_created",
                "tab": {"tab_id": "wR:t2", "workspace_id": "wR", "label": "coder-2 · idle"},
                "root_pane": {"pane_id": "wR:p2", "tab_id": "wR:t2", "workspace_id": "wR"},
            },
        }
    )
    rec = fake_run(out)
    assert Herdr().create_tab("wR", "/root", "coder-2 · idle", {"A": "1"}) == ("wR:t2", "wR:p2")
    argv = rec.argv[0]
    assert argv[:3] == ["herdr", "tab", "create"]
    assert argv[argv.index("--workspace") + 1] == "wR"
    assert argv[argv.index("--env") + 1] == "A=1"


def test_herdr_lists(fake_run):
    fake_run(
        '{"id":"cli:workspace:list","result":{"type":"workspace_list","workspaces":'
        '[{"label":"coder · repo","workspace_id":"wN"}]}}'
    )
    assert Herdr().workspaces() == {"wN": "coder · repo"}

    rec = fake_run(
        '{"id":"cli:tab:list","result":{"tabs":[{"label":"coder-1 · idle","tab_id":"wN:t1",'
        '"workspace_id":"wN"}],"type":"tab_list"}}'
    )
    tabs = Herdr().tabs("wN")
    assert tabs[0]["tab_id"] == "wN:t1" and tabs[0]["label"] == "coder-1 · idle"
    assert rec.argv[0] == ["herdr", "tab", "list", "--workspace", "wN"]

    fake_run(
        '{"id":"cli:agent:list","result":{"agents":[{"agent":"claude","agent_session":'
        '{"agent":"claude","kind":"id","source":"herdr:claude","value":"sid-1"},'
        '"agent_status":"blocked","pane_id":"wN:p1","tab_id":"wN:t1","workspace_id":"wN"}]}}'
    )
    (agent,) = Herdr().agents()
    assert agent["pane_id"] == "wN:p1"
    assert agent["agent_status"] == "blocked"
    assert agent["session_id"] == "sid-1"
    assert agent["name"] == "claude"


def test_herdr_agent_start_argv(fake_run):
    rec = fake_run('{"id":"cli:agent:start","result":{"type":"agent_started"}}')
    Herdr().agent_start("coder-1", "claude", "wR:p1", ["--session-id", "u", "hello"])
    assert rec.argv[0] == [
        "herdr", "agent", "start", "coder-1", "--kind", "claude", "--pane", "wR:p1",
        "--timeout", "90000", "--", "--session-id", "u", "hello",
    ]


def test_herdr_small_commands_argv(fake_run):
    rec = fake_run('{"id":"x","result":{}}')
    h = Herdr(bin="/bin/herdr")
    h.rename_tab("wR:t1", "coder-1 · Fix It")
    h.close_tab("wR:t1")
    h.close_workspace("wR")
    h.notify("coder-1 is blocked", "answer it in its tab")
    assert rec.argv == [
        ["/bin/herdr", "tab", "rename", "wR:t1", "coder-1 · Fix It"],
        ["/bin/herdr", "tab", "close", "wR:t1"],
        ["/bin/herdr", "workspace", "close", "wR"],
        ["/bin/herdr", "notification", "show", "coder-1 is blocked", "--body",
         "answer it in its tab"],
    ]


def test_herdr_error_raises(fake_run):
    fake_run(
        '{"error":{"code":"workspace_not_found","message":"workspace wZ not found"},'
        '"id":"cli:workspace:close"}',
        returncode=1,
    )
    with pytest.raises(HerdrError, match="workspace wZ not found"):
        Herdr().close_workspace("wZ")


def test_herdr_missing_binary_raises():
    with pytest.raises(HerdrError):
        Herdr(bin="/nonexistent/herdr-binary").workspaces()


def test_fake_herdr_round_trip():
    fake = FakeHerdr()
    ws, tab, pane = fake.create_workspace("/r", "coder · r", {"A": "1"})
    fake.rename_tab(tab, "coder-1 · idle")
    fake.agent_start("coder-1", "claude", pane, ["--session-id", "u1"])
    assert fake.workspaces() == {ws: "coder · r"}
    assert fake.tabs(ws) == [{"tab_id": tab, "workspace_id": ws, "label": "coder-1 · idle"}]
    assert fake.agents()[0]["session_id"] == "u1"
    tab2, pane2 = fake.create_tab(ws, "/r", "coder-2 · idle", {"A": "1"})
    fake.close_tab(tab2)
    fake.close_workspace(ws)
    assert fake.workspaces() == {} and fake.agents() == []
