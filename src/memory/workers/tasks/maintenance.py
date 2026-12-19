import itertools
import logging
import pathlib
import re
import stat
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from typing import Sequence, Any, cast

from celery.backends.database.models import Task as CeleryTaskMeta
from qdrant_client.http.exceptions import ApiException, UnexpectedResponse
from sqlalchemy import CursorResult, and_, delete, func, inspect as sa_inspect, or_, update
from sqlalchemy import BigInteger, Integer, exists, literal, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session as DBSession, aliased, defer, selectinload, with_polymorphic

from memory.common import (
    collections,
    embedding,
    extract,
    qdrant,
    settings,
    summarizer,
    summary_batch,
)
from memory.agents import clock, run_notify, subscriptions
from memory.agents.cancel import cancel_tree
from memory.common.db.models.agents import EXECUTOR_SERVER, MAX_RETENTION_DAYS, RunStatus
from memory.common.db.models.events import ITEM, REMOVED
from memory.common.db.models.beeper import BeeperChat
from memory.common.db.models.discord import DiscordChannel
from memory.common.db.models.slack import SlackChannel
from memory.common.telemetry import UNREAD_EVENTS
from memory.common.celery_app import (
    app,
    BACKFILL_SEARCH_VECTORS,
    CLEAN_ALL_COLLECTIONS,
    CLEAN_CHUNK_IMAGES,
    CLEAN_COLLECTION,
    CLEAN_MAIL_HEADERS,
    REPARSE_MAIL_BODIES,
    LINK_MAIL_SENDERS,
    CLEANUP_EXPIRED_SESSIONS,
    LINK_USER_PEOPLE,
    DELETE_ORPHANED_SOURCE_ITEMS,
    PURGE_AGENT_RUNS,
    RUN_AGENT,
    ROUTE_EVENTS,
    RUN_CLOCK,
    NOTIFY_FINISHED_RUNS,
    SWEEP_AGENT_RUNS,
    SWEEP_DELIVERIES,
    CLEANUP_OLD_CLAUDE_SESSIONS,
    CLEANUP_OLD_TASK_RESULTS,
    CLEAN_INCOMING_UPLOADS,
    CLEANUP_OLD_PENDING_JOBS,
    PURGE_OLD_USAGE,
    REINGEST_MISSING_CHUNKS,
    REINGEST_CHUNK,
    REINGEST_ITEM,
    REINGEST_EMPTY_SOURCE_ITEMS,
    REINGEST_ALL_EMPTY_SOURCE_ITEMS,
    PROCESS_RAW_ITEMS,
    UPDATE_METADATA_FOR_SOURCE_ITEMS,
    UPDATE_METADATA_FOR_ITEM,
    UPDATE_SOURCE_ACCESS_CONTROL,
    RECONCILE_ACCESS_CONTROL,
    SUBMIT_SUMMARY_BATCH,
    COLLECT_SUMMARY_BATCHES,
)
from memory.common.db.connection import make_session
from memory.common.db.orphans import orphaned_source_ids
from memory.common.identity import link_all_users
from memory.common.session_transcripts import delete_transcript_files
from memory.common.db.models import (
    ACCESS_CONTROLLED_SOURCE_MODELS,
    AgentDefinition,
    AgentRun,
    AuditEvent,
    Chunk,
    CodingProject,
    Event,
    JobStatus,
    LLMSpend,
    OAuthClientInformation,
    OAuthRefreshToken,
    OAuthState,
    PendingJob,
    Session,
    SourceItem,
    TelemetryEvent,
    UserSession,
)
from memory.common.db.models.source_item import EMBED_RETRY_BASE, MAX_EMBED_ATTEMPTS
from memory.common.db.models.source_items import (
    BeeperMessage,
    BlogPost,
    CalendarEvent,
    DiscordMessage,
    EmailAttachment,
    ForumComment,
    GoogleDoc,
    MailMessage,
    Meeting,
    SessionSegment,
    SlackMessage,
    Task,
)
from memory.common.content_processing import (
    chunk_ids_by_collection,
    clear_item_chunks,
    delete_vectors,
    process_content_item,
)
from memory.common.jobs import LOST_JOB_ERROR, tracked_task
from memory.common.redis_lock import distributed_lock
from memory.common.people import link_people
from memory.parsers.email import decode_mime_header, parse_email_message

logger = logging.getLogger(__name__)


@app.task(name=CLEAN_COLLECTION)
@tracked_task
def clean_collection(collection: str) -> dict[str, int]:
    logger.info(f"Cleaning collection {collection}")

    if collection not in collections.ALL_COLLECTIONS:
        raise ValueError(f"Unsupported collection {collection}")

    client = qdrant.get_qdrant_client()
    batches, deleted, checked = 0, 0, 0
    for batch in qdrant.batch_ids(client, collection):
        batches += 1
        batch_ids = set(batch)
        with make_session() as session:
            db_ids = {
                str(c.id) for c in session.query(Chunk).filter(Chunk.id.in_(batch_ids))
            }
        ids_to_delete = batch_ids - db_ids
        checked += len(batch_ids)
        if ids_to_delete:
            qdrant.delete_points(client, collection, list(ids_to_delete))
            deleted += len(ids_to_delete)
    return {
        "batches": batches,
        "deleted": deleted,
        "checked": checked,
    }


@app.task(name=CLEAN_ALL_COLLECTIONS)
@tracked_task
def clean_all_collections():
    logger.info("Cleaning all collections")
    for collection in collections.ALL_COLLECTIONS:
        clean_collection.delay(collection)
    return {"status": "dispatched", "collections": len(collections.ALL_COLLECTIONS)}


@app.task(name=REINGEST_CHUNK)
@tracked_task
def reingest_chunk(chunk_id: str, collection: str):
    logger.debug(f"Reingesting chunk {chunk_id}")
    with make_session() as session:
        chunk = session.get(Chunk, chunk_id)
        if not chunk:
            logger.warning(f"Chunk {chunk_id} not found, nothing to reingest")
            return

        if collection not in collections.ALL_COLLECTIONS:
            raise ValueError(f"Unsupported collection {collection}")

        # Load the source item with full polymorphic subclass columns
        # (plain lazy load can fail with deferred column errors for subclasses like GithubItem)
        poly = with_polymorphic(SourceItem, "*")
        source = session.query(poly).filter(SourceItem.id == chunk.source_id).first()
        if not source:
            logger.warning(
                f"Source item {chunk.source_id} not found for chunk {chunk_id}, deleting orphaned chunk"
            )
            session.delete(chunk)
            session.commit()
            return

        try:
            data = [extract.DataChunk(data=chunk.data)]
            if collection in collections.MULTIMODAL_COLLECTIONS:
                vector = embedding.embed_mixed(data)[0]
            elif collection in collections.TEXT_COLLECTIONS:
                vector = embedding.embed_text(data)[0]
            else:
                raise ValueError(f"Unsupported data type for collection {collection}")

            client = qdrant.get_qdrant_client()
            qdrant.upsert_vectors(
                client,
                collection,
                [chunk_id],
                [vector],
                [dict(source.as_payload())],
            )
        except embedding.EmbeddingsNotConfigured:
            embedding.warn_not_configured()
        except Exception:
            logger.exception(f"Failed to reingest chunk {chunk_id}")
        finally:
            # Always update checked_at so broken chunks don't loop forever
            chunk.checked_at = datetime.now()
            session.commit()


def get_item_class(item_type: str) -> type[SourceItem]:
    """The SourceItem subclass whose polymorphic identity is `item_type`."""
    identities = sa_inspect(SourceItem).polymorphic_map
    if item_type not in identities:
        raise ValueError(f"Unsupported item type {item_type}. Available types: {', '.join(sorted(identities))}")
    return identities[item_type].class_


@app.task(name=REINGEST_ITEM)
@tracked_task
def reingest_item(item_id: str, item_type: str, only_if_status: str | None = None):
    """Re-embed an item; with `only_if_status`, only while its embed_status is that."""
    logger.debug(f"Reingesting {item_type} {item_id}")
    class_ = get_item_class(item_type)
    with make_session() as session:
        item = session.get(class_, item_id)
        if not item:
            return {"status": "error", "error": f"Item {item_id} not found"}
        if only_if_status and item.embed_status != only_if_status:
            return {"status": "skipped", "reason": f"Item already processed (status={item.embed_status})"}

        clear_item_chunks(item, session)
        return process_content_item(item, session)


