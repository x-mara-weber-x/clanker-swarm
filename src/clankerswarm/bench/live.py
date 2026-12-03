"""The bench's live output: one line per event on the owner's terminal.

    [1/3] test_algorithms · item 2 claimed by coder-1 · 210k tok · $0.62 · 3m
"""

from __future__ import annotations

ENDS = {
    "done": "task done",
    "cost": "cost cap reached",
    "time": "time cap reached",
    "no_agents": "no live agent",
}


def short_id(instance_id: str) -> str:
    """`test_algorithms` of `mwaskom__seaborn.7001ebe7.test_algorithms.1f0181c2.lv1`."""
    parts = instance_id.split(".")
    return parts[2] if len(parts) >= 5 else instance_id


def _tokens(n: int) -> str:
    if n < 1000:
        return str(n)
    if round(n / 1000) < 1000:
        return f"{round(n / 1000)}k"
    return f"{n / 1_000_000:.1f}M"


def _metrics(event: dict) -> str:
    return (
        f" · {_tokens(int(event.get('tokens') or 0))} tok"
        f" · ${float(event.get('cost_usd') or 0.0):.2f}"
        f" · {int(event.get('elapsed_s') or 0) // 60}m"
    )


def _text(event: dict) -> str:
    kind = event.get("event")
    if kind == "prepared":
        return f"prepared /testbed ({int(event.get('elapsed_s') or 0)}s)"
    if kind in ("item_added", "item_claimed", "item_done"):
        verb = kind.removeprefix("item_")
        return f"item {event.get('item')} {verb} by {event.get('member') or '-'}" + _metrics(
            event
        )
    if kind == "task_status":
        return f"task {event.get('status')}" + _metrics(event)
    if kind == "heartbeat":
        return "working" + _metrics(event)
    if kind == "end":
        reason = event.get("reason")
        return ENDS.get(reason, f"ended ({reason})") + _metrics(event) + " · scoring…"
    if kind == "scored":
        verdict = "RESOLVED" if event.get("resolved") else "not resolved"
        line = f"{verdict} (F2P {round(float(event.get('f2p_pass_rate') or 0.0) * 100)}%)"
        if not event.get("p2p_pass"):
            line += " · P2P failing"
        if event.get("capped"):
            line += f" · capped: {event['capped']}"
        return line
    if kind == "failed":
        return f"FAILED: {event.get('reason')}"
    return str(kind)


def format(index: int, total: int, short_id: str, event: dict) -> str:
    """One event as the owner sees it, prefixed `[index/total] short_id`."""
    return f"[{index}/{total}] {short_id} · {_text(event)}"
