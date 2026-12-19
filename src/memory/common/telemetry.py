"""
OpenTelemetry parsing and telemetry data handling.

Parses OTLP data (metrics, logs and spans) in its JSON shape; protobuf bodies
are converted to that shape before they get here.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import chain, islice
from typing import Any

from sqlalchemy.dialects.postgresql import insert

from memory.common.audit import AUDIT_ACTIONS
from memory.common.db.connection import make_session
from memory.common.db.models import APIKey, TelemetryEvent


@dataclass
class ParsedTelemetryEvent:
    """A parsed telemetry event from OTLP data."""

    timestamp: datetime
    event_type: str  # 'metric', 'log' or 'span'
    name: str
    value: float | None = None
    session_id: str | None = None
    source: str | None = None
    tool_name: str | None = None
    attributes: dict[str, Any] = field(default_factory=dict)
    body: str | None = None


def parse_otlp_timestamp(nano: int | str | None) -> datetime:
    """Convert nanosecond Unix timestamp to datetime."""
    if nano is None:
        return datetime.now(timezone.utc)
    if isinstance(nano, str):
        nano = int(nano)
    return datetime.fromtimestamp(nano / 1_000_000_000, tz=timezone.utc)


# Every resource attribute is copied into each of its events, so an unbounded list
# would multiply by the event count.
MAX_ATTRIBUTES = 128
# Bounds the parse itself, not just what's stored: a small payload of nested OTLP
# can fan out to a huge number of events.
MAX_EVENTS_PER_REQUEST = 10000


def extract_otlp_attributes(obj: dict) -> dict[str, Any]:
    """Extract OTLP-style attributes array into dict."""
    result = {}
    for attr in obj.get("attributes", [])[:MAX_ATTRIBUTES]:
        key = attr.get("key", "")
        value = attr.get("value", {})
        # OTLP values are typed: stringValue, intValue, doubleValue, boolValue, etc.
        for v_type in ["stringValue", "intValue", "doubleValue", "boolValue"]:
            if v_type in value:
                result[key] = value[v_type]
                break
        # Handle arrayValue
        if "arrayValue" in value:
            result[key] = [
                v.get("stringValue") or v.get("intValue") or v.get("doubleValue")
                for v in value["arrayValue"].get("values", [])
            ]
    return result


def normalize_metric_name(name: str) -> str:
    """Normalize metric names to shorter form.

    Strips 'claude_code.' prefix if present.
    """
    if name.startswith("claude_code."):
        return name[len("claude_code.") :]
    return name


def hash_prompt(prompt: str) -> str:
    """Create a SHA-256 hash of a prompt for privacy-preserving storage."""
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def parse_metric_datapoint(
    dp: dict,
    name: str,
    resource_attrs: dict,
    session_id: str | None,
) -> ParsedTelemetryEvent:
    """Parse a single metric datapoint into a telemetry event."""
    dp_attrs = extract_otlp_attributes(dp)
    all_attrs = {**resource_attrs, **dp_attrs}

    # Check datapoint attributes for session_id if not in resource attributes
    effective_session_id = session_id
    if not effective_session_id:
        effective_session_id = dp_attrs.get("session.id") or dp_attrs.get("session_id")

    return ParsedTelemetryEvent(
        timestamp=parse_otlp_timestamp(dp.get("timeUnixNano")),
        event_type="metric",
        name=name,
        value=dp.get("asDouble") or dp.get("asInt"),
        session_id=effective_session_id,
        source=all_attrs.get("model"),
        tool_name=all_attrs.get("tool_name") or all_attrs.get("tool"),
        attributes=all_attrs,
        body=None,
    )


def parse_log_record(
    log_record: dict,
    resource_attrs: dict,
    session_id: str | None,
) -> ParsedTelemetryEvent:
    """Parse a single log record into a telemetry event."""
    log_attrs = extract_otlp_attributes(log_record)
    all_attrs = {**resource_attrs, **log_attrs}

    # Event name comes from attributes
    event_name = (
        all_attrs.get("event.name")
        or all_attrs.get("event_name")
        or "unknown"
    )
    event_name = normalize_metric_name(event_name)

    # Only a string body is kept; a structured one is dropped.
    body_obj = log_record.get("body", {})
    body = body_obj.get("stringValue") if isinstance(body_obj, dict) else None

    # For user_prompt events, hash the body for privacy
    if event_name == "user_prompt" and body:
        body = hash_prompt(body)
    elif not is_short(body):
        body = None

    return ParsedTelemetryEvent(
        timestamp=parse_otlp_timestamp(log_record.get("timeUnixNano")),
        event_type="log",
        name=event_name,
        value=all_attrs.get("duration_ms") or all_attrs.get("cost"),
        session_id=session_id or all_attrs.get("session.id") or all_attrs.get("session_id"),
        source=all_attrs.get("model"),
        tool_name=all_attrs.get("tool_name") or all_attrs.get("tool"),
        attributes=all_attrs,
        body=body,
    )


# Attributes the spans reference tags Content: prompts, replies, tool input and
# output, grader text. The table holds usage metrics, not conversations.
SPAN_CONTENT_ATTRIBUTES = frozenset(
    {
        "gen_ai.system_instructions",
        "gen_ai.input.messages",
        "gen_ai.output.messages",
        "gen_ai.request.stop_sequences",
        "gen_ai.tool.call.arguments",
        "anthropic.tool_result.content",
        "anthropic.session.outcome_evaluation.explanation",
    }
)
# Metadata values are short; a longer one is content under a name the list above
# doesn't know yet, so it is dropped whole rather than truncated.
MAX_SPAN_VALUE_CHARS = 1024
# Token counts are summed in SQL, which needs them as numbers it can cast.
TIME_ATTRIBUTES = frozenset({"gen_ai.response.time_to_first_chunk"})
MAX_COUNT = 10**15
SPAN_KINDS = {0: "unspecified", 1: "internal", 2: "server", 3: "client", 4: "producer", 5: "consumer"}
SPAN_STATUS_CODES = {0: "unset", 1: "ok", 2: "error"}
# Width of TelemetryEvent's string columns; a longer value fails the whole batch insert.
COLUMN_WIDTH = 100


# OTLP ids are 16- and 8-byte values, hex in JSON. A span with any other id can't be
# deduplicated or joined to its parent, and an overlong one fails the batch insert.
TRACE_ID = re.compile(r"[0-9a-fA-F]{32}")
SPAN_ID = re.compile(r"[0-9a-fA-F]{16}")


def otlp_id(value: Any, pattern: re.Pattern[str]) -> str | None:
    return value.lower() if isinstance(value, str) and pattern.fullmatch(value) else None


def clip(value: Any) -> str | None:
    return str(value)[:COLUMN_WIDTH] if value else None


def is_short(value: Any) -> bool:
    if isinstance(value, str):
        return len(value) <= MAX_SPAN_VALUE_CHARS
    if isinstance(value, list):
        return sum(len(str(v)) for v in value) <= MAX_SPAN_VALUE_CHARS
    return True


def as_number(value: Any, integer: bool) -> int | float | None:
    """A usage or timing attribute as a number, or None if it isn't a sane one."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or not 0 <= number < MAX_COUNT:
        return None
    return int(number) if integer else number