@app.task(name=REINGEST_EMPTY_SOURCE_ITEMS)
@tracked_task
def reingest_empty_source_items(item_type: str):
    """Re-embed the items of exactly this type (not its subtypes') that have no
    chunks or failed to embed, and those skipped that would be embedded now."""
    logger.info("Reingesting empty source items")
    class_ = get_item_class(item_type)

    with make_session() as session:
        empty = session.scalars(
            select(class_.id).where(
                class_.type == item_type,
                or_(~class_.chunks.any(), class_.embed_status == "FAILED"),
                class_.embed_status != "SKIPPED",
            )
        ).all()
        # A skip is stale when the rules for what is worth embedding have since widened.
        skipped = session.scalars(
            select(class_).where(class_.type == item_type, class_.embed_status == "SKIPPED").execution_options(yield_per=1000)
        )
        item_ids = [*empty, *(item.id for item in skipped if item.should_embed)]

        logger.info(f"Found {len(item_ids)} items to reingest")

        for item_id in item_ids:
            reingest_item.delay(item_id, item_type)

        return {"status": "success", "items": len(item_ids)}


@app.task(name=REINGEST_ALL_EMPTY_SOURCE_ITEMS)
@tracked_task
def reingest_all_empty_source_items():
    logger.info("Reingesting all empty source items")
    # Each pass takes only its own type's rows, so an item is found once, loaded
    # by its own class with its columns joined.
    for item_type in sa_inspect(SourceItem).polymorphic_map:
        reingest_empty_source_items.delay(item_type)


RAW_ITEM_GRACE = timedelta(hours=1)
# Hourly, so a backlog of failures drains in a day without flooding Voyage.
RAW_ITEMS_PER_RUN = 300


@app.task(name=PROCESS_RAW_ITEMS)
@tracked_task
def process_raw_items(
    item_type: str | None = None,
    modality: str | None = None,
    batch_size: int = RAW_ITEMS_PER_RUN,
):
    """Embed RAW items, and retry FAILED ones whose backoff is over and QUEUED ones left stuck.

    RAW and QUEUED items updated within RAW_ITEM_GRACE are skipped: process_content_item
    commits new items as RAW while it embeds them, and as QUEUED while it pushes their
    vectors. A QUEUED item older than that lost its worker mid-push and is re-embedded;
    each resend counts as an attempt, since an item that kills its worker records no
    failure. FAILED and stuck QUEUED items are retried, backing off, until
    MAX_EMBED_ATTEMPTS attempts (see SourceItem.embed_failed).

    Can filter by item_type (e.g., 'slack_message') or modality (e.g., 'message').
    Dispatches a reingest_item task per item, newest first.
    """
    if not embedding.configured():
        return {"status": "skipped", "reason": "embeddings not configured"}

    class_ = SourceItem
    if item_type:
        class_ = get_item_class(item_type)

    now = datetime.now(timezone.utc)
    with make_session() as session:
        query = session.query(class_.id, class_.type, class_.embed_status).filter(
            or_(
                and_(class_.embed_status == "RAW", class_.updated_at < now - RAW_ITEM_GRACE),
                and_(
                    or_(
                        class_.embed_status == "FAILED",
                        and_(class_.embed_status == "QUEUED", class_.updated_at < now - RAW_ITEM_GRACE),
                    ),
                    class_.embed_attempts < MAX_EMBED_ATTEMPTS,
                    or_(class_.embed_retry_at.is_(None), class_.embed_retry_at <= now),
                ),
            )
        )
        if modality:
            query = query.filter(class_.modality == modality)

        items = query.order_by(class_.inserted_at.desc()).limit(batch_size).all()
        logger.info(f"Found {len(items)} RAW, stuck QUEUED or retryable FAILED items to process")

        # Push each retry's next slot forward now, so a later run doesn't queue it
        # again while this one still waits in the queue; the outcome resets it.
        failed_ids = [item_id for item_id, _, status in items if status == "FAILED"]
        queued_ids = [item_id for item_id, _, status in items if status == "QUEUED"]
        session.execute(
            update(SourceItem)
            .where(SourceItem.id.in_(failed_ids))
            .values(
                embed_retry_at=literal(now)
                + literal(EMBED_RETRY_BASE) * func.power(2, SourceItem.embed_attempts)
            )
        )
        # A run killed mid-push records no failure, so the resend is counted here.
        session.execute(
            update(SourceItem)
            .where(SourceItem.id.in_(queued_ids))
            .values(
                embed_attempts=SourceItem.embed_attempts + 1,
                embed_retry_at=literal(now)
                + literal(EMBED_RETRY_BASE) * func.power(2, SourceItem.embed_attempts),
            )
        )
        session.commit()

        for item_id, type_name, embed_status in items:
            # A RAW item may have been embedded since; the others are retried whatever they are now.
            args = (item_id, type_name, "RAW") if embed_status == "RAW" else (item_id, type_name)
            reingest_item.delay(*args)

        return {"status": "success", "queued": len(items)}


def check_batch(session: DBSession, batch: Sequence[Any]) -> dict:
    """Queue a reingest of every chunk in `batch` (rows with id and
    collection_name) whose vector is missing from Qdrant."""
    if not batch:
        return {}
    client = qdrant.get_qdrant_client()
    by_collection = defaultdict(list)
    for chunk in batch:
        by_collection[chunk.collection_name].append(str(chunk.id))

    stats = {}
    for collection, ids in by_collection.items():
        missing = qdrant.find_missing_points(client, collection, ids)
        for chunk_id in ids:
            if chunk_id in missing:
                reingest_chunk.delay(chunk_id, collection)
        stats[collection] = {
            "missing": len(missing),
            "correct": len(ids) - len(missing),
            "total": len(ids),
        }

    # Every inspected chunk, so one still waiting in the reingest queue isn't
    # re-dispatched by the next hourly run.
    session.execute(
        update(Chunk).where(Chunk.id.in_([c.id for c in batch])).values(checked_at=datetime.now())
    )
    return stats


CLEAN_CHUNK_IMAGES_LOCK = "memory:lock:clean_chunk_images"


def referenced_chunk_image_names() -> set[str]:
    """Basenames of every chunk file path: stored paths spell the storage dir in
    more than one way (container vs host, symlinks), so only the name is compared."""
    with make_session() as session:
        rows = session.execute(
            select(Chunk.file_paths).where(func.cardinality(Chunk.file_paths) > 0)
        ).scalars()
        return {pathlib.Path(p).name for paths in rows for p in paths or ()}


@app.task(name=CLEAN_CHUNK_IMAGES)
@tracked_task
def clean_chunk_images(orphan_age_hours: int = 24) -> dict[str, Any]:
    """Delete chunk images that no chunk references.

    Orphans younger than orphan_age_hours are kept: their chunk may not be
    committed yet.
    """
    with distributed_lock(CLEAN_CHUNK_IMAGES_LOCK, 3600) as lock:
        if lock is None:
            return {"status": "locked"}

        cutoff = datetime.now().timestamp() - orphan_age_hours * 3600
        referenced = referenced_chunk_image_names()
        candidates = []
        for path in settings.CHUNK_STORAGE_DIR.iterdir():
            try:
                info = path.lstat()
            except OSError:
                continue
            if path.name in referenced or not stat.S_ISREG(info.st_mode):
                continue
            if info.st_mtime < cutoff:
                candidates.append((path, info.st_size))

        # Chunks written while the directory was listed.
        referenced = referenced_chunk_image_names()
        deleted, freed, failed = 0, 0, 0
        for path, size in candidates:
            if path.name in referenced:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                failed += 1
                continue
            deleted += 1
            freed += size

    logger.info(f"Deleted {deleted} orphaned chunk images ({freed} bytes), {failed} failed")
    return {"deleted": deleted, "bytes": freed, "failed": failed}


