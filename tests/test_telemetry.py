import copy
import dataclasses
import json
import socket
import urllib.request
from pathlib import Path

import pytest

from clankerswarm import db, telemetry

FIXTURE = Path(__file__).parent / "fixtures" / "otlp_logs.json"
PII = ("email", "account", "organization", "user.id", "user-hash", "4a1b-org")


def load_fixture() -> dict:
    return json.loads(FIXTURE.read_text())


@pytest.fixture
def conn(repo: Path):
    connection = db.connect(repo)
    yield connection
    connection.close()


def test_parse_logs_keeps_two_kinds():
    events = telemetry.parse_logs(load_fixture())
    assert [event.kind for event in events] == ["api_request", "tool_result", "api_request"]
    first, tool, second = events
    assert first.member == "coder-1"
    assert first.role == "coder"
    assert first.input_tokens == 2
    assert isinstance(first.input_tokens, int)
    assert first.output_tokens == 310
    assert first.cache_read_tokens == 15000
    assert first.cache_creation_tokens == 1200
    assert isinstance(first.cost_usd, float)
    assert first.cost_usd == pytest.approx(0.0421)
    assert first.duration_ms == 4200
    assert first.ttft_ms == 900
    assert first.model == "claude-opus-5-5"
    assert first.session_id == "sess-1"
    assert first.ts == "2026-12-03T10:00:00.123Z"
    assert tool.tool_name == "Bash"
    assert tool.duration_ms == 1500
    assert tool.success == 1
    assert tool.input_tokens is None
    assert second.input_tokens == 8
    fields = {field.name for field in dataclasses.fields(telemetry.UsageEvent)}
    assert not fields & {"id", "task", "item"}
    for event in events:
        for value in dataclasses.asdict(event).values():
            for word in PII:
                assert word not in str(value)


