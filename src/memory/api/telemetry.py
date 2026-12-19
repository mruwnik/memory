"""OpenTelemetry ingest. Clients point OTEL_EXPORTER_OTLP_ENDPOINT here; the data is read through /usage."""

import base64
import zlib

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from google.protobuf.json_format import MessageToDict
from google.protobuf.message import DecodeError, Message
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.logs.v1.logs_pb2 import LogRecord
from opentelemetry.proto.metrics.v1.metrics_pb2 import Metric
from opentelemetry.proto.trace.v1.trace_pb2 import Span
from pydantic import BaseModel
from sqlalchemy.orm import Session as DBSession
from starlette.concurrency import run_in_threadpool

from memory.api.auth import require_rest_access, request_api_key
from memory.common import settings
from memory.common.db.connection import get_session
from memory.common.db.models import User
from memory.common.telemetry import (
    MAX_ATTRIBUTES,
    MAX_EVENTS_PER_REQUEST,
    ParsedTelemetryEvent,
    parse_otlp_json,
    parse_otlp_payload,
    write_events_to_db,
)

router = APIRouter(prefix="/telemetry", tags=["telemetry"])

# Protobuf isn't self-describing, so the route names the message: the three
# export requests share a layout and the wrong one would decode as garbage.
# Each comes with its resource, scope and record fields.
PROTOBUF_REQUESTS: dict[str, tuple[type[Message], str, str, str]] = {
    "traces": (ExportTraceServiceRequest, "resource_spans", "scope_spans", "spans"),
    "metrics": (ExportMetricsServiceRequest, "resource_metrics", "scope_metrics", "metrics"),
    "logs": (ExportLogsServiceRequest, "resource_logs", "scope_logs", "log_records"),
}
PROTOBUF_TYPES = {"application/x-protobuf", "application/protobuf"}
JSON_TYPES = {"", "application/json"}


class IngestResponse(BaseModel):
    """Response from the ingest endpoint."""

    status: str
    events_received: int
    events_stored: int


def too_large(max_bytes: int) -> HTTPException:
    return HTTPException(
        status_code=413,
        detail=(
            f"Telemetry payload exceeds {max_bytes} bytes; "
            "split into smaller batches or raise MAX_TELEMETRY_PAYLOAD_BYTES."
        ),
    )


def decompress(body: bytes, encoding: str, max_bytes: int) -> bytes:
    """Undo Content-Encoding, holding the decompressed size to the same cap as the wire size."""
    if encoding in ("", "identity"):
        return body
    if encoding != "gzip":
        raise HTTPException(status_code=415, detail=f"Unsupported Content-Encoding: {encoding}")
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        data = decompressor.decompress(body, max_bytes + 1)
    except zlib.error:
        raise HTTPException(status_code=400, detail="Invalid gzip body")
    # Input left over means the cap stopped decompression, not a short body. A 400
    # would also make a Claude Console destination stop compressing for a day.
    if len(data) > max_bytes or decompressor.unconsumed_tail:
        raise too_large(max_bytes)
    if not decompressor.eof:
        raise HTTPException(status_code=400, detail="Truncated gzip body")
    return data


def hex_span_ids(payload: dict) -> dict:
    """Protobuf → dict renders bytes as base64; OTLP JSON, and what we store, uses hex."""
    for resource in payload.get("resourceSpans", []):
        for scope in resource.get("scopeSpans", []):
            for span in scope.get("spans", []):
                for key in ("traceId", "spanId", "parentSpanId"):
                    if key in span:
                        span[key] = base64.b64decode(span[key]).hex()
    return payload


def prune_span(span: Span, budget: int) -> int:
    span.ClearField("events")
    span.ClearField("links")
    del span.attributes[MAX_ATTRIBUTES:]
    return 1


def prune_metric(metric: Metric, budget: int) -> int:
    kind = metric.WhichOneof("data")
    if kind not in ("sum", "gauge"):
        if kind:
            metric.ClearField(kind)
        return 1
    points = getattr(metric, kind).data_points
    del points[budget:]
    for point in points:
        point.ClearField("exemplars")
        del point.attributes[MAX_ATTRIBUTES:]
    return max(len(points), 1)


def prune_log(record: LogRecord, budget: int) -> int:
    if record.body.WhichOneof("value") != "string_value":
        record.ClearField("body")
    del record.attributes[MAX_ATTRIBUTES:]
    return 1


PRUNERS = {"spans": prune_span, "metrics": prune_metric, "log_records": prune_log}