@app.task(name=REINGEST_MISSING_CHUNKS)
@tracked_task
def reingest_missing_chunks(
    batch_size: int = 1000,
    collection: str | None = None,
    minutes_ago: int = settings.CHUNK_REINGEST_SINCE_MINUTES,
):
    logger.info("Reingesting missing chunks")
    total_stats = defaultdict(lambda: {"missing": 0, "correct": 0, "total": 0})
    since = datetime.now() - timedelta(minutes=minutes_ago)

    with make_session() as session:
        # Keyset pagination: chunks checked by earlier batches no longer match
        # the filter, but restarting from the lowest id would walk past them
        # again on every batch.
        last_id = None
        while True:
            stmt = select(Chunk.id, Chunk.collection_name).where(Chunk.checked_at < since)
            if collection:
                stmt = stmt.where(Chunk.collection_name == collection)
            if last_id is not None:
                stmt = stmt.where(Chunk.id > last_id)
            rows = session.execute(stmt.order_by(Chunk.id).limit(batch_size)).all()
            if not rows:
                break

            for name, stats in check_batch(session, rows).items():
                for key, value in stats.items():
                    total_stats[name][key] += value
            session.commit()
            last_id = rows[-1].id

        return dict(total_stats)


def _payloads_equal(current: dict[str, Any], new: dict[str, Any]) -> bool:
    """Compare two payloads to see if they're effectively equal."""
    # Handle tags specially - compare as sets since order doesn't matter
    current_tags = set(current.get("tags", []))
    new_tags = set(new.get("tags", []))

    if current_tags != new_tags:
        return False

    # Compare all other fields
    current_without_tags = {k: v for k, v in current.items() if k != "tags"}
    new_without_tags = {k: v for k, v in new.items() if k != "tags"}

    return current_without_tags == new_without_tags


@app.task(name=UPDATE_METADATA_FOR_ITEM)
@tracked_task
def update_metadata_for_item(item_id: str, item_type: str):
    """Update metadata in Qdrant for all chunks of a single source item, merging tags."""
    logger.debug(f"Updating metadata for {item_type} {item_id}")
    class_ = get_item_class(item_type)

    client = qdrant.get_qdrant_client()
    updated_chunks = 0
    errors = 0

    with make_session() as session:
        item = session.get(class_, item_id)
        if not item:
            return {"status": "error", "error": f"Item {item_id} not found"}

        ids_by_collection = chunk_ids_by_collection(item.chunks)
        if not ids_by_collection:
            return {"status": "success", "updated_chunks": 0, "errors": 0}

        # Setup is genuinely all-or-nothing: if get_payloads / as_payload
        # fails we have no work to do for this item. Per-chunk failures
        # below get their own try/except so a single network blip on one
        # chunk doesn't strand the rest with stale payloads.
        try:
            current_payloads = {
                collection: qdrant.get_payloads(client, collection, chunk_ids)
                for collection, chunk_ids in ids_by_collection.items()
            }
            # Note: as_payload() triggers a lazy load of item.people. For
            # single-item operations this N+1 cost is acceptable. Bulk
            # operations should eager-load.
            new_metadata: dict[str, Any] = dict(item.as_payload())
            new_tags: set[str] = set(new_metadata.get("tags", []))
        except Exception as e:
            logger.exception(f"Error preparing metadata update for item {item.id}")
            return {
                "status": "error",
                "error": str(e),
                "updated_chunks": 0,
                "errors": 1,
            }

        for collection, chunk_ids in ids_by_collection.items():
            for chunk_id in chunk_ids:
                current_payload = current_payloads[collection].get(chunk_id)
                if current_payload is None:
                    logger.warning(f"Chunk {chunk_id} not found in Qdrant collection {collection}")
                    errors += 1
                    continue
                current_tags: set[str] = set(current_payload.get("tags", []))

                # Merge tags (combine existing and new tags)
                merged_tags: list[str] = list(current_tags | new_tags)
                updated_metadata: dict[str, Any] = dict(new_metadata)
                updated_metadata["tags"] = merged_tags

                if _payloads_equal(current_payload, updated_metadata):
                    continue

                # Per-chunk error handling: a transient failure on one chunk
                # MUST NOT abort the loop. Otherwise items end up with mixed-
                # state metadata — half the chunks have the new payload, half
                # have stale ``project_id`` / ``sensitivity`` — which is an
                # access-control consistency bug when sources get reprojected.
                # Each error counts as one toward the returned ``errors`` so
                # the dashboard sees the true failure count, not just "1".
                try:
                    qdrant.set_payload(client, collection, chunk_id, updated_metadata)
                    updated_chunks += 1
                except Exception:
                    logger.exception("Failed to update chunk %s of item %s", chunk_id, item.id)
                    errors += 1

    return {"status": "success", "updated_chunks": updated_chunks, "errors": errors}


@app.task(name=UPDATE_METADATA_FOR_SOURCE_ITEMS)
@tracked_task
def update_metadata_for_source_items(item_type: str):
    """Update metadata in Qdrant for all chunks of all items of a given source type."""
    logger.info(f"Updating metadata for all {item_type} source items")
    class_ = get_item_class(item_type)

    with make_session() as session:
        item_ids = session.query(class_.id).all()
        logger.info(f"Found {len(item_ids)} items to update metadata for")

        for item_id in item_ids:
            update_metadata_for_item.delay(item_id.id, item_type)

        return {"status": "success", "items": len(item_ids)}


def prune_abandoned_oauth_states(session: DBSession, now: datetime) -> int:
    """Delete OAuth authorization requests that expired before anyone logged in through them."""
    result = session.execute(
        delete(OAuthState).where(
            OAuthState.expires_at < now.replace(tzinfo=None),
            OAuthState.user_id.is_(None),
        )
    )
    return cast(CursorResult, result).rowcount


def prune_unused_oauth_clients(session: DBSession, now: datetime) -> int:
    """Delete OAuth clients registered over OAUTH_UNUSED_CLIENT_DAYS ago that never
    completed a login: no authorization request or refresh token refers to them.

    A completed login keeps its authorization request until its user is deleted,
    so clients people use are never pruned. Run after prune_abandoned_oauth_states.
    """
    cutoff = (now - timedelta(days=settings.OAUTH_UNUSED_CLIENT_DAYS)).timestamp()
    client_id = OAuthClientInformation.client_id
    result = session.execute(
        delete(OAuthClientInformation)
        .where(
            OAuthClientInformation.client_id_issued_at < cutoff,
            ~exists().where(OAuthState.client_id == client_id),
            ~exists().where(OAuthRefreshToken.client_id == client_id),
        )
        .execution_options(synchronize_session=False)
    )
    return cast(CursorResult, result).rowcount


@app.task(name=CLEANUP_EXPIRED_SESSIONS)
@tracked_task
def cleanup_expired_sessions() -> dict[str, int]:
    """Delete expired sessions, abandoned OAuth authorization requests and OAuth
    clients that never completed a login."""
    now = datetime.now(timezone.utc)
    with make_session() as session:
        sessions = cast(
            CursorResult,
            session.execute(
                delete(UserSession).where(UserSession.expires_at < now.replace(tzinfo=None))
            ),
        ).rowcount
        states = prune_abandoned_oauth_states(session, now)
        clients = prune_unused_oauth_clients(session, now)
        session.commit()

    logger.info(
        "Deleted %d expired sessions, %d abandoned OAuth states, %d unused OAuth clients",
        sessions,
        states,
        clients,
    )
    return {"sessions": sessions, "oauth_states": states, "oauth_clients": clients}


@app.task(name=CLEANUP_OLD_CLAUDE_SESSIONS)
@tracked_task
def cleanup_old_claude_sessions(max_age_days: int | None = None):
    """Clean up old coding sessions.

    Deletes old sessions and their transcript files to maintain storage limits.
    Also cleans up orphaned projects (projects with no remaining sessions).
    """
    if max_age_days is None:
        max_age_days = settings.SESSION_RETENTION_DAYS

    logger.info(f"Cleaning up sessions older than {max_age_days} days")

    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
    deleted_sessions = 0
    deleted_files = 0
    deleted_projects = 0

    with make_session() as db_session:
        # Find old sessions
        old_sessions = (
            db_session.query(Session)
            .filter(Session.started_at < cutoff)
            .all()
        )

        # Delete search-index segments via their source_item parent rows.
        # The sessions FK cascade would only remove the session_segment
        # subtype rows, leaving orphaned source_item bases (and their
        # chunks/vectors) behind. Deleting the parent rows cascades to
        # segments and chunks; the clean-all-collections sweep then GCs
        # the Qdrant points.
        if old_sessions:
            old_ids = [s.id for s in old_sessions]
            segment_ids = select(SessionSegment.id).where(
                SessionSegment.session_id.in_(old_ids)
            )
            db_session.query(SourceItem).filter(
                SourceItem.id.in_(segment_ids)
            ).delete(synchronize_session=False)

        for coding_session in old_sessions:
            # Delete transcript file if it exists
            if not coding_session.transcript_path:
                db_session.delete(coding_session)
                deleted_sessions += 1
                continue

            transcript_file = settings.SESSIONS_STORAGE_DIR / coding_session.transcript_path
            if transcript_file.exists():
                try:
                    delete_transcript_files(transcript_file)
                    deleted_files += 1
                except OSError as e:
                    logger.warning(f"Failed to delete transcript file {transcript_file}: {e}")

            db_session.delete(coding_session)
            deleted_sessions += 1

        db_session.commit()

        # Clean up orphaned projects (no remaining sessions)
        orphaned_projects = (
            db_session.query(CodingProject)
            .filter(~CodingProject.sessions.any())
            .all()
        )

        for project in orphaned_projects:
            db_session.delete(project)
            deleted_projects += 1

        db_session.commit()

    logger.info(
        f"Deleted {deleted_sessions} old sessions ({deleted_files} files) and "
        f"{deleted_projects} orphaned projects"
    )
    return {
        "deleted_sessions": deleted_sessions,
        "deleted_files": deleted_files,
        "deleted_projects": deleted_projects,
    }


