"""Tests for telemetry parsing and processing."""

import json
from datetime import datetime, timezone

import pytest

from memory.common.telemetry import (
    MAX_ATTRIBUTES,
    MAX_EVENTS_PER_REQUEST,
    ParsedTelemetryEvent,
    extract_otlp_attributes,
    hash_prompt,
    normalize_metric_name,
    parse_otlp_json,
    parse_otlp_payload,
)


# =============================================================================
# extract_otlp_attributes tests
# =============================================================================


@pytest.mark.parametrize(
    "obj,expected",
    [
        ({}, {}),
        ({"attributes": []}, {}),
        (
            {"attributes": [{"key": "model", "value": {"stringValue": "claude-opus-4"}}]},
            {"model": "claude-opus-4"},
        ),
        (
            {"attributes": [{"key": "count", "value": {"intValue": "42"}}]},
            {"count": "42"},
        ),
        (
            {"attributes": [{"key": "cost", "value": {"doubleValue": 0.05}}]},
            {"cost": 0.05},
        ),
        (
            {"attributes": [{"key": "cached", "value": {"boolValue": True}}]},
            {"cached": True},
        ),
        (
            {
                "attributes": [
                    {"key": "model", "value": {"stringValue": "claude-opus-4"}},
                    {"key": "tokens", "value": {"intValue": "1000"}},
                    {"key": "cost", "value": {"doubleValue": 0.05}},
                ]
            },
            {"model": "claude-opus-4", "tokens": "1000", "cost": 0.05},
        ),
    ],
    ids=[
        "empty_object",
        "empty_attributes",
        "string_value",
        "int_value",
        "double_value",
        "bool_value",
        "multiple_attributes",
    ],
)
def test_extract_otlp_attributes(obj, expected):
    assert extract_otlp_attributes(obj) == expected


def test_extract_otlp_attributes_array_value():
    obj = {
        "attributes": [
            {
                "key": "tags",
                "value": {
                    "arrayValue": {
                        "values": [
                            {"stringValue": "tag1"},
                            {"stringValue": "tag2"},
                        ]
                    }
                },
            }
        ]
    }
    assert extract_otlp_attributes(obj) == {"tags": ["tag1", "tag2"]}


# =============================================================================
# normalize_metric_name tests
# =============================================================================


@pytest.mark.parametrize(
    "name,expected",
    [
        ("claude_code.token.usage", "token.usage"),
        ("claude_code.session.count", "session.count"),
        ("token.usage", "token.usage"),
        ("custom.metric", "custom.metric"),
    ],
    ids=[
        "strips_prefix_token",
        "strips_prefix_session",
        "preserves_without_prefix",
        "preserves_custom",
    ],
)
def test_normalize_metric_name(name, expected):
    assert normalize_metric_name(name) == expected


# =============================================================================
# parse_otlp_json tests
# =============================================================================


def test_parse_otlp_json_empty():
    assert parse_otlp_json(b"{}") == []


@pytest.mark.parametrize("data", [b"not json", b"[]", b"\xff"])
def test_parse_otlp_json_invalid(data):
    with pytest.raises(ValueError):
        parse_otlp_json(data)


def test_parse_otlp_json_metric_sum():
    payload = {
        "resourceMetrics": [
            {
                "resource": {"attributes": []},
                "scopeMetrics": [
                    {
                        "metrics": [
                            {
                                "name": "token.usage",
                                "sum": {
                                    "dataPoints": [
                                        {
                                            "asDouble": 1500.0,
                                            "attributes": [
                                                {
                                                    "key": "model",
                                                    "value": {"stringValue": "claude-opus-4"},
                                                },
                                                {
                                                    "key": "token_type",
                                                    "value": {"stringValue": "input"},
                                                },
                                            ],
                                        }
                                    ]
                                },
                            }
                        ]
                    }
                ],
            }
        ]
    }

    events = parse_otlp_json(json.dumps(payload).encode())

    assert len(events) == 1
    event = events[0]
    assert event.event_type == "metric"
    assert event.name == "token.usage"
    assert event.value == 1500.0
    assert event.source == "claude-opus-4"
    assert event.attributes["token_type"] == "input"


