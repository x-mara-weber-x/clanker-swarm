import json
from pathlib import Path

import pytest

from clankerswarm import cli, db, stats

KEYS = {"since", "totals", "by_task", "by_item", "by_role", "by_member", "by_call", "by_tree"}
TOTAL_KEYS = {
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens",
    "cost_usd", "request_ms", "tool_ms", "wall_seconds",
}


@pytest.fixture
def conn(repo: Path):
    connection = db.connect(repo)
    yield connection
    connection.close()


def _usage(conn, *, ts, kind, member, role, task, item, tokens=0, cost=0.0, ms=0.0,
           call=None):
    conn.execute(
        "INSERT INTO usage(ts, kind, member, role, task, item, input_tokens, output_tokens, "
        "cache_read_tokens, cache_creation_tokens, cost_usd, duration_ms, call) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (ts, kind, member, role, task, item,
         tokens if kind == "api_request" else None,
         tokens * 10 if kind == "api_request" else None,
         tokens * 100 if kind == "api_request" else None,
         tokens * 1000 if kind == "api_request" else None,
         cost if kind == "api_request" else None, ms, call),
    )


def seed(conn) -> None:
    with db.write_tx(conn):
        conn.execute(
            "INSERT INTO tasks(id, slug, created_at, status, started_at, done_at) VALUES "
            "(1, 'a', '2026-12-03T09:00:00Z', 'done', '2026-12-03T10:00:00Z', "
            "'2026-12-03T10:30:00Z'), "
            "(2, 'b', '2026-12-03T09:00:00Z', 'open', NULL, NULL)"
        )
        conn.execute(
            "INSERT INTO items(id, task, role, text, status, claimed_by, claimed_at, done_at) "
            "VALUES (10, 1, 'coder', 'x', 'done', 'coder-1', '2026-12-03T10:00:00Z', "
            "'2026-12-03T10:10:00Z'), "
            "(11, 1, 'code-reviewer', 'y', 'done', 'code-reviewer-1', '2026-12-03T10:10:00Z', "
            "'2026-12-03T10:15:00Z')"
        )
        _usage(conn, ts="2026-12-03T10:01:00.000Z", kind="api_request", member="coder-1",
               role="coder", task=1, item=10, tokens=1, cost=0.5, ms=1000)
        _usage(conn, ts="2026-12-03T10:02:00.000Z", kind="tool_result", member="coder-1",
               role="coder", task=1, item=10, ms=250)
        _usage(conn, ts="2026-12-03T10:11:00.000Z", kind="api_request",
               member="code-reviewer-1", role="code-reviewer", task=1, item=11, tokens=2,
               cost=0.25, ms=2000)
        _usage(conn, ts="2026-12-03T09:59:00.000Z", kind="api_request",
               member="orchestrator", role=None, task=None, item=None, tokens=3, cost=1.0,
               ms=3000)


def _by(rows: list[dict], key: str) -> dict:
    return {row[key]: row for row in rows}


def test_stats_collect_by_role_and_task(conn):
    seed(conn)
    data = stats.collect(conn)
    assert set(data) == KEYS
    assert data["since"] == "2026-12-03T09:59:00.000Z"
    assert TOTAL_KEYS <= set(data["totals"])
    assert data["totals"]["input_tokens"] == 6
    assert data["totals"]["output_tokens"] == 60
    assert data["totals"]["cache_read_tokens"] == 600
    assert data["totals"]["cache_creation_tokens"] == 6000
    assert data["totals"]["cost_usd"] == pytest.approx(1.75)
    assert data["totals"]["request_ms"] == 6000
    assert data["totals"]["tool_ms"] == 250

    by_task = _by(data["by_task"], "task")
    assert by_task[1]["input_tokens"] == 3
    assert by_task[1]["cost_usd"] == pytest.approx(0.75)
    assert by_task[1]["wall_seconds"] == 1800
    assert by_task[1]["status"] == "done"
    assert by_task[2]["input_tokens"] == 0
    assert by_task[2]["wall_seconds"] is None
    assert by_task[None]["cost_usd"] == pytest.approx(1.0)

    by_item = _by(data["by_item"], "item")
    assert by_item[10]["wall_seconds"] == 600
    assert by_item[10]["tool_ms"] == 250
    assert by_item[11]["wall_seconds"] == 300

    by_role = _by(data["by_role"], "role")
    assert by_role["coder"]["request_ms"] == 1000
    assert by_role["code-reviewer"]["input_tokens"] == 2
    assert by_role[None]["input_tokens"] == 3
    by_member = _by(data["by_member"], "member")
    assert by_member["coder-1"]["tool_ms"] == 250
    assert by_member["orchestrator"]["cost_usd"] == pytest.approx(1.0)
    for group in ("by_task", "by_item", "by_role", "by_member"):
        for row in data[group]:
            assert TOTAL_KEYS <= set(row)

    only = stats.collect(conn, task=1)
    assert only["totals"]["input_tokens"] == 3
    assert [row["task"] for row in only["by_task"]] == [1]
    assert set(_by(only["by_member"], "member")) == {"coder-1", "code-reviewer-1"}

    text = stats.render(data)
    assert "telemetry since 2026-12-03T09:59:00.000Z" in text
    assert "coder-1" in text