def paginate_source_items(session, model, condition, offset: int, limit: int):
    """Fetch one offset/limit page of ``model`` rows matching ``condition``.

    Ordered by primary key: offset pagination without a stable ORDER BY can
    skip or double-process rows across batches, which matters because the
    caller commits per batch and is designed to be resumable. Content is
    left unloaded: only access fields are resolved.
    """
    return (
        session.query(model)
        .options(defer(model.content))
        .filter(condition)
        .order_by(model.id)
        .offset(offset)
        .limit(limit)
        .all()
    )


def paginate_with_derived_items(
    session, parent_ids, derived_model, derived_parent_column, offset: int, limit: int
):
    """Page through parent items plus the items derived from them.

    Derived items (attachments, action-item tasks) inherit from their parent
    rather than from the source directly, so they must be re-resolved along
    with it. Ordering by id keeps parents ahead of what was derived from them.
    """
    derived_ids = select(derived_model.id).where(derived_parent_column.in_(parent_ids))
    return paginate_source_items(
        session, SourceItem,
        or_(SourceItem.id.in_(parent_ids), SourceItem.id.in_(derived_ids)),
        offset, limit,
    )


def chunk_points(session, item_ids: list[int]) -> dict[int, dict[str, list[str]]]:
    """Each item's Qdrant point ids, grouped by collection, without loading chunk rows."""
    rows = session.execute(
        select(Chunk.source_id, Chunk.collection_name, Chunk.id).where(
            Chunk.source_id.in_(item_ids), Chunk.collection_name.isnot(None)
        )
    )
    points: dict[int, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        points[row.source_id][row.collection_name].append(str(row.id))
    return points


def get_items_for_source(
    session, source_type: str, source_id: int | str, offset: int = 0, limit: int = 100
):
    """Get items that belong to a data source for access control updates."""
    if source_type == "email_account":
        return paginate_with_derived_items(
            session,
            select(MailMessage.id).where(MailMessage.email_account_id == source_id),
            EmailAttachment, EmailAttachment.mail_message_id, offset, limit,
        )
    elif source_type == "slack_channel":
        return paginate_source_items(
            session, SlackMessage,
            SlackMessage.channel_id == str(source_id), offset, limit,
        )
    elif source_type == "slack_workspace":
        # Get all messages in channels belonging to this workspace
        channel_ids = [
            c.id for c in session.query(SlackChannel.id)
            .filter(SlackChannel.workspace_id == str(source_id))
            .all()
        ]
        if not channel_ids:
            return []
        return paginate_source_items(
            session, SlackMessage,
            SlackMessage.channel_id.in_(channel_ids), offset, limit,
        )
    elif source_type == "discord_channel":
        # A thread's messages are filed under its parent channel.
        threads = select(DiscordChannel.id).where(DiscordChannel.parent_id == source_id)
        return paginate_source_items(
            session, DiscordMessage,
            or_(DiscordMessage.channel_id == source_id, DiscordMessage.channel_id.in_(threads)), offset, limit,
        )
    elif source_type == "discord_server":
        # Get all messages in channels belonging to this server
        channel_ids = [
            c.id for c in session.query(DiscordChannel.id)
            .filter(DiscordChannel.server_id == source_id)
            .all()
        ]
        if not channel_ids:
            return []
        return paginate_source_items(
            session, DiscordMessage,
            DiscordMessage.channel_id.in_(channel_ids), offset, limit,
        )
    elif source_type == "beeper_chat":
        return paginate_source_items(
            session, BeeperMessage, BeeperMessage.chat_id == source_id, offset, limit,
        )
    elif source_type == "beeper_network":
        chat_ids = select(BeeperChat.id).where(BeeperChat.network_id == source_id)
        return paginate_source_items(
            session, BeeperMessage, BeeperMessage.chat_id.in_(chat_ids), offset, limit,
        )
    elif source_type == "calendar_account":
        return paginate_source_items(
            session, CalendarEvent,
            CalendarEvent.calendar_account_id == source_id, offset, limit,
        )
    elif source_type == "google_folder":
        return paginate_source_items(
            session, GoogleDoc, GoogleDoc.folder_id == source_id, offset, limit,
        )
    elif source_type == "article_feed":
        return paginate_source_items(
            session, BlogPost, BlogPost.feed_id == source_id, offset, limit,
        )
    elif source_type == "transcript_account":
        return paginate_with_derived_items(
            session,
            select(Meeting.id).where(Meeting.transcript_account_id == source_id),
            Task, Task.source_item_id, offset, limit,
        )
    else:
        raise ValueError(f"Unknown source type: {source_type}")


def get_data_source_model(source_type: str):
    """Get the SQLAlchemy model for a data source type."""
    model = ACCESS_CONTROLLED_SOURCE_MODELS.get(source_type)
    if model is None:
        raise ValueError(f"Unknown source type: {source_type}")
    return model


@app.task(name=UPDATE_SOURCE_ACCESS_CONTROL, bind=True, max_retries=3)
@tracked_task
def update_source_access_control(
    self, source_type: str, source_id: int | str, config_version: int
):
    """Persist resolved access control when data source config changes.

    When a data source's project_id or sensitivity changes, this task
    resolves each belonging item's inherited access control and writes the
    result to BOTH the Qdrant payload AND the SQL row (``project_id`` /
    ``sensitivity``). Persisting to the row is what keeps SQL/BM25 search in
    sync with vector search — without it, inherited-only items are
    discoverable via vector search but not via BM25 or direct row checks.

    Rows with an explicit override (``project_id_inherited`` /
    ``sensitivity_inherited`` is False) are left untouched; only inherited
    values are (re-)resolved. A missing ``creator_id`` is filled from the
    source's owner, but a set one is never moved: it records who brought
    the item in, and no code path reassigns a source's owner, so owner
    changes neither dispatch this task nor rewrite existing creators.

    Args:
        source_type: Type of data source (email_account, slack_channel, etc.)
        source_id: ID of the data source
        config_version: Version number to detect stale jobs (race condition mitigation)

    The config_version parameter prevents race conditions: if a newer config change
    happens during processing, this job will abort because the version won't match.

    Retries on transient Qdrant failures (connection errors, API errors) if no
    progress has been made yet. Once updates start succeeding, errors are logged
    but processing continues to avoid losing partial progress.

    Dispatch: this task is the only caller of the resolution path. It is
    dispatched (a) on a data source's config change, by the ``after_commit``
    listener in ``models/access_control_events.py``, and (b) on a schedule by
    the ``reconcile_access_control`` beat task — the backstop that catches
    content whose parent item changed. Ingestion resolves each item itself
    (``process_content_item``) before embedding it.
    """
    logger.info(
        f"Updating access control for {source_type} {source_id} (version {config_version})"
    )

    model = get_data_source_model(source_type)
    client = qdrant.get_qdrant_client()
    updated_items = 0
    updated_chunks = 0
    errors = 0

    with make_session() as session:
        # Get the data source and verify config_version
        source = session.get(model, source_id)
        if source is None:
            logger.warning(f"Data source {source_type} {source_id} not found")
            return {"status": "not_found"}

        current_version = getattr(source, "config_version", None)
        if current_version is not None and current_version != config_version:
            logger.info(
                f"Stale job: source version {current_version} != job version {config_version}"
            )
            return {"status": "stale", "reason": "config_version_mismatch"}

        # Process items in batches
        batch_size = 100

        for batch_num in itertools.count():
            items = get_items_for_source(
                session, source_type, source_id, offset=batch_num * batch_size, limit=batch_size
            )
            if not items:
                break
            points = chunk_points(session, [item.id for item in items])

            for item in items:
                # Resolve access control and persist inherited values onto
                # the SQL row (no-op for explicit overrides). The returned
                # values are what's now effective on the row — used below
                # for the Qdrant payload so both stores stay consistent.
                resolved_project_id, resolved_sensitivity = (
                    item.apply_inherited_access_control()
                )

                # One Qdrant write per collection. If one fails on the "log
                # and continue" path below, the SQL row is still committed
                # with the new values, so SQL and Qdrant can briefly disagree
                # for that item. Access
                # filters apply at both layers, so the stricter one wins —
                # the divergence costs visibility, never leaks. The item stays
                # stale, so the reconcile sweep retries it.
                payload = {
                    "project_id": resolved_project_id,
                    "sensitivity": resolved_sensitivity,
                    "creator_id": item.creator_id,
                }
                errors_before = errors
                for collection, point_ids in sorted(points[item.id].items()):
                    try:
                        qdrant.set_payloads(client, collection, point_ids, payload)
                        updated_chunks += len(point_ids)
                    except (UnexpectedResponse, ApiException, ConnectionError) as e:
                        # Retry on transient failures if we haven't made progress yet
                        if updated_chunks == 0:
                            logger.warning(
                                f"Transient error updating item {item.id} in {collection}, retrying task: {e}"
                            )
                            raise self.retry(exc=e, countdown=60)
                        # Once we've made progress, log and continue to avoid losing work
                        logger.exception(f"Failed to update item {item.id} payload in {collection}")
                        errors += 1
                    except Exception:
                        logger.exception(f"Failed to update item {item.id} payload in {collection}")
                        errors += 1

                if errors == errors_before:
                    item.payload_written(payload)
                updated_items += 1

            # Persist this batch's resolved project_id / sensitivity. Commit
            # per batch so a later failure doesn't discard rows already
            # reconciled — the task is idempotent and safe to resume.
            session.commit()

    logger.info(
        f"Updated {updated_items} items ({updated_chunks} chunks, {errors} errors) for "
        f"{source_type} {source_id}"
    )
    return {
        "status": "success",
        "updated_items": updated_items,
        "updated_chunks": updated_chunks,
        "errors": errors,
    }


# The sweep reads every item daily, so it leaves content and chunks unloaded:
# only items whose payload is rewritten need their chunk ids.
RECONCILE_LOAD = (defer(SourceItem.content), selectinload(SourceItem.people))


def derived_items(session, parent_ids: list[int]) -> list[SourceItem]:
    """Attachments, forum comments and action-item tasks of the given items."""
    derived_ids = select(Task.id).where(Task.source_item_id.in_(parent_ids)).union(
        select(EmailAttachment.id).where(EmailAttachment.mail_message_id.in_(parent_ids)),
        select(ForumComment.id).where(ForumComment.post_id.in_(parent_ids)),
    )
    return (
        session.query(SourceItem)
        .options(*RECONCILE_LOAD)
        .filter(SourceItem.id.in_(derived_ids))
        .order_by(SourceItem.id)
        .all()
    )


def reconcile_item(session, client, item: SourceItem, rewrite_payloads: bool) -> bool:
    """Resolve one item onto its row and, if its payload is stale, onto Qdrant.

    Returns whether the payload needed writing, which its derived items follow.
    """
    project_id, sensitivity = item.apply_inherited_access_control()
    if not (item.access_payload_stale or rewrite_payloads):
        return False
    # Unstored items have no points to update; the push that stores them
    # carries the current payload and clears the flag.
    if item.embed_status != "STORED":
        return True
    payload = {
        "project_id": project_id,
        "sensitivity": sensitivity,
        "creator_id": item.creator_id,
        "people": [p.id for p in item.people],
    }
    points = session.execute(
        select(Chunk.collection_name, Chunk.id)
        .where(Chunk.source_id == item.id, Chunk.collection_name.isnot(None))
        .order_by(Chunk.collection_name)
    )
    failed = False
    for collection, rows in itertools.groupby(points, key=lambda row: row.collection_name):
        try:
            qdrant.set_payloads(client, collection, [str(row.id) for row in rows], payload)
        except Exception:
            logger.exception("reconcile_access_control: failed to update item %s in %s", item.id, collection)
            failed = True
    if not failed:
        item.payload_written(payload)
    return True


@app.task(name=RECONCILE_ACCESS_CONTROL)
@tracked_task
def reconcile_access_control(
    updated_within_seconds: int | None = None, rewrite_payloads: bool = False
):
    """Reconcile inherited access control for source *items*.

    Resolves each item's project_id / sensitivity onto its SQL row and Qdrant
    payloads — the same per-item work ``update_source_access_control`` does,
    but keyed on the items themselves rather than their data source. That is
    what catches freshly-ingested or recently-edited content directly:
    ``SourceItem.updated_at`` has ``onupdate``, so any insert or change lands
    the item in the window.

    The ``after_commit`` listener in ``models/access_control_events.py``
    handles the other direction (a data source's *config* changing). This
    task is the periodic backstop, run in two tiers:

    - ``updated_within_seconds`` set (frequent, e.g. every 30 min): only
      items whose row changed within the window.
    - ``updated_within_seconds=None`` (daily): every item — the full sweep.

    Attachments and action-item tasks copy their parent's stored values, so
    whenever a parent's payload is rewritten its derived items are
    reconciled with it, even if their own rows didn't change.

    ``rewrite_payloads`` rewrites every examined item's payload even when
    nothing changed, for payloads written before a field (``creator_id``)
    existed.

    Lost-dispatch recovery window: a config change whose ``after_commit``
    dispatch was lost (broker briefly down — the listener logs and swallows
    the failure) does not move any *item's* ``updated_at``, so the recent
    item-keyed tier cannot re-detect it. Such a lost dispatch is recovered
    only by the daily full sweep — i.e. within ~24h, not ~30min. This is an
    accepted trade for keying on items: lost dispatches are rare and logged,
    and the failure direction (stale resolved values) is corrected, not a
    hard breakage.

    Idempotent: ``apply_inherited_access_control`` skips unchanged rows, and
    the Qdrant payload is rewritten only for rows flagged
    ``access_payload_stale`` (or with ``rewrite_payloads``). Any write of
    project_id / sensitivity / creator_id sets that flag, explicit item-level
    overrides included, and a successful Qdrant write clears it.

    Cost note: per item this lazy-loads the data-source chain
    (``apply_inherited_access_control`` -> ``resolve_access_control`` ->
    ``get_data_source``), one extra query per item. Acceptable for a
    background task; grouping items by source would remove it if it matters.
    Pagination is keyset (``id > last_id``), so the daily full sweep stays
    O(N) and doesn't skip rows deleted mid-sweep.
    """
    cutoff = None
    if updated_within_seconds is not None:
        cutoff = datetime.now(timezone.utc) - timedelta(
            seconds=updated_within_seconds
        )

    client = qdrant.get_qdrant_client()
    reconciled = 0
    changed = 0
    batch_size = 100
    last_id = 0
    written_by_parent: set[int] = set()
    with make_session() as session:
        while True:
            query = (
                session.query(SourceItem)
                .options(*RECONCILE_LOAD)
                .filter(SourceItem.id > last_id)
                .order_by(SourceItem.id)
            )
            if cutoff is not None:
                query = query.filter(SourceItem.updated_at >= cutoff)
            items = query.limit(batch_size).all()
            if not items:
                break
            last_id = items[-1].id

            changed_ids = []
            for item in items:
                reconciled += 1
                if item.id in written_by_parent:
                    continue
                if reconcile_item(session, client, item, rewrite_payloads):
                    changed += 1
                    changed_ids.append(item.id)
            # Without rewrite_payloads here, a derived item the sweep also
            # covers is written once by whichever pass reaches it first.
            for item in derived_items(session, changed_ids):
                if reconcile_item(session, client, item, rewrite_payloads=False):
                    written_by_parent.add(item.id)

            session.commit()

    logger.info(
        "reconcile_access_control(updated_within_seconds=%s): %d items examined, %d changed",
        updated_within_seconds,
        reconciled,
        changed,
    )
    return {"status": "success", "reconciled": reconciled, "changed": changed}


RAW_HEADER_TAG = re.compile(r"<[^>]*@[^>]*>|=\?.*\?=")


def strip_address_tags(client, item: SourceItem, stale: set[str], extra: dict[str, Any]) -> None:
    by_collection: dict[str, list[str]] = defaultdict(list)
    for chunk in item.chunks:
        if chunk.id and chunk.collection_name:
            by_collection[chunk.collection_name].append(str(chunk.id))
    for collection, ids in by_collection.items():
        for chunk_id, payload in qdrant.get_payloads(client, collection, ids).items():
            tags = payload.get("tags") or []
            kept = [t for t in tags if t not in stale and not RAW_HEADER_TAG.search(t)]
            changes = {"tags": kept, **extra}
            if any(payload.get(k) != v for k, v in changes.items()):
                qdrant.set_payload(client, collection, chunk_id, changes)


@app.task(name=CLEAN_MAIL_HEADERS)
@tracked_task
def clean_mail_headers() -> dict[str, str | int]:
    """Decode MIME-encoded sender/subject of stored mail, and drop the sender,
    recipient and raw-header tags ingest used to write into the Qdrant payloads
    of mail and attachments. Safe to re-run."""
    client = qdrant.get_qdrant_client()
    messages = 0
    last_id = 0
    with make_session() as session:
        while batch := (
            session.query(MailMessage)
            .options(
                selectinload(MailMessage.chunks),
                selectinload(MailMessage.attachments).selectinload(EmailAttachment.chunks),
            )
            .filter(MailMessage.id > last_id)
            .order_by(MailMessage.id)
            .limit(100)
            .all()
        ):
            last_id = batch[-1].id
            for message in batch:
                stale = {message.sender or "", *(message.recipients or [])}
                if message.sender:
                    message.sender = decode_mime_header("From", message.sender)
                if message.subject:
                    message.subject = decode_mime_header("Subject", message.subject)
                headers = {"sender": message.sender, "subject": message.subject}
                strip_address_tags(client, message, stale, headers)
                for attachment in message.attachments:
                    strip_address_tags(client, attachment, stale, {})
            messages += len(batch)
            session.commit()
    return {"status": "success", "messages": messages}


def reparsed_body(message: MailMessage) -> str | None:
    if not message.content:
        return None
    try:
        return parse_email_message(message.content)["body"]
    except Exception:
        # One unparseable message would otherwise stop every re-run at the same place.
        logger.exception("Could not re-parse mail %s", message.id)
        return None


@app.task(name=REPARSE_MAIL_BODIES)
@tracked_task
def reparse_mail_bodies() -> dict[str, str | int]:
    """Re-parse stored mail whose body holds U+FFFD (decoded as UTF-8 regardless
    of its charset) or literal \\uXXXX / \\UXXXXXXXX text (8bit text above U+00FF,
    emoji included, which the old decode left raw-unicode-escaped), and re-embed the ones that come out
    different. Only those cost embedding spend. Safe to re-run."""
    reparsed = 0
    last_id = 0
    with make_session() as session:
        while batch := (
            session.query(MailMessage)
            .filter(
                MailMessage.id > last_id,
                MailMessage.parsed_body.contains("\ufffd") | MailMessage.parsed_body.regexp_match(r"\\(u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8})"),
            )
            .order_by(MailMessage.id)
            .limit(100)
            .all()
        ):
            last_id = batch[-1].id
            changed = [
                (message, body)
                for message in batch
                if (body := reparsed_body(message)) is not None and body != message.parsed_body
            ]
            for message, body in changed:
                message.parsed_body = body
            session.commit()
            for message, _ in changed:
                reingest_item.delay(str(message.id), "mail_message")
            reparsed += len(changed)
    return {"status": "success", "reparsed": reparsed}


@app.task(name=LINK_MAIL_SENDERS)
@tracked_task
def link_mail_senders() -> dict[str, str | int]:
    """Link stored mail to the Person its From address belongs to, which ingest missed
    when the header had a display name. Safe to re-run."""
    linked = 0
    last_id = 0
    with make_session() as session:
        while batch := (
            session.query(MailMessage)
            .options(selectinload(MailMessage.people))
            .filter(MailMessage.id > last_id, MailMessage.sender.contains("<"))
            .order_by(MailMessage.id)
            .limit(500)
            .all()
        ):
            last_id = batch[-1].id
            for message in batch:
                linked += link_people(session, message, {parseaddr(message.sender or "")[1]})
            session.commit()
    return {"status": "success", "linked": linked}


@app.task(name=DELETE_ORPHANED_SOURCE_ITEMS)
@tracked_task
def delete_orphaned_source_items(batch_size: int = 1000) -> dict[str, str | int]:
    """Delete source items whose subclass row is gone, their Qdrant vectors first.
    Safe to re-run."""
    deleted = 0
    with make_session() as session:
        orphans = orphaned_source_ids(session)
        for batch in itertools.batched(orphans, batch_size):
            chunks = session.query(Chunk.id, Chunk.collection_name).filter(
                Chunk.source_id.in_(batch), Chunk.collection_name.isnot(None)
            )
            by_collection: dict[str, list[str]] = defaultdict(list)
            for chunk_id, collection in chunks:
                by_collection[collection].append(str(chunk_id))
            delete_vectors(by_collection)
            ids = session.scalars(
                delete(SourceItem)
                .where(SourceItem.id.in_(batch))
                .returning(SourceItem.id)
                .execution_options(synchronize_session=False)
            ).all()
            session.add_all(Event(kind=ITEM, action=REMOVED, item_id=i) for i in ids)
            deleted += len(ids)
            session.commit()
    logger.info("Deleted %d orphaned source items", deleted)
    return {"status": "success", "deleted": deleted}


@app.task(name=BACKFILL_SEARCH_VECTORS)
@tracked_task
def backfill_search_vectors(batch_size: int = 1000) -> dict[str, str | int]:
    """Fill chunk.search_vector where it is missing, one committed batch at a time
    so no long lock is held on chunk. Safe to re-run."""
    updated = batches = 0
    last_id = uuid.UUID(int=0)
    with make_session() as session:
        while ids := session.scalars(
            select(Chunk.id)
            .where(Chunk.id > last_id)
            .order_by(Chunk.id)
            .limit(batch_size)
        ).all():
            last_id = ids[-1]
            # Rewriting content fires chunk_search_vector_trigger, so the
            # tsvector is built by the one definition ingest also uses.
            result = session.execute(
                update(Chunk)
                .where(
                    Chunk.id.in_(ids),
                    Chunk.search_vector.is_(None),
                    Chunk.content.isnot(None),
                )
                .values(content=Chunk.content)
                .execution_options(synchronize_session=False)
            )
            updated += cast(CursorResult, result).rowcount
            session.commit()
            batches += 1
            if batches % 50 == 0:
                logger.info(
                    "backfill_search_vectors: %d batches, %d updated, at chunk %s",
                    batches, updated, last_id,
                )
    return {"status": "success", "updated": updated}


# Small enough that each DELETE holds row locks briefly on tables with millions of rows.
RETENTION_DELETE_BATCH_SIZE = 5000


def apply_in_batches(statement, id_column, *conditions) -> int:
    """Run an UPDATE/DELETE over rows matching conditions, one committed batch at a time.

    The statement must take each row out of conditions, or this never ends.
    """
    total = 0
    with make_session() as session:
        while True:
            batch = select(id_column).where(*conditions).limit(RETENTION_DELETE_BATCH_SIZE)
            # Repeating conditions outside the subquery makes Postgres recheck them
            # against a row changed concurrently, rather than only its id.
            result = cast(
                CursorResult,
                session.execute(statement.where(*conditions, id_column.in_(batch))),
            )
            session.commit()
            if result.rowcount == 0:
                return total
            total += result.rowcount


# A Celery retry is due within minutes or hours; a job pending on one for longer lost it.
LOST_RETRY_AFTER = timedelta(days=1)


def fail_lost_jobs() -> int:
    """Fail jobs that nothing will finish.

    - Processing long past the time limit: the worker died (time-limit SIGKILL, OOM,
      deploy), so tracked_task couldn't record it. mark_processing stamps updated_at,
      and nothing else touches it while a job runs.
    - Pending with a task id for a day: dispatched or awaiting a retry, and the
      message was lost.
    """
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=2 * app.conf.task_time_limit)
    return apply_in_batches(
        update(PendingJob).values(
            status=JobStatus.FAILED.value,
            error_message=LOST_JOB_ERROR,
            completed_at=now,
            updated_at=now,
        ),
        PendingJob.id,
        or_(
            and_(PendingJob.status == JobStatus.PROCESSING.value, PendingJob.updated_at < cutoff),
            and_(
                PendingJob.status == JobStatus.PENDING.value,
                PendingJob.celery_task_id.is_not(None),
                PendingJob.updated_at < now - LOST_RETRY_AFTER,
            ),
        ),
    )


