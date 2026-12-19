"""Tests for /telemetry ingest: size caps, body decoding, and span storage.

Size invariants: ``Content-Length`` over the cap → 413 before reading; a
streamed body over the cap → 413 mid-stream; a gzip body whose decompressed
size is over the cap → 413. None of them parse or queue anything.
"""

import gzip
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, InstrumentationScope, KeyValue
from opentelemetry.proto.common.v1.common_pb2 import KeyValueList
from opentelemetry.proto.logs.v1.logs_pb2 import LogRecord, ResourceLogs, ScopeLogs
from opentelemetry.proto.metrics.v1.metrics_pb2 import (
    Gauge,
    Histogram,
    HistogramDataPoint,
    Metric,
    NumberDataPoint,
    ResourceMetrics,
    ScopeMetrics,
    Sum,
)
from opentelemetry.proto.resource.v1.resource_pb2 import Resource
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span, Status

from memory.api.telemetry import PROTOBUF_REQUESTS, prune
from memory.common.db.models import HumanUser, TelemetryEvent
from memory.common.telemetry import MAX_EVENTS_PER_REQUEST, ParsedTelemetryEvent, write_events_to_db


@pytest.fixture
def small_cap():
    """Squash the cap to 1 KiB so the tests don't have to allocate megabytes."""
    with patch("memory.common.settings.MAX_TELEMETRY_PAYLOAD_BYTES", 1024):
        yield 1024


@pytest.fixture
def bare_client(small_cap):
    """Mount the telemetry router on a bare app with auth mocked and no DB."""
    from memory.api import telemetry
    from memory.api.auth import get_current_user

    app = FastAPI()
    app.include_router(telemetry.router)

    user = MagicMock()
    user.id = 1
    user.scopes = ["read", "write"]
    app.dependency_overrides[get_current_user] = lambda: user

    return TestClient(app)


def test_ingest_rejects_oversized_content_length(bare_client, small_cap):
    """Declared Content-Length over the cap must 413 before reading the body."""
    payload = b"x" * (small_cap + 1)

    with (
        patch("memory.api.telemetry.parse_otlp_json") as mock_parse,
        patch("memory.api.telemetry.write_events_to_db") as mock_write,
    ):
        response = bare_client.post(
            "/telemetry/ingest",
            content=payload,
            headers={"Content-Type": "application/json"},
        )

    assert response.status_code == 413
    detail = response.json()["detail"]
    assert "exceeds" in detail
    # The handler must NOT have parsed or queued anything.
    mock_parse.assert_not_called()
    mock_write.assert_not_called()


