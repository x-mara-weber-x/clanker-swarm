"""How deliveries are printed: plain text, or one JSON object."""

from __future__ import annotations

import json as _json
from dataclasses import asdict
from typing import Any

from clankerswarm.messaging import Delivery


def _time(created_at: str | None) -> str:
    """`2026-12-02T12:04:31Z` → `12:04:31`."""
    if not created_at or "T" not in created_at:
        return created_at or "-"
    return created_at.split("T", 1)[1].rstrip("Z")[:8]


def _line(d: Delivery) -> str:
    if d.kind != "message":
        return d.text
    where = f"#{d.topic}" if d.topic else f"@{d.to_member}"
    reply = f" (reply to #msg {d.reply_to})" if d.reply_to else ""
    return f"[{where}] {d.sender} ({_time(d.created_at)}) #msg {d.message_id}{reply}: {d.text}"


def text(deliveries: list[Delivery]) -> str:
    """One block per delivery: `[#topic] coder-2 (12:04:31) #msg 812: text`."""
    return "\n".join(_line(d) for d in deliveries)


def json(deliveries: list[Delivery], **extra: Any) -> str:
    """`{"deliveries": [...], **extra}`."""
    return _json.dumps({**extra, "deliveries": [asdict(d) for d in deliveries]})