@app.task(name=CLEANUP_OLD_TASK_RESULTS)
@tracked_task
def cleanup_old_task_results(retention_days: int | None = None) -> dict:
    """Delete Celery result rows (celery_taskmeta) older than retention_days."""
    if retention_days is None:
        retention_days = settings.TASK_RESULT_RETENTION_DAYS

    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=retention_days)
    deleted = apply_in_batches(
        delete(CeleryTaskMeta), CeleryTaskMeta.id, CeleryTaskMeta.date_done < cutoff
    )

    logger.info(f"Deleted {deleted} task results older than {retention_days} days")
    return {"deleted": deleted, "retention_days": retention_days}


@app.task(name=CLEANUP_OLD_PENDING_JOBS)
@tracked_task
def cleanup_old_pending_jobs(retention_days: int | None = None) -> dict:
    """Fail lost jobs, then delete complete/failed jobs older than retention_days.

    Pending and live processing jobs are never deleted: they may still be
    running or awaiting a retry.
    """
    if retention_days is None:
        retention_days = settings.PENDING_JOB_RETENTION_DAYS

    failed_lost = fail_lost_jobs()

    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    deleted = apply_in_batches(
        delete(PendingJob),
        PendingJob.id,
        PendingJob.status.in_([JobStatus.COMPLETE.value, JobStatus.FAILED.value]),
        PendingJob.created_at < cutoff,
    )

    logger.info(
        f"Failed {failed_lost} lost jobs; deleted {deleted} finished jobs older than {retention_days} days"
    )
    return {"deleted": deleted, "failed_lost": failed_lost, "retention_days": retention_days}