def prune(message: Message, resources_field: str, scopes_field: str, records_field: str) -> Message:
    """Drop what the parse would skip, before MessageToDict expands all of it into dicts.

    Each record costs at least one unit of the event budget, so a flood of empty
    records is cut off too.
    """
    prune_record = PRUNERS[records_field]
    budget = MAX_EVENTS_PER_REQUEST
    for resource in getattr(message, resources_field):
        del resource.resource.attributes[MAX_ATTRIBUTES:]
        for scope in getattr(resource, scopes_field):
            scope.scope.ClearField("attributes")
            records = getattr(scope, records_field)
            kept = 0
            for record in records:
                if budget <= 0:
                    break
                budget -= prune_record(record, budget)
                kept += 1
            del records[kept:]
    return message


def parse_body(body: bytes, content_type: str, signal: str) -> list[ParsedTelemetryEvent]:
    media_type = content_type.split(";")[0].strip().lower()
    if media_type in JSON_TYPES:
        try:
            return parse_otlp_json(body)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid OTLP JSON body")
    if media_type not in PROTOBUF_TYPES:
        raise HTTPException(status_code=415, detail=f"Unsupported Content-Type: {media_type}")
    if signal not in PROTOBUF_REQUESTS:
        raise HTTPException(
            status_code=415, detail="Post OTLP protobuf to /telemetry/v1/traces, /v1/metrics or /v1/logs"
        )
    request_type, *fields = PROTOBUF_REQUESTS[signal]
    try:
        message = request_type.FromString(body)
    except DecodeError:
        raise HTTPException(status_code=400, detail="Invalid OTLP protobuf body")
    message = prune(message, *fields)
    return parse_otlp_payload(hex_span_ids(MessageToDict(message, use_integers_for_enums=True)))


def decode(body: bytes, encoding: str, content_type: str, signal: str, max_bytes: int) -> list[ParsedTelemetryEvent]:
    return parse_body(decompress(body, encoding, max_bytes), content_type, signal)


@router.post("/ingest", response_model=IngestResponse)
@router.post("/v1/metrics", response_model=IngestResponse)
@router.post("/v1/logs", response_model=IngestResponse)
@router.post("/v1/traces", response_model=IngestResponse)
async def ingest_telemetry(
    request: Request,
    background_tasks: BackgroundTasks,
    user: User = Depends(require_rest_access),
    db: DBSession = Depends(get_session),
) -> IngestResponse:
    """
    Accept OpenTelemetry data.

    Supports OTLP/HTTP with JSON or protobuf bodies (protobuf only on the
    /v1/* signal routes), optionally gzip-encoded. Configure your telemetry
    source with:
    ```
    export OTEL_EXPORTER_OTLP_ENDPOINT=https://your-server/telemetry
    export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer <your-token>"
    ```
    A Claude Console telemetry destination takes the same base URL and header;
    set it to "Metadata only", since full-content batches can pass the size cap.

    Authentication: Requires Bearer token (same auth as other endpoints).

    Bounded by ``settings.MAX_TELEMETRY_PAYLOAD_BYTES`` (default 5 MiB),
    before and after decompression, so a misbehaving collector — or an
    authenticated attacker — can't OOM the API process while the body is
    buffered and parsed before any rate limit fires.
    """
    max_bytes = settings.MAX_TELEMETRY_PAYLOAD_BYTES
    # Trust the declared Content-Length when present; bail before reading.
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            declared_int = int(declared)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Content-Length")
        if declared_int > max_bytes:
            raise too_large(max_bytes)

    # Even with a small/missing Content-Length, defend against chunked or
    # lying clients by reading in chunks and bailing if the cumulative
    # size crosses the cap.
    chunks: list[bytes] = []
    received = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        received += len(chunk)
        if received > max_bytes:
            raise too_large(max_bytes)
        chunks.append(chunk)
    body = b"".join(chunks)

    if not body:
        return IngestResponse(status="accepted", events_received=0, events_stored=0)

    # Decoding a few MiB of protobuf takes long enough to stall every other request on the loop.
    events = await run_in_threadpool(
        decode,
        body,
        request.headers.get("content-encoding", "").strip().lower(),
        request.headers.get("content-type", ""),
        request.url.path.rsplit("/", 1)[-1],
        max_bytes,
    )

    if not events:
        return IngestResponse(status="accepted", events_received=0, events_stored=0)

    # Process in background to avoid blocking the response
    api_key = request_api_key(request, db)
    background_tasks.add_task(
        write_events_to_db, events, user.id, api_key.id if api_key else None
    )

    return IngestResponse(
        status="accepted",
        events_received=len(events),
        events_stored=len(events),  # Optimistic - actual count may differ
    )