def span_attributes(raw: dict[str, Any]) -> dict[str, Any]:
    attrs = {}
    for key, value in raw.items():
        if key in SPAN_CONTENT_ATTRIBUTES or not is_short(value):
            continue
        if key.startswith(("gen_ai.usage.", "anthropic.usage.")) or key in TIME_ATTRIBUTES:
            value = as_number(value, integer=key not in TIME_ATTRIBUTES)
            if value is None:
                continue
        attrs[key] = value
    return attrs


def enum_name(value: Any, names: dict[int, str], prefix: str) -> str | None:
    """OTLP/JSON may send an enum as its number or its name, e.g. 2 or "SPAN_KIND_SERVER"."""
    if isinstance(value, str):
        name = value.removeprefix(prefix).lower()
        return name if name in names.values() else None
    return names.get(value)


def parse_span(span: dict, resource_attrs: dict, scope_name: str | None) -> ParsedTelemetryEvent | None:
    """A span event, or None when its ids are malformed."""
    trace_id, span_id = otlp_id(span.get("traceId"), TRACE_ID), otlp_id(span.get("spanId"), SPAN_ID)
    parent = span.get("parentSpanId") or None
    parent_id = parent and otlp_id(parent, SPAN_ID)
    if not trace_id or not span_id or (parent and not parent_id):
        return None
    attrs = span_attributes({**resource_attrs, **extract_otlp_attributes(span)})
    status = span.get("status") or {}
    start, end = span.get("startTimeUnixNano"), span.get("endTimeUnixNano")
    message = status.get("message")
    return ParsedTelemetryEvent(
        timestamp=parse_otlp_timestamp(start),
        event_type="span",
        name=clip(span.get("name")) or "unknown",
        value=(int(end) - int(start)) / 1_000_000 if start and end else None,
        session_id=clip(attrs.get("anthropic.session.id") or attrs.get("gen_ai.conversation.id")),
        source=clip(attrs.get("gen_ai.response.model") or attrs.get("gen_ai.request.model")),
        tool_name=clip(attrs.get("gen_ai.tool.name")),
        attributes={
            **attrs,
            "trace_id": trace_id,
            "span_id": span_id,
            "parent_span_id": parent_id,
            "kind": enum_name(span.get("kind", 0), SPAN_KINDS, "SPAN_KIND_"),
            "status_code": enum_name(status.get("code", 0), SPAN_STATUS_CODES, "STATUS_CODE_"),
            "status_message": message if is_short(message) else None,
            "scope": clip(scope_name),
        },
    )


def parse_resource_spans(resource_span: dict) -> Iterator[ParsedTelemetryEvent]:
    resource_attrs = extract_otlp_attributes(resource_span.get("resource", {}))
    for scope_span in resource_span.get("scopeSpans", []):
        scope_name = scope_span.get("scope", {}).get("name")
        for span in scope_span.get("spans", []):
            if event := parse_span(span, resource_attrs, scope_name):
                yield event