@app.task(name=PURGE_OLD_USAGE)
@tracked_task
def purge_old_usage() -> dict:
    """Drop old usage rows and roll up old telemetry metrics.

    Telemetry logs go after TELEMETRY_LOG_RETENTION_DAYS, other telemetry and spend
    rows after USAGE_RETENTION_DAYS, audit rows after AUDIT_RETENTION_DAYS, and
    events that ingest drops whatever their age.
    """
    now = datetime.now(timezone.utc)
    usage_cutoff = now - timedelta(days=settings.USAGE_RETENTION_DAYS)
    log_cutoff = now - timedelta(days=settings.TELEMETRY_LOG_RETENTION_DAYS)
    audit_cutoff = now - timedelta(days=settings.AUDIT_RETENTION_DAYS)
    telemetry = [
        TelemetryEvent.name.in_(UNREAD_EVENTS),
        and_(TelemetryEvent.event_type == "log", TelemetryEvent.timestamp < log_cutoff),
        TelemetryEvent.timestamp < usage_cutoff,
    ]
    deleted = {
        "telemetry_events": sum(
            apply_in_batches(delete(TelemetryEvent), TelemetryEvent.id, condition) for condition in telemetry
        ),
        "telemetry_metrics_rolled_up": rollup_telemetry_metrics(),
        "llm_spend": apply_in_batches(delete(LLMSpend), LLMSpend.id, LLMSpend.hour < usage_cutoff),
        "audit_events": apply_in_batches(
            delete(AuditEvent), AuditEvent.id, AuditEvent.timestamp < audit_cutoff
        ),
    }
    logger.info(f"Purged old usage rows: {deleted}")
    return deleted