def test_ingest_streamed_payload_overflow_is_413(bare_client, small_cap):
    """A client without Content-Length that exceeds the cap mid-stream
    must also 413.

    TestClient computes Content-Length from a raw bytes payload, so to
    exercise the streaming path we send a chunked iterator and pop the
    Content-Length header off the request. The handler's per-chunk
    accumulator should bail before the body finishes."""

    def gen():
        # Three chunks each just under the cap. Total > 2x the cap.
        for _ in range(3):
            yield b"y" * (small_cap // 2)

    with (
        patch("memory.api.telemetry.parse_otlp_json") as mock_parse,
        patch("memory.api.telemetry.write_events_to_db") as mock_write,
    ):
        response = bare_client.post(
            "/telemetry/ingest",
            content=gen(),
            headers={
                "Content-Type": "application/json",
                # Force chunked transfer.
                "Transfer-Encoding": "chunked",
            },
        )

    assert response.status_code == 413
    mock_parse.assert_not_called()
    mock_write.assert_not_called()


def test_ingest_within_cap_succeeds(bare_client, small_cap):
    """A normal, small payload still gets parsed and queued."""
    payload = b'{"resourceMetrics": []}'

    with (
        patch("memory.api.telemetry.parse_otlp_json", return_value=[{"id": 1}]) as mock_parse,
        patch("memory.api.telemetry.write_events_to_db"),
    ):
        response = bare_client.post(
            "/telemetry/ingest",
            content=payload,
            headers={"Content-Type": "application/json"},
        )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "accepted"
    assert body["events_received"] == 1
    mock_parse.assert_called_once()


PROTOBUF = {"Content-Type": "application/x-protobuf"}
GZIP_PROTOBUF = {**PROTOBUF, "Content-Encoding": "gzip"}
GZIP_JSON = {"Content-Type": "application/json", "Content-Encoding": "gzip"}
TRACE_ID = "5b8efff798038103d269b633813fc60c"


def attr(key: str, value: str | int) -> KeyValue:
    if isinstance(value, int):
        return KeyValue(key=key, value=AnyValue(int_value=value))
    return KeyValue(key=key, value=AnyValue(string_value=value))


def span(span_id: int, name: str, parent: int | None = None, attrs: dict | None = None) -> Span:
    return Span(
        trace_id=bytes.fromhex(TRACE_ID),
        span_id=span_id.to_bytes(8, "big"),
        parent_span_id=parent.to_bytes(8, "big") if parent else b"",
        name=name,
        kind=Span.SPAN_KIND_SERVER,
        start_time_unix_nano=1_700_000_000_000_000_000,
        end_time_unix_nano=1_700_000_000_250_000_000,
        status=Status(code=Status.STATUS_CODE_OK),
        attributes=[attr(k, v) for k, v in (attrs or {}).items()],
    )


def traces(*spans: Span) -> bytes:
    request = ExportTraceServiceRequest(
        resource_spans=[
            ResourceSpans(
                resource=Resource(attributes=[attr("service.name", "claude-platform")]),
                scope_spans=[ScopeSpans(scope=InstrumentationScope(name="com.anthropic.claude-platform"), spans=spans)],
            )
        ]
    )
    return gzip.compress(request.SerializeToString())


def post_traces(client, body: bytes):
    return client.post(
        "/telemetry/v1/traces", content=body, headers={**GZIP_PROTOBUF, "User-Agent": "Claude-Platform"}
    )


def stored_spans(db_session, user_id: int) -> list[TelemetryEvent]:
    db_session.expire_all()
    return (
        db_session.query(TelemetryEvent)
        .filter(TelemetryEvent.user_id == user_id, TelemetryEvent.event_type == "span")
        .order_by(TelemetryEvent.id)
        .all()
    )


def test_gzipped_protobuf_traces_are_stored_as_spans(client, db_session, user):
    request_attrs = {
        "gen_ai.request.model": "claude-opus-4",
        "gen_ai.usage.input_tokens": 1200,
        "anthropic.session.id": "sesn_1",
        "gen_ai.input.messages": "secret prompt",
    }
    body = traces(span(1, "anthropic.test"), span(3, "anthropic.model_request", parent=2, attrs=request_attrs))

    response = post_traces(client, body)

    assert response.status_code == 200, response.text
    assert response.json()["events_received"] == 2
    test_span, request_span = stored_spans(db_session, user.id)
    assert test_span.name == "anthropic.test"
    assert test_span.attributes["parent_span_id"] is None
    assert request_span.name == "anthropic.model_request"
    assert request_span.timestamp == datetime.fromtimestamp(1_700_000_000, tz=timezone.utc)
    assert request_span.value == 250.0
    assert request_span.session_id == "sesn_1"
    assert request_span.source == "claude-opus-4"
    assert request_span.attributes == {
        "service.name": "claude-platform",
        "gen_ai.request.model": "claude-opus-4",
        "gen_ai.usage.input_tokens": 1200,
        "anthropic.session.id": "sesn_1",
        "trace_id": TRACE_ID,
        "span_id": "0000000000000003",
        "parent_span_id": "0000000000000002",
        "kind": "server",
        "status_code": "ok",
        "status_message": None,
        "scope": "com.anthropic.claude-platform",
    }


def test_redelivered_spans_are_stored_once(client, db_session, user):
    post_traces(client, traces(span(1, "anthropic.messages.create"), span(2, "anthropic.model_request", parent=1)))
    post_traces(client, traces(span(1, "anthropic.messages.create"), span(2, "anthropic.model_request", parent=1)))
    post_traces(client, traces(span(2, "anthropic.model_request", parent=1), span(3, "tools/call search", parent=1)))

    assert [s.attributes["span_id"] for s in stored_spans(db_session, user.id)] == [
        "0000000000000001",
        "0000000000000002",
        "0000000000000003",
    ]


def test_the_same_span_is_stored_for_each_user(db_session, user):
    other = HumanUser(name="Other", email="other-spans@example.com", password_hash="x")
    db_session.add(other)
    db_session.commit()
    event = ParsedTelemetryEvent(
        timestamp=datetime.now(timezone.utc),
        event_type="span",
        name="anthropic.test",
        attributes={"trace_id": TRACE_ID, "span_id": "0000000000000001"},
    )

    assert write_events_to_db([event, event], user.id) == 1
    assert write_events_to_db([event], other.id) == 1
    assert len(stored_spans(db_session, user.id)) == len(stored_spans(db_session, other.id)) == 1


def test_protobuf_metrics_are_stored(client, db_session, user):
    point = NumberDataPoint(
        as_int=42, time_unix_nano=1_700_000_000_000_000_000, attributes=[attr("type", "input")]
    )
    metric = Metric(name="claude_code.token.usage", sum=Sum(data_points=[point]))
    body = ExportMetricsServiceRequest(
        resource_metrics=[ResourceMetrics(scope_metrics=[ScopeMetrics(metrics=[metric])])]
    ).SerializeToString()

    response = client.post("/telemetry/v1/metrics", content=body, headers=PROTOBUF)

    assert response.status_code == 200, response.text
    db_session.expire_all()
    [event] = db_session.query(TelemetryEvent).filter(TelemetryEvent.user_id == user.id).all()
    assert (event.name, event.value, event.attributes) == ("token.usage", 42.0, {"type": "input"})


@pytest.mark.parametrize(
    "path, body, headers, status",
    [
        ("/telemetry/ingest", b"\x0a\x00", PROTOBUF, 415),
        ("/telemetry/v1/traces", b"<xml/>", {"Content-Type": "text/xml"}, 415),
        ("/telemetry/v1/traces", b"{}", {"Content-Type": "application/json", "Content-Encoding": "br"}, 415),
        ("/telemetry/v1/logs", b"not json", {"Content-Type": "application/json"}, 400),
        ("/telemetry/v1/traces", b"\x0a\xff", PROTOBUF, 400),
        ("/telemetry/v1/traces", b"not gzip", GZIP_PROTOBUF, 400),
        ("/telemetry/v1/traces", gzip.compress(b"\x0a\x00")[:-4], GZIP_PROTOBUF, 400),
        ("/telemetry/v1/traces", gzip.compress(b"\x00" * 100_000), GZIP_PROTOBUF, 413),
        ("/telemetry/v1/traces", gzip.compress(b"{}" + b" " * 1023), GZIP_JSON, 413),
    ],
    ids=[
        "protobuf_without_signal",
        "unknown_content_type",
        "unknown_encoding",
        "bad_json",
        "bad_protobuf",
        "bad_gzip",
        "truncated_gzip",
        "gzip_bomb",
        "gzip_one_byte_over",
    ],
)
def test_undecodable_bodies_are_rejected(bare_client, path, body, headers, status):
    with patch("memory.api.telemetry.write_events_to_db") as mock_write:
        response = bare_client.post(path, content=body, headers=headers)

    assert response.status_code == status, response.text
    mock_write.assert_not_called()


@pytest.mark.parametrize(
    "headers",
    [{}, {"Content-Type": "application/json; charset=utf-8"}],
    ids=["no_content_type", "json_with_charset"],
)
def test_json_without_known_signals_is_accepted(bare_client, headers):
    response = bare_client.post("/telemetry/v1/metrics", content=b'{"resourceMetrics": []}', headers=headers)

    assert response.status_code == 200, response.text
    assert response.json()["events_received"] == 0


def test_gzip_body_at_the_cap_is_accepted(bare_client, small_cap):
    body = gzip.compress(b"{}" + b" " * (small_cap - 2))

    response = bare_client.post("/telemetry/v1/traces", content=body, headers=GZIP_JSON)

    assert response.status_code == 200, response.text


def test_ingest_stops_at_the_event_cap(bare_client):
    body = ExportTraceServiceRequest(
        resource_spans=[ResourceSpans(scope_spans=[ScopeSpans(spans=[span(1, "s")] * (MAX_EVENTS_PER_REQUEST + 5))])]
    ).SerializeToString()

    with (
        patch("memory.common.settings.MAX_TELEMETRY_PAYLOAD_BYTES", 5 * 1024 * 1024),
        patch("memory.api.telemetry.write_events_to_db") as mock_write,
    ):
        response = bare_client.post("/telemetry/v1/traces", content=body, headers=PROTOBUF)

    assert response.status_code == 200, response.text
    assert response.json()["events_received"] == MAX_EVENTS_PER_REQUEST
    assert len(mock_write.call_args.args[0]) == MAX_EVENTS_PER_REQUEST



def ingest_protobuf(client, signal: str, request) -> list[ParsedTelemetryEvent]:
    """Post a protobuf body under a 5 MiB cap; return what would be stored."""
    with (
        patch("memory.common.settings.MAX_TELEMETRY_PAYLOAD_BYTES", 5 * 1024 * 1024),
        patch("memory.api.telemetry.write_events_to_db") as mock_write,
    ):
        started = time.monotonic()
        response = client.post(f"/telemetry/v1/{signal}", content=request.SerializeToString(), headers=PROTOBUF)
        elapsed = time.monotonic() - started

    assert response.status_code == 200, response.text
    # A loose guard only; the structural asserts on prune are what pin the fix.
    assert elapsed < 3
    return mock_write.call_args.args[0]


def test_unread_span_events_and_links_are_not_expanded(bare_client):
    heavy = span(1, "anthropic.model_request")
    heavy.events.extend([Span.Event()] * 2_000_000)
    heavy.links.extend([Span.Link()] * 300_000)
    request = ExportTraceServiceRequest(resource_spans=[ResourceSpans(scope_spans=[ScopeSpans(spans=[heavy])])])

    [event] = ingest_protobuf(bare_client, "traces", request)

    assert event.attributes["span_id"] == "0000000000000001"
    prune(request, *PROTOBUF_REQUESTS["traces"][1:])
    pruned = request.resource_spans[0].scope_spans[0].spans[0]
    assert (len(pruned.events), len(pruned.links)) == (0, 0)


def test_metric_datapoints_count_against_the_event_cap(bare_client):
    point = NumberDataPoint(as_int=1)
    metrics = [
        Metric(name="claude_code.token.usage", sum=Sum(data_points=[point] * 300_000)),
        Metric(name="claude_code.latency", histogram=Histogram(data_points=[HistogramDataPoint(count=1)] * 50_000)),
        Metric(name="claude_code.cost.usage", gauge=Gauge(data_points=[point] * 10)),
    ]
    request = ExportMetricsServiceRequest(resource_metrics=[ResourceMetrics(scope_metrics=[ScopeMetrics(metrics=metrics)])])

    events = ingest_protobuf(bare_client, "metrics", request)

    assert len(events) == MAX_EVENTS_PER_REQUEST
    assert {e.name for e in events} == {"token.usage"}
    prune(request, *PROTOBUF_REQUESTS["metrics"][1:])
    [kept] = request.resource_metrics[0].scope_metrics[0].metrics
    assert len(kept.sum.data_points) == MAX_EVENTS_PER_REQUEST


def test_structured_log_bodies_are_not_expanded(bare_client):
    body = AnyValue(kvlist_value=KeyValueList(values=[attr("k", "v")] * 300_000))
    record = LogRecord(body=body, attributes=[attr("event.name", "claude_code.api_request")])
    request = ExportLogsServiceRequest(resource_logs=[ResourceLogs(scope_logs=[ScopeLogs(log_records=[record])])])

    [event] = ingest_protobuf(bare_client, "logs", request)

    assert (event.name, event.body) == ("api_request", None)
    prune(request, *PROTOBUF_REQUESTS["logs"][1:])
    pruned = request.resource_logs[0].scope_logs[0].log_records[0]
    assert not pruned.HasField("body")
