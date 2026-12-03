import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from clankerswarm import db, identity, work
from clankerswarm.bench import orchestrate
from clankerswarm.hosts import PREFIX, PRINT_ARGS

INSTRUCTION = "Implement the missing seaborn algorithms so that the tests pass."


def titler(text: str) -> str:
    return "Some Title"


@pytest.fixture
def root(repo: Path) -> Path:
    (repo / "clankerswarm.yaml").write_text(
        "base: main\nroles:\n  architect: { count: 1 }\n  coder: { count: 1 }\n"
    )
    return repo


@pytest.fixture
def conn(root: Path):
    connection = db.connect(root)
    yield connection
    connection.close()


class Clock:
    """A fake clock; `sleep` advances it and runs the scripted actions now due."""

    def __init__(self, script: dict[float, object] | None = None) -> None:
        self.t = 0.0
        self.script = sorted((script or {}).items())

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds
        while self.script and self.script[0][0] <= self.t:
            _, action = self.script.pop(0)
            action()


def add_agent(conn, member_id: str, role: str) -> identity.Member:
    with db.write_tx(conn):
        identity._register(conn, member_id, "agent")
        conn.execute(
            "UPDATE members SET kind = 'agent', role = ?, herdr_pane = ? WHERE id = ?",
            (role, f"{PREFIX}{member_id}", member_id),
        )
    return identity.Member(member_id, "agent", role)


def add_usage(conn, cost: float, tokens: int) -> None:
    with db.write_tx(conn):
        conn.execute(
            "INSERT INTO usage(ts, kind, member, input_tokens, output_tokens, cost_usd) "
            "VALUES (?, 'api_request', 'architect-1', ?, 0, ?)",
            (db.now_iso(), tokens, cost),
        )


def watch(conn, task_id: int, clock: Clock, *, live=lambda: 1, cost=15.0, minutes=45.0):
    return list(
        orchestrate.watch(
            conn, task_id, max_cost=cost, max_minutes=minutes,
            now=clock.now, sleep=clock.sleep, live_agents=live,
        )
    )


def test_starts_task_and_architect_item(conn, root: Path):
    task_id = orchestrate.start(conn, root, INSTRUCTION)
    tasks = work.list_tasks(conn)
    assert [(t["id"], t["description"], t["status"]) for t in tasks] == [
        (task_id, INSTRUCTION, "open")
    ]
    items = work.list_items(conn, task_id)
    assert [(i["role"], i["status"], i["created_by"]) for i in items] == [
        ("architect", "queued", identity.ORCHESTRATOR)
    ]


def test_emits_item_events_once(conn, root: Path):
    task_id = orchestrate.start(conn, root, INSTRUCTION)
    architect = add_agent(conn, "architect-1", "architect")
    item_id = work.list_items(conn, task_id)[0]["id"]

    def claim():
        work.claim_next(conn, architect, root=root, titler=titler)

    def done():
        work.item_done(conn, root, architect, item_id, "split")

    def close():
        work.task_done(conn, root, architect, task_id)

    clock = Clock({4: claim, 10: done, 20: close})
    events = watch(conn, task_id, clock)
    kinds = [(e["event"], e["item"], e["member"]) for e in events if e["event"] != "heartbeat"]
    assert kinds == [
        ("item_added", item_id, identity.ORCHESTRATOR),
        ("task_status", None, None),
        ("item_claimed", item_id, "architect-1"),
        ("task_status", None, None),
        ("item_done", item_id, "architect-1"),
        ("task_status", None, None),
        ("end", None, None),
    ]
    assert [e["status"] for e in events if e["event"] == "task_status"] == [
        "open", "in_progress", "done"
    ]
    claimed = next(e for e in events if e["event"] == "item_claimed")
    assert claimed["elapsed_s"] == 4
    for event in events:
        assert set(event) == {
            "event", "item", "member", "status", "tokens", "cost_usd", "elapsed_s", "reason"
        }


