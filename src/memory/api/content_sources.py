"""API endpoints for listing content sources (books, forum posts, photos)."""

import logging
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, Query, UploadFile, File, Form, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session as DBSession

from memory.api.auth import assert_can_place, request_api_key, require_rest_access, require_scope
from memory.api.request_body import Staged, stage_upload
from memory.common.access_control import (
    apply_access_filter_to_query,
    build_access_filter,
    credential_scopes,
    get_user_project_roles,
    has_admin_scope,
    user_can_access,
    user_can_delete,
    user_can_edit,
)
from memory.common.db.connection import get_session
from memory.common.scopes import SCOPE_ADMIN
from memory.common.db.models import ForumComment, ForumPost, ForumSyncConfig, User, JobType
from memory.common.db.models.source_items import Photo
from memory.common.db.models.sources import LESSWRONG
from memory.common import paths, settings
from memory.common.celery_app import SYNC_BOOK, SYNC_LESSWRONG, SYNC_PHOTO, SYNC_REPORT
from memory.common.celery_app import app as celery_app
from memory.common.html_text import report_markup_error
from memory.common.jobs import dispatch_job
from memory.common.content_processing import clear_item_chunks
from memory.common.db.models.source_items import Report
from memory.common.rate_limit import check_rate_limit_spec

logger = logging.getLogger(__name__)

router = APIRouter(tags=["content-sources"])


# === Photos ===


class PhotoResponse(BaseModel):
    id: int
    filename: str
    file_path: str | None
    exif_taken_at: str | None
    camera: str | None
    tags: list[str]
    mime_type: str | None


@router.get("/photos")
def list_photos(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(require_rest_access),
    db: DBSession = Depends(get_session),
) -> list[PhotoResponse]:
    """The photos the user may see, newest taken first."""
    access_filter = build_access_filter(user, get_user_project_roles(db, user))
    accessible_photos = (
        apply_access_filter_to_query(db.query(Photo), access_filter, model=Photo)
        .order_by(Photo.exif_taken_at.desc().nulls_last(), Photo.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    return [
        PhotoResponse(
            id=photo.id,
            # filename field stores the relative path in SourceItem
            filename=Path(photo.filename).name if photo.filename else "unknown",
            file_path=photo.filename,  # The path relative to FILE_STORAGE_DIR
            exif_taken_at=photo.exif_taken_at.isoformat()
            if photo.exif_taken_at
            else None,
            camera=photo.camera,
            tags=photo.tags or [],
            mime_type=photo.mime_type,
        )
        for photo in accessible_photos
    ]


class DeleteResponse(BaseModel):
    status: str


@router.delete("/photos/{photo_id}")
def delete_photo(
    photo_id: int,
    user: User = Depends(require_rest_access),
    db: DBSession = Depends(get_session),
) -> DeleteResponse:
    """Delete a photo and its associated data."""
    photo = db.get(Photo, photo_id)
    if not photo:
        raise HTTPException(status_code=404, detail="Photo not found")

    # Check user has access to this photo
    project_roles = get_user_project_roles(db, user)
    if not user_can_access(user, photo, project_roles):
        raise HTTPException(status_code=404, detail="Photo not found")
    if not user_can_delete(user, photo):
        raise HTTPException(
            status_code=403,
            detail="Only the photo's creator or an admin can delete it",
        )

    try:
        clear_item_chunks(photo, db)
    except IOError:
        logger.exception(f"Error clearing chunks for photo {photo_id}")
        raise HTTPException(status_code=503, detail="vector store unavailable, try again")

    # Delete the physical file if it exists
    if photo.filename:
        file_path = settings.FILE_STORAGE_DIR / photo.filename
        if file_path.exists():
            try:
                file_path.unlink()
                logger.info(f"Deleted the file of photo {photo_id}")
            except OSError:
                logger.exception(f"Error deleting the file of photo {photo_id}")

    # Delete the photo record
    db.delete(photo)
    db.commit()

    return DeleteResponse(status="deleted")


# === Upload Endpoints ===


class UploadResponse(BaseModel):
    status: str
    message: str
    job_id: int | None = None
    filename: str | None = None


ALLOWED_EBOOK_EXTENSIONS = {".epub", ".pdf", ".mobi", ".azw", ".azw3"}
# Types common.images decodes. Leaving HEIC/HEIF out of the form's accept list
# makes iOS Safari convert them to JPEG on upload.
ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}


def upload_name(file: UploadFile, allowed_extensions: set[str]) -> str:
    """The upload's base filename, once it has one with an allowed extension."""
    if not file.filename:
        raise HTTPException(status_code=400, detail="No filename provided")
    if Path(file.filename).suffix.lower() not in allowed_extensions:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid file type. Allowed: {', '.join(allowed_extensions)}",
        )
    return Path(file.filename).name