# Delta counters (Claude Code's default temporality), which every /usage reader sums.
# tool.token.usage stays raw: its per-call percentiles need every call.
ROLLUP_METRICS = ("token.usage", "cost.usage")
ROLLUP_KEYS = ("user_id", "api_key_id", "name", "session_id", "source", "tool_name", "attributes")


def rollup_telemetry_metrics() -> int:
    """Sum raw metric rows older than TELEMETRY_ROLLUP_AFTER_DAYS into one row per series per hour.

    Each hour of each metric is one statement that deletes its raw rows and inserts
    their sums, so an interrupted run loses nothing and a rerun finds only rows that
    arrived since. A rolled row keeps its earliest timestamp and how many rows it sums.
    Returns how many raw rows were rolled up.
    """
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=settings.TELEMETRY_ROLLUP_AFTER_DAYS)
    ).replace(minute=0, second=0, microsecond=0)
    raw = [TelemetryEvent.event_type == "metric", TelemetryEvent.samples.is_(None)]
    rolled = 0
    with make_session() as session:
        for name in ROLLUP_METRICS:
            while oldest := session.scalar(
                select(func.min(TelemetryEvent.timestamp)).where(
                    *raw, TelemetryEvent.name == name, TelemetryEvent.timestamp < cutoff
                )
            ):
                hour = oldest.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
                gone = (
                    delete(TelemetryEvent)
                    .where(
                        *raw,
                        TelemetryEvent.name == name,
                        TelemetryEvent.timestamp >= hour,
                        TelemetryEvent.timestamp < hour + timedelta(hours=1),
                    )
                    .returning(TelemetryEvent)
                    .cte("gone")
                )
                keys = [gone.c[k] for k in ROLLUP_KEYS]
                sums = select(
                    func.min(gone.c.timestamp),
                    literal("metric"),
                    *keys,
                    func.sum(gone.c.value),
                    func.count().cast(Integer),
                ).group_by(*keys)
                samples = session.scalars(
                    insert(TelemetryEvent)
                    .from_select(["timestamp", "event_type", *ROLLUP_KEYS, "value", "samples"], sums)
                    .add_cte(gone)
                    .returning(TelemetryEvent.samples)
                ).all()
                session.commit()
                rolled += sum(cast(list[int], samples))
    return rolled


@app.task(name=SUBMIT_SUMMARY_BATCH)
@tracked_task
def submit_summary_batch() -> dict:
    if not summarizer.batch_enabled():
        return {"status": "disabled"}
    with make_session() as session:
        return {"status": "success", "batch_ids": summary_batch.submit_pending(session)}


@app.task(name=COLLECT_SUMMARY_BATCHES)
@tracked_task
def collect_summary_batches() -> dict:
    # Runs even with batching disabled, to drain batches already in flight
    with make_session() as session:
        return {"status": "success", **summary_batch.collect_finished(session)}


# A run is stuck once it has outlived its own timeout by this much.
STUCK_RUN_GRACE_SEC = 600
# One sweep interval: a run's own publish has had that long to reach the queue.
REDISPATCH_AFTER_SEC = 300
PURGE_BATCH_SIZE = 1000