def test_parse_otlp_json_metric_gauge():
    payload = {
        "resourceMetrics": [
            {
                "scopeMetrics": [
                    {
                        "metrics": [
                            {
                                "name": "session.count",
                                "gauge": {
                                    "dataPoints": [{"asDouble": 5.0, "attributes": []}]
                                },
                            }
                        ]
                    }
                ]
            }
        ]
    }

    events = parse_otlp_json(json.dumps(payload).encode())

    assert len(events) == 1
    assert events[0].name == "session.count"
    assert events[0].value == 5.0


def test_parse_otlp_json_log_event():
    payload = {
        "resourceLogs": [
            {
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "body": {"stringValue": "tool executed"},
                                "attributes": [
                                    {
                                        "key": "event.name",
                                        "value": {"stringValue": "tool_result"},
                                    },
                                    {
                                        "key": "session_id",
                                        "value": {"stringValue": "sess-123"},
                                    },
                                ],
                            }
                        ]
                    }
                ]
            }
        ]
    }

    events = parse_otlp_json(json.dumps(payload).encode())

    assert len(events) == 1
    event = events[0]
    assert event.event_type == "log"
    assert event.name == "tool_result"
    assert event.body == "tool executed"
    assert event.attributes.get("session_id") == "sess-123"


def test_parse_otlp_json_user_prompt_hashes_body():
    """User prompts should have their bodies hashed for privacy, however long."""
    prompt = "my secret prompt " * 100
    payload = {
        "resourceLogs": [
            {
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "body": {"stringValue": prompt},
                                "attributes": [
                                    {
                                        "key": "event.name",
                                        "value": {"stringValue": "user_prompt"},
                                    },
                                ],
                            }
                        ]
                    }
                ]
            }
        ]
    }

    events = parse_otlp_json(json.dumps(payload).encode())

    assert len(events) == 1
    event = events[0]
    assert event.name == "user_prompt"
    assert event.body is not None
    assert event.body == hash_prompt(prompt)
    assert len(event.body) == 64


@pytest.mark.parametrize(
    "body, expected",
    [({"stringValue": "x" * 1024}, "x" * 1024), ({"stringValue": "x" * 1025}, None), ({"kvlistValue": {}}, None)],
    ids=["short", "long", "structured"],
)
def test_parse_log_keeps_only_short_string_bodies(body, expected):
    payload = {"resourceLogs": [{"scopeLogs": [{"logRecords": [{"body": body}]}]}]}

    [event] = parse_otlp_payload(payload)

    assert event.body == expected


def test_parse_otlp_json_tool_result_extracts_tool_name():
    payload = {
        "resourceLogs": [
            {
                "scopeLogs": [
                    {
                        "logRecords": [
                            {
                                "body": {"stringValue": "success"},
                                "attributes": [
                                    {
                                        "key": "event.name",
                                        "value": {"stringValue": "tool_result"},
                                    },
                                    {
                                        "key": "tool_name",
                                        "value": {"stringValue": "Read"},
                                    },
                                ],
                            }
                        ]
                    }
                ]
            }
        ]
    }

    events = parse_otlp_json(json.dumps(payload).encode())

    assert len(events) == 1
    assert events[0].name == "tool_result"
    assert events[0].tool_name == "Read"


def test_parse_otlp_json_strips_claude_code_prefix():
    payload = {
        "resourceMetrics": [
            {
                "scopeMetrics": [
                    {
                        "metrics": [
                            {
                                "name": "claude_code.token.usage",
                                "gauge": {
                                    "dataPoints": [{"asDouble": 100.0, "attributes": []}]
                                },
                            }
                        ]
                    }
                ]
            }
        ]
    }

    events = parse_otlp_json(json.dumps(payload).encode())

    assert len(events) == 1
    assert events[0].name == "token.usage"