async def save_upload(
    request: Request, file: UploadFile, user: User, allowed_extensions: set[str], max_bytes: int, storage_dir: Path
) -> tuple[Path, str]:
    """Store an upload as ``{sha256}_{user id}_{name}``; returns its path and filename."""
    name = upload_name(file, allowed_extensions)
    # The cap keeps one user from filling FILE_STORAGE_DIR (shared with the
    # Postgres/Qdrant volumes) with a multi-GB upload.
    with Staged(max_bytes) as staged:
        await stage_upload(file, staged, request)
        filename = f"{staged.digest}_{user.id}_{name}"
        path = await run_in_threadpool(staged.keep, storage_dir, filename)
    return path, filename


def comma_list(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def dispatch_upload(
    db: DBSession, user: User, path: Path, filename: str, task_name: str, task_kwargs: dict, message: str
) -> UploadResponse:
    """Queue the ingest job for a stored upload, removing the file if queueing fails."""
    try:
        result = dispatch_job(
            session=db,
            job_type=JobType.CONTENT_INGEST,
            task_name=task_name,
            task_kwargs={"file_path": str(path), **task_kwargs},
            user_id=user.id,
        )
    except Exception:
        path.unlink(missing_ok=True)
        logger.warning("Cleaned up orphaned file after dispatch failure")
        raise
    return UploadResponse(
        status="queued" if result.is_new else result.job.status,
        message=message,
        job_id=result.job.id,
        filename=filename,
    )


@router.post("/books/upload")
async def upload_book(
    request: Request,
    file: UploadFile = File(...),
    title: str = Form(default=""),
    author: str = Form(default=""),
    tags: str = Form(default=""),
    user: User = Depends(require_rest_access),
    db: DBSession = Depends(get_session),
) -> UploadResponse:
    """
    Upload an ebook file for processing.

    Returns a job_id that can be used to track processing status via GET /jobs/{job_id}
    """
    path, filename = await save_upload(
        request, file, user, ALLOWED_EBOOK_EXTENSIONS, settings.MAX_BOOK_UPLOAD_BYTES, settings.EBOOK_STORAGE_DIR
    )
    return dispatch_upload(
        db,
        user,
        path,
        filename,
        SYNC_BOOK,
        {
            "tags": comma_list(tags),
            "title": title,
            "author": author,
            "creator_id": user.id,
            "creator_scopes": credential_scopes(user, request_api_key(request, db)),
        },
        f"Book '{file.filename}' uploaded and queued for processing",
    )


@router.post("/photos/upload")
async def upload_photo(
    request: Request,
    file: UploadFile = File(...),
    tags: str = Form(default=""),
    user: User = Depends(require_rest_access),
    db: DBSession = Depends(get_session),
) -> UploadResponse:
    """
    Upload a photo for indexing.

    Returns a job_id that can be used to track processing status via GET /jobs/{job_id}
    """
    path, filename = await save_upload(
        request, file, user, ALLOWED_IMAGE_EXTENSIONS, settings.MAX_PHOTO_UPLOAD_BYTES, settings.PHOTO_STORAGE_DIR
    )
    return dispatch_upload(
        db,
        user,
        path,
        filename,
        SYNC_PHOTO,
        {
            "tags": comma_list(tags),
            "creator_id": user.id,
            "creator_scopes": credential_scopes(user, request_api_key(request, db)),
        },
        f"Photo '{file.filename}' uploaded and queued for processing",
    )


# === Reports ===

ALLOWED_REPORT_EXTENSIONS = {".pdf", ".html", ".htm"}


@router.post("/reports/upload")
async def upload_report(
    request: Request,
    file: UploadFile = File(...),
    title: str = Form(default=""),
    tags: str = Form(default=""),
    project_id: int | None = Form(default=None),
    allow_scripts: bool | None = Form(default=None),
    allowed_connect_urls: str = Form(default=""),
    user: User = Depends(require_rest_access),
    db: DBSession = Depends(get_session),
) -> UploadResponse:
    """Upload an HTML or PDF report for indexing. Re-uploading a report keeps
    the tags, allow_scripts and allowed_connect_urls the upload leaves out; a
    non-admin's upload always turns scripts and connect URLs off.

    Args:
        allowed_connect_urls: Comma-separated list of external URLs allowed for CSP connect-src
    """
    name = upload_name(file, ALLOWED_REPORT_EXTENSIONS)
    report_format = "pdf" if Path(name).suffix.lower() == ".pdf" else "html"

    # Stored XSS guard: allow_scripts makes serve_report run the uploaded
    # HTML's inline scripts (in an opaque-origin sandbox) under our domain,
    # which is enough to phish other viewers. The flag is intended for
    # admin-curated / system-generated reports only — admins can still set
    # it explicitly here, and background workers bypass this endpoint
    # entirely. (CWE-79 / OWASP A03:2021.)
    is_admin = has_admin_scope(user)
    if allow_scripts and not is_admin:
        raise HTTPException(
            status_code=403,
            detail="allow_scripts=true requires admin scope",
        )
    # Explicitly off rather than "unchanged": a non-admin overwriting a report
    # an admin enabled scripts on must not inherit that permission. The
    # connect URLs widen the CSP connect-src, so they go the same way.
    if not is_admin:
        allow_scripts, allowed_connect_urls = False, ""
    assert_can_place(db, user, project_id, Report.default_sensitivity)

    # Kept only once the overwrite checks pass, so a refused upload touches no stored report.
    with Staged(settings.MAX_REPORT_UPLOAD_BYTES) as staged:
        await stage_upload(file, staged, request)
        if report_format == "html" and (
            error := await run_in_threadpool(lambda: report_markup_error(staged.path.read_text(errors="replace")))
        ):
            raise HTTPException(status_code=413, detail=error)
        content_hash = staged.digest
        safe_filename = f"{content_hash}_{name}"
        file_path = settings.REPORT_STORAGE_DIR / safe_filename
        # Report.filename is FILE_STORAGE_DIR-relative (matches every other
        # SourceItem subtype).
        db_filename = paths.to_db_filename(file_path)
        # Build the prefix directly rather than feeding a synthetic
        # non-existent path through to_db_filename — clearer for the reader and
        # doesn't lean on Path.resolve() lex-normalization for non-existent
        # paths. content_hash is hex-only so safe to use in a LIKE prefix.
        db_filename_prefix = (
            paths.to_db_filename(settings.REPORT_STORAGE_DIR) + f"/{content_hash}_"
        )

        # An upload overwrites the report stored under the same filename; one
        # with the same content under another name is a duplicate the worker
        # skips. autoescape=True keeps `%`/`_` literal should the prefix ever
        # include user-supplied bytes (content_hash is hex-only today).
        target = db.query(Report).filter(Report.filename == db_filename).one_or_none()
        duplicate = target or (
            db.query(Report)
            .filter(Report.filename.startswith(db_filename_prefix, autoescape=True))
            .first()
        )
        if duplicate:
            project_roles = get_user_project_roles(db, user) if not is_admin else {}
            if not user_can_access(user, duplicate, project_roles):
                raise HTTPException(status_code=403, detail="Cannot overwrite this report")
        if target and not user_can_edit(user, target):
            raise HTTPException(
                status_code=403,
                detail="Only the report's creator or an admin can overwrite it",
            )

        await run_in_threadpool(staged.keep, settings.REPORT_STORAGE_DIR, safe_filename)
    logger.info("Saved a report")

    url_list = comma_list(allowed_connect_urls) if allowed_connect_urls or not is_admin else None
    return dispatch_upload(
        db,
        user,
        file_path,
        safe_filename,
        SYNC_REPORT,
        {
            # None, unlike [], keeps a re-uploaded report's tags.
            "tags": comma_list(tags) or None,
            "title": title or None,
            "report_format": report_format,
            "project_id": project_id,
            "creator_id": user.id,
            "existing_report_id": target.id if target else None,
            "allow_scripts": allow_scripts,
            "allowed_connect_urls": url_list,
        },
        f"Report '{file.filename}' uploaded and queued for processing",
    )


# === Forum Sync ===


# Server-side ceiling on the per-request fan-out for /forums/sync. Independent
# of the BaseModel default so a malicious caller can't request a higher value.
# Picked so a single sync still does meaningful work without burning the whole
# embedding budget on one call.
FORUM_SYNC_MAX_ITEMS_CAP = 200

# Per-user rate limit. The endpoint enqueues a Celery task that fans out to
# LessWrong's API, embeds via OpenAI/Voyage (real money cost), and writes to
# Postgres + Qdrant — far more expensive than a typical request, so the
# bucket is much tighter than the API_RATE_LIMIT_DEFAULT 100/minute.
FORUM_SYNC_RATE_LIMIT = "1/minute"


class ForumSyncRequest(BaseModel):
    since: str | None = None
    min_karma: int = 10
    limit: int = Field(default=50, ge=1, le=200)
    max_items: int = Field(default=1000, ge=1)
    af: bool = False
    tags: list[str] = []


class ForumSyncResponse(BaseModel):
    status: str
    message: str
    task_id: str


@router.post("/forums/sync", dependencies=[require_scope(SCOPE_ADMIN)])
def trigger_forum_sync(
    request: ForumSyncRequest,
    user: User = Depends(require_rest_access),
) -> ForumSyncResponse:
    """Trigger a LessWrong forum sync with the given parameters.

    Restricted to admin scope and rate-limited per user: the task fans out to
    a third-party API and runs paid embeddings.
    """
    # Keyed on the user alone: adding the IP would let one user rotate IPs/XFF for fresh buckets.
    bucket_key = f"forum_sync:user:{user.id}"
    if not check_rate_limit_spec(bucket_key, FORUM_SYNC_RATE_LIMIT):
        raise HTTPException(
            status_code=429,
            detail="Forum sync rate limit exceeded. Please wait a minute and try again.",
        )

    # Cap max_items server-side regardless of caller value. Independent of
    # the Pydantic default so a value above the cap is silently clamped
    # rather than rejected — keeps the legitimate behaviour at the cap and
    # prevents over-budget runs.
    capped_max_items = min(request.max_items, FORUM_SYNC_MAX_ITEMS_CAP)

    task = celery_app.send_task(
        SYNC_LESSWRONG,
        kwargs={
            "since": request.since,
            "min_karma": request.min_karma,
            "limit": request.limit,
            "max_items": capped_max_items,
            "af": request.af,
            "tags": request.tags,
        },
    )

    return ForumSyncResponse(
        status="queued",
        message="LessWrong sync started",
        task_id=task.id,
    )


class ForumSettings(BaseModel):
    active: bool
    check_interval: int = Field(ge=60, description="Minutes between syncs")
    days_back: int = Field(ge=1, le=365)
    max_items: int = Field(ge=1, le=10_000)
    ingest_delay: int = Field(ge=0, description="Minutes after posting before a post is listed")
    min_karma: int
    af: bool
    comments_enabled: bool
    min_comment_karma: int
    comment_recheck_divisor: int = Field(ge=1)
    comment_recheck_max_days: int = Field(ge=1, le=3650)
    comment_max_age_days: int = Field(ge=0, le=36500)
    max_comment_fetches: int = Field(ge=0, le=5_000)


class NewestForumPost(BaseModel):
    title: str | None
    url: str | None
    published_at: datetime | None


class ForumSummary(BaseModel):
    posts: int
    comments: int
    newest_post: NewestForumPost | None
    last_sync_at: datetime | None
    last_sync_result: dict | None
    sync_error: str | None
    settings: ForumSettings


def forum_settings(config: ForumSyncConfig) -> ForumSettings:
    return ForumSettings(**{field: getattr(config, field) for field in ForumSettings.model_fields})


@router.get("/forums/summary")
def forum_summary(
    user: User = Depends(require_rest_access),
    db: DBSession = Depends(get_session),
) -> ForumSummary:
    """What has been synced from the forum that the caller can see, and how syncing is set up."""
    access = build_access_filter(user, get_user_project_roles(db, user))

    def visible(query, model):
        return apply_access_filter_to_query(query.select_from(model), access)

    newest = (
        visible(db.query(ForumPost.title, ForumPost.url, ForumPost.published_at), ForumPost)
        .filter(ForumPost.published_at.isnot(None))
        .order_by(ForumPost.published_at.desc())
        .first()
    )
    config = ForumSyncConfig.load(db, LESSWRONG)
    db.commit()
    return ForumSummary(
        posts=visible(db.query(func.count(ForumPost.id)), ForumPost).scalar() or 0,
        comments=visible(db.query(func.count(ForumComment.id)), ForumComment).scalar() or 0,
        newest_post=newest and NewestForumPost(**newest._asdict()),
        last_sync_at=config.last_sync_at,
        last_sync_result=config.last_sync_result,
        # Only admins can act on a failing sync, as on the Sources tab badges.
        sync_error=config.sync_error if has_admin_scope(user) else None,
        settings=forum_settings(config),
    )


@router.put("/forums/settings", dependencies=[require_scope(SCOPE_ADMIN)])
def update_forum_settings(
    settings_update: ForumSettings,
    user: User = Depends(require_rest_access),
    db: DBSession = Depends(get_session),
) -> ForumSettings:
    """Set how often and how much the scheduled forum sync fetches."""
    config = ForumSyncConfig.load(db, LESSWRONG)
    for field, value in settings_update.model_dump().items():
        setattr(config, field, value)
    db.commit()
    return forum_settings(config)