@app.task(name=SWEEP_AGENT_RUNS)
def sweep_agent_runs() -> dict[str, int]:
    """Fail server runs no agents-worker will ever finish. Never re-runs them: tools have
    side effects. Runs on workers wait for one (until retention) and are held by leases;
    sweep_worker_runs handles them, and moves server_first runs with a fallback.

    Pending server runs are dispatched again, in case their publish failed: the
    runner claims a run only while it is pending, so a duplicate message is refused."""
    now = datetime.now(timezone.utc)
    timeout = func.coalesce(
        AgentRun.spec["timeout_sec"].as_integer(), settings.AGENT_MAX_TIMEOUT_SEC
    )
    with make_session() as db:
        stale = (
            db.query(AgentRun)
            .filter(
                AgentRun.executor == EXECUTOR_SERVER,
                AgentRun.status == RunStatus.RUNNING.value,
                AgentRun.started_at
                + func.make_interval(0, 0, 0, 0, 0, 0, timeout + STUCK_RUN_GRACE_SEC)
                < now,
            )
            .with_for_update(skip_locked=True)
            .all()
        )
        # A busy queue can hold a run for as long as the longest runs ahead of it,
        # timed from when it was placed on the server (a fallback may have moved it).
        orphaned = (
            db.query(AgentRun)
            .filter(
                AgentRun.executor == EXECUTOR_SERVER,
                AgentRun.status == RunStatus.PENDING.value,
                AgentRun.placed_at
                < now - timedelta(seconds=settings.AGENT_MAX_TIMEOUT_SEC + STUCK_RUN_GRACE_SEC),
                or_(
                    AgentRun.spec["placement"].astext.is_distinct_from("server_first"),
                    AgentRun.spec["fallback_after"].astext.is_(None),
                ),
            )
            .with_for_update(skip_locked=True)
            .all()
        )
        undispatched = [
            run_id
            for (run_id,) in db.query(AgentRun.id).filter(
                AgentRun.executor == EXECUTOR_SERVER,
                AgentRun.status == RunStatus.PENDING.value,
                AgentRun.placed_at < now - timedelta(seconds=REDISPATCH_AFTER_SEC),
                AgentRun.placed_at
                >= now - timedelta(seconds=settings.AGENT_MAX_TIMEOUT_SEC + STUCK_RUN_GRACE_SEC),
            )
        ]
        for r in stale:
            r.status, r.finished_at = RunStatus.FAILED.value, now
            r.error = (
                "worker lost: the run outlived its timeout without finishing "
                "(not retried: tools have side effects)"
            )
        for r in orphaned:
            r.status, r.finished_at = RunStatus.FAILED.value, now
            r.error = (
                "never picked up: the agents queue is backed up, or no agents-worker "
                "service is consuming it"
            )
        # As when a run ends normally: its children would spend a budget nobody follows.
        for r in stale + orphaned:
            cancel_tree(db, r, now, spare_worker_only=True)
    for run_id in undispatched:
        # The run id doubles as the Celery task id, as enqueue.dispatch sends it.
        app.send_task(RUN_AGENT, args=[run_id], task_id=run_id)
    if stale or orphaned:
        logger.warning("swept %d stale and %d orphaned agent runs", len(stale), len(orphaned))
    return {"stale": len(stale), "orphaned": len(orphaned), "redispatched": len(undispatched)}


RUN_TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")


def fold_into_spend(runs):
    """Upsert deleted runs' cost and tokens into llm_spend as kind "run", so usage
    history outlives run retention.

    Runs whose key is gone land in fresh rows: the bucket index covers keyed rows only.
    """
    hour = func.date_trunc("hour", runs.c.created_at, "UTC")
    agent = func.coalesce(runs.c.agent, AgentDefinition.name, "inline")
    model = runs.c.spec["model"].astext
    tokens = [
        func.sum(func.coalesce(runs.c.usage[name].astext.cast(BigInteger), 0))
        for name in RUN_TOKENS
    ]
    rows = (
        select(
            runs.c.provider_key_id,
            runs.c.user_id,
            agent,
            model,
            hour,
            literal("run"),
            func.sum(runs.c.cost_usd),
            func.count(),
            *tokens,
        )
        .outerjoin(AgentDefinition, AgentDefinition.id == runs.c.definition_id)
        .group_by(runs.c.provider_key_id, runs.c.user_id, agent, model, hour)
    )
    bucket = ["provider_key_id", "user_id", "agent", "model", "hour", "kind"]
    summed = ["cost_usd", "calls", *RUN_TOKENS]
    stmt = insert(LLMSpend).from_select([*bucket, *summed], rows)
    return stmt.on_conflict_do_update(
        index_elements=bucket,
        index_where=LLMSpend.provider_key_id.is_not(None),
        set_={name: getattr(LLMSpend, name) + stmt.excluded[name] for name in summed},
    )


@app.task(name=PURGE_AGENT_RUNS)
def purge_agent_runs() -> dict[str, int]:
    """Delete runs (with their transcripts) past their agent's retention_days, else
    AGENT_RUN_RETENTION_DAYS, unless they or a run that started them are starred,
    keeping their cost and tokens in llm_spend; old deliveries; old routed events;
    and raw events' payloads past EVENT_RAW_PAYLOAD_DAYS."""
    retention = func.least(
        func.coalesce(
            AgentRun.spec["retention_days"].as_integer(), settings.AGENT_RUN_RETENTION_DAYS
        ),
        MAX_RETENTION_DAYS,
    )
    starred = select(AgentRun.id).where(AgentRun.starred).cte("starred", recursive=True)
    parent = aliased(AgentRun)
    starred = starred.union(
        select(parent.id).where(parent.parent_run_id == starred.c.id)
    )
    # Re-checked inside each statement, so a run starred mid-purge is kept.
    purgeable = (
        # No retention is shorter: this lets the finished_at index narrow the scan.
        AgentRun.finished_at < func.now() - timedelta(days=1),
        AgentRun.finished_at + func.make_interval(0, 0, 0, retention) < func.now(),
        AgentRun.id.not_in(select(starred.c.id)),
    )
    purged = 0
    while True:
        with make_session() as db:
            batch = (
                select(AgentRun.id).where(*purgeable).limit(PURGE_BATCH_SIZE).scalar_subquery()
            )
            deleted = (
                delete(AgentRun)
                .where(AgentRun.id.in_(batch), *purgeable)
                .returning(
                    AgentRun.id,
                    AgentRun.created_at,
                    AgentRun.user_id,
                    AgentRun.provider_key_id,
                    AgentRun.agent,
                    AgentRun.definition_id,
                    AgentRun.spec,
                    AgentRun.cost_usd,
                    AgentRun.usage,
                )
                .cte("deleted")
            )
            folded = fold_into_spend(deleted).cte("folded")
            ids = db.execute(select(deleted.c.id).add_cte(folded)).scalars().all()
        if not ids:
            break
        purged += len(ids)
    logger.info("purged %d agent runs", purged)
    with make_session() as db:
        purged_deliveries = subscriptions.purge_deliveries(db, subscriptions.DELIVERY_RETENTION)
    events = apply_in_batches(
        delete(Event),
        Event.id,
        Event.routed_at < func.now() - timedelta(days=settings.EVENT_RETENTION_DAYS),
    )
    payloads = apply_in_batches(
        update(Event).values(payload=None),
        Event.id,
        Event.payload.is_not(None),
        Event.created_at < func.now() - timedelta(days=settings.EVENT_RAW_PAYLOAD_DAYS),
    )
    return {
        "purged_runs": purged,
        "purged_deliveries": purged_deliveries,
        "purged_events": events,
        "purged_raw_payloads": payloads,
    }


@app.task(name=ROUTE_EVENTS)
def route_events() -> dict[str, int]:
    """Write a delivery for every subscription a pending event matches, and send the per-item ones."""
    return {"delivered": len(subscriptions.route_events())}


@app.task(name=RUN_CLOCK)
def run_clock() -> dict[str, int]:
    """Write the ticks of cron subscriptions that are due and deliver due ticks and timers."""
    return clock.run_clock()


@app.task(name=NOTIFY_FINISHED_RUNS)
def notify_finished_runs() -> dict[str, int]:
    """Tell owners that the runs they asked to hear about have ended."""
    return run_notify.notify_finished_runs()


@app.task(name=SWEEP_DELIVERIES)
def sweep_deliveries() -> dict[str, int]:
    """Send deliveries that are due or were lost, and end stale or excess ones."""
    return subscriptions.sweep_deliveries()


@app.task(name=LINK_USER_PEOPLE)
def link_user_people() -> dict[str, int]:
    """Link each user to the Person their proven accounts point to, where that is safe."""
    with make_session() as session:
        return link_all_users(session)


# Longer than any upload takes to arrive.
INCOMING_MAX_AGE = timedelta(days=1)


@app.task(name=CLEAN_INCOMING_UPLOADS)
@tracked_task
def clean_incoming_uploads() -> dict[str, int]:
    """Delete upload staging files older than a day. An upload removes its own
    on the way out, so these are what a crashed or killed API process left."""
    incoming = settings.FILE_STORAGE_DIR / "incoming"
    cutoff = (datetime.now(timezone.utc) - INCOMING_MAX_AGE).timestamp()
    stale = [p for p in incoming.glob("*") if p.is_file() and p.stat().st_mtime < cutoff]
    for path in stale:
        path.unlink(missing_ok=True)
    return {"deleted": len(stale)}
