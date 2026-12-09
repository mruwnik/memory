"""Photo processing tasks."""

import hashlib
import logging
from pathlib import Path
from datetime import datetime
from typing import TypedDict

from PIL.ExifTags import TAGS

from memory.common import paths, settings
from memory.common.images import open_image
from memory.common.celery_app import SYNC_PHOTO, REPROCESS_PHOTO, app
from memory.common.db.connection import DBSession, make_session
from memory.common.dates import as_utc
from memory.common.db.models import Photo, User
from memory.common import jobs as job_utils
from memory.common.content_processing import (
    find_readable_upload,
    clear_item_chunks,
    process_content_item,
    safe_task_execution,
)

logger = logging.getLogger(__name__)


class PhotoProcessingResult(TypedDict, total=False):
    """Result of photo processing operations."""

    status: str
    photo_id: int
    error: str


def extract_exif_data(image_path: Path) -> dict:
    """Extract EXIF metadata from an image file."""
    exif_data = {}
    try:
        with open_image(image_path) as img:
            # _getexif is a private method not in type stubs
            exif = getattr(img, "_getexif", lambda: None)()
            if exif:
                for tag_id, value in exif.items():
                    tag = TAGS.get(tag_id, tag_id)
                    exif_data[tag] = value
    except Exception as e:
        logger.warning(f"Failed to extract EXIF from a photo: {type(e).__name__}")
    return exif_data


EXIF_TIMES = {
    "DateTimeOriginal": "OffsetTimeOriginal",
    "DateTime": "OffsetTime",
    "DateTimeDigitized": "OffsetTimeDigitized",
}


def parse_exif_datetime(exif_data: dict, zone: str) -> datetime | None:
    """When the photo was taken, in UTC.

    EXIF times are the camera's wall clock. The matching offset tag says where
    that was; without one the wall clock is read in the owner's ``zone``.
    """
    for field, offset_field in EXIF_TIMES.items():
        try:
            taken = datetime.strptime(exif_data[field], "%Y:%m:%d %H:%M:%S")
        except (KeyError, ValueError, TypeError):
            continue
        try:
            offset = datetime.strptime(str(exif_data.get(offset_field)).strip(), "%z").tzinfo
        except ValueError:
            offset = None
        return as_utc(taken.replace(tzinfo=offset), zone)
    return None


def get_camera_info(exif_data: dict) -> str | None:
    """Extract camera make/model from EXIF."""
    make = exif_data.get("Make", "")
    model = exif_data.get("Model", "")
    if make and model:
        # Avoid duplication like "Canon Canon EOS 5D"
        if model.startswith(make):
            return model
        return f"{make} {model}"
    return model or make or None


def get_gps_coordinates(exif_data: dict) -> tuple[float | None, float | None]:
    """Extract GPS coordinates from EXIF."""
    gps_info = exif_data.get("GPSInfo", {})
    if not gps_info:
        return None, None

    def convert_to_degrees(value):
        """Convert GPS coordinates to degrees."""
        try:
            d, m, s = value
            return float(d) + float(m) / 60 + float(s) / 3600
        except (TypeError, ValueError):
            return None

    lat = convert_to_degrees(gps_info.get(2))  # GPSLatitude
    lon = convert_to_degrees(gps_info.get(4))  # GPSLongitude

    if lat and gps_info.get(1) == "S":  # GPSLatitudeRef
        lat = -lat
    if lon and gps_info.get(3) == "W":  # GPSLongitudeRef
        lon = -lon

    return lat, lon


def prepare_photo_for_reingest(session: DBSession, item_id: int) -> Photo | None:
    """
    Fetch an existing photo and clear its chunks for reprocessing.

    Returns the photo if found, None otherwise.
    """
    photo = session.get(Photo, item_id)
    if not photo:
        return None

    clear_item_chunks(photo, session)
    session.flush()
    logger.info(f"Prepared photo {item_id} for reingest: cleared chunks")
    return photo


def execute_photo_processing(
    session: DBSession,
    photo: Photo,
    job_id: int | None = None,
) -> PhotoProcessingResult:
    """
    Run the full processing pipeline on a photo.

    This is the shared processing step for both ingest and reingest:
    1. Generate embeddings
    2. Push to Qdrant

    Args:
        session: Database session
        photo: Photo record (new or existing with chunks cleared)
        job_id: Optional job ID for status tracking

    Returns:
        Dict with processing results
    """
    # Capture ID before try block to avoid DetachedInstanceError after rollback
    photo_id = photo.id

    try:
        result = process_content_item(photo, session)

        if job_id and result.get("status") == "failed":
            job_utils.fail_job(session, job_id, "The photo could not be read or embedded")
        elif job_id:
            job_utils.complete_job(session, job_id, result_id=photo.id, result_type="Photo")

        session.commit()
        logger.info(f"Successfully processed photo {photo.id}")

        return PhotoProcessingResult(
            status=str(result.get("status", "")),
            photo_id=photo_id,
            error="",
        )

    except Exception as e:
        logger.exception(f"Failed to process photo {photo_id}")
        # Rollback partial work to avoid persisting incomplete state
        session.rollback()
        # Now mark the job as failed in a clean transaction
        if job_id:
            job_utils.fail_job(session, job_id, str(e))
            session.commit()
        return PhotoProcessingResult(status="error", error=str(e), photo_id=photo_id)