def span_payload(**span_overrides) -> dict:
    span = {
        "traceId": "5b8efff798038103d269b633813fc60c",
        "spanId": "eee19b7ec3c1b174",
        "parentSpanId": "eee19b7ec3c1b173",
        "name": "anthropic.model_request",
        "kind": 3,
        "startTimeUnixNano": "1700000000000000000",
        "endTimeUnixNano": "1700000001500000000",
        "status": {"code": 2, "message": "overloaded"},
        "attributes": [
            {"key": "gen_ai.request.model", "value": {"stringValue": "claude-opus-4"}},
            {"key": "gen_ai.response.model", "value": {"stringValue": "claude-opus-4-20250514"}},
            {"key": "gen_ai.usage.input_tokens", "value": {"intValue": "1200"}},
            {"key": "anthropic.session.id", "value": {"stringValue": "sesn_1"}},
            {"key": "gen_ai.input.messages", "value": {"stringValue": "secret prompt"}},
            {"key": "gen_ai.output.messages", "value": {"stringValue": "secret reply"}},
            {"key": "gen_ai.system_instructions", "value": {"stringValue": "secret system"}},
            {"key": "gen_ai.tool.call.arguments", "value": {"stringValue": "{}"}},
            {"key": "anthropic.session.outcome_evaluation.explanation", "value": {"stringValue": "secret"}},
            {"key": "anthropic.content.truncated", "value": {"boolValue": True}},
            {"key": "unlisted.content", "value": {"stringValue": "x" * 1025}},
            {"key": "unlisted.list", "value": {"arrayValue": {"values": [{"stringValue": "x" * 600}] * 2}}},
            {"key": "short.list", "value": {"arrayValue": {"values": [{"stringValue": "stop"}]}}},
        ],
        **span_overrides,
    }
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "claude-platform"}}]},
                "scopeSpans": [{"scope": {"name": "com.anthropic.claude-platform"}, "spans": [span]}],
            }
        ]
    }


def test_parse_otlp_json_span():
    [event] = parse_otlp_json(json.dumps(span_payload()).encode())

    assert event.event_type == "span"
    assert event.name == "anthropic.model_request"
    assert event.timestamp == datetime.fromtimestamp(1_700_000_000, tz=timezone.utc)
    assert event.value == 1500.0
    assert event.session_id == "sesn_1"
    assert event.source == "claude-opus-4-20250514"
    assert event.tool_name is None
    assert event.attributes == {
        "service.name": "claude-platform",
        "gen_ai.request.model": "claude-opus-4",
        "gen_ai.response.model": "claude-opus-4-20250514",
        "gen_ai.usage.input_tokens": 1200,
        "anthropic.session.id": "sesn_1",
        "anthropic.content.truncated": True,
        "short.list": ["stop"],
        "trace_id": "5b8efff798038103d269b633813fc60c",
        "span_id": "eee19b7ec3c1b174",
        "parent_span_id": "eee19b7ec3c1b173",
        "kind": "client",
        "status_code": "error",
        "status_message": "overloaded",
        "scope": "com.anthropic.claude-platform",
    }


def test_parse_otlp_json_span_fallbacks():
    tool = "x" * 150
    payload = span_payload(
        name=f"anthropic.mcp_tool_use {tool}",
        attributes=[
            {"key": "gen_ai.request.model", "value": {"stringValue": "claude-haiku"}},
            {"key": "gen_ai.conversation.id", "value": {"stringValue": "conv_1"}},
            {"key": "gen_ai.tool.name", "value": {"stringValue": tool}},
        ],
    )
    del payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["parentSpanId"]

    [event] = parse_otlp_json(json.dumps(payload).encode())

    assert event.source == "claude-haiku"
    assert event.session_id == "conv_1"
    # Columns are String(100); an overlong value would fail the whole batch insert.
    assert event.name == f"anthropic.mcp_tool_use {tool}"[:100]
    assert event.tool_name == tool[:100]
    assert event.attributes["parent_span_id"] is None


@pytest.mark.parametrize(
    "key, value, expected",
    [
        ("gen_ai.usage.input_tokens", {"intValue": "1200"}, 1200),
        ("gen_ai.usage.output_tokens", {"intValue": 7}, 7),
        ("anthropic.usage.compaction.input_tokens", {"stringValue": "30"}, 30),
        ("gen_ai.usage.input_tokens", {"doubleValue": 12.5}, 12),
        ("gen_ai.response.time_to_first_chunk", {"stringValue": "0.8"}, 0.8),
        ("gen_ai.usage.input_tokens", {"stringValue": "abc"}, None),
        ("gen_ai.usage.input_tokens", {"boolValue": True}, None),
        ("gen_ai.usage.input_tokens", {"intValue": "-5"}, None),
        ("gen_ai.usage.input_tokens", {"stringValue": "9" * 25}, None),
        ("gen_ai.response.time_to_first_chunk", {"stringValue": "nan"}, None),
    ],
)
def test_parse_span_coerces_usage_numbers(key, value, expected):
    [event] = parse_otlp_json(json.dumps(span_payload(attributes=[{"key": key, "value": value}])).encode())

    assert event.attributes.get(key) == expected


