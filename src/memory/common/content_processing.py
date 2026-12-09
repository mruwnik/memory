"""
Content processing utilities for memory workers.

This module provides core functionality for processing content items through
the complete workflow: existence checking, content hashing, embedding generation,
vector storage, and result tracking.
"""

from collections import defaultdict
import hashlib
import inspect
import time
import logging
from typing import Any, Callable, Iterable, Sequence, TypeVar, cast

from celery.exceptions import Retry, TaskPredicate
from sqlalchemy import or_
from memory.common import embedding, qdrant
from memory.common.access_control import apply_access_filter_to_query, uploader_access_filter
from memory.common.db.connection import DBSession
from memory.common.db.models import SourceItem, Chunk, item_event
from memory.common.db.models.events import CAUSING_EVENT, caused_by_event
from memory.common.discord import job_id_of, notify_task_failure
from memory.common.metrics import record_metric

# TaskPredicate is the common base for Celery's flow-control exceptions
# (Retry, Reject, Ignore). They subclass Exception, so a broad `except
# Exception` would catch and log them as errors — wrong: they're not
# failures, they're control flow. Using the base class auto-covers any
# future predicate Celery adds.

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=SourceItem)


def chunk_ids_by_collection(chunks: Iterable[Chunk]) -> dict[str, list[str]]:
    """Group chunk ids by the Qdrant collection each chunk is stored in, which
    need not be its item's modality (observations live in semantic/temporal)."""
    grouped: dict[str, list[str]] = defaultdict(list)
    for chunk in chunks:
        if chunk.id and chunk.collection_name:
            grouped[chunk.collection_name].append(str(chunk.id))
    return grouped


def delete_vectors(ids_by_collection: dict[str, list[str]]) -> None:
    """Delete points from each collection. Raises IOError on the first failure."""
    if not ids_by_collection:
        return
    client = qdrant.get_qdrant_client()
    for collection, ids in ids_by_collection.items():
        qdrant.delete_points(client, collection, ids)


def delete_chunk_vectors(chunks: Iterable[Chunk]) -> None:
    """Delete the chunks' points from their own collections. Raises IOError."""
    delete_vectors(chunk_ids_by_collection(chunks))


def clear_item_chunks(item: SourceItem, session: DBSession) -> int:
    """
    Delete all chunks for a source item from both Qdrant and PostgreSQL.

    Args:
        item: The source item whose chunks should be deleted
        session: Database session

    Returns:
        Number of chunks deleted

    Raises:
        IOError: Qdrant refused the delete. The rows stay, as dropping them
            would orphan their vectors as duplicate search results.
    """
    if not item.chunks:
        return 0

    count = len(item.chunks)
    delete_chunk_vectors(item.chunks)

    # Delete from PostgreSQL. Iterate a snapshot — `item.chunks` is the
    # backing collection of the relationship, and the delete-orphan cascade
    # mutates it as we iterate.
    for chunk in list(item.chunks):
        session.delete(chunk)

    session.flush()
    # Drop the in-memory collection so a subsequent assignment like
    # `item.chunks = new_chunks` doesn't re-process the already-deleted
    # instances (which would raise InvalidRequestError: "Instance has been
    # deleted").
    session.expire(item, ["chunks"])
    logger.debug(f"Deleted {count} chunks for {item.__class__.__name__} {item.id}")
    return count


# Configuration for which task parameters to log in metrics
# Keys are function names, values are lists of parameter names to capture
TASK_LOGGED_PARAMS: dict[str, list[str]] = {
    "sync_account": ["account_id"],
    "process_message": ["account_id", "message_id"],
    "sync_lesswrong": ["since_date"],
    "sync_github_repo": ["repo_id"],
    "sync_google_account": ["account_id"],
    "sync_calendar_account": ["account_id"],
    # Add more tasks as needed
}


