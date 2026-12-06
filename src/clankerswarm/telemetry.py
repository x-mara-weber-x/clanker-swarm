"""The OTLP/HTTP-JSON receiver: the agents' `api_request` and `tool_result` events into `usage`.

Only the fields named in `UsageEvent` are read from an event; everything else (in particular
the account's email and ids) is never stored. A missing or oddly typed attribute becomes
null, never a failure of the batch.
"""

from __future__ import annotations

import gzip
import json
import sqlite3
import threading
from dataclasses import astuple, dataclass, fields
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from clankerswarm import db

KINDS = ("api_request", "tool_result")
MEMBER_ATTRIBUTE = "clankerswarm.member"
ROLE_ATTRIBUTE = "clankerswarm.role"
CALL_ATTRIBUTE = "clankerswarm.call"
EVENT_PREFIX = "claude_code."


@dataclass(frozen=True)
class UsageEvent:
    """One stored event: the `usage` columns but `id`, `task` and `item`."""

    ts: str
    kind: str
    member: str | None
    role: str | None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_creation_tokens: int | None = None
    cost_usd: float | None = None
    duration_ms: float | None = None
    ttft_ms: float | None = None
    tool_name: str | None = None
    success: int | None = None
    session_id: str | None = None
    call: int | None = None


def _attributes(raw: object) -> dict[str, dict]:
    """OTLP `[{key, value: {stringValue|intValue|...}}]` → `{key: value}`, the odd ones skipped."""
    out: dict[str, dict] = {}
    if not isinstance(raw, list):
        return out
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        key, value = entry.get("key"), entry.get("value")
        if isinstance(key, str) and isinstance(value, dict):
            out[key] = value
    return out


def _string(value: dict | None) -> str | None:
    if not value:
        return None
    for kind in ("stringValue", "intValue", "doubleValue"):
        if kind in value and value[kind] is not None and not isinstance(value[kind], (dict, list)):
            return str(value[kind])
    return None


def _number(value: dict | None) -> float | None:
    """intValue (a string in OTLP/JSON), doubleValue, or a numeric stringValue; else None."""
    if not value:
        return None
    for kind in ("intValue", "doubleValue", "stringValue"):
        if kind not in value:
            continue
        raw = value[kind]
        if isinstance(raw, bool):
            return None
        try:
            number = float(raw)
        except (TypeError, ValueError):
            return None
        return number if number == number and abs(number) != float("inf") else None
    return None


def _int(value: dict | None) -> int | None:
    number = _number(value)
    return int(number) if number is not None and number.is_integer() else None


def _float(value: dict | None) -> float | None:
    return _number(value)


def _bool(value: dict | None) -> int | None:
    if not value:
        return None
    raw = value.get("boolValue", value.get("stringValue"))
    if isinstance(raw, bool):
        return int(raw)
    if isinstance(raw, str) and raw.lower() in ("true", "false"):
        return int(raw.lower() == "true")
    return None