@pytest.mark.parametrize(
    "kind, code, expected",
    [(2, 2, ("server", "error")), ("SPAN_KIND_SERVER", "STATUS_CODE_ERROR", ("server", "error")), ("bogus", 9, (None, None))],
)
def test_parse_span_kind_and_status(kind, code, expected):
    [event] = parse_otlp_json(json.dumps(span_payload(kind=kind, status={"code": code})).encode())

    assert (event.attributes["kind"], event.attributes["status_code"]) == expected


def test_parse_span_drops_a_long_status_message():
    [event] = parse_otlp_json(json.dumps(span_payload(status={"code": 2, "message": "x" * 1025})).encode())

    assert event.attributes["status_message"] is None


def test_parse_caps_attributes_per_resource_and_span():
    payload = span_payload(attributes=[{"key": f"span.{i}", "value": {"intValue": i}} for i in range(500)])
    payload["resourceSpans"][0]["resource"]["attributes"] = [
        {"key": f"resource.{i}", "value": {"intValue": i}} for i in range(500)
    ]

    [event] = parse_otlp_payload(payload)

    assert sum(k.startswith("resource.") for k in event.attributes) == MAX_ATTRIBUTES
    assert sum(k.startswith("span.") for k in event.attributes) == MAX_ATTRIBUTES


@pytest.mark.parametrize(
    "overrides",
    [
        {"traceId": "x" * 3000},
        {"traceId": "5b8efff798038103d269b633813fc60"},
        {"spanId": "eee19b7ec3c1b17"},
        {"spanId": 12},
        {"parentSpanId": "zzz19b7ec3c1b173"},
        {"traceId": None},
    ],
    ids=["huge_trace", "short_trace", "short_span", "non_string", "bad_parent", "missing_trace"],
)
def test_parse_drops_spans_with_malformed_ids(overrides):
    assert parse_otlp_payload(span_payload(**overrides)) == []


def test_parse_normalizes_span_ids_and_clips_scope():
    payload = span_payload(traceId="5B8EFFF798038103D269B633813FC60C", spanId="EEE19B7EC3C1B174")
    payload["resourceSpans"][0]["scopeSpans"][0]["scope"]["name"] = "s" * 5000

    [event] = parse_otlp_payload(payload)

    assert (event.attributes["trace_id"], event.attributes["span_id"]) == (
        "5b8efff798038103d269b633813fc60c",
        "eee19b7ec3c1b174",
    )
    assert event.attributes["scope"] == "s" * 100


def test_parse_stops_at_the_event_cap():
    payload = span_payload()
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    payload["resourceSpans"][0]["scopeSpans"][0]["spans"] = spans * (MAX_EVENTS_PER_REQUEST + 5)
    payload["resourceSpans"] *= 3

    assert len(parse_otlp_payload(payload)) == MAX_EVENTS_PER_REQUEST


# =============================================================================
# hash_prompt tests
# =============================================================================


def test_hash_prompt_returns_64_char_hex():
    result = hash_prompt("test prompt")
    assert len(result) == 64
    assert all(c in "0123456789abcdef" for c in result)


def test_hash_prompt_deterministic():
    assert hash_prompt("test") == hash_prompt("test")


def test_hash_prompt_different_inputs():
    assert hash_prompt("test1") != hash_prompt("test2")


def test_hash_prompt_empty_string():
    result = hash_prompt("")
    assert len(result) == 64


# =============================================================================
# ParsedTelemetryEvent tests
# =============================================================================


def test_parsed_telemetry_event_defaults():
    event = ParsedTelemetryEvent(
        timestamp=datetime.now(timezone.utc),
        event_type="metric",
        name="test",
    )
    assert event.value is None
    assert event.session_id is None
    assert event.source is None
    assert event.tool_name is None
    assert event.attributes == {}
    assert event.body is None


def test_parsed_telemetry_event_all_fields():
    ts = datetime.now(timezone.utc)
    event = ParsedTelemetryEvent(
        timestamp=ts,
        event_type="log",
        name="tool_result",
        value=100.0,
        session_id="sess-123",
        source="claude-opus-4",
        tool_name="Read",
        attributes={"key": "value"},
        body="result body",
    )
    assert event.timestamp == ts
    assert event.event_type == "log"
    assert event.name == "tool_result"
    assert event.value == 100.0
    assert event.session_id == "sess-123"
    assert event.source == "claude-opus-4"
    assert event.tool_name == "Read"
    assert event.attributes == {"key": "value"}
    assert event.body == "result body"