def _call(conn, *, id, root, parent, depth, skill, status="closed", started=None,
          closed=None):
    conn.execute(
        "INSERT INTO calls(id, root, parent, depth, skill, inputs, context, worktree, tier, "
        "lead, status, key, created_at, started_at, closed_at) "
        "VALUES (?, ?, ?, ?, ?, '{}', '', '/w', 'medium', 'owner', ?, ?, "
        "'2026-12-03T11:00:00Z', ?, ?)",
        (id, root, parent, depth, skill, status, f"k{id}", started, closed),
    )


def seed_calls(conn) -> None:
    with db.write_tx(conn):
        _call(conn, id=1, root=1, parent=None, depth=0, skill="brainstorm", status="running",
              started="2026-12-03T11:00:00Z")
        _call(conn, id=2, root=1, parent=1, depth=1, skill="primer",
              started="2026-12-03T11:01:00Z", closed="2026-12-03T11:05:00Z")
        _call(conn, id=3, root=3, parent=None, depth=0, skill="invoke",
              started="2026-12-03T12:00:00Z", closed="2026-12-03T12:02:00Z")
        _usage(conn, ts="2026-12-03T11:00:30.000Z", kind="api_request", member="call-1",
               role="brainstorm", task=None, item=None, tokens=4, cost=2.0, ms=500, call=1)
        _usage(conn, ts="2026-12-03T11:02:00.000Z", kind="api_request", member="call-2",
               role="primer", task=None, item=None, tokens=5, cost=3.0, ms=700, call=2)
        _usage(conn, ts="2026-12-03T11:03:00.000Z", kind="tool_result", member="call-2",
               role="primer", task=None, item=None, ms=100, call=2)
        _usage(conn, ts="2026-12-03T12:01:00.000Z", kind="api_request", member="call-3",
               role="invoke", task=None, item=None, tokens=6, cost=4.0, ms=900, call=3)


def test_stats_calls_kept_out_of_roster_and_shown_per_call_and_tree(conn):
    seed(conn)
    seed_calls(conn)
    data = stats.collect(conn)
    assert set(data) == KEYS
    assert data["totals"]["input_tokens"] == 6
    assert data["totals"]["cost_usd"] == pytest.approx(1.75)
    assert _by(data["by_task"], "task")[None]["cost_usd"] == pytest.approx(1.0)
    members = set(_by(data["by_member"], "member"))
    assert not any(str(m).startswith("call-") for m in members)
    roles = set(_by(data["by_role"], "role"))
    assert not roles & {"brainstorm", "primer", "invoke"}

    by_call = _by(data["by_call"], "call")
    assert set(by_call) == {1, 2, 3}
    assert by_call[2]["root"] == 1
    assert by_call[2]["parent"] == 1
    assert by_call[2]["depth"] == 1
    assert by_call[2]["skill"] == "primer"
    assert by_call[2]["status"] == "closed"
    assert by_call[2]["input_tokens"] == 5
    assert by_call[2]["cost_usd"] == pytest.approx(3.0)
    assert by_call[2]["tool_ms"] == 100
    assert by_call[2]["wall_seconds"] == 240
    assert by_call[1]["parent"] is None

    by_tree = _by(data["by_tree"], "root")
    assert set(by_tree) == {1, 3}
    assert by_tree[1]["skill"] == "brainstorm"
    assert by_tree[1]["status"] == "running"
    assert by_tree[1]["calls"] == 2
    assert by_tree[1]["input_tokens"] == 9
    assert by_tree[1]["cost_usd"] == pytest.approx(5.0)
    assert by_tree[1]["request_ms"] == 1200
    assert by_tree[3]["cost_usd"] == pytest.approx(4.0)
    assert by_tree[3]["wall_seconds"] == 120
    for group in ("by_call", "by_tree"):
        for row in data[group]:
            assert TOTAL_KEYS <= set(row)

    only = stats.collect(conn, task=1)
    assert only["by_call"] == []
    assert only["by_tree"] == []

    text = stats.render(data)
    assert "brainstorm" in text
    assert "primer" in text


def test_stats_only_calls(conn):
    seed_calls(conn)
    data = stats.collect(conn)
    assert data["since"] == "2026-12-03T11:00:30.000Z"
    assert data["totals"]["input_tokens"] == 0
    assert data["by_member"] == []
    assert len(data["by_tree"]) == 2
    assert "telemetry since" in stats.render(data)


def test_stats_empty(conn):
    data = stats.collect(conn)
    assert data["since"] is None
    assert data["totals"]["input_tokens"] == 0
    assert "no telemetry" in stats.render(data)


def test_stats_json_cli(repo: Path, conn, monkeypatch, capsys):
    seed(conn)
    monkeypatch.chdir(repo)
    assert cli.main(["stats", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert set(data) == KEYS
    assert TOTAL_KEYS <= set(data["totals"])
    assert cli.main(["stats", "--task", "1", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["totals"]["input_tokens"] == 3
    assert cli.main(["stats"]) == 0
    assert "telemetry since" in capsys.readouterr().out
    seed_calls(conn)
    assert cli.main(["stats", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert {row["root"] for row in data["by_tree"]} == {1, 3}
    assert {row["call"] for row in data["by_call"]} == {1, 2, 3}