def _format(moment: datetime) -> str:
    moment = moment.astimezone(UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def parse_ts(text: str | None) -> datetime | None:
    """An ISO 8601 time (a `Z` or an offset; naive taken as UTC) → an aware datetime, else None."""
    if not isinstance(text, str) or not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _timestamp(attributes: dict[str, dict], record: dict) -> str:
    moment = parse_ts(_string(attributes.get("event.timestamp")))
    if moment is None:
        for key in ("timeUnixNano", "observedTimeUnixNano"):
            try:
                nanos = int(record.get(key) or 0)
            except (TypeError, ValueError):
                nanos = 0
            if nanos > 0:
                moment = datetime.fromtimestamp(nanos / 1e9, UTC)
                break
    return _format(moment or datetime.now(UTC))


def _kind(attributes: dict[str, dict], record: dict) -> str | None:
    name = _string(attributes.get("event.name"))
    if name is None:
        body = record.get("body")
        name = _string(body) if isinstance(body, dict) else None
    if name and name.startswith(EVENT_PREFIX):
        name = name[len(EVENT_PREFIX):]
    return name if name in KINDS else None


def _event(record: dict, resource: dict[str, dict]) -> UsageEvent | None:
    attributes = _attributes(record.get("attributes"))
    kind = _kind(attributes, record)
    if kind is None:
        return None
    member = _string(resource.get(MEMBER_ATTRIBUTE) or attributes.get(MEMBER_ATTRIBUTE))
    role = _string(resource.get(ROLE_ATTRIBUTE) or attributes.get(ROLE_ATTRIBUTE))
    common = {
        "ts": _timestamp(attributes, record),
        "kind": kind,
        "member": member,
        "role": role,
        "duration_ms": _float(attributes.get("duration_ms")),
        "session_id": _string(attributes.get("session.id")),
        "call": _int(resource.get(CALL_ATTRIBUTE) or attributes.get(CALL_ATTRIBUTE)),
    }
    if kind == "api_request":
        return UsageEvent(
            **common,
            model=_string(attributes.get("model")),
            input_tokens=_int(attributes.get("input_tokens")),
            output_tokens=_int(attributes.get("output_tokens")),
            cache_read_tokens=_int(attributes.get("cache_read_tokens")),
            cache_creation_tokens=_int(attributes.get("cache_creation_tokens")),
            cost_usd=_float(attributes.get("cost_usd")),
            ttft_ms=_float(attributes.get("ttft_ms")),
        )
    return UsageEvent(
        **common,
        tool_name=_string(attributes.get("tool_name")),
        success=_bool(attributes.get("success")),
    )


def _list(container: object, key: str) -> list:
    value = container.get(key) if isinstance(container, dict) else None
    return value if isinstance(value, list) else []


def parse_logs(body: dict) -> list[UsageEvent]:
    """The `api_request` and `tool_result` events of an OTLP/JSON logs export, in order."""
    events: list[UsageEvent] = []
    for resource_logs in _list(body, "resourceLogs"):
        resource = resource_logs.get("resource") if isinstance(resource_logs, dict) else None
        resource_attributes = _attributes(resource.get("attributes") if isinstance(
            resource, dict) else None)
        for scope_logs in _list(resource_logs, "scopeLogs"):
            for record in _list(scope_logs, "logRecords"):
                if isinstance(record, dict):
                    event = _event(record, resource_attributes)
                    if event is not None:
                        events.append(event)
    return events


def attribute(
    conn: sqlite3.Connection, member: str | None, ts: str
) -> tuple[int | None, int | None]:
    """The (task, item) an event of `member` at `ts` counts toward.

    The item the member held a claim on at `ts` (`claimed_at ≤ ts < done_at`, or still
    claimed); else the task of the member's most recent claim before `ts`, item None; else
    (None, None). Claims are the `items` rows as they stand: a released claim is forgotten.
    """
    moment = parse_ts(ts)
    if member is None or moment is None:
        return None, None
    rows = conn.execute(
        "SELECT id, task, status, claimed_at, done_at FROM items "
        "WHERE claimed_by = ? AND claimed_at IS NOT NULL",
        (member,),
    ).fetchall()
    held: tuple[datetime, int, int] | None = None
    latest: tuple[datetime, int, int] | None = None
    for row in rows:
        claimed = parse_ts(row["claimed_at"])
        if claimed is None or claimed > moment:
            continue
        key = (claimed, row["id"], row["task"])
        if latest is None or key > latest:
            latest = key
        done = parse_ts(row["done_at"])
        holding = moment < done if done is not None else row["status"] == "claimed"
        if holding and (held is None or key > held):
            held = key
    if held is not None:
        return held[2], held[1]
    if latest is not None:
        return latest[2], None
    return None, None


_COLUMNS = [field.name for field in fields(UsageEvent)]
_INSERT = (
    f"INSERT INTO usage({', '.join(_COLUMNS)}, task, item) "
    f"VALUES ({', '.join('?' for _ in _COLUMNS)}, ?, ?)"
)


def store(conn: sqlite3.Connection, events: list[UsageEvent]) -> int:
    """Insert the events, each joined to its task and item at insert time; the count stored."""
    with db.write_tx(conn):
        for event in events:
            task, item = attribute(conn, event.member, event.ts)
            conn.execute(_INSERT, (*astuple(event), task, item))
    return len(events)


def otel_env(port: int, member: str, role: str, call: int | None = None) -> dict[str, str]:
    """The environment that makes a Claude Code agent export its events to the receiver; a call
    worker's events also carry its call (`usage.call`)."""
    resource = f"{MEMBER_ATTRIBUTE}={member},{ROLE_ATTRIBUTE}={role}"
    if call is not None:
        resource += f",{CALL_ATTRIBUTE}={call}"
    return {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{port}",
        "OTEL_LOGS_EXPORT_INTERVAL": "1000",
        "OTEL_RESOURCE_ATTRIBUTES": resource,
    }


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def _answer(self, status: int, payload: bytes = b"{}") -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:  # noqa: N802 (the http.server name)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        if self.path == "/v1/metrics":
            self._answer(200)
            return
        if self.path != "/v1/logs":
            self._answer(404)
            return
        try:
            if self.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("not an object")
            events = parse_logs(body)
        except (ValueError, OSError, EOFError):
            self._answer(400)
            return
        if events:
            self.server.store(events)
        self._answer(200)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, root: Path) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.root = root
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    def store(self, events: list[UsageEvent]) -> None:
        """Store through the receiver's one connection, opened at the first batch without the
        migration (`run` has migrated the schema), one handler thread at a time."""
        with self._lock:
            if self._conn is None:
                self._conn = db.open_db(self.root, check_same_thread=False)
            store(self._conn, events)

    def server_close(self) -> None:
        super().server_close()
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None


class Receiver:
    """The receiver of one `run` or of the engine: `start()` binds `127.0.0.1:0` and serves
    on a daemon thread."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> int:
        self._server = _Server(self.root)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="clankerswarm-otlp", daemon=True
        )
        self._thread.start()
        return self._server.server_address[1]

    def close(self) -> None:
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._server = None
        self._thread = None
