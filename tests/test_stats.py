import json
from pathlib import Path

import pytest

from clankerswarm import cli, db, stats

TOTAL_KEYS = {
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens",
    "cost_usd", "request_ms", "tool_ms", "wall_seconds",
}


@pytest.fixture
def conn(repo: Path):
    connection = db.connect(repo)
    yield connection
    connection.close()


def _usage(conn, *, ts, kind, member, role, task, item, tokens=0, cost=0.0, ms=0.0):
    conn.execute(
        "INSERT INTO usage(ts, kind, member, role, task, item, input_tokens, output_tokens, "
        "cache_read_tokens, cache_creation_tokens, cost_usd, duration_ms) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (ts, kind, member, role, task, item,
         tokens if kind == "api_request" else None,
         tokens * 10 if kind == "api_request" else None,
         tokens * 100 if kind == "api_request" else None,
         tokens * 1000 if kind == "api_request" else None,
         cost if kind == "api_request" else None, ms),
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
    assert set(data) == {"since", "totals", "by_task", "by_item", "by_role", "by_member"}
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
    assert set(data) == {"since", "totals", "by_task", "by_item", "by_role", "by_member"}
    assert TOTAL_KEYS <= set(data["totals"])
    assert cli.main(["stats", "--task", "1", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["totals"]["input_tokens"] == 3
    assert cli.main(["stats"]) == 0
    assert "telemetry since" in capsys.readouterr().out
