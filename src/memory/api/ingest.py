"""Generic content ingestion: the /ingest/upload endpoint (token-bound) plus
the shared helper that lands a staged upload and dispatches the right bucket task.

The helper ``land_and_dispatch`` is reused by the MCP add_content tool so both
paths share the same content-based routing from ``ingest_routing``.
"""

import hashlib
import logging
import pathlib
import time

import redis

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy.orm import Session as DBSession

from memory.api import ingest_tokens
from memory.api.request_body import Staged, stage_request_body
from memory.common import ingest_routing
from memory.common.db.connection import get_session
from memory.common.db.models import JobType
from memory.common.jobs import dispatch_job
from memory.common.redis_pool import get_redis

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ingest"])


class IngestResponse(BaseModel):
    status: str
    job_id: int | None = None
    task_id: str | None = None
    filename: str | None = None


def land_and_dispatch(
    db: DBSession,
    *,
    staged: Staged,
    intent: ingest_tokens.IngestTokenPayload,
) -> IngestResponse:
    """Route a finished upload to a bucket, move it to that bucket's storage dir,
    and dispatch its Celery task.

    Routing inspects the file (``ingest_routing.detect_bucket``) rather than
    trusting the declared type. Raises ValueError if it exceeds the chosen
    bucket's cap; removes the stored file if task dispatch fails.
    """
    spec = ingest_routing.detect_bucket(intent.type, staged.path)

    if staged.size > spec.max_bytes:
        raise ValueError(f"Content too large (max {spec.max_bytes} bytes)")

    safe_name = f"{staged.digest}_{intent.user_id}_{pathlib.Path(intent.filename).name}"
    file_path = staged.keep(spec.storage_dir, safe_name)

    task_kwargs = build_task_kwargs(spec, file_path, intent)
    try:
        result = dispatch_job(
            session=db,
            job_type=JobType.CONTENT_INGEST,
            task_name=spec.task_name,
            task_kwargs=task_kwargs,
            user_id=intent.user_id,
        )
    except Exception:
        file_path.unlink(missing_ok=True)
        raise

    return IngestResponse(
        status="queued" if result.is_new else result.job.status,
        job_id=result.job.id,
        task_id=result.job.celery_task_id,
        filename=safe_name,
    )


def build_task_kwargs(
    spec: ingest_routing.BucketSpec,
    file_path: pathlib.Path,
    intent: ingest_tokens.IngestTokenPayload,
) -> dict:
    """Build the task-specific kwargs for the chosen bucket. Every bucket
    carries the owner/project so ingested content is visible to its creator,
    not admin-only."""
    common = {
        "file_path": str(file_path),
        "tags": intent.tags,
        "creator_id": intent.user_id,
        "creator_scopes": intent.scopes,
        "project_id": intent.project_id,
    }
    if spec.name == "image":
        return common
    if spec.name == "book":
        return {
            **common,
            "title": str(intent.doc_metadata.get("title", "")),
            "author": str(intent.doc_metadata.get("author", "")),
        }
    return {
        **common,
        "mime_type": ingest_routing.normalize_mime(intent.type),
        "doc_metadata": intent.doc_metadata,
    }


def claim_upload_token(token: str, exp: int | None) -> bool:
    """Mark an upload token used, until it would expire anyway. False when it
    already was, so each upload link takes one upload."""
    ttl = max(1, (exp or 0) - int(time.time()) + 1)
    key = f"ingest-upload-used:{hashlib.sha256(token.encode()).hexdigest()}"
    return bool(get_redis().set(key, 1, nx=True, ex=ttl))


@router.api_route(
    "/ingest/upload", methods=["PUT", "POST"], response_model=IngestResponse
)
async def ingest_upload(
    request: Request,
    token: str,
    db: DBSession = Depends(get_session),
) -> IngestResponse:
    """Token-authenticated upload endpoint.

    The signed token in the ``?token=`` query string is the sole
    authorization (verified here, not by the session middleware — the path
    is whitelisted), so a non-browser client following the minted
    ``upload_url`` can upload with no session cookie. The token encodes the
    declared MIME, filename, tags, metadata, and the user who minted it.

    Each token takes one upload: it is claimed before the body is read, so
    a replayed link (from a log or a transcript) gets 409, and a failed upload
    needs a new link from add_content.

    The add_content tool documents the call as a PUT; POST is accepted too so
    either verb reaches the same handler. The raw request body is written to disk
    under a generous cap as it arrives (the bucket and its specific cap are
    resolved from the file in ``land_and_dispatch``), then dispatched as a Celery task.
    """
    try:
        intent = ingest_tokens.verify_token(token)
    except ingest_tokens.IngestTokenExpiredError:
        raise HTTPException(status_code=401, detail="Upload link expired")
    except ingest_tokens.IngestTokenError:
        raise HTTPException(status_code=403, detail="Invalid upload token")
    try:
        claimed = claim_upload_token(token, intent.exp)
    except redis.RedisError:
        logger.exception("Could not claim upload token")
        raise HTTPException(status_code=503, detail="Uploads are unavailable, try again shortly")
    if not claimed:
        raise HTTPException(status_code=409, detail="Upload link already used")

    with Staged(ingest_routing.max_ingest_bytes()) as staged:
        await stage_request_body(request, staged)
        try:
            return await run_in_threadpool(land_and_dispatch, db, staged=staged, intent=intent)
        except ValueError as e:
            raise HTTPException(status_code=413, detail=str(e))