def validate_and_parse_photo(file_path: str) -> tuple[Path, bytes, dict, bytes]:
    """
    Validate file exists and extract photo data.

    Returns:
        Tuple of (resolved path, file content, exif_data dict, sha256 digest).

    The sha256 is computed once here so that ``sync_photo`` can both
    dedupe-check by hash AND pass the value through to
    ``create_photo_from_file`` without re-hashing the photo bytes
    (which can be many megabytes on the ingestion hot path).
    """
    path = Path(file_path)

    # Resolve relative paths
    if not path.is_absolute():
        path = settings.PHOTO_STORAGE_DIR / path

    if not path.exists():
        raise FileNotFoundError(f"Photo file not found: {path}")

    content = path.read_bytes()
    exif_data = extract_exif_data(path)
    sha256 = hashlib.sha256(content).digest()

    return path, content, exif_data, sha256


def create_photo_from_file(
    path: Path,
    content: bytes,
    exif_data: dict,
    tags: list[str],
    sha256: bytes,
    creator_id: int | None = None,
    project_id: int | None = None,
    zone: str = "UTC",
) -> Photo:
    """Create a Photo model from file data.

    ``sha256`` is required (rather than computed here) so callers can
    avoid hashing the photo bytes twice. Pass the value returned from
    ``validate_and_parse_photo``.
    """
    taken_at = parse_exif_datetime(exif_data, zone)
    camera = get_camera_info(exif_data)
    lat, lon = get_gps_coordinates(exif_data)

    # Determine mime type
    suffix = path.suffix.lower()
    mime_types = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".gif": "image/gif",
        ".webp": "image/webp",
    }
    mime_type = mime_types.get(suffix, "image/jpeg")

    # Compute relative path for storage. Photo.filename must be
    # FILE_STORAGE_DIR-relative to match the unified SourceItem convention —
    # otherwise core_fetch_file / serve_file can never look the row up.
    # Refuse to ingest photos from outside FILE_STORAGE_DIR rather than
    # silently producing a non-conformant filename.
    relative_path = paths.to_db_filename(path)

    return Photo(
        filename=relative_path,
        mime_type=mime_type,
        modality="photo",
        size=len(content),
        sha256=sha256,
        tags=tags,
        embed_status="RAW",
        exif_taken_at=taken_at,
        exif_lat=lat,
        exif_lon=lon,
        camera=camera,
        creator_id=creator_id,
        project_id=project_id,
    )


@app.task(name=SYNC_PHOTO)
@safe_task_execution
def sync_photo(
    file_path: str,
    tags: list[str] | None = None,
    creator_id: int | None = None,
    project_id: int | None = None,
    job_id: int | None = None,
    creator_scopes: list[str] | None = None,
) -> PhotoProcessingResult:
    """
    Process a new photo file and add it to the knowledge base.

    Args:
        file_path: Path to the photo file (absolute or relative to PHOTO_STORAGE_DIR)
        tags: Optional list of tags to apply
        creator_id: Optional owner; sets content visibility for the uploader
        creator_scopes: Scopes of the credential that uploaded, for deduping
        project_id: Optional project to scope visibility
        job_id: Optional job ID for status tracking

    Returns:
        PhotoProcessingResult with status and photo_id
    """
    logger.info(f"Processing new photo (job_id={job_id})")

    tags = tags or []
    with job_utils.fail_job_on_error(job_id):
        path, content, exif_data, sha256 = validate_and_parse_photo(file_path)

        with make_session() as session:
            if job_id:
                job_utils.start_job(session, job_id)
                session.commit()

            existing, sha256 = find_readable_upload(session, Photo, sha256, creator_id, creator_scopes)
            if existing:
                logger.info(f"Photo already exists: {existing.id}")
                if job_id:
                    job_utils.complete_job(
                        session, job_id, result_id=existing.id, result_type="Photo"
                    )
                    session.commit()
                return {"status": "already_exists", "photo_id": existing.id}

            # Create new photo record (reuse the hash already computed in
            # validate_and_parse_photo to avoid hashing photo bytes twice).
            owner = session.get(User, creator_id) if creator_id else None
            photo = create_photo_from_file(
                path, content, exif_data, tags, sha256,
                creator_id=creator_id, project_id=project_id,
                zone=owner.timezone if owner else "UTC",
            )
            session.add(photo)
            session.flush()

            return execute_photo_processing(session, photo, job_id=job_id)


@app.task(name=REPROCESS_PHOTO)
@safe_task_execution
def reprocess_photo(
    item_id: int,
    job_id: int | None = None,
) -> PhotoProcessingResult:
    """
    Reprocess an existing photo.

    Fetches the photo, clears existing chunks, and re-runs the processing pipeline.

    Args:
        item_id: ID of the photo to reprocess
        job_id: Optional job ID for status tracking

    Returns:
        PhotoProcessingResult with status and photo_id or error
    """
    logger.info(f"Reprocessing photo {item_id} (job_id={job_id})")

    with make_session() as session:
        if job_id:
            job_utils.start_job(session, job_id)
            session.commit()

        photo = prepare_photo_for_reingest(session, item_id)
        if not photo:
            error = f"Photo {item_id} not found"
            if job_id:
                job_utils.fail_job(session, job_id, error)
                session.commit()
            return {"status": "error", "error": error}

        return execute_photo_processing(session, photo, job_id=job_id)