def find_readable_upload(
    session: DBSession,
    model: type[T],
    content_sha256: bytes,
    creator_id: int | None,
    creator_scopes: list[str] | None,
) -> tuple[T | None, bytes]:
    """Dedup an upload onto an item of ``model`` the uploader can read.

    Returns the readable item, or ``None`` and the sha256 to store the new item
    under. Deduping onto an item the uploader can't read would hand them its id
    and metadata, so they get their own copy; sha256 is unique across all items,
    so that copy is keyed on the content hash salted with the uploader's id.
    """
    hashes = [content_sha256]
    if creator_id is not None:
        hashes.append(hashlib.sha256(content_sha256 + f":{creator_id}".encode()).digest())
    candidates = session.query(model).filter(model.sha256.in_(hashes))
    access_filter = uploader_access_filter(session, creator_id, creator_scopes)
    readable = apply_access_filter_to_query(candidates, access_filter).first()
    if readable is not None:
        return readable, readable.sha256
    hidden_own = (
        session.query(model)
        .filter(
            model.sha256 == content_sha256,
            model.sensitivity == "hidden",
            model.creator_id == creator_id,
        )
        .first()
    )
    if hidden_own is not None:
        # The salted hash is for someone else's copy, not a way back for an
        # item its owner hid.
        raise ValueError("This file was uploaded before and has been hidden")
    taken = {
        sha for (sha,) in session.query(SourceItem.sha256).filter(SourceItem.sha256.in_(hashes))
    }
    free = [sha for sha in hashes if sha not in taken]
    if not free:
        raise ValueError("This file was uploaded before and has been hidden")
    return None, free[0]


def check_content_exists(
    session: DBSession,
    model_class: type[T],
    **kwargs: Any,
) -> T | None:
    """
    Check if content already exists in the database.

    Searches for existing content by any of the provided attributes
    (typically URL, file_path, or SHA256 hash).
    Uses OR logic - returns content if ANY attribute matches.

    Args:
        session: Database session for querying
        model_class: The SourceItem model class to search in
        **kwargs: Attribute-value pairs to search for

    Returns:
        Existing SourceItem if found, None otherwise
    """
    # Return None if no search criteria provided
    if not kwargs:
        return None

    filters = []
    for key, value in kwargs.items():
        if hasattr(model_class, key):
            filters.append(getattr(model_class, key) == value)

    # Return None if none of the provided attributes exist on the model
    if not filters:
        return None

    # Use OR logic to find content matching any of the provided attributes
    query = session.query(model_class).filter(or_(*filters))
    return query.first()


def create_content_hash(content: str | bytes, *additional_data: str) -> bytes:
    """
    Create SHA256 hash from content and optional additional data.

    Args:
        content: Primary content to hash (str or bytes)
        *additional_data: Additional strings to include in the hash

    Returns:
        SHA256 hash digest as bytes
    """
    if isinstance(content, bytes):
        hash_input = content + "".join(additional_data).encode()
    else:
        hash_input = (content + "".join(additional_data)).encode()
    return hashlib.sha256(hash_input).digest()


def embed_source_item(
    source_item: SourceItem, before_embed: Callable[[], None] = lambda: None
) -> int:
    """
    Generate embeddings for a source item's content.

    Processes the source item through the embedding pipeline, creating
    chunks and their corresponding vector embeddings. Updates the item's
    embed_status based on success, skip, or failure.

    Args:
        source_item: The SourceItem to embed
        before_embed: Run before the embedding API calls (see embedding.embed_source_item)

    Returns:
        Number of successfully embedded chunks

    Side effects:
        - Sets source_item.chunks with generated chunks
        - Sets source_item.embed_status to "QUEUED", "SKIPPED", or "FAILED"
    """
    # Check if content should be embedded (e.g., not too short)
    if not source_item.should_embed:
        source_item.embed_status = "SKIPPED"
        logger.debug(
            f"Skipping embedding for {type(source_item).__name__}: "
            f"{getattr(source_item, 'title', 'unknown')} (should_embed=False)"
        )
        return 0

    try:
        chunks = embedding.embed_source_item(source_item, before_embed)
    except embedding.EmbeddingsNotConfigured:
        # Not the item's fault: retried as soon as a key is set, however long that takes.
        source_item.embed_failed("EmbeddingsNotConfigured", counts=False)
        embedding.warn_not_configured()
        return 0
    except Exception as e:
        error = error_name(e)
        source_item.embed_failed(error)
        logger.warning(
            f"Embedding {type(source_item).__name__} {source_item.id} failed: {error}",
            exc_info=True,
        )
        return 0

    if not chunks:
        source_item.embed_failed("no chunks")
        logger.warning(f"No chunks generated for {type(source_item).__name__} {source_item.id}")
        return 0
    source_item.chunks = chunks
    source_item.embed_status = "QUEUED"
    return len(chunks)


