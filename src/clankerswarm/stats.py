"""`clankerswarm stats`: tokens, cost and time from `usage`, by task, item, role and member."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

from clankerswarm.telemetry import parse_ts

SUMS = (
    "COALESCE(SUM(input_tokens), 0) AS input_tokens, "
    "COALESCE(SUM(output_tokens), 0) AS output_tokens, "
    "COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens, "
    "COALESCE(SUM(cache_creation_tokens), 0) AS cache_creation_tokens, "
    "COALESCE(SUM(cost_usd), 0.0) AS cost_usd, "
    "COALESCE(SUM(CASE WHEN kind = 'api_request' THEN duration_ms END), 0.0) AS request_ms, "
    "COALESCE(SUM(CASE WHEN kind = 'tool_result' THEN duration_ms END), 0.0) AS tool_ms"
)
METRICS = (
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens",
    "cost_usd", "request_ms", "tool_ms",
)


def _zero() -> dict:
    return {key: 0 for key in METRICS[:4]} | {"cost_usd": 0.0, "request_ms": 0.0, "tool_ms": 0.0}


def _seconds(start: str | None, end: str | None, now: datetime) -> float | None:
    """`end − start` in seconds (`now` when not ended); None when not started."""
    begun = parse_ts(start)
    if begun is None:
        return None
    ended = parse_ts(end) or now
    return (ended - begun).total_seconds()


def _sums(conn: sqlite3.Connection, group: str, where: str, params: tuple) -> dict:
    rows = conn.execute(
        f"SELECT {group} AS k, {SUMS} FROM usage{where} GROUP BY {group}", params
    ).fetchall()
    return {row["k"]: {key: row[key] for key in METRICS} for row in rows}


def _add_wall(totals: list[float | None]) -> float | None:
    known = [value for value in totals if value is not None]
    return sum(known) if known else None


def collect(conn: sqlite3.Connection, task: int | None = None) -> dict:
    """The totals and their breakdowns; `task` limits every part to one task.

    `wall_seconds`: a task's `done_at − started_at`, an item's `done_at − claimed_at` (now
    while open); a role's or member's, the sum over the items it claimed; the totals', the
    sum over the tasks.
    """
    now = datetime.now(UTC)
    where, params = (" WHERE task = ?", (task,)) if task is not None else ("", ())
    since = conn.execute(f"SELECT MIN(ts) FROM usage{where}", params).fetchone()[0]
    totals = conn.execute(f"SELECT {SUMS} FROM usage{where}", params).fetchone()

    task_rows = conn.execute(
        f"SELECT id, slug, status, started_at, done_at FROM tasks{where.replace('task', 'id')} "
        "ORDER BY id",
        params,
    ).fetchall()
    task_sums = _sums(conn, "task", where, params)
    by_task = []
    for row in task_rows:
        by_task.append({
            "task": row["id"], "slug": row["slug"], "status": row["status"],
            **task_sums.pop(row["id"], _zero()),
            "wall_seconds": _seconds(row["started_at"], row["done_at"], now),
        })
    for key, sums in sorted(task_sums.items(), key=lambda pair: (pair[0] is None, pair[0])):
        by_task.append(
            {"task": key, "slug": None, "status": None, **sums, "wall_seconds": None}
        )

    item_rows = conn.execute(
        f"SELECT id, task, role, claimed_by, status, claimed_at, done_at FROM items{where} "
        "ORDER BY id",
        params,
    ).fetchall()
    item_sums = _sums(conn, "item", where, params)
    item_sums.pop(None, None)
    by_item = []
    role_wall: dict[str | None, list[float | None]] = {}
    member_wall: dict[str | None, list[float | None]] = {}
    for row in item_rows:
        wall = _seconds(row["claimed_at"], row["done_at"], now)
        by_item.append({
            "item": row["id"], "task": row["task"], "role": row["role"],
            "member": row["claimed_by"], "status": row["status"],
            **item_sums.pop(row["id"], _zero()), "wall_seconds": wall,
        })
        role_wall.setdefault(row["role"], []).append(wall)
        member_wall.setdefault(row["claimed_by"], []).append(wall)
    for key, sums in sorted(item_sums.items()):
        by_item.append({
            "item": key, "task": None, "role": None, "member": None, "status": None,
            **sums, "wall_seconds": None,
        })

    def breakdown(column: str, walls: dict) -> list[dict]:
        sums = _sums(conn, column, where, params)
        keys = sorted(sums, key=lambda key: (key is None, key or ""))
        return [
            {column: key, **sums[key], "wall_seconds": _add_wall(walls.get(key, []))}
            for key in keys
        ]

    return {
        "since": since,
        "totals": {
            **{key: totals[key] for key in METRICS},
            "wall_seconds": _add_wall([row["wall_seconds"] for row in by_task]),
        },
        "by_task": by_task,
        "by_item": by_item,
        "by_role": breakdown("role", role_wall),
        "by_member": breakdown("member", member_wall),
    }


COLUMNS = (
    ("input", "input_tokens"), ("output", "output_tokens"), ("cache read", "cache_read_tokens"),
    ("cache write", "cache_creation_tokens"), ("cost $", "cost_usd"),
    ("request s", "request_ms"), ("tool s", "tool_ms"), ("wall s", "wall_seconds"),
)


def _cell(key: str, value: object) -> str:
    if value is None:
        return "-"
    if key == "cost_usd":
        return f"{value:.4f}"
    if key in ("request_ms", "tool_ms"):
        return f"{value / 1000:.1f}"
    if key == "wall_seconds":
        return f"{value:.0f}"
    return str(value)


def _table(title: str, rows: list[tuple[str, dict]]) -> list[str]:
    header = [title, *(name for name, _ in COLUMNS)]
    body = [[label, *(_cell(key, row.get(key)) for _, key in COLUMNS)] for label, row in rows]
    widths = [max(len(line[i]) for line in [header, *body]) for i in range(len(header))]

    def line(cells: list[str]) -> str:
        first = cells[0].ljust(widths[0])
        rest = (cell.rjust(width) for cell, width in zip(cells[1:], widths[1:], strict=True))
        return "  ".join([first, *rest]).rstrip()

    return [line(header), *(line(cells) for cells in body)]


def render(data: dict) -> str:
    """The plain table output of `stats`."""
    if data["since"] is None:
        lines = ["no telemetry yet"]
    else:
        lines = [f"telemetry since {data['since']}"]
    lines += ["", *_table("total", [("all", data["totals"])])]
    sections = (
        ("task", "by_task", lambda row: "-" if row["task"] is None
         else f"{row['task']} {row['slug'] or ''}".rstrip()),
        ("item", "by_item", lambda row: f"{row['item']} {row['member'] or '-'}"),
        ("role", "by_role", lambda row: row["role"] or "-"),
        ("member", "by_member", lambda row: row["member"] or "-"),
    )
    for title, key, label in sections:
        if data[key]:
            lines += ["", *_table(title, [(label(row), row) for row in data[key]])]
    return "\n".join(lines)