def test_events_are_json_lines(conn, root: Path, capsys):
    task_id = orchestrate.start(conn, root, INSTRUCTION)
    clock = Clock()
    for event in orchestrate.watch(
        conn, task_id, max_cost=15, max_minutes=0.1, now=clock.now, sleep=clock.sleep,
        live_agents=lambda: 1,
    ):
        orchestrate.emit(event)
    lines = capsys.readouterr().out.splitlines()
    assert json.loads(lines[-1])["event"] == "end"
    assert all(json.loads(line)["event"] for line in lines)


def test_heartbeat_every_30s(conn, root: Path):
    task_id = orchestrate.start(conn, root, INSTRUCTION)
    clock = Clock()
    events = watch(conn, task_id, clock, minutes=1.5)
    assert [e["elapsed_s"] for e in events if e["event"] == "heartbeat"] == [30, 60]
    assert events[-1]["event"] == "end"


def test_ends_on_task_done(conn, root: Path):
    task_id = orchestrate.start(conn, root, INSTRUCTION)
    architect = add_agent(conn, "architect-1", "architect")
    item_id = work.list_items(conn, task_id)[0]["id"]
    clock = Clock({
        2: lambda: work.claim_next(conn, architect, root=root, titler=titler),
        4: lambda: work.item_done(conn, root, architect, item_id, "split"),
        6: lambda: work.task_done(conn, root, architect, task_id),
    })
    events = watch(conn, task_id, clock)
    assert events[-1]["event"] == "end"
    assert events[-1]["reason"] == "done"
    assert events[-1]["elapsed_s"] == 6


def test_ends_on_cost_cap(conn, root: Path):
    task_id = orchestrate.start(conn, root, INSTRUCTION)
    clock = Clock({
        4: lambda: add_usage(conn, 1.5, 1000),
        8: lambda: add_usage(conn, 1.0, 500),
    })
    events = watch(conn, task_id, clock, cost=2.0)
    end = events[-1]
    assert (end["event"], end["reason"], end["elapsed_s"]) == ("end", "cost", 8)
    assert end["cost_usd"] == pytest.approx(2.5)
    assert end["tokens"] == 1500


def test_ends_on_time_cap(conn, root: Path):
    task_id = orchestrate.start(conn, root, INSTRUCTION)
    clock = Clock()
    events = watch(conn, task_id, clock, minutes=1)
    assert (events[-1]["event"], events[-1]["reason"], events[-1]["elapsed_s"]) == (
        "end", "time", 60
    )
    assert [e for e in events if e["event"] == "end"] == [events[-1]]


def test_ends_when_no_live_agent(conn, root: Path):
    task_id = orchestrate.start(conn, root, INSTRUCTION)
    architect = add_agent(conn, "architect-1", "architect")
    claimed = []

    def claim():
        work.claim_next(conn, architect, root=root, titler=titler)
        claimed.append(True)

    clock = Clock({4: claim})
    events = watch(conn, task_id, clock, live=lambda: 0 if claimed else 1)
    end = events[-1]
    assert (end["event"], end["reason"]) == ("end", "no_agents")
    assert end["elapsed_s"] >= 4 + orchestrate.NO_AGENT_GRACE


def test_a_short_gap_without_agents_does_not_end(conn, root: Path):
    """The reconciler relaunches an exited agent within a pass: a brief gap is no end."""
    task_id = orchestrate.start(conn, root, INSTRUCTION)
    clock = Clock()
    events = watch(conn, task_id, clock, live=lambda: 0 if 4 <= clock.t < 8 else 1, minutes=1)
    assert events[-1]["reason"] == "time"


@pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="needs /proc")
def test_live_agents_counts_process_host_agents(conn, root: Path):
    add_agent(conn, "coder-1", "coder")
    add_agent(conn, "coder-2", "coder")
    env = {**os.environ, "CLANKERSWARM_AGENT": "1", "CLANKERSWARM_AGENT_ID": "coder-1"}
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", *PRINT_ARGS], env=env
    )
    try:
        deadline = time.monotonic() + 5
        while orchestrate.live_agent_count(conn) != 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert orchestrate.live_agent_count(conn) == 1
    finally:
        proc.kill()
        proc.wait()
    assert orchestrate.live_agent_count(conn) == 0
