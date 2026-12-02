import json
from pathlib import Path

import pytest

from clankerswarm import db, hooks, identity, liveness, messaging
from clankerswarm.providers.claude import ClaudeProvider

FIXTURES = Path(__file__).parent / "fixtures"
QUESTION = str(FIXTURES / "transcript_question.jsonl")
PLAIN = str(FIXTURES / "transcript_plain.jsonl")
AGENT_ENV = {"CLANKERSWARM_AGENT": "1", "CLANKERSWARM_AGENT_ID": "coder-1"}


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture
def conn(repo: Path):
    connection = db.connect(repo)
    yield connection
    connection.close()


@pytest.fixture
def agent(conn) -> identity.Member:
    with db.write_tx(conn):
        identity._register(conn, "coder-1", "agent")
        conn.execute("UPDATE members SET kind = 'agent', role = 'coder' WHERE id = 'coder-1'")
    return identity.Member("coder-1", "agent", "coder")


@pytest.fixture
def live(repo: Path):
    handle = liveness.hold_run_lock(repo)
    yield
    handle.close()


def payload(transcript: str = PLAIN, active: bool = False) -> dict:
    return {
        "hook_event_name": "Stop",
        "session_id": "s",
        "transcript_path": transcript,
        "stop_hook_active": active,
    }


def stop(repo: Path, data: dict, env=AGENT_ENV, clock: FakeClock | None = None) -> str:
    clock = clock or FakeClock()
    return hooks.stop_hook(data, env, repo, now=clock.now, sleep=clock.sleep)


def log_lines(repo: Path) -> list[str]:
    path = repo / ".cache" / "clankerswarm" / "log" / "coder-1.log"
    return path.read_text().splitlines()


def test_last_assistant_text():
    assert hooks.last_assistant_text(QUESTION) == (
        "The README says nothing about storage.\nShould I use Postgres?"
    )
    assert hooks.last_assistant_text(PLAIN) == "The storage layer is done and committed."
    assert hooks.last_assistant_text("/nonexistent/transcript.jsonl") == ""


def test_hooks_noop_without_agent_env(repo: Path):
    def boom(*_args):
        raise AssertionError("no hook may wait without CLANKERSWARM_AGENT")

    assert hooks.stop_hook(payload(QUESTION), {}, repo, now=boom, sleep=boom) == ""
    assert hooks.ask_hook({"tool_name": "AskUserQuestion"}, {}) == ""
    assert not (repo / ".cache" / "clankerswarm" / "log").exists()


def test_stop_blocks_on_question(conn, repo: Path, agent):
    out = json.loads(stop(repo, payload(QUESTION)))
    assert out == {"decision": "block", "reason": hooks.QUESTION_TEXT}
    assert hooks.QUESTION_TEXT == (
        "There is no user. Post your question with `clankerswarm send` (to the topic or `--to` "
        "the member who can answer); the answer arrives at a later checkpoint. Then end your turn."
    )
    assert "question" in log_lines(repo)[-1]


def test_stop_question_not_repeated_when_active(conn, repo: Path, agent, live):
    sender = identity.Member("guest-x", "guest", None)
    messaging.post(conn, identity.source_for({}, repo, sender.id), "use SQLite", to="coder-1")
    out = json.loads(stop(repo, payload(QUESTION, active=True)))
    assert out["decision"] == "block"
    assert "use SQLite" in out["reason"]


def test_stop_delivers_message(conn, repo: Path, agent, live):
    msg_id = messaging.post(
        conn, identity.source_for({}, repo, "guest-x"), "please review #12", topic="global"
    )
    out = json.loads(stop(repo, payload(PLAIN)))
    assert out["decision"] == "block"
    assert "please review #12" in out["reason"]
    assert f"#msg {msg_id}" in out["reason"]
    assert str(msg_id) in log_lines(repo)[-1]
    # delivered once: the next run finds nothing and gives up
    clock = FakeClock()
    again = json.loads(stop(repo, payload(PLAIN), clock=clock))
    assert again["reason"] == hooks.NOTHING_NEW_TEXT


def test_stop_waits_while_shut_down(conn, repo: Path, agent):
    messaging.post(conn, identity.source_for({}, repo, "guest-x"), "hello", topic="global")
    clock = FakeClock()
    out = json.loads(stop(repo, payload(PLAIN), clock=clock))
    assert out["reason"] == hooks.NOTHING_NEW_TEXT  # never delivered without `run`


def test_stop_gives_up_with_nothing_new(conn, repo: Path, agent, live):
    clock = FakeClock()
    out = json.loads(stop(repo, payload(PLAIN), clock=clock))
    assert out == {"decision": "block", "reason": "Nothing new. End your turn to keep waiting."}
    assert clock.t >= 3300.0
    assert clock.t < 3600.0
    assert "nothing-new" in log_lines(repo)[-1]


def test_stop_allows_retired(conn, repo: Path, agent):
    with db.write_tx(conn):
        conn.execute("UPDATE members SET state = 'retired' WHERE id = 'coder-1'")
    assert stop(repo, payload(QUESTION)) == ""
    assert "allow" in log_lines(repo)[-1]


def test_ask_hook_denies(repo: Path):
    out = json.loads(hooks.ask_hook({"tool_name": "AskUserQuestion"}, AGENT_ENV, root=repo))
    assert out == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "There is no user here. Post the question with `clankerswarm send`; the answer "
                "arrives in the response of a later send. Then end your turn."
            ),
        }
    }
    assert "deny" in log_lines(repo)[-1]


def test_hook_settings_shape():
    assert ClaudeProvider().hook_settings("/usr/bin/clankerswarm") == {
        "hooks": {
            "Stop": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": "/usr/bin/clankerswarm hook stop",
                            "timeout": 3600,
                        }
                    ]
                }
            ],
            "PreToolUse": [
                {
                    "matcher": "AskUserQuestion",
                    "hooks": [{"type": "command", "command": "/usr/bin/clankerswarm hook ask"}],
                }
            ],
        }
    }


def test_cli_hook_noop_without_agent_env(monkeypatch, capsys, tmp_path: Path):
    from clankerswarm import cli

    monkeypatch.delenv("CLANKERSWARM_AGENT", raising=False)
    monkeypatch.chdir(tmp_path)  # not even a git checkout
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload(QUESTION))))
    assert cli.main(["hook", "stop"]) == 0
    assert cli.main(["hook", "ask"]) == 0
    assert capsys.readouterr().out == ""


def test_cli_hook_stop_question(monkeypatch, capsys, conn, repo: Path, agent):
    from clankerswarm import cli

    for key, value in AGENT_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(repo)
    data = dict(payload(QUESTION), cwd=str(repo))
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(data)))
    assert cli.main(["hook", "stop"]) == 0
    assert json.loads(capsys.readouterr().out)["reason"] == hooks.QUESTION_TEXT
