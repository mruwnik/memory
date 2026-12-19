"""OpenTelemetry ingest. Clients point OTEL_EXPORTER_OTLP_ENDPOINT here; the data is read through /usage."""

import base64
import zlib

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from google.protobuf.json_format import MessageToDict
from google.protobuf.message import DecodeError, Message
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from pydantic import BaseModel
from sqlalchemy.orm import Session as DBSession

from memory.api.auth import require_rest_access, request_api_key
from memory.common import settings
from memory.common.db.connection import get_session
from memory.common.db.models import User
from memory.common.telemetry import (
    ParsedTelemetryEvent,
    parse_otlp_json,
    parse_otlp_payload,
    write_events_to_db,
)

router = APIRouter(prefix="/telemetry", tags=["telemetry"])

# Protobuf isn't self-describing, so the route names the message: the three
# export requests share a layout and the wrong one would decode as garbage.
PROTOBUF_REQUESTS: dict[str, type[Message]] = {
    "traces": ExportTraceServiceRequest,
    "metrics": ExportMetricsServiceRequest,
    "logs": ExportLogsServiceRequest,
}
PROTOBUF_TYPES = {"application/x-protobuf", "application/protobuf"}
JSON_TYPES = {"", "application/json"}

# Maximum events extracted from a single OTLP payload. Even within the
# byte cap an OTLP "metrics" payload can fan out to thousands of
# datapoints; bound the in-memory list before it's handed off to a
# background task so a burst of valid-but-fat payloads can't pile up
# write_events_to_db invocations on the asyncio loop.
_MAX_TELEMETRY_EVENTS_PER_REQUEST = 10000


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
    if len(data) > max_bytes:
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


def parse_body(body: bytes, content_type: str, signal: str) -> list[ParsedTelemetryEvent]:
    media_type = content_type.split(";")[0].strip().lower()
    if media_type in JSON_TYPES:
        try:
            return parse_otlp_json(body)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid OTLP JSON body")
    if media_type not in PROTOBUF_TYPES:
        raise HTTPException(status_code=415, detail=f"Unsupported Content-Type: {media_type}")
    request_type = PROTOBUF_REQUESTS.get(signal)
    if request_type is None:
        raise HTTPException(
            status_code=415, detail="Post OTLP protobuf to /telemetry/v1/traces, /v1/metrics or /v1/logs"
        )
    try:
        message = request_type.FromString(body)
    except DecodeError:
        raise HTTPException(status_code=400, detail="Invalid OTLP protobuf body")
    return parse_otlp_payload(hex_span_ids(MessageToDict(message, use_integers_for_enums=True)))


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
    A Claude Console telemetry destination takes the same base URL and header.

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

    body = decompress(body, request.headers.get("content-encoding", "").strip().lower(), max_bytes)
    signal = request.url.path.rsplit("/", 1)[-1]
    events = parse_body(body, request.headers.get("content-type", ""), signal)

    if not events:
        return IngestResponse(status="accepted", events_received=0, events_stored=0)

    # Cap event count per request — a small payload of nested OTLP can
    # still expand to a large datapoint list. Truncate rather than fail
    # so a chatty collector doesn't lose the whole batch.
    if len(events) > _MAX_TELEMETRY_EVENTS_PER_REQUEST:
        events = events[:_MAX_TELEMETRY_EVENTS_PER_REQUEST]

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