def error_name(e: BaseException) -> str:
    """The exception's type, and its cause's: EmbeddingError wraps Voyage's real error."""
    cause = e.__cause__
    return f"{type(e).__name__}: {type(cause).__name__}" if cause else type(e).__name__


def by_collection(chunks: Sequence[Chunk]) -> dict[str, dict[str, Any]]:
    collections: dict[str, dict[str, list[Any]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for chunk in chunks:
        collection = collections[cast(str, chunk.collection_name)]
        collection["ids"].append(chunk.id)
        collection["vectors"].append(chunk.vector)
        collection["payloads"].append(chunk.item_metadata)
    return collections


def push_chunks_to_qdrant(chunks: Sequence[Chunk]) -> None:
    """Push chunks with their vectors directly to Qdrant.

    This function takes chunks that already have their vector attribute populated,
    avoiding the need to reload them from the database.

    Args:
        chunks: Sequence of Chunk objects with populated vector attributes

    Raises:
        Exception: If the Qdrant upsert operation fails
    """
    if not chunks:
        return

    client = qdrant.get_qdrant_client()
    collections = by_collection(chunks)
    for collection_name, collection in collections.items():
        qdrant.upsert_vectors(
            client=client,
            collection_name=collection_name,
            ids=collection["ids"],
            vectors=collection["vectors"],
            payloads=collection["payloads"],
        )


def push_to_qdrant(source_items: Sequence[SourceItem]):
    """
    Push embeddings to Qdrant vector database.

    Uploads vector embeddings for all source items that have been successfully
    embedded (status "QUEUED") and have chunks available.

    Args:
        source_items: Sequence of SourceItems to process
        collection_name: Name of the Qdrant collection to store vectors in

    Raises:
        Exception: If the Qdrant upsert operation fails

    Side effects:
        - Updates embed_status to "STORED" for successful items
        - Updates embed_status to "FAILED" for failed items
    """
    items_to_process = [
        item
        for item in source_items
        if cast(str, getattr(item, "embed_status", None)) == "QUEUED" and item.chunks
    ]

    if not items_to_process:
        return

    all_chunks = [chunk for item in items_to_process for chunk in item.chunks]
    if not all_chunks:
        return

    try:
        client = qdrant.get_qdrant_client()
        collections = by_collection(all_chunks)
        for collection_name, collection in collections.items():
            qdrant.upsert_vectors(
                client=client,
                collection_name=collection_name,
                ids=collection["ids"],
                vectors=collection["vectors"],
                payloads=collection["payloads"],
            )

        for item in items_to_process:
            item.embed_stored(item.chunks[0].item_metadata)
            logger.debug(
                f"Successfully stored embeddings for: {getattr(item, 'title', 'unknown')}"
            )

    except Exception as e:
        for item in items_to_process:
            item.embed_failed(error_name(e))
        logger.exception("Failed to push embeddings to Qdrant")
        raise


def create_task_result(
    item: SourceItem, status: str, **additional_fields: Any
) -> dict[str, Any]:
    """
    Create standardized task result dictionary.

    Generates a consistent result format for task execution reporting,
    including item metadata and processing status.

    Args:
        item: The processed SourceItem
        status: Processing status string
        **additional_fields: Extra fields to include in the result

    Returns:
        Dictionary with standardized task result format
    """
    return {
        f"{type(item).__name__.lower()}_id": item.id,
        "title": getattr(item, "title", None) or getattr(item, "subject", None),
        "status": status,
        "chunks_count": len(item.chunks),
        "embed_status": item.embed_status,
        **additional_fields,
    }


def process_content_item(
    item: SourceItem,
    session: DBSession,
    changes: list[str] | None = None,
    backfill: bool = False,
    actors: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """
    Execute complete content processing workflow.

    Performs the full pipeline for processing a content item:
    1. Add to database session, flush to get ID, resolve inherited
       access control (so payloads and subscriptions see it), and write
       the item's event
    2. Generate embeddings and chunks
    3. Push embeddings to Qdrant vector store
    4. Commit transaction and return result

    A new item whose sha256 is already stored is dropped by the flush; the
    result is then "already_exists" for the stored item, and nothing is committed.

    Args:
        item: SourceItem to process
        session: Database session for persistence
        changes: What changed, for subscriptions; an empty list writes no event
        backfill: A history import stored the item, which subscriptions don't react to
        actors: Who made each of `changes`, where the ingester knows

    Returns:
        Task result dictionary with processing status and metadata

    Side effects:
        - Adds item to database session
        - Commits database transaction
        - Stores vectors in Qdrant
    """
    status = "failed"
    session.add(item)
    session.flush()
    if item not in session:
        # handle_duplicate_sha256 expunged it.
        stored = session.query(SourceItem).filter(SourceItem.sha256 == item.sha256).first()
        return create_task_result(stored or item, "already_exists")
    item.apply_inherited_access_control()
    if changes != []:
        session.add(item_event(session, item, changes, backfill, actors))

    # An edited item keeps its old chunks until new ones replace them, so a failed
    # re-embed leaves it searchable on its old text.
    old_vectors = chunk_ids_by_collection(item.chunks)
    # Embedding API calls can outlast Postgres' idle_in_transaction_session_timeout,
    # which would kill the connection under the item, so commit before them.
    chunks_count = embed_source_item(item, session.commit)
    session.flush()

    if not chunks_count and item.embed_status != "SKIPPED":
        session.commit()
        return create_task_result(item, "failed", content_length=getattr(item, "size", 0))

    if not chunks_count:
        # Unlike a failure this is the item's new state, and the edit may have
        # removed text that the old chunks, or a summary of it still in a batch,
        # would keep searchable.
        item.chunks = []
        item.summary_requests = []
        session.commit()
        drop_vectors(item, old_vectors)
        return create_task_result(item, "skipped", content_length=getattr(item, "size", 0))

    # Commit DB changes first to ensure chunks are persisted.
    # This prevents orphaned vectors if we push to Qdrant but DB commit fails.
    # Status stays QUEUED to indicate processing is in progress but vectors
    # haven't been pushed to Qdrant yet. If process crashes here, items remain
    # QUEUED and can be retried.
    item.embed_status = "QUEUED"

    # Keep chunks in memory before commit - after commit, SQLAlchemy expires
    # the relationship and reloads from DB, losing the transient vector attribute
    chunks_with_vectors = list(item.chunks)
    session.commit()

    try:
        push_chunks_to_qdrant(chunks_with_vectors)
        status = "processed"
        item.embed_stored(chunks_with_vectors[0].item_metadata)
        logger.debug(
            f"Successfully processed {type(item).__name__}: {getattr(item, 'title', 'unknown')} ({chunks_count} chunks embedded)"
        )
    except Exception as e:
        status = "failed"
        item.embed_failed(error_name(e))
        logger.exception("Failed to push embeddings to Qdrant")
    session.commit()
    drop_vectors(item, old_vectors)
    return create_task_result(item, status, content_length=getattr(item, "size", 0))


def drop_vectors(item: SourceItem, vectors: dict[str, list[str]]) -> None:
    """Delete vectors whose chunk rows were already committed away; left alone
    they would take search slots until the daily sweep."""
    try:
        delete_vectors(vectors)
    except IOError:
        logger.warning("Could not delete the old vectors of item %s", item.id)


def extract_task_params(
    func: Callable, args: tuple, kwargs: dict
) -> dict[str, Any]:
    """Extract parameters to log based on TASK_LOGGED_PARAMS config."""
    param_names = TASK_LOGGED_PARAMS.get(func.__name__, [])
    if not param_names:
        return {}

    try:
        sig = inspect.signature(func)
        bound = sig.bind(*args, **kwargs)
        bound.apply_defaults()
        all_params = dict(bound.arguments)
    except Exception:
        return {}

    return {k: v for k, v in all_params.items() if k in param_names}


def get_celery_task_name(func: Callable, args: tuple) -> str:
    """Get the full Celery task name for metric recording.

    Tries (in order):
    1. celery.current_task.name - works for both bound and unbound tasks
    2. self.name for bound tasks (first arg has .request attribute)
    3. func.__name__ as fallback
    """
    from celery import current_task

    if current_task and hasattr(current_task, "name") and current_task.name is not None:
        return cast(str, current_task.name)

    task_self = args[0] if args and hasattr(args[0], "request") else None
    if task_self and hasattr(task_self, "name"):
        return task_self.name

    return func.__name__


_R = TypeVar("_R")


def safe_task_execution(
    func: Callable[..., _R],
) -> Callable[..., _R]:
    """
    Decorator for safe task execution with comprehensive error handling and metrics.

    Wraps task functions to:
    - Record execution timing and status to metrics
    - Log exceptions and notify on failures
    - Allow Celery to handle retries
    - Link the item events the task writes to the raw event named by a
      ``caused_by`` kwarg (else the enclosing task's), which the task itself never sees

    Note: This decorator has its own metric recording rather than using the @profile
    decorator from memory.common.metrics because Celery tasks require:
    - Extraction of Celery-specific context (queue name, retry count from task.request)
    - Integration with task failure notifications (notify_task_failure)
    - Handling of bound tasks (first arg is self with request attribute)
    The @profile decorator is designed for general functions and doesn't have access
    to Celery's runtime context.

    Args:
        func: Task function to wrap

    Returns:
        Wrapped function that records metrics, logs exceptions, and re-raises for retry

    Example:
        @app.task(bind=True)
        @safe_task_execution
        def my_task(self, arg1, arg2):
            # Task implementation
            return {"status": "success"}
    """
    from functools import wraps

    @wraps(func)
    def wrapper(*args, **kwargs) -> _R:
        start_time = time.perf_counter()
        status = "success"
        error_message = ""

        try:
            with caused_by_event(kwargs.pop("caused_by", None) or CAUSING_EVENT.get()):
                return func(*args, **kwargs)
        except Retry:
            # Celery scheduled a retry — task is in-progress, not done. Record
            # as a separate metric status so retry attempts don't masquerade
            # as fast successes in dashboards.
            status = "retry"
            raise
        except TaskPredicate:
            # Reject (workflow drop) and Ignore (silent skip) are terminal-
            # by-design — count them as success-shaped. (Retry above is the
            # only flow-control exception that's *not* terminal.)
            raise
        except Exception as e:
            status = "failure"
            error_message = str(e)
            logger.exception(f"Task {func.__name__} failed")

            # Check if this is a bound task and if retries are exhausted
            task_self = args[0] if args and hasattr(args[0], "request") else None
            is_final_retry = (
                task_self
                and hasattr(task_self, "request")
                and task_self.request.retries >= task_self.max_retries
            )

            # Notify on final failure only
            if is_final_retry or task_self is None:
                notify_task_failure(
                    task_name=func.__name__,
                    error_type=type(e).__name__,
                    task_id=getattr(task_self.request, "id", None) if task_self else None,
                    job_id=job_id_of(kwargs),
                )

            # Re-raise to allow Celery retries
            raise
        finally:
            duration_ms = (time.perf_counter() - start_time) * 1000
            labels = extract_task_params(func, args, kwargs)

            # Include error info in labels for failed tasks (truncated to
            # avoid bloating the metrics table with full stack traces)
            if status == "failure" and error_message:
                labels["error"] = error_message[:500]

            # Try to get queue name from Celery task
            task_self = args[0] if args and hasattr(args[0], "request") else None
            if task_self and hasattr(task_self, "request"):
                request = task_self.request
                if hasattr(request, "delivery_info") and request.delivery_info:
                    queue = request.delivery_info.get("routing_key")
                    if queue:
                        labels["queue"] = queue
                if hasattr(request, "retries"):
                    labels["retry_count"] = request.retries

            metric_name = get_celery_task_name(func, args)

            # Wrap metric recording to avoid masking original exceptions
            try:
                record_metric(
                    metric_type="task",
                    name=metric_name,
                    duration_ms=duration_ms,
                    status=status,
                    labels=labels,
                )
            except Exception as metric_err:
                logger.warning(f"Failed to record metric for {metric_name}: {metric_err}")

    return wrapper