def parse_resource_metrics(resource_metric: dict) -> Iterator[ParsedTelemetryEvent]:
    """Parse metrics from a single resource block."""
    resource_attrs = extract_otlp_attributes(resource_metric.get("resource", {}))
    session_id = resource_attrs.get("session.id") or resource_attrs.get("session_id")

    for scope_metric in resource_metric.get("scopeMetrics", []):
        for metric in scope_metric.get("metrics", []):
            raw_name = metric.get("name", "unknown")
            name = normalize_metric_name(raw_name)

            # Sum metrics (counters)
            if "sum" in metric:
                for dp in metric["sum"].get("dataPoints", []):
                    yield parse_metric_datapoint(dp, name, resource_attrs, session_id)

            # Gauge metrics
            if "gauge" in metric:
                for dp in metric["gauge"].get("dataPoints", []):
                    yield parse_metric_datapoint(dp, name, resource_attrs, session_id)


def parse_resource_logs(resource_log: dict) -> Iterator[ParsedTelemetryEvent]:
    """Parse logs from a single resource block."""
    resource_attrs = extract_otlp_attributes(resource_log.get("resource", {}))
    session_id = resource_attrs.get("session.id") or resource_attrs.get("session_id")

    for scope_log in resource_log.get("scopeLogs", []):
        for log_record in scope_log.get("logRecords", []):
            yield parse_log_record(log_record, resource_attrs, session_id)


def parse_otlp_json(data: bytes | str) -> list[ParsedTelemetryEvent]:
    """
    Parse an OTLP JSON body. Raises ValueError if it isn't a JSON object.

    OTLP JSON structure for metrics:
    {
        "resourceMetrics": [{
            "resource": {"attributes": [...]},
            "scopeMetrics": [{
                "metrics": [{
                    "name": "token.usage",
                    "sum": {"dataPoints": [{"asInt": 1000, "attributes": [...]}]}
                }]
            }]
        }]
    }

    OTLP JSON structure for logs:
    {
        "resourceLogs": [{
            "resource": {"attributes": [...]},
            "scopeLogs": [{
                "logRecords": [{
                    "timeUnixNano": "...",
                    "body": {"stringValue": "..."},
                    "attributes": [...]
                }]
            }]
        }]
    }


    Spans arrive as resourceSpans → scopeSpans → spans, with hex ids.
    """
    payload = json.loads(data)
    if not isinstance(payload, dict):
        raise ValueError("OTLP JSON body must be an object")
    return parse_otlp_payload(payload)


def parse_otlp_payload(payload: dict) -> list[ParsedTelemetryEvent]:
    """Parse an OTLP export request in its JSON shape, up to MAX_EVENTS_PER_REQUEST events."""
    events = chain(
        chain.from_iterable(map(parse_resource_metrics, payload.get("resourceMetrics", []))),
        chain.from_iterable(map(parse_resource_logs, payload.get("resourceLogs", []))),
        chain.from_iterable(map(parse_resource_spans, payload.get("resourceSpans", []))),
    )
    return list(islice(events, MAX_EVENTS_PER_REQUEST))


# Claude Code events that nothing reads and that would otherwise fill telemetry_events.
UNREAD_EVENTS = frozenset(
    {"hook_execution_start", "hook_execution_complete", "hook_registered", "plugin_loaded", "hook_plugin_metrics"}
)


def write_events_to_db(
    events: list[ParsedTelemetryEvent], user_id: int, api_key_id: int | None = None
) -> int:
    """Write parsed events to the database.

    Args:
        events: List of parsed telemetry events
        user_id: ID of the user who reported these events
        api_key_id: ID of the API key that sent them, if any

    Returns:
        Number of events written. A span this user already stored (delivery is
        at-least-once) is skipped by the unique index on its trace and span ids.
    """
    # Audit records live in audit_events; one forged through OTLP would pass for real.
    events = [e for e in events if e.name not in AUDIT_ACTIONS and e.name not in UNREAD_EVENTS]
    if not events:
        return 0

    with make_session() as session:
        # The key may have been deleted since the request was authenticated;
        # a dangling id would fail the foreign key and lose the whole batch.
        if api_key_id is not None and session.get(APIKey, api_key_id) is None:
            api_key_id = None
        rows = [
            {
                "timestamp": event.timestamp,
                "user_id": user_id,
                "api_key_id": api_key_id,
                "event_type": event.event_type,
                "name": event.name,
                "value": event.value,
                "session_id": event.session_id,
                "source": event.source,
                "tool_name": event.tool_name,
                "attributes": event.attributes,
                "body": event.body,
            }
            for event in events
        ]
        stored = session.scalars(
            insert(TelemetryEvent).values(rows).on_conflict_do_nothing().returning(TelemetryEvent.id)
        ).all()
        session.commit()

    return len(stored)