def test_parse_logs_bad_attribute_is_null():
    body = load_fixture()
    records = body["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
    for attribute in records[0]["attributes"]:
        if attribute["key"] == "input_tokens":
            attribute["value"] = {"stringValue": "x"}
        if attribute["key"] == "cost_usd":
            attribute["value"] = {"arrayValue": {"values": []}}
    events = telemetry.parse_logs(body)
    assert len(events) == 3
    assert events[0].input_tokens is None
    assert events[0].cost_usd is None
    assert events[0].output_tokens == 310
    assert events[2].input_tokens == 8


def test_parse_logs_odd_shapes_never_fail():
    assert telemetry.parse_logs({}) == []
    body = load_fixture()
    records = body["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
    odd = copy.deepcopy(records[0])
    odd["attributes"] = [{"key": "event.name"}, "junk", {"value": {"intValue": "3"}}]
    odd["body"] = {"stringValue": "claude_code.api_request"}
    records.append(odd)
    events = telemetry.parse_logs(body)
    assert len(events) == 4
    assert events[3].kind == "api_request"
    assert events[3].input_tokens is None
    assert events[3].ts == "2026-12-03T10:00:00.123Z"  # from timeUnixNano


def _task(conn, task_id: int) -> None:
    conn.execute(
        "INSERT INTO tasks(id, slug, created_at) VALUES (?, ?, '2026-12-03T09:00:00Z')",
        (task_id, f"t{task_id}"),
    )


def _item(conn, item_id, task, *, status, claimed_by=None, claimed_at=None, done_at=None):
    conn.execute(
        "INSERT INTO items(id, task, role, text, status, claimed_by, claimed_at, done_at) "
        "VALUES (?, ?, 'coder', 'x', ?, ?, ?, ?)",
        (item_id, task, status, claimed_by, claimed_at, done_at),
    )


def test_attribute_open_claim(conn):
    with db.write_tx(conn):
        _task(conn, 1)
        _item(conn, 10, 1, status="claimed", claimed_by="coder-1",
              claimed_at="2026-12-03T10:00:00Z")
    assert telemetry.attribute(conn, "coder-1", "2026-12-03T10:00:00.123Z") == (1, 10)
    assert telemetry.attribute(conn, "coder-1", "2026-12-03T10:00:00.000Z") == (1, 10)
    assert telemetry.attribute(conn, "coder-1", "2026-12-03T09:59:59.999Z") == (None, None)


def test_attribute_most_recent_claim_after_done(conn):
    with db.write_tx(conn):
        _task(conn, 1)
        _task(conn, 2)
        _item(conn, 10, 1, status="done", claimed_by="architect-1",
              claimed_at="2026-12-03T10:00:00Z", done_at="2026-12-03T10:05:00Z")
        _item(conn, 11, 2, status="done", claimed_by="architect-1",
              claimed_at="2026-12-03T10:10:00Z", done_at="2026-12-03T10:20:00Z")
    assert telemetry.attribute(conn, "architect-1", "2026-12-03T10:04:59.900Z") == (1, 10)
    assert telemetry.attribute(conn, "architect-1", "2026-12-03T10:05:00.000Z") == (1, None)
    assert telemetry.attribute(conn, "architect-1", "2026-12-03T10:07:00.000Z") == (1, None)
    assert telemetry.attribute(conn, "architect-1", "2026-12-03T10:25:00.000Z") == (2, None)


def test_attribute_released_claim_falls_back(conn):
    with db.write_tx(conn):
        _task(conn, 1)
        _task(conn, 2)
        _item(conn, 10, 1, status="done", claimed_by="coder-1",
              claimed_at="2026-12-03T10:00:00Z", done_at="2026-12-03T10:05:00Z")
        # Claimed at 10:10 and released: `item release` cleared claimed_by and claimed_at.
        _item(conn, 11, 2, status="queued")
    assert telemetry.attribute(conn, "coder-1", "2026-12-03T10:12:00.000Z") == (1, None)


def test_attribute_unknown_member_is_null(conn):
    with db.write_tx(conn):
        _task(conn, 1)
        _item(conn, 10, 1, status="claimed", claimed_by="coder-1",
              claimed_at="2026-12-03T10:00:00Z")
    assert telemetry.attribute(conn, "ghost-9", "2026-12-03T10:01:00.000Z") == (None, None)
    assert telemetry.attribute(conn, None, "2026-12-03T10:01:00.000Z") == (None, None)


def test_store_attributes_and_keeps_unknown_member(conn):
    with db.write_tx(conn):
        _task(conn, 1)
        _item(conn, 10, 1, status="claimed", claimed_by="coder-1",
              claimed_at="2026-12-03T09:00:00Z")
    events = telemetry.parse_logs(load_fixture())
    ghost = dataclasses.replace(events[0], member="ghost-9", role=None)
    assert telemetry.store(conn, [*events, ghost]) == 4
    rows = conn.execute("SELECT * FROM usage ORDER BY id").fetchall()
    assert [(row["member"], row["task"], row["item"]) for row in rows] == [
        ("coder-1", 1, 10), ("coder-1", 1, 10), ("coder-1", 1, 10), ("ghost-9", None, None),
    ]


def _post(port: int, path: str, payload: bytes) -> tuple[int, bytes]:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=payload,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_receiver_roundtrip(repo: Path, conn):
    receiver = telemetry.Receiver(repo)
    port = receiver.start()
    try:
        status, _ = _post(port, "/v1/logs", FIXTURE.read_bytes())
        assert status == 200
        status, body = _post(port, "/v1/metrics", b"{}")
        assert status == 200
        assert json.loads(body) == {}
        status, _ = _post(port, "/v1/logs", b"not json")
        assert status == 400
    finally:
        receiver.close()
    rows = conn.execute("SELECT kind FROM usage ORDER BY id").fetchall()
    assert [row["kind"] for row in rows] == ["api_request", "tool_result", "api_request"]
    with socket.socket() as probe:
        # SO_REUSEADDR passes the closed connections' TIME_WAIT, never a listening socket.
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", port))
        probe.listen()


def test_receiver_reuses_one_unmigrated_connection(repo: Path, conn, monkeypatch):
    opened = []
    real_open = db.open_db

    def counting_open(root, **kwargs):
        opened.append(root)
        return real_open(root, **kwargs)

    def no_connect(root):
        raise AssertionError("the receiver never migrates")

    monkeypatch.setattr(db, "open_db", counting_open)
    monkeypatch.setattr(db, "connect", no_connect)
    receiver = telemetry.Receiver(repo)
    port = receiver.start()
    try:
        for _ in range(2):
            status, _ = _post(port, "/v1/logs", FIXTURE.read_bytes())
            assert status == 200
    finally:
        receiver.close()
    assert len(opened) == 1
    assert conn.execute("SELECT count(*) FROM usage").fetchone()[0] == 6


def test_otel_env_values():
    assert telemetry.otel_env(4318, "coder-1", "coder") == {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318",
        "OTEL_LOGS_EXPORT_INTERVAL": "1000",
        "OTEL_RESOURCE_ATTRIBUTES": "clankerswarm.member=coder-1,clankerswarm.role=coder",
    }


def test_call_attribute_is_stored_on_usage(conn):
    body = load_fixture()
    resource = body["resourceLogs"][0].setdefault("resource", {"attributes": []})
    resource.setdefault("attributes", []).append(
        {"key": "clankerswarm.call", "value": {"stringValue": "42"}}
    )
    events = telemetry.parse_logs(body)
    assert {event.call for event in events} == {42}
    telemetry.store(conn, events)
    assert {row[0] for row in conn.execute("SELECT call FROM usage")} == {42}
    assert telemetry.otel_env(4318, "call-42", "primer", 42)["OTEL_RESOURCE_ATTRIBUTES"] == (
        "clankerswarm.member=call-42,clankerswarm.role=primer,clankerswarm.call=42"
    )
