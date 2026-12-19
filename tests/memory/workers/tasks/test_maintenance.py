# FIXME: Most of this was vibe-coded
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import patch, call
from typing import cast

import pytest
from celery.backends.database.models import Task as CeleryTaskMeta
from PIL import Image
from sqlalchemy import insert, select, text, update
from sqlalchemy.orm import Session

from memory.common import qdrant as qd
from memory.common.jobs import LOST_JOB_ERROR
from memory.common.people import find_or_create_person
from memory.common.redis_lock import distributed_lock
from memory.common import settings
from memory.parsers.email import parse_email_message
from memory.common.db.models import (
    ACCESS_CONTROLLED_SOURCE_MODELS,
    Chunk,
    DiscordChannel,
    DiscordMessage,
    DiscordServer,
    DiscordUser,
    SourceItem,
    MailMessage,
    EmailAttachment,
    ForumComment,
    ForumPost,
    BlogPost,
    EmailAccount,
    GithubIssue,
    GithubItem,
    Meeting,
    Person,
    Project,
    Task,
    TranscriptAccount,
)
from memory.workers.tasks.maintenance import (
    backfill_search_vectors,
    clean_collection,
    clean_mail_headers,
    reparse_mail_bodies,
    link_mail_senders,
    delete_orphaned_source_items,
    reingest_chunk,
    check_batch,
    reingest_missing_chunks,
    reingest_item,
    reingest_empty_source_items,
    reingest_all_empty_source_items,
    update_metadata_for_item,
    update_metadata_for_source_items,
    update_source_access_control,
    reconcile_access_control,
    get_item_class,
    get_items_for_source,
    _payloads_equal,
)
from memory.common.db.models.source_item import MAX_EMBED_ATTEMPTS
from tests.conftest import item_events, unique_sha256
import memory.workers.tasks.maintenance as maintenance_module

from memory.common.db.models import (
    AuditEvent,
    JobStatus,
    LLMSpend,
    PendingJob,
    TelemetryEvent,
)


@pytest.fixture
def source(db_session):
    s = SourceItem(id=1, modality="text", sha256=b"123")
    db_session.add(s)
    db_session.commit()
    return s


@pytest.fixture
def mock_uuid4():
    i = 0

    def uuid4():
        nonlocal i
        i += 1
        return f"00000000-0000-0000-0000-00000000000{i}"

    with patch("uuid.uuid4", side_effect=uuid4):
        yield


@pytest.fixture
def test_image(mock_file_storage):
    img = Image.new("RGB", (100, 100), color=(73, 109, 137))
    img_path = settings.CHUNK_STORAGE_DIR / "test.png"
    img.save(img_path)
    return img_path


@pytest.fixture(params=["text", "photo"])
def chunk(request, test_image, db_session):
    """Parametrized fixture for chunk configuration"""
    collection = request.param
    if collection == "photo":
        content = None
        file_paths = [str(test_image)]
    else:
        content = "Test content for reingestion"
        file_paths = None

    chunk = Chunk(
        id=str(uuid.uuid4()),
        source=SourceItem(id=1, modality=collection, sha256=b"123"),
        content=content,
        file_paths=file_paths,
        embedding_model="test-model",
        checked_at=datetime(2025, 1, 1),
    )
    db_session.add(chunk)
    db_session.commit()
    return chunk


def test_clean_collection_no_mismatches(db_session, qdrant, source):
    """Test when all Qdrant points exist in the database - nothing should be deleted."""
    # Create chunks in the database
    chunk_ids = [str(uuid.uuid4()) for _ in range(3000)]
    collection = "text"

    # Add chunks to the database
    for chunk_id in chunk_ids:
        db_session.add(
            Chunk(
                id=chunk_id,
                source=source,
                content="Test content",
                embedding_model="test-model",
            )
        )
    db_session.commit()
    qd.ensure_collection_exists(qdrant, collection, 1024)
    qd.upsert_vectors(qdrant, collection, chunk_ids, [[1] * 1024] * len(chunk_ids))

    assert set(chunk_ids) == {
        str(i) for batch in qd.batch_ids(qdrant, collection) for i in batch
    }

    clean_collection(collection)

    # Check that the chunks are still in the database - no points were deleted
    assert set(chunk_ids) == {
        str(i) for batch in qd.batch_ids(qdrant, collection) for i in batch
    }


def test_clean_collection_with_orphaned_vectors(db_session, qdrant, source):
    """Test when there are vectors in Qdrant that don't exist in the database."""
    existing_ids = [str(uuid.uuid4()) for _ in range(3000)]
    orphaned_ids = [str(uuid.uuid4()) for _ in range(3000)]
    all_ids = existing_ids + orphaned_ids
    collection = "text"

    # Add only the existing chunks to the database
    for chunk_id in existing_ids:
        db_session.add(
            Chunk(
                id=chunk_id,
                source=source,
                content="Test content",
                embedding_model="test-model",
            )
        )
    db_session.commit()
    qd.ensure_collection_exists(qdrant, collection, 1024)
    qd.upsert_vectors(qdrant, collection, all_ids, [[1] * 1024] * len(all_ids))

    clean_collection(collection)

    # The orphaned vectors should be deleted
    assert set(existing_ids) == {
        str(i) for batch in qd.batch_ids(qdrant, collection) for i in batch
    }


def test_clean_collection_empty_batches(db_session, qdrant):
    collection = "text"
    qd.ensure_collection_exists(qdrant, collection, 1024)

    clean_collection(collection)

    assert not [i for b in qd.batch_ids(qdrant, collection) for i in b]


def test_reingest_chunk(db_session, qdrant, chunk):
    """Test reingesting a chunk using parameterized fixtures"""
    collection = chunk.source.modality
    qd.ensure_collection_exists(qdrant, collection, 1024)

    start = datetime.now()
    test_vector = [0.1] * 1024
    reingest_chunk(str(chunk.id), collection)

    [vectors] = qd.search_vectors_batch(qdrant, collection, [test_vector], limit=1)
    assert [str(v.id) for v in vectors] == [str(chunk.id)]
    [point] = qdrant.retrieve(collection, ids=[str(chunk.id)])
    assert point.payload == chunk.source.as_payload()
    db_session.refresh(chunk)
    assert chunk.checked_at.isoformat() > start.isoformat()


@pytest.mark.parametrize("chunk", ["text"], indirect=True)
def test_reingest_chunk_without_a_voyage_key_logs_no_error(db_session, qdrant, chunk, monkeypatch, caplog):
    monkeypatch.setattr(settings, "VOYAGE_API_KEY", "")

    reingest_chunk(str(chunk.id), "text")

    assert [r for r in caplog.records if r.name == "memory.workers.tasks.maintenance" and r.levelname == "ERROR"] == []
    db_session.refresh(chunk)
    assert chunk.checked_at is not None


def test_reingest_chunk_not_found(db_session, qdrant):
    """Test when the chunk to reingest doesn't exist."""
    non_existent_id = str(uuid.uuid4())
    collection = "text"

    reingest_chunk(non_existent_id, collection)


def test_reingest_chunk_unsupported_collection(db_session, qdrant, source):
    """Test reingesting with an unsupported collection type."""
    chunk_id = str(uuid.uuid4())
    chunk = Chunk(
        id=chunk_id,
        source=source,
        content="Test content",
        embedding_model="test-model",
    )
    db_session.add(chunk)
    db_session.commit()

    unsupported_collection = "unsupported"
    qd.ensure_collection_exists(qdrant, unsupported_collection, 1024)

    with pytest.raises(
        ValueError, match=f"Unsupported collection {unsupported_collection}"
    ):
        reingest_chunk(chunk_id, unsupported_collection)


def test_check_batch_empty(db_session, qdrant):
    assert check_batch(db_session, []) == {}


@pytest.mark.transactional_db
def test_check_batch(db_session, qdrant):
    modalities = ["text", "photo", "mail"]
    chunks = [
        Chunk(
            id=f"00000000-0000-0000-0000-00000000{m}0{i:02d}",
            source=SourceItem(modality=modality, sha256=f"123{m}{i}".encode()),
            content="Test content",
            file_paths=None,
            embedding_model="test-model",
            collection_name=modality,
            checked_at=datetime(2025, 1, 1),
        )
        for m, modality in enumerate(modalities, start=1)
        for i in range(5)
    ]
    db_session.add_all(chunks)
    db_session.commit()
    start_time = datetime.now()

    for modality in modalities:
        qd.ensure_collection_exists(qdrant, modality, 1024)

    for chunk in chunks[::2]:
        qd.upsert_vectors(qdrant, chunk.source.modality, [str(chunk.id)], [[1] * 1024])

    with patch.object(reingest_chunk, "delay") as mock_reingest:
        stats = check_batch(db_session, chunks)

    assert mock_reingest.call_args_list == [
        call("00000000-0000-0000-0000-000000001001", "text"),
        call("00000000-0000-0000-0000-000000001003", "text"),
        call("00000000-0000-0000-0000-000000002000", "photo"),
        call("00000000-0000-0000-0000-000000002002", "photo"),
        call("00000000-0000-0000-0000-000000002004", "photo"),
        call("00000000-0000-0000-0000-000000003001", "mail"),
        call("00000000-0000-0000-0000-000000003003", "mail"),
    ]
    assert stats == {
        "mail": {"correct": 3, "missing": 2, "total": 5},
        "text": {"correct": 3, "missing": 2, "total": 5},
        "photo": {"correct": 2, "missing": 3, "total": 5},
    }
    db_session.commit()
    # check_batch updates checked_at for *every* chunk it inspects (not only
    # the ones that were found in qdrant) so a chunk waiting in the reingest
    # queue isn't re-dispatched on the next hourly run.
    checked = db_session.scalars(select(Chunk.checked_at)).all()
    assert len(checked) == 15
    assert min(checked).replace(tzinfo=None) > start_time


@pytest.mark.parametrize("batch_size", [4, 10, 100])
def test_reingest_missing_chunks(db_session, qdrant, batch_size):
    now = datetime.now()
    old_time = now - timedelta(minutes=120)  # Older than the threshold

    modalities = ["text", "photo", "mail"]
    ids_generator = (f"00000000-0000-0000-0000-00000000{i:04d}" for i in range(1000))

    old_chunks = [
        Chunk(
            id=next(ids_generator),
            source=SourceItem(modality=modality, sha256=f"{modality}-{i}".encode()),
            content="Old content",
            file_paths=None,
            embedding_model="test-model",
            collection_name=modality,
            checked_at=old_time,
        )
        for modality in modalities
        for i in range(20)
    ]

    recent_chunks = [
        Chunk(
            id=next(ids_generator),
            source=SourceItem(
                modality=modality, sha256=f"recent-{modality}-{i}".encode()
            ),
            content="Recent content",
            file_paths=None,
            embedding_model="test-model",
            collection_name=modality,
            checked_at=now,
        )
        for modality in modalities
        for i in range(5)
    ]

    db_session.add_all(old_chunks + recent_chunks)
    db_session.commit()

    for modality in modalities:
        qd.ensure_collection_exists(qdrant, modality, 1024)

    for chunk in old_chunks[::2]:
        qd.upsert_vectors(qdrant, chunk.source.modality, [str(chunk.id)], [[1] * 1024])

    with patch.object(reingest_chunk, "delay", reingest_chunk):
        result = reingest_missing_chunks(batch_size=batch_size, minutes_ago=60)

    assert result == {
        "photo": {"correct": 10, "missing": 10, "total": 20},
        "mail": {"correct": 10, "missing": 10, "total": 20},
        "text": {"correct": 10, "missing": 10, "total": 20},
    }

    db_session.commit()
    # All the old chunks should be reingested
    client = qd.get_qdrant_client()
    for modality in modalities:
        qdrant_ids = [
            i for b in qd.batch_ids(client, modality, batch_size=1000) for i in b
        ]
        db_ids = [str(c.id) for c in old_chunks if c.source.modality == modality]
        assert set(qdrant_ids) == set(db_ids)


@pytest.mark.parametrize("item_type", ["mail_message", "blog_post"])
@pytest.mark.transactional_db
def test_reingest_item_success(db_session, qdrant, item_type):
    """Test successful reingestion of an item with existing chunks."""
    if item_type == "mail_message":
        item = MailMessage(
            sha256=b"test_hash" + bytes(24),
            tags=["test"],
            size=100,
            mime_type="message/rfc822",
            embed_status="STORED",
            message_id="<test@example.com>",
            subject="Test Subject",
            sender="sender@example.com",
            recipients=["recipient@example.com"],
            content="Test content for reingestion",
            folder="INBOX",
            modality="mail",
        )
    else:  # blog_post
        item = BlogPost(
            sha256=b"test_hash" + bytes(24),
            tags=["test"],
            size=100,
            mime_type="text/html",
            embed_status="STORED",
            url="https://example.com/post",
            title="Test Blog Post",
            author="Author Name",
            content="Test blog content for reingestion",
            modality="blog",
        )

    db_session.add(item)
    db_session.flush()

    # Add some chunks to the item
    chunk_ids = [str(uuid.uuid4()) for _ in range(3)]
    chunks = [
        Chunk(
            id=chunk_id,
            source=item,
            content=f"Test chunk content {i}",
            collection_name=item.modality,
            embedding_model="test-model",
        )
        for i, chunk_id in enumerate(chunk_ids)
    ]
    db_session.add_all(chunks)
    db_session.commit()

    # Add vectors to Qdrant
    modality = cast(str, item.modality)
    qd.ensure_collection_exists(qdrant, modality, 1024)
    qd.upsert_vectors(qdrant, modality, chunk_ids, [[1] * 1024] * len(chunk_ids))

    # Verify chunks exist in Qdrant before reingestion
    qdrant_ids_before = {
        str(i) for batch in qd.batch_ids(qdrant, modality) for i in batch
    }
    assert set(chunk_ids).issubset(qdrant_ids_before)

    # Mock the embedding function to return chunks
    with patch("memory.common.embedding.embed_source_item") as mock_embed:
        mock_embed.return_value = [
            Chunk(
                id=str(uuid.uuid4()),
                content="New chunk content 1",
                embedding_model="test-model",
                collection_name=modality,
                vector=[0.1] * 1024,
                item_metadata={"source_id": item.id, "tags": ["test"]},
            ),
            Chunk(
                id=str(uuid.uuid4()),
                content="New chunk content 2",
                embedding_model="test-model",
                collection_name=modality,
                vector=[0.2] * 1024,
                item_metadata={"source_id": item.id, "tags": ["test"]},
            ),
        ]

        result = reingest_item(str(item.id), item_type)

    assert result["status"] == "processed"
    assert result[f"{type(item).__name__.lower()}_id"] == item.id
    assert result["chunks_count"] == 2
    assert result["embed_status"] == "STORED"

    # Verify old chunks were deleted from database
    db_session.refresh(item)
    remaining_chunks = db_session.query(Chunk).filter(Chunk.id.in_(chunk_ids)).all()
    assert len(remaining_chunks) == 0

    # Verify old vectors were deleted from Qdrant
    qdrant_ids_after = {
        str(i) for batch in qd.batch_ids(qdrant, modality) for i in batch
    }
    assert not set(chunk_ids).intersection(qdrant_ids_after)


def test_reingest_item_not_found(db_session):
    """Test reingesting a non-existent item."""
    non_existent_id = "999"
    result = reingest_item(non_existent_id, "mail_message")

    assert result == {"status": "error", "error": f"Item {non_existent_id} not found"}




def test_reingest_item_no_chunks(db_session, qdrant):
    """Test reingesting an item that has no chunks."""
    item = MailMessage(
        sha256=b"test_hash" + bytes(24),
        tags=["test"],
        size=100,
        mime_type="message/rfc822",
        embed_status="RAW",
        message_id="<test@example.com>",
        subject="Test Subject",
        sender="sender@example.com",
        recipients=["recipient@example.com"],
        content="Test content",
        folder="INBOX",
        modality="mail",
    )
    db_session.add(item)
    db_session.commit()

    # Mock the embedding function to return a chunk
    with patch("memory.common.embedding.embed_source_item") as mock_embed:
        mock_embed.return_value = [
            Chunk(
                id=str(uuid.uuid4()),
                content="New chunk content",
                embedding_model="test-model",
                collection_name=item.modality,
                vector=[0.1] * 1024,
                item_metadata={"source_id": item.id, "tags": ["test"]},
            ),
        ]

        result = reingest_item(str(item.id), "mail_message")

    assert result["status"] == "processed"
    assert result["mailmessage_id"] == item.id
    assert result["chunks_count"] == 1
    assert result["embed_status"] == "STORED"


@pytest.mark.parametrize("item_type", ["mail_message", "blog_post"])
def test_reingest_empty_source_items_success(db_session, item_type):
    """Test reingesting empty source items."""
    # Create items with and without chunks
    if item_type == "mail_message":
        empty_items = [
            MailMessage(
                sha256=f"empty_hash_{i}".encode() + bytes(32 - len(f"empty_hash_{i}")),
                tags=["test"],
                size=100,
                mime_type="message/rfc822",
                embed_status="RAW",
                message_id=f"<empty{i}@example.com>",
                subject=f"Empty Subject {i}",
                sender="sender@example.com",
                recipients=["recipient@example.com"],
                content=f"Empty content {i}",
                folder="INBOX",
                modality="mail",
            )
            for i in range(3)
        ]

        item_with_chunks = MailMessage(
            sha256=b"with_chunks_hash" + bytes(16),
            tags=["test"],
            size=100,
            mime_type="message/rfc822",
            embed_status="STORED",
            message_id="<with_chunks@example.com>",
            subject="With Chunks Subject",
            sender="sender@example.com",
            recipients=["recipient@example.com"],
            content="Content with chunks",
            folder="INBOX",
            modality="mail",
        )
    else:  # blog_post
        empty_items = [
            BlogPost(
                sha256=f"empty_hash_{i}".encode() + bytes(32 - len(f"empty_hash_{i}")),
                tags=["test"],
                size=100,
                mime_type="text/html",
                embed_status="RAW",
                url=f"https://example.com/empty{i}",
                title=f"Empty Post {i}",
                author="Author Name",
                content=f"Empty blog content {i}",
                modality="blog",
            )
            for i in range(3)
        ]

        item_with_chunks = BlogPost(
            sha256=b"with_chunks_hash" + bytes(16),
            tags=["test"],
            size=100,
            mime_type="text/html",
            embed_status="STORED",
            url="https://example.com/with_chunks",
            title="With Chunks Post",
            author="Author Name",
            content="Blog content with chunks",
            modality="blog",
        )

    db_session.add_all(empty_items + [item_with_chunks])
    db_session.flush()

    # Add a chunk to the item_with_chunks
    chunk = Chunk(
        id=str(uuid.uuid4()),
        source=item_with_chunks,
        content="Test chunk content",
        embedding_model="test-model",
        collection_name=item_with_chunks.modality,
    )
    db_session.add(chunk)
    db_session.commit()

    with patch.object(reingest_item, "delay") as mock_reingest:
        result = reingest_empty_source_items(item_type)

    assert result == {"status": "success", "items": 3}

    # Verify that reingest_item.delay was called for each empty item
    assert mock_reingest.call_count == 3
    expected_calls = [call(item.id, item_type) for item in empty_items]
    mock_reingest.assert_has_calls(expected_calls, any_order=True)


@pytest.mark.parametrize(
    "embed_status, has_chunks, requeued",
    [
        ("RAW", False, True),
        ("FAILED", False, True),
        # A failed Qdrant push leaves chunks behind but the item unfetchable.
        ("FAILED", True, True),
        ("STORED", False, True),
        ("STORED", True, False),
        # Mail is always worth embedding, so a skip is stale.
        ("SKIPPED", False, True),
    ],
)
def test_reingest_empty_source_items_selection(
    db_session, embed_status, has_chunks, requeued
):
    item = MailMessage(
        sha256=b"selection_hash" + bytes(18),
        tags=["test"],
        size=100,
        mime_type="message/rfc822",
        embed_status=embed_status,
        message_id="<selection@example.com>",
        subject="Subject",
        sender="sender@example.com",
        recipients=["recipient@example.com"],
        content="Content",
        folder="INBOX",
        modality="mail",
    )
    db_session.add(item)
    db_session.flush()
    chunks = [
        Chunk(id=str(uuid.uuid4()), source=item, content="c", embedding_model="m")
    ]
    db_session.add_all(chunks[: int(has_chunks)])
    db_session.commit()

    with patch.object(reingest_item, "delay") as mock_reingest:
        result = reingest_empty_source_items("mail_message")

    assert result == {"status": "success", "items": int(requeued)}
    assert mock_reingest.call_args_list == [call(item.id, "mail_message")][: int(requeued)]


def test_reingest_all_empty_source_items_queues_each_item_once(db_session):
    mail = MailMessage(sha256=unique_sha256("mail"), modality="mail", embed_status="FAILED")
    issue = GithubIssue(sha256=unique_sha256("gh"), modality="github", kind="issue", repo_path="o/r", embed_status="FAILED")
    # A row of a type that has subtypes, as GitHub items stored before the split are.
    legacy = GithubItem(sha256=unique_sha256("gh"), modality="github", kind="issue", repo_path="o/r", embed_status="FAILED")
    db_session.add_all([mail, issue, legacy])
    db_session.commit()

    with (
        patch.object(reingest_empty_source_items, "delay", side_effect=reingest_empty_source_items),
        patch.object(reingest_item, "delay") as mock_reingest,
    ):
        reingest_all_empty_source_items()

    queued = [args[0] for args, _ in mock_reingest.call_args_list]
    assert sorted(queued) == sorted([mail.id, issue.id, legacy.id])


@pytest.mark.parametrize(
    "embed_status, content, embeds, requeued",
    [
        # Skipped before rich embeds counted as text.
        ("SKIPPED", "", [{"type": "rich", "title": "Pull request opened: #12 Fix search"}], True),
        ("SKIPPED", "", [{"type": "link", "title": "Someone else's page about search"}], False),
        ("SKIPPED", "thanks", None, False),
        ("STORED", "", [{"type": "rich", "title": "Pull request opened: #12 Fix search"}], True),
    ],
)
def test_reingest_empty_source_items_requeues_skipped_items_that_would_now_embed(
    db_session, embed_status, content, embeds, requeued
):
    db_session.add_all([DiscordUser(id=5, username="bot"), DiscordChannel(id=2, name="ci", channel_type="text")])
    db_session.flush()
    message = DiscordMessage(
        sha256=unique_sha256(),
        modality="message",
        message_id=10,
        channel_id=2,
        author_id=5,
        sent_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        content=content,
        embeds=embeds,
        embed_status=embed_status,
    )
    db_session.add(message)
    db_session.commit()

    with patch.object(reingest_item, "delay") as mock_reingest:
        result = reingest_empty_source_items("discord_message")

    assert result == {"status": "success", "items": int(requeued)}
    assert mock_reingest.call_args_list == [call(message.id, "discord_message")][: int(requeued)]


PAST = datetime(2000, 1, 1, tzinfo=timezone.utc)
FUTURE = datetime(2999, 1, 1, tzinfo=timezone.utc)


def raw_items_mail(**fields) -> MailMessage:
    return MailMessage(
        sha256=unique_sha256(),
        size=100,
        mime_type="message/rfc822",
        message_id=f"<{uuid.uuid4()}@example.com>",
        subject="Subject",
        sender="sender@example.com",
        recipients=["recipient@example.com"],
        content="Content",
        folder="INBOX",
        modality="mail",
        **fields,
    )


@pytest.mark.parametrize("item_type", [None, "mail_message"])
@pytest.mark.parametrize(
    "embed_status, updated_hours_ago, attempts, retry_at, raw_queued, failed_queued",
    [
        ("RAW", 2, 0, None, True, False),
        # Probably still being embedded by the task that created it.
        ("RAW", 0.5, 0, None, False, False),
        # Failed before any retry was scheduled, e.g. while no Voyage key was set.
        ("FAILED", 0, 0, None, False, True),
        ("FAILED", 0, 3, PAST, False, True),
        ("FAILED", 0, 3, FUTURE, False, False),
        ("FAILED", 0, MAX_EMBED_ATTEMPTS, PAST, False, False),
        # Chunks committed, then the worker died before the Qdrant push finished.
        ("QUEUED", 2, 0, None, False, True),
        ("QUEUED", 0.5, 0, None, False, False),
        # A stuck run counts as an attempt, so an item that kills its worker stops being retried.
        ("QUEUED", 2, 3, FUTURE, False, False),
        ("QUEUED", 2, MAX_EMBED_ATTEMPTS, None, False, False),
        ("STORED", 2, 0, None, False, False),
        ("SKIPPED", 2, 0, None, False, False),
    ],
)
def test_process_raw_items_selection(
    db_session,
    item_type,
    embed_status,
    updated_hours_ago,
    attempts,
    retry_at,
    raw_queued,
    failed_queued,
):
    item = raw_items_mail(
        embed_status=embed_status,
        embed_attempts=attempts,
        embed_retry_at=retry_at,
        inserted_at=datetime(2001, 1, 1, tzinfo=timezone.utc),
        updated_at=datetime.now(timezone.utc) - timedelta(hours=updated_hours_ago),
    )
    db_session.add(item)
    db_session.commit()

    with patch.object(reingest_item, "delay") as mock_reingest:
        result = maintenance_module.process_raw_items(item_type=item_type)

    assert result == {"status": "success", "queued": int(raw_queued or failed_queued)}
    sent = [call(item.id, "mail_message", "RAW")][: int(raw_queued)] + [call(item.id, "mail_message")][
        : int(failed_queued)
    ]
    assert mock_reingest.call_args_list == sent


def test_resending_a_stuck_queued_item_counts_an_attempt(db_session):
    item = raw_items_mail(
        embed_status="QUEUED", embed_attempts=1,
        updated_at=datetime.now(timezone.utc) - timedelta(hours=2),
    )
    db_session.add(item)
    db_session.commit()

    with patch.object(reingest_item, "delay"):
        maintenance_module.process_raw_items()

    db_session.refresh(item)
    assert item.embed_attempts == 2
    assert item.embed_retry_at is not None and item.embed_retry_at > datetime.now(timezone.utc)


def test_process_raw_items_retries_newest_failures_first(db_session):
    now = datetime.now(timezone.utc)
    items = [
        raw_items_mail(embed_status="FAILED", inserted_at=now - timedelta(hours=hours_ago))
        for hours_ago in [40, 2, 20]
    ]
    db_session.add_all(items)
    db_session.commit()

    with patch.object(reingest_item, "delay") as mock_reingest:
        maintenance_module.process_raw_items(batch_size=2)

    assert mock_reingest.call_args_list == [
        call(items[1].id, "mail_message"),
        call(items[2].id, "mail_message"),
    ]


def test_process_raw_items_does_not_requeue_a_retry_still_waiting_in_the_queue(db_session):
    item = raw_items_mail(embed_status="FAILED", embed_attempts=2)
    db_session.add(item)
    db_session.commit()

    with patch.object(reingest_item, "delay") as mock_reingest:
        maintenance_module.process_raw_items()
        maintenance_module.process_raw_items()

    assert mock_reingest.call_args_list == [call(item.id, "mail_message")]


def test_process_raw_items_waits_for_a_voyage_key(db_session, monkeypatch):
    monkeypatch.setattr(settings, "VOYAGE_API_KEY", "")
    item = raw_items_mail(embed_status="FAILED")
    db_session.add(item)
    db_session.commit()

    with patch.object(reingest_item, "delay") as mock_reingest:
        result = maintenance_module.process_raw_items()

    assert result == {"status": "skipped", "reason": "embeddings not configured"}
    assert mock_reingest.call_args_list == []




def test_reingest_missing_chunks_checks_only_the_given_collection(db_session, qdrant):
    old = datetime.now() - timedelta(days=2)
    chunks = [
        Chunk(
            id=f"00000000-0000-0000-0000-000000000{n}{i:02d}",
            source=SourceItem(modality=modality, sha256=f"only-{modality}-{i}".encode()),
            content="c",
            embedding_model="test-model",
            collection_name=modality,
            checked_at=old,
        )
        for n, modality in enumerate(["text", "mail"], start=1)
        for i in range(3)
    ]
    db_session.add_all(chunks)
    db_session.commit()
    for modality in ["text", "mail"]:
        qd.ensure_collection_exists(qdrant, modality, 1024)

    with patch.object(reingest_chunk, "delay") as mock_reingest:
        result = reingest_missing_chunks(batch_size=2, collection="text", minutes_ago=60)

    assert result == {"text": {"missing": 3, "correct": 0, "total": 3}}
    assert {c.args[1] for c in mock_reingest.call_args_list} == {"text"}


def test_reingest_missing_chunks_no_chunks(db_session):
    assert reingest_missing_chunks() == {}


@pytest.mark.parametrize(
    "payload1,payload2,expected",
    [
        # Identical payloads
        (
            {"tags": ["a", "b"], "source_id": 1, "title": "Test"},
            {"tags": ["a", "b"], "source_id": 1, "title": "Test"},
            True,
        ),
        # Different tag order (should be equal)
        (
            {"tags": ["a", "b"], "source_id": 1},
            {"tags": ["b", "a"], "source_id": 1},
            True,
        ),
        # Different tags
        (
            {"tags": ["a", "b"], "source_id": 1},
            {"tags": ["a", "c"], "source_id": 1},
            False,
        ),
        # Different non-tag fields
        ({"tags": ["a"], "source_id": 1}, {"tags": ["a"], "source_id": 2}, False),
        # Missing tags in one payload
        ({"tags": ["a"], "source_id": 1}, {"source_id": 1}, False),
        # Empty tags (should be equal)
        ({"tags": [], "source_id": 1}, {"source_id": 1}, True),
    ],
)
def test_payloads_equal(payload1, payload2, expected):
    """Test the _payloads_equal helper function."""
    assert _payloads_equal(payload1, payload2) == expected


def test_update_metadata_for_item_updates_each_chunk_in_its_own_collection(db_session, qdrant):
    """Chunks need not live in the item's modality collection (an email's attachment
    text sits in doc); each is read and written where it is, and one missing there is an error."""
    item = MailMessage(
        sha256=b"test_hash" + bytes(24),
        tags=["original", "test"],
        size=100,
        mime_type="message/rfc822",
        embed_status="STORED",
        message_id="<test@example.com>",
        subject="Test Subject",
        sender="sender@example.com",
        recipients=["recipient@example.com"],
        content="Test content",
        folder="INBOX",
        modality="mail",
    )
    db_session.add(item)
    db_session.flush()
    stored = {str(uuid.uuid4()): "mail", str(uuid.uuid4()): "doc"}
    missing = {str(uuid.uuid4()): "text"}
    db_session.add_all(
        Chunk(id=chunk_id, source=item, content="chunk", embedding_model="test-model", collection_name=collection)
        for chunk_id, collection in (stored | missing).items()
    )
    db_session.commit()
    for chunk_id, collection in (stored | missing).items():
        qd.ensure_collection_exists(qdrant, collection, 1024)
    for chunk_id, collection in stored.items():
        qd.upsert_vectors(qdrant, collection, [chunk_id], [[1] * 1024], [{"tags": ["existing"], "source_id": item.id}])

    result = update_metadata_for_item(str(item.id), "mail_message")

    tags = {
        chunk_id: set(qd.get_payloads(qdrant, collection, [chunk_id])[chunk_id]["tags"])
        for chunk_id, collection in stored.items()
    }
    assert (result["status"], result["updated_chunks"], result["errors"]) == ("success", 2, 1)
    assert tags == {chunk_id: {"existing", "original", "test"} for chunk_id in stored}


def test_update_metadata_for_item_no_changes(db_session, qdrant):
    """Test that no updates are made when metadata hasn't changed."""
    item = MailMessage(
        sha256=b"test_hash" + bytes(24),
        tags=["test"],
        size=100,
        mime_type="message/rfc822",
        embed_status="STORED",
        message_id="<test@example.com>",
        subject="Test Subject",
        sender="sender@example.com",
        recipients=["recipient@example.com"],
        content="Test content",
        folder="INBOX",
        modality="mail",
    )
    db_session.add(item)
    db_session.flush()

    chunk_id = str(uuid.uuid4())
    chunk = Chunk(
        id=chunk_id,
        source=item,
        content="Test chunk content",
        embedding_model="test-model",
        collection_name="mail",
    )
    db_session.add(chunk)
    db_session.commit()

    # Setup payload that matches what the item would generate
    item_payload = item.as_payload()
    existing_payload = {chunk_id: item_payload}

    with (
        patch(
            "memory.workers.tasks.maintenance.qdrant.get_payloads"
        ) as mock_get_payloads,
        patch(
            "memory.workers.tasks.maintenance.qdrant.set_payload"
        ) as mock_set_payload,
    ):
        mock_get_payloads.return_value = existing_payload

        result = update_metadata_for_item(str(item.id), "mail_message")

    # Verify no updates were made
    assert result["status"] == "success"
    assert result["updated_chunks"] == 0
    assert result["errors"] == 0

    # Verify set_payload was never called since nothing changed
    mock_set_payload.assert_not_called()


def test_update_metadata_for_item_no_chunks(db_session):
    """Test updating metadata for an item with no chunks."""
    item = MailMessage(
        sha256=b"test_hash" + bytes(24),
        tags=["test"],
        size=100,
        mime_type="message/rfc822",
        embed_status="RAW",
        message_id="<test@example.com>",
        subject="Test Subject",
        sender="sender@example.com",
        recipients=["recipient@example.com"],
        content="Test content",
        folder="INBOX",
        modality="mail",
    )
    db_session.add(item)
    db_session.commit()

    result = update_metadata_for_item(str(item.id), "mail_message")

    assert result["status"] == "success"
    assert result["updated_chunks"] == 0
    assert result["errors"] == 0


def test_update_metadata_for_item_not_found(db_session):
    """Test updating metadata for a non-existent item."""
    non_existent_id = "999"
    result = update_metadata_for_item(non_existent_id, "mail_message")

    assert result == {"status": "error", "error": f"Item {non_existent_id} not found"}




def test_update_metadata_for_item_per_chunk_failure_does_not_abort_loop(
    db_session, qdrant
):
    """A transient failure on one chunk MUST NOT strand the rest with stale payload.

    Pre-fix the try/except wrapped the whole loop, so a single failed
    set_payload call left every chunk after it with stale ``project_id`` /
    ``sensitivity`` — an access-control consistency bug when sources get
    reprojected. The error count was also pegged to 1 regardless of how
    many chunks actually went unprocessed.
    """
    item = MailMessage(
        sha256=b"test_hash" + bytes(24),
        tags=["test"],
        size=100,
        mime_type="message/rfc822",
        embed_status="STORED",
        message_id="<test@example.com>",
        subject="Test Subject",
        sender="sender@example.com",
        recipients=["recipient@example.com"],
        content="Test content",
        folder="INBOX",
        modality="mail",
    )
    db_session.add(item)
    db_session.flush()

    chunk_ids = [str(uuid.uuid4()) for _ in range(5)]
    chunks = [
        Chunk(
            id=chunk_id,
            source=item,
            content=f"Test chunk content {i}",
            embedding_model="test-model",
            collection_name="mail",
        )
        for i, chunk_id in enumerate(chunk_ids)
    ]
    db_session.add_all(chunks)
    db_session.commit()

    payloads = {
        cid: {"tags": ["existing"], "source_id": item.id, "old_field": "x"}
        for cid in chunk_ids
    }

    # Make set_payload fail on the middle chunk only.
    failing_chunk = chunk_ids[2]

    def fake_set_payload(client, collection, chunk_id, payload):
        if chunk_id == failing_chunk:
            raise RuntimeError("simulated qdrant blip")

    with (
        patch(
            "memory.workers.tasks.maintenance.qdrant.get_payloads",
            return_value=payloads,
        ),
        patch(
            "memory.workers.tasks.maintenance.qdrant.set_payload",
            side_effect=fake_set_payload,
        ) as mock_set_payload,
    ):
        result = update_metadata_for_item(str(item.id), "mail_message")

    # All 5 chunks were attempted (the loop did not abort on the failure).
    assert mock_set_payload.call_count == 5
    # 4 succeeded, 1 errored — the dashboard sees the true failure count.
    assert result["status"] == "success"
    assert result["updated_chunks"] == 4
    assert result["errors"] == 1


def test_update_metadata_for_item_setup_failure_returns_error(db_session):
    """Failing get_payloads for the whole item is correctly reported as an error."""
    item = MailMessage(
        sha256=b"test_hash" + bytes(24),
        tags=["test"],
        size=100,
        mime_type="message/rfc822",
        embed_status="STORED",
        message_id="<test@example.com>",
        subject="Test Subject",
        sender="sender@example.com",
        recipients=["recipient@example.com"],
        content="Test content",
        folder="INBOX",
        modality="mail",
    )
    db_session.add(item)
    db_session.flush()

    chunk = Chunk(
        id=str(uuid.uuid4()),
        source=item,
        content="Test chunk content",
        embedding_model="test-model",
        collection_name="mail",
    )
    db_session.add(chunk)
    db_session.commit()

    with patch(
        "memory.workers.tasks.maintenance.qdrant.get_payloads",
        side_effect=RuntimeError("qdrant unreachable"),
    ):
        result = update_metadata_for_item(str(item.id), "mail_message")

    assert result["status"] == "error"
    assert result["errors"] == 1
    assert "qdrant unreachable" in result["error"]


@pytest.mark.parametrize("item_type", ["mail_message", "blog_post"])
def test_update_metadata_for_source_items_success(db_session, item_type):
    """Test updating metadata for all items of a given type."""
    if item_type == "mail_message":
        items = [
            MailMessage(
                sha256=f"test_hash_{i}".encode() + bytes(32 - len(f"test_hash_{i}")),
                tags=["test"],
                size=100,
                mime_type="message/rfc822",
                embed_status="STORED",
                message_id=f"<test{i}@example.com>",
                subject=f"Test Subject {i}",
                sender="sender@example.com",
                recipients=["recipient@example.com"],
                content=f"Test content {i}",
                folder="INBOX",
                modality="mail",
            )
            for i in range(3)
        ]
    else:
        items = [
            BlogPost(
                sha256=f"test_hash_{i}".encode() + bytes(32 - len(f"test_hash_{i}")),
                tags=["test"],
                size=100,
                mime_type="text/html",
                embed_status="STORED",
                url=f"https://example.com/post{i}",
                title=f"Test Blog Post {i}",
                author="Author Name",
                content=f"Test blog content {i}",
                modality="blog",
            )
            for i in range(3)
        ]

    db_session.add_all(items)
    db_session.commit()

    with patch.object(update_metadata_for_item, "delay") as mock_update:
        result = update_metadata_for_source_items(item_type)

    assert result == {"status": "success", "items": 3}

    # Verify that update_metadata_for_item.delay was called for each item
    assert mock_update.call_count == 3
    expected_calls = [call(item.id, item_type) for item in items]
    mock_update.assert_has_calls(expected_calls, any_order=True)


def test_update_metadata_for_source_items_no_items(db_session):
    """Test when there are no items of the specified type."""
    with patch.object(update_metadata_for_item, "delay") as mock_update:
        result = update_metadata_for_source_items("mail_message")

    assert result == {"status": "success", "items": 0}
    mock_update.assert_not_called()




# ====== get_item_class lookup tests ======


@pytest.mark.parametrize(
    "task,args",
    [
        (reingest_item, ("1", "invalid_type")),
        (reingest_empty_source_items, ("invalid_type",)),
        (update_metadata_for_item, ("1", "invalid_type")),
        (update_metadata_for_source_items, ("invalid_type",)),
    ],
)
def test_an_unknown_item_type_fails_the_task(task, args):
    with pytest.raises(ValueError, match="Unsupported item type invalid_type. Available types: .*mail_message"):
        task(*args)


@pytest.mark.parametrize("key, cls", [("mail_message", MailMessage), ("blog_post", BlogPost)])
def test_get_item_class_resolves_polymorphic_identities(key, cls):
    assert get_item_class(key) is cls


def test_get_item_class_rejects_class_names():
    with pytest.raises(ValueError, match="Unsupported item type"):
        get_item_class("MailMessage")


def test_update_source_access_control_persists_to_sql_rows(
    db_session, qdrant, test_user
):
    """update_source_access_control writes the resolved project_id /
    sensitivity onto inherited SQL rows (the BM25/vector-search asymmetry
    fix) while leaving explicit overrides untouched."""
    account_project = Project(title="Account Project", state="open")
    other_project = Project(title="Other Project", state="open")
    db_session.add_all([account_project, other_project])
    db_session.flush()

    account = EmailAccount(
        name="AC Account",
        email_address="ac@example.com",
        imap_server="imap.example.com",
        imap_port=993,
        username="ac@example.com",
        password="pw",
        use_ssl=True,
        folders=["INBOX"],
        tags=[],
        active=True,
        user_id=test_user.id,
        project_id=account_project.id,
        sensitivity="internal",
    )
    db_session.add(account)
    db_session.flush()

    # Inherited message: no project assigned -> should inherit the account's.
    inherited = MailMessage(
        sha256=b"inherited" + bytes(23),
        subject="inherited",
        email_account_id=account.id,
    )
    # Explicit override: pinned to a different project -> must NOT be touched.
    explicit = MailMessage(
        sha256=b"explicit" + bytes(24),
        subject="explicit",
        email_account_id=account.id,
        project_id=other_project.id,
    )
    db_session.add_all([inherited, explicit])
    db_session.commit()

    # Preconditions: the set-listener classified the rows on assignment.
    assert inherited.project_id is None
    assert inherited.project_id_inherited is True
    assert explicit.project_id == other_project.id
    assert explicit.project_id_inherited is False

    result = update_source_access_control(
        "email_account", account.id, account.config_version
    )
    assert result["status"] == "success"

    db_session.refresh(inherited)
    db_session.refresh(explicit)

    # Inherited row now carries the account's resolved values...
    assert inherited.project_id == account_project.id
    assert inherited.sensitivity == "internal"
    assert inherited.project_id_inherited is True
    assert inherited.creator_id == test_user.id
    # ...and the explicit override is left exactly as it was.
    assert explicit.project_id == other_project.id
    assert explicit.project_id_inherited is False
    # Both payloads were just written, so the sweep has nothing left to push.
    assert (inherited.access_payload_stale, explicit.access_payload_stale) == (False, False)


def test_update_source_access_control_reresolves_when_source_moves(
    db_session, qdrant, test_user
):
    """A row whose project_id was previously resolved (inherited=True) is
    re-resolved — not skipped — when the source moves to a new project."""
    project_a = Project(title="Project A", state="open")
    project_b = Project(title="Project B", state="open")
    db_session.add_all([project_a, project_b])
    db_session.flush()

    account = EmailAccount(
        name="Moving Account",
        email_address="move@example.com",
        imap_server="imap.example.com",
        imap_port=993,
        username="move@example.com",
        password="pw",
        use_ssl=True,
        folders=["INBOX"],
        tags=[],
        active=True,
        user_id=test_user.id,
        project_id=project_a.id,
        sensitivity="basic",
    )
    db_session.add(account)
    db_session.flush()

    msg = MailMessage(
        sha256=b"moving" + bytes(26),
        subject="moving",
        email_account_id=account.id,
    )
    db_session.add(msg)
    db_session.commit()

    # First run: resolves to project A.
    update_source_access_control("email_account", account.id, account.config_version)
    db_session.refresh(msg)
    assert msg.project_id == project_a.id
    assert msg.project_id_inherited is True

    # Source moves to project B; bump config_version like the real flow does.
    account.project_id = project_b.id
    account.config_version += 1
    db_session.commit()

    # Second run: the stale inherited value must be re-resolved, not kept.
    update_source_access_control("email_account", account.id, account.config_version)
    db_session.refresh(msg)
    assert msg.project_id == project_b.id
    assert msg.project_id_inherited is True


@pytest.mark.parametrize(
    "server_project, parent_sensitivity",
    [(False, "basic"), (True, "confidential")],
    ids=["server has no project", "server project with confidential parent"],
)
def test_a_thread_message_gets_exactly_its_parent_channels_access(
    db_session, qdrant, server_project, parent_sensitivity
):
    """A thread's messages are filed under its parent channel's project and
    sensitivity, and re-resolve when the parent's access changes."""
    channel_project = Project(title="Channel Project", state="open")
    other_project = Project(title="Server Project", state="open")
    db_session.add_all([channel_project, other_project])
    db_session.flush()
    db_session.add_all([
        DiscordServer(id=1, name="server", project_id=other_project.id if server_project else None),
        DiscordUser(id=5, username="author"),
    ])
    db_session.flush()
    parent = DiscordChannel(id=2, server_id=1, name="general", channel_type="text", sensitivity=parent_sensitivity)
    thread = DiscordChannel(id=3, server_id=1, name="a thread", channel_type="thread", parent_id=2)
    message = DiscordMessage(
        sha256=unique_sha256(), modality="message", content="in the thread", message_id=10,
        channel_id=3, server_id=1, author_id=5, sent_at=datetime.now(timezone.utc),
    )
    db_session.add_all([parent, thread, message])
    db_session.commit()

    parent.project_id = channel_project.id
    db_session.commit()
    update_source_access_control("discord_channel", parent.id, parent.config_version)
    db_session.refresh(message)

    assert (message.project_id, message.sensitivity) == (channel_project.id, parent_sensitivity)


def test_update_source_access_control_crosses_batch_boundary(
    db_session, qdrant, test_user
):
    """>100 inherited items on one source: every row across the 100-item
    batch boundary is resolved. Exercises the per-batch commit and the
    ordered pagination in get_items_for_source."""
    project = Project(title="Batch Project", state="open")
    db_session.add(project)
    db_session.flush()

    account = EmailAccount(
        name="Batch Account",
        email_address="batch@example.com",
        imap_server="imap.example.com",
        imap_port=993,
        username="batch@example.com",
        password="pw",
        use_ssl=True,
        folders=["INBOX"],
        tags=[],
        active=True,
        user_id=test_user.id,
        project_id=project.id,
        sensitivity="basic",
    )
    db_session.add(account)
    db_session.flush()

    n = 150  # > one 100-item batch
    messages = [
        MailMessage(
            sha256=b"batchmsg" + str(i).zfill(24).encode(),
            subject=f"m{i}",
            email_account_id=account.id,
        )
        for i in range(n)
    ]
    db_session.add_all(messages)
    db_session.commit()
    message_ids = [m.id for m in messages]

    result = update_source_access_control(
        "email_account", account.id, account.config_version
    )
    assert result["status"] == "success"
    assert result["updated_items"] == n

    # update_source_access_control wrote through its own session; force the
    # test session to re-read from DB rather than return cached instances.
    db_session.expire_all()
    rows = (
        db_session.query(MailMessage)
        .filter(MailMessage.id.in_(message_ids))
        .all()
    )
    assert len(rows) == n
    # No row skipped or left stale across the batch boundary.
    assert all(r.project_id == project.id for r in rows)
    assert all(r.project_id_inherited is True for r in rows)


def test_update_source_access_control_writes_each_collection_in_one_call(db_session, qdrant, test_user):
    project, account, messages = make_recon_setup(db_session, test_user, 1)
    chunks = [
        Chunk(id=str(uuid.uuid4()), source=messages[0], content="chunk", embedding_model="test-model", collection_name=collection)
        for collection in ("mail", "mail", "mail", "doc")
    ]
    db_session.add_all(chunks)
    db_session.commit()

    with patch("memory.workers.tasks.maintenance.qdrant.set_payloads") as mock_set:
        result = update_source_access_control("email_account", account.id, account.config_version)

    assert {(c.args[1], frozenset(c.args[2])) for c in mock_set.call_args_list} == {
        ("mail", frozenset(str(c.id) for c in chunks[:3])),
        ("doc", frozenset({str(chunks[3].id)})),
    }
    assert (result["updated_chunks"], result["errors"]) == (4, 0)


def test_update_source_access_control_counts_a_failed_collection_and_leaves_the_item_stale(
    db_session, qdrant, test_user
):
    project, account, messages = make_recon_setup(db_session, test_user, 1)
    db_session.add_all(
        Chunk(id=str(uuid.uuid4()), source=messages[0], content="chunk", embedding_model="test-model", collection_name=collection)
        for collection in ("doc", "mail", "mail")
    )
    db_session.commit()

    def set_payloads(client, collection, ids, payload):
        if collection == "mail":
            raise RuntimeError("qdrant blip")

    with patch("memory.workers.tasks.maintenance.qdrant.set_payloads", side_effect=set_payloads):
        result = update_source_access_control("email_account", account.id, account.config_version)

    db_session.expire_all()
    assert (result["updated_chunks"], result["errors"], messages[0].access_payload_stale) == (1, 1, True)


def email_account_with_attachment(db_session, owner, project):
    account = EmailAccount(
        name="Derived",
        email_address="derived@example.com",
        imap_server="imap.example.com",
        imap_port=993,
        username="derived@example.com",
        password="pw",
        use_ssl=True,
        folders=["INBOX"],
        tags=[],
        active=True,
        user_id=owner.id,
        project_id=project.id,
        sensitivity="internal",
    )
    message = MailMessage(sha256=b"derived-msg" + bytes(21), email_account=account)
    attachment = EmailAttachment(
        sha256=b"derived-att" + bytes(21), modality="doc", mail_message=message
    )
    db_session.add_all([message, attachment])
    return account, attachment


def forum_post_with_comment(db_session, owner, project):
    post = ForumPost(
        sha256=b"derived-post" + bytes(20),
        modality="forum",
        creator_id=owner.id,
        project_id=project.id,
        sensitivity="internal",
    )
    comment = ForumComment(
        sha256=b"derived-comment" + bytes(17), modality="forum", comment_id="c1", post=post
    )
    db_session.add_all([post, comment])
    return post, comment


def transcript_account_with_task(db_session, owner, project):
    account = TranscriptAccount(
        user_id=owner.id,
        name="Derived FF",
        provider="fireflies",
        project_id=project.id,
        sensitivity="internal",
    )
    account.api_key = "k"
    meeting = Meeting(sha256=b"derived-meeting" + bytes(17), transcript_account=account)
    task = Task(
        sha256=b"derived-task" + bytes(20), task_title="Follow up", source_item=meeting
    )
    db_session.add_all([meeting, task])
    return account, task


@pytest.mark.parametrize(
    "source_type,make_source",
    [
        ("email_account", email_account_with_attachment),
        ("transcript_account", transcript_account_with_task),
    ],
)
def test_update_source_access_control_resolves_derived_items(
    db_session, qdrant, test_user, source_type, make_source
):
    """Attachments and meeting action items inherit from their parent item,
    so a source's reconciliation must reach them too."""
    project = Project(title="Derived Project", state="open")
    db_session.add(project)
    db_session.flush()
    account, child = make_source(db_session, test_user, project)
    db_session.commit()

    result = update_source_access_control(
        source_type, account.id, account.config_version
    )

    assert result["updated_items"] == 2
    db_session.refresh(child)
    assert (child.project_id, child.sensitivity, child.creator_id) == (
        project.id,
        "internal",
        test_user.id,
    )


def make_recon_setup(db_session, test_user, n_messages):
    """Create a project, an EmailAccount on it, and n inherited MailMessages."""
    project = Project(title="Reconcile Project", state="open")
    db_session.add(project)
    db_session.flush()
    account = EmailAccount(
        name="Recon Account",
        email_address="recon@example.com",
        imap_server="imap.example.com",
        imap_port=993,
        username="recon@example.com",
        password="pw",
        use_ssl=True,
        folders=["INBOX"],
        tags=[],
        active=True,
        user_id=test_user.id,
        project_id=project.id,
    )
    db_session.add(account)
    db_session.flush()
    messages = [
        MailMessage(
            sha256=b"recon" + str(i).zfill(27).encode(),
            subject=f"m{i}",
            email_account_id=account.id,
            embed_status="STORED",
        )
        for i in range(n_messages)
    ]
    db_session.add_all(messages)
    db_session.commit()
    return project, account, messages


def test_reconcile_access_control_full_resolves_all_items(
    db_session, qdrant, test_user
):
    """With no window, the sweep reconciles every source item — inherited
    rows get their project_id resolved onto the SQL row."""
    project, account, messages = make_recon_setup(db_session, test_user, 3)
    assert all(m.project_id is None for m in messages)  # precondition

    result = reconcile_access_control()

    assert result["status"] == "success"
    assert result["reconciled"] == 3
    assert result["changed"] == 3
    for message in messages:
        db_session.refresh(message)
        assert message.project_id == project.id
        assert message.project_id_inherited is True


def test_reconcile_access_control_recent_window_includes_fresh_items(
    db_session, qdrant, test_user
):
    """The recent-window mode reconciles just-ingested items (their
    updated_at is within the window)."""
    project, account, messages = make_recon_setup(db_session, test_user, 2)

    result = reconcile_access_control(updated_within_seconds=3600)

    assert result["reconciled"] == 2
    for message in messages:
        db_session.refresh(message)
        assert message.project_id == project.id


def test_reconcile_access_control_recent_window_excludes_old_items(
    db_session, qdrant, test_user
):
    """An item whose updated_at predates the window is skipped entirely."""
    project, account, messages = make_recon_setup(db_session, test_user, 2)
    # Backdate one item via a Core UPDATE. updated_at is explicit in the SET
    # clause, so onupdate=func.now() does not override it.
    old = datetime.now(timezone.utc) - timedelta(hours=5)
    db_session.execute(
        update(SourceItem)
        .where(SourceItem.id == messages[0].id)
        .values(updated_at=old)
    )
    db_session.commit()

    result = reconcile_access_control(updated_within_seconds=3600)

    assert result["reconciled"] == 1  # only the fresh item examined
    db_session.refresh(messages[0])
    db_session.refresh(messages[1])
    assert messages[0].project_id is None  # excluded -> still inherited NULL
    assert messages[1].project_id == project.id  # included -> resolved


def test_reconcile_access_control_updates_qdrant_payload(
    db_session, qdrant, test_user
):
    """A reconciled item's chunks get their Qdrant payload rewritten with the
    resolved project_id / sensitivity, in one write per collection."""
    project, account, messages = make_recon_setup(db_session, test_user, 1)
    chunks = [
        Chunk(id=str(uuid.uuid4()), source=messages[0], content="chunk", embedding_model="test-model", collection_name=collection)
        for collection in ("mail", "mail", "mail", "doc")
    ]
    db_session.add_all(chunks)
    db_session.commit()

    with patch("memory.workers.tasks.maintenance.qdrant.set_payloads") as mock_set:
        result = reconcile_access_control()

    assert result["changed"] == 1
    written = {(call.args[1], frozenset(call.args[2])) for call in mock_set.call_args_list}
    assert len(mock_set.call_args_list) == 2
    assert written == {
        ("mail", frozenset(str(c.id) for c in chunks[:3])),
        ("doc", frozenset({str(chunks[3].id)})),
    }
    expected = {"project_id": project.id, "sensitivity": "basic", "creator_id": test_user.id, "people": []}
    assert [call.args[3] for call in mock_set.call_args_list] == [expected, expected]


def test_reconcile_access_control_crosses_batch_boundary(
    db_session, qdrant, test_user
):
    """>100 items: the keyset-paginated sweep reconciles every one across
    the batch boundary."""
    n = 150
    project, account, messages = make_recon_setup(db_session, test_user, n)

    result = reconcile_access_control()

    assert result["reconciled"] == n
    assert result["changed"] == n
    rows = (
        db_session.query(MailMessage)
        .filter(MailMessage.id.in_([m.id for m in messages]))
        .all()
    )
    assert len(rows) == n
    assert all(r.project_id == project.id for r in rows)


@pytest.mark.parametrize("second_window", [None, 3600])
def test_reconcile_access_control_writes_qdrant_for_explicit_override(
    db_session, qdrant, test_user, second_window
):
    """An item-level override has no event-driven dispatch, so the sweep lands
    it in Qdrant although ``apply_inherited_access_control`` leaves the row
    alone, and then leaves it be."""
    project, account, messages = make_recon_setup(db_session, test_user, 1)
    msg = messages[0]
    other_project = Project(title="Override Project", state="open")
    db_session.add(other_project)
    db_session.flush()
    # Direct assignment trips the `set` listener -> project_id_inherited=False.
    msg.project_id = other_project.id
    chunk = Chunk(
        id=str(uuid.uuid4()),
        source=msg,
        content="chunk",
        embedding_model="test-model",
        collection_name="mail",
    )
    db_session.add(chunk)
    db_session.commit()
    chunk_id = str(chunk.id)
    assert msg.project_id_inherited is False  # precondition

    with patch("memory.workers.tasks.maintenance.qdrant.set_payloads") as mock_set:
        result = reconcile_access_control()

    assert result["changed"] == 1
    mock_set.assert_called_once()
    _client, collection, point_ids, payload = mock_set.call_args.args
    assert collection == "mail"
    assert point_ids == [chunk_id]
    assert payload == {
        "project_id": other_project.id,
        "sensitivity": "basic",
        "creator_id": test_user.id,
        "people": [],
    }

    # Once landed, the override is not rewritten by later sweeps of either tier.
    with patch("memory.workers.tasks.maintenance.qdrant.set_payloads") as mock_set:
        reconcile_access_control(updated_within_seconds=second_window)
    mock_set.assert_not_called()


def add_mail_chunk(db_session, message) -> Chunk:
    chunk = Chunk(
        id=str(uuid.uuid4()),
        source=message,
        content="chunk",
        embedding_model="test-model",
        collection_name="mail",
    )
    db_session.add(chunk)
    db_session.commit()
    return chunk


def test_reconcile_access_control_retries_a_payload_it_failed_to_write(
    db_session, qdrant, test_user
):
    project, account, messages = make_recon_setup(db_session, test_user, 1)
    add_mail_chunk(db_session, messages[0])

    with patch(
        "memory.workers.tasks.maintenance.qdrant.set_payloads", side_effect=ConnectionError
    ):
        reconcile_access_control()
    db_session.refresh(messages[0])
    assert messages[0].access_payload_stale is True

    with patch("memory.workers.tasks.maintenance.qdrant.set_payloads") as mock_set:
        reconcile_access_control(updated_within_seconds=3600)
    db_session.refresh(messages[0])
    assert (mock_set.call_count, messages[0].access_payload_stale) == (1, False)


def test_reconcile_access_control_writes_the_items_people(db_session, qdrant, test_user):
    project, account, messages = make_recon_setup(db_session, test_user, 1)
    person = Person(identifier="recon-person", display_name="Recon Person")
    messages[0].people = [person]
    add_mail_chunk(db_session, messages[0])

    with patch("memory.workers.tasks.maintenance.qdrant.set_payloads") as mock_set:
        reconcile_access_control()

    assert mock_set.call_args.args[3]["people"] == [person.id]


@pytest.mark.parametrize(
    "embed_status, writes", [("STORED", 1), ("RAW", 0), ("QUEUED", 0), ("FAILED", 0)]
)
def test_reconcile_access_control_writes_only_items_whose_vectors_are_stored(
    db_session, qdrant, test_user, embed_status, writes
):
    """Unstored items have no points to update; their push carries the payload."""
    project, account, messages = make_recon_setup(db_session, test_user, 1)
    messages[0].embed_status = embed_status
    add_mail_chunk(db_session, messages[0])

    with patch("memory.workers.tasks.maintenance.qdrant.set_payloads") as mock_set:
        reconcile_access_control()

    assert mock_set.call_count == writes


@pytest.mark.parametrize("rewrite_payloads", [False, True])
def test_reconcile_access_control_rewrite_payloads_writes_unchanged_items(
    db_session, qdrant, test_user, rewrite_payloads
):
    """Rows the migration backfilled have no SQL change to detect, so their
    payloads get creator_id only from an explicit rewrite."""
    project, account, messages = make_recon_setup(db_session, test_user, 1)
    messages[0].apply_inherited_access_control()
    messages[0].access_payload_stale = False
    db_session.add(
        Chunk(
            id=str(uuid.uuid4()),
            source=messages[0],
            content="chunk",
            embedding_model="test-model",
            collection_name="mail",
        )
    )
    db_session.commit()

    with patch("memory.workers.tasks.maintenance.qdrant.set_payloads") as mock_set:
        reconcile_access_control(rewrite_payloads=rewrite_payloads)

    expected = {"project_id": project.id, "sensitivity": "basic", "creator_id": test_user.id, "people": []}
    assert [c.args[3] for c in mock_set.call_args_list] == [expected] * rewrite_payloads


@pytest.mark.parametrize("rewrite_payloads", [False, True])
@pytest.mark.parametrize("child_age", [timedelta(0), timedelta(hours=5)])
@pytest.mark.parametrize(
    "make_source",
    [email_account_with_attachment, transcript_account_with_task, forum_post_with_comment],
)
def test_reconcile_access_control_propagates_parent_override_to_derived_items(
    db_session, qdrant, test_user, make_source, child_age, rewrite_payloads
):
    """A child outside the window still follows its moved parent, and a
    child the sweep covers itself isn't written a second time."""
    project = Project(title="Derived Project", state="open")
    moved_to = Project(title="Moved", state="open")
    db_session.add_all([project, moved_to])
    db_session.flush()
    _account, child = make_source(db_session, test_user, project)
    db_session.flush()
    parent = child.get_data_source()
    parent.apply_inherited_access_control()
    child.apply_inherited_access_control()
    parent.access_payload_stale = child.access_payload_stale = False
    child.embed_status = "STORED"
    chunk = Chunk(
        id=str(uuid.uuid4()),
        source=child,
        content="chunk",
        embedding_model="test-model",
        collection_name="doc",
    )
    db_session.add(chunk)
    db_session.commit()
    db_session.execute(
        update(SourceItem)
        .where(SourceItem.id == child.id)
        .values(updated_at=datetime.now(timezone.utc) - child_age)
    )
    parent.project_id = moved_to.id
    db_session.commit()

    with patch("memory.workers.tasks.maintenance.qdrant.set_payloads") as mock_set:
        reconcile_access_control(
            updated_within_seconds=3600, rewrite_payloads=rewrite_payloads
        )

    db_session.refresh(child)
    assert (child.project_id, child.creator_id) == (moved_to.id, test_user.id)
    assert [c.args[2:] for c in mock_set.call_args_list] == [
        (
            [str(chunk.id)],
            {
                "project_id": moved_to.id,
                "sensitivity": "internal",
                "creator_id": test_user.id,
                "people": [],
            },
        )
    ]


@pytest.fixture
def taskmeta_table(db_session):
    # Celery creates its result table lazily; alembic ignores it.
    CeleryTaskMeta.__table__.create(db_session.connection(), checkfirst=True)


def add_task_results(session, *rows: tuple[str, int]) -> None:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    session.execute(
        insert(CeleryTaskMeta.__table__),
        [
            {"task_id": task_id, "status": "SUCCESS", "date_done": now - timedelta(days=age)}
            for task_id, age in rows
        ],
    )
    session.commit()


def test_cleanup_old_task_results_deletes_only_expired(db_session, taskmeta_table):
    add_task_results(db_session, ("old", 10), ("recent", 2))

    result = maintenance_module.cleanup_old_task_results(retention_days=7)

    db_session.expire_all()
    assert result["deleted"] == 1
    assert {r.task_id for r in db_session.query(CeleryTaskMeta)} == {"recent"}


def test_cleanup_old_task_results_deletes_across_batches(
    db_session, taskmeta_table, monkeypatch
):
    monkeypatch.setattr(maintenance_module, "RETENTION_DELETE_BATCH_SIZE", 2)
    add_task_results(db_session, *[(f"old-{i}", 10) for i in range(5)])

    result = maintenance_module.cleanup_old_task_results(retention_days=7)

    assert result["deleted"] == 5
    assert db_session.query(CeleryTaskMeta).count() == 0


def test_purge_old_usage_keeps_each_table_to_its_window(db_session, regular_user, monkeypatch):
    monkeypatch.setattr(settings, "USAGE_RETENTION_DAYS", 365)
    monkeypatch.setattr(settings, "TELEMETRY_LOG_RETENTION_DAYS", 30)
    monkeypatch.setattr(settings, "AUDIT_RETENTION_DAYS", 730)
    now = datetime.now(timezone.utc)
    for age in (1, 300, 400, 800):
        at = now - timedelta(days=age)
        db_session.add_all(
            [
                TelemetryEvent(timestamp=at, user_id=regular_user.id, event_type="metric", name=f"t{age}"),
                TelemetryEvent(timestamp=at, user_id=regular_user.id, event_type="span", name=f"span{age}"),
                TelemetryEvent(timestamp=at, user_id=regular_user.id, event_type="log", name=f"log{age}"),
                TelemetryEvent(timestamp=at, user_id=regular_user.id, event_type="log", name="hook_execution_start"),
                LLMSpend(agent=f"s{age}", hour=at, cost_usd=0, calls=1),
                AuditEvent(timestamp=at, action=f"a{age}"),
            ]
        )
    db_session.commit()

    result = maintenance_module.purge_old_usage()

    db_session.expire_all()
    assert result == {
        "telemetry_events": 4 + 4 + 3,
        "telemetry_metrics_rolled_up": 0,
        "llm_spend": 2,
        "audit_events": 1,
    }
    assert sorted(e.name for e in db_session.query(TelemetryEvent)) == [
        "log1", "span1", "span300", "t1", "t300"
    ]
    assert sorted(s.agent for s in db_session.query(LLMSpend)) == ["s1", "s300"]
    assert sorted(a.action for a in db_session.query(AuditEvent)) == ["a1", "a300", "a400"]


def make_job(status: str, age_days: int, **kwargs) -> PendingJob:
    created = datetime.now(timezone.utc) - timedelta(days=age_days)
    return PendingJob(
        job_type="test",
        status=status,
        created_at=created,
        updated_at=created,
        **kwargs,
    )


@pytest.mark.parametrize(
    "status, age_days, kept",
    [
        (JobStatus.COMPLETE.value, 60, False),
        (JobStatus.FAILED.value, 60, False),
        (JobStatus.COMPLETE.value, 5, True),
        (JobStatus.FAILED.value, 5, True),
        (JobStatus.PENDING.value, 60, True),
        # A lost processing job is failed first, then pruned like any failed job.
        (JobStatus.PROCESSING.value, 60, False),
    ],
)
def test_cleanup_old_pending_jobs(db_session, status, age_days, kept):
    job = make_job(status, age_days)
    db_session.add(job)
    db_session.commit()
    job_id = job.id

    maintenance_module.cleanup_old_pending_jobs(retention_days=30)

    db_session.expire_all()
    assert (db_session.get(PendingJob, job_id) is not None) == kept


@pytest.mark.parametrize(
    "status, celery_task_id, started_hours_ago, expected_status",
    [
        (JobStatus.PROCESSING.value, "t", 3, JobStatus.FAILED.value),
        (JobStatus.PROCESSING.value, "t", 1, JobStatus.PROCESSING.value),
        (JobStatus.PENDING.value, "t", 3, JobStatus.PENDING.value),
        # Waiting on a Celery retry that never arrived
        (JobStatus.PENDING.value, "t", 25, JobStatus.FAILED.value),
        # Never dispatched: nothing will ever run it, but it isn't lost either
        (JobStatus.PENDING.value, None, 25, JobStatus.PENDING.value),
        (JobStatus.COMPLETE.value, "t", 3, JobStatus.COMPLETE.value),
    ],
)
def test_cleanup_old_pending_jobs_fails_lost_jobs(
    db_session, status, celery_task_id, started_hours_ago, expected_status
):
    # Created long ago but (re)started recently must count from the start.
    job = make_job(status, 10, celery_task_id=celery_task_id)
    job.updated_at = datetime.now(timezone.utc) - timedelta(hours=started_hours_ago)
    db_session.add(job)
    db_session.commit()
    job_id = job.id

    maintenance_module.cleanup_old_pending_jobs(retention_days=30)

    db_session.expire_all()
    assert cast(PendingJob, db_session.get(PendingJob, job_id)).status == expected_status


def test_cleanup_old_pending_jobs_fails_lost_jobs_across_batches(db_session, monkeypatch):
    monkeypatch.setattr(maintenance_module, "RETENTION_DELETE_BATCH_SIZE", 2)
    db_session.add_all([make_job(JobStatus.PROCESSING.value, 1) for _ in range(5)])
    db_session.commit()

    result = maintenance_module.cleanup_old_pending_jobs(retention_days=30)

    db_session.expire_all()
    assert result["failed_lost"] == 5
    assert {
        (j.status, j.error_message, j.completed_at is not None)
        for j in db_session.query(PendingJob).filter(PendingJob.job_type == "test")
    } == {(JobStatus.FAILED.value, LOST_JOB_ERROR, True)}


@pytest.mark.parametrize(
    "started_hours_ago, expected_status",
    [
        (1, JobStatus.PROCESSING.value),
        (3, JobStatus.FAILED.value),
    ],
)
def test_fail_lost_jobs_allows_twice_the_task_time_limit(
    db_session, started_hours_ago, expected_status
):
    job = make_job(JobStatus.PROCESSING.value, 1)
    job.updated_at = datetime.now(timezone.utc) - timedelta(hours=started_hours_ago)
    db_session.add(job)
    db_session.commit()

    maintenance_module.fail_lost_jobs()

    db_session.expire_all()
    assert cast(PendingJob, db_session.get(PendingJob, job.id)).status == expected_status


def wait_for_lock_waiter(session: Session):
    deadline = time.monotonic() + 10
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    while not session.execute(waiting).scalar():
        assert time.monotonic() < deadline, "fail_lost_jobs never blocked on the row lock"
        session.rollback()
        time.sleep(0.05)


@pytest.mark.transactional_db
def test_fail_lost_jobs_keeps_job_that_completes_concurrently(db_session, db_engine):
    job = make_job(JobStatus.PROCESSING.value, 1)
    job.updated_at = datetime.now(timezone.utc) - timedelta(hours=3)
    db_session.add(job)
    db_session.commit()

    with Session(db_engine) as worker, ThreadPoolExecutor(1) as pool:
        worker.execute(
            update(PendingJob)
            .where(PendingJob.id == job.id)
            .values(status=JobStatus.COMPLETE.value)
        )
        failed = pool.submit(maintenance_module.fail_lost_jobs)
        wait_for_lock_waiter(db_session)
        worker.commit()
        assert failed.result(timeout=10) == 0

    db_session.expire_all()
    assert (
        cast(PendingJob, db_session.get(PendingJob, job.id)).status
        == JobStatus.COMPLETE.value
    )


def test_cleanup_old_pending_jobs_deletes_across_batches(db_session, monkeypatch):
    monkeypatch.setattr(maintenance_module, "RETENTION_DELETE_BATCH_SIZE", 2)
    db_session.add_all([make_job(JobStatus.COMPLETE.value, 60) for _ in range(5)])
    db_session.commit()

    result = maintenance_module.cleanup_old_pending_jobs(retention_days=30)

    # The tracked_task wrapper adds its own running job, which is recent and kept.
    assert result["deleted"] == 5


@pytest.mark.parametrize(
    "use_batch, expected",
    [
        (True, {"status": "success", "batch_ids": ["batch-a", "batch-b"]}),
        (False, {"status": "disabled"}),
    ],
)
def test_submit_summary_batch_reports_each_keys_batch(monkeypatch, use_batch, expected):
    monkeypatch.setattr(settings, "SUMMARIZER_USE_BATCH", use_batch)
    monkeypatch.setattr(
        maintenance_module.summary_batch, "submit_pending", lambda session: ["batch-a", "batch-b"]
    )

    assert maintenance_module.submit_summary_batch() == expected


@pytest.mark.parametrize("batch_size", [1, 1000])
def test_backfill_search_vectors_fills_only_missing(db_session, source, batch_size):
    chunks = [
        Chunk(source=source, content=f"zqxbackfill{i}", embedding_model="m", collection_name="text")
        for i in range(3)
    ]
    files_only = Chunk(source=source, file_paths=["a.png"], embedding_model="m", collection_name="photo")
    db_session.add_all([*chunks, files_only])
    db_session.commit()
    db_session.execute(
        update(Chunk).where(Chunk.id.in_([chunks[0].id, chunks[1].id])).values(search_vector=None)
    )
    db_session.commit()

    assert backfill_search_vectors(batch_size=batch_size) == {"status": "success", "updated": 2}
    assert backfill_search_vectors(batch_size=batch_size) == {"status": "success", "updated": 0}

    vectors = db_session.execute(
        text("SELECT content, search_vector::text FROM chunk ORDER BY content NULLS LAST")
    ).all()
    assert vectors == [
        ("zqxbackfill0", "'zqxbackfill0':1"),
        ("zqxbackfill1", "'zqxbackfill1':1"),
        ("zqxbackfill2", "'zqxbackfill2':1"),
        (None, None),
    ]


def test_delete_orphaned_source_items_removes_rows_and_vectors(db_session, qdrant):
    posts = {}
    for name in ("kept", "orphan"):
        chunk_id = str(uuid.uuid4())
        post = BlogPost(
            sha256=name.encode() + bytes(32 - len(name)), modality="blog", title=name, tags=[]
        )
        db_session.add_all([
            post,
            Chunk(id=chunk_id, source=post, content=name, embedding_model="m", collection_name="blog"),
        ])
        db_session.flush()
        posts[name] = (post.id, chunk_id)
    db_session.commit()
    qd.ensure_collection_exists(qdrant, "blog", 1024)
    chunk_ids = [chunk_id for _, chunk_id in posts.values()]
    qd.upsert_vectors(qdrant, "blog", chunk_ids, [[1] * 1024] * 2, [{}, {}])
    db_session.execute(text("DELETE FROM blog_post WHERE id = :id"), {"id": posts["orphan"][0]})
    db_session.commit()

    assert delete_orphaned_source_items() == {"status": "success", "deleted": 1}
    assert delete_orphaned_source_items() == {"status": "success", "deleted": 0}

    remaining = db_session.scalars(text("SELECT id FROM source_item")).all()
    assert remaining == [posts["kept"][0]]
    assert set(qd.get_payloads(qdrant, "blog", chunk_ids)) == {posts["kept"][1]}
    assert item_events(db_session) == [(posts["orphan"][0], "removed", None)]


def test_link_mail_senders_links_stored_mail_to_the_person_behind_its_from(db_session):
    alice, _ = find_or_create_person(db_session, name="Alice", email="alice@example.com")
    mails = [
        MailMessage(
            sha256=unique_sha256(sender),
            modality="mail",
            sender=sender,
            recipients=["bob@example.com"],
        )
        for sender in ["Alice Smith <alice@example.com>", "Carol <carol@example.com>"]
    ]
    db_session.add_all(mails)
    db_session.commit()

    assert link_mail_senders() == {"status": "success", "linked": 1}

    db_session.expire_all()
    assert [m.people for m in mails] == [[alice], []]
    assert [m.access_payload_stale for m in mails] == [True, False]
    assert link_mail_senders() == {"status": "success", "linked": 0}


def test_clean_mail_headers_decodes_rows_and_strips_address_tags(db_session, qdrant):
    raw_sender = "=?UTF-8?Q?Karolina_Wal=C4=99cik?= <karolina@far.ai>"
    message = MailMessage(
        sha256=b"clean-mail" + bytes(22),
        modality="mail",
        sender=raw_sender,
        subject="=?UTF-8?Q?Cze=C5=9B=C4=87?=",
        recipients=["r@x.com"],
        tags=["work"],
    )
    attachment = EmailAttachment(
        sha256=b"clean-att" + bytes(23),
        modality="doc",
        mail_message=message,
        tags=["email", "work"],
    )
    mail_chunk, doc_chunk = str(uuid.uuid4()), str(uuid.uuid4())
    db_session.add_all(
        [
            message,
            attachment,
            Chunk(id=mail_chunk, source=message, content="m", embedding_model="m", collection_name="mail"),
            Chunk(id=doc_chunk, source=attachment, content="d", embedding_model="m", collection_name="doc"),
        ]
    )
    db_session.commit()
    for collection, chunk_id, tags in [
        ("mail", mail_chunk, ["work", raw_sender, "r@x.com", "summary-tag"]),
        ("doc", doc_chunk, ["email", raw_sender, "work"]),
    ]:
        qd.ensure_collection_exists(qdrant, collection, 1024)
        qd.upsert_vectors(qdrant, collection, [chunk_id], [[1] * 1024], [{"tags": tags, "sender": raw_sender}])

    clean_mail_headers()
    clean_mail_headers()

    db_session.refresh(message)
    assert (message.sender, message.subject) == ("Karolina Walęcik <karolina@far.ai>", "Cześć")
    assert qd.get_payloads(qdrant, "mail", [mail_chunk])[mail_chunk] == {
        "tags": ["work", "summary-tag"],
        "sender": "Karolina Walęcik <karolina@far.ai>",
        "subject": "Cześć",
    }
    assert qd.get_payloads(qdrant, "doc", [doc_chunk])[doc_chunk]["tags"] == ["email", "work"]


def chunk_with_files(db_session, source, *paths):
    chunk = Chunk(
        id=str(uuid.uuid4()),
        source=source,
        file_paths=[str(p) for p in paths],
        embedding_model="test-model",
    )
    db_session.add(chunk)
    db_session.commit()
    return chunk


def write_image(path, age_days=0):
    Image.new("RGB", (4, 4)).save(path, format="PNG")
    stamp = time.time() - age_days * 86400
    os.utime(path, (stamp, stamp))
    return path


@pytest.mark.parametrize(
    "name, age_days, kept",
    [
        ("orphan_0.PNG", 2, False),
        ("orphan_0.webp", 2, False),
        ("orphan_0.PnG", 2, False),
        ("fresh_0.webp", 0, True),
    ],
)
def test_clean_chunk_images_deletes_old_orphans(db_session, name, age_days, kept):
    path = write_image(settings.CHUNK_STORAGE_DIR / name, age_days=age_days)

    maintenance_module.clean_chunk_images()

    assert path.exists() == kept


@pytest.mark.parametrize("name", ["a_0.webp", "b_0.PNG", "c_0.JPEG"])
def test_clean_chunk_images_keeps_referenced_images(db_session, source, name):
    path = write_image(settings.CHUNK_STORAGE_DIR / name, age_days=10)
    chunk_with_files(db_session, source, path)

    maintenance_module.clean_chunk_images()

    assert path.exists()


def test_clean_chunk_images_keeps_images_referenced_through_another_dir(
    db_session, source, tmp_path
):
    path = write_image(settings.CHUNK_STORAGE_DIR / "a_0.webp", age_days=10)
    linked = tmp_path / "linked_chunks"
    linked.symlink_to(settings.CHUNK_STORAGE_DIR)
    chunk_with_files(db_session, source, "/app/memory_files/chunks/a_0.webp")
    other = write_image(settings.CHUNK_STORAGE_DIR / "b_0.webp", age_days=10)
    chunk_with_files(db_session, source, linked / "b_0.webp")

    maintenance_module.clean_chunk_images()

    assert path.exists()
    assert other.exists()


def test_clean_chunk_images_keeps_images_shared_by_chunks(db_session, source):
    shared = write_image(settings.CHUNK_STORAGE_DIR / "a_0.webp", age_days=10)
    first = chunk_with_files(db_session, source, shared)
    chunk_with_files(db_session, source, shared)
    db_session.delete(first)
    db_session.commit()

    maintenance_module.clean_chunk_images()

    assert shared.exists()


def test_clean_chunk_images_carries_on_past_odd_entries(db_session):
    (settings.CHUNK_STORAGE_DIR / "dir_0.webp").mkdir()
    (settings.CHUNK_STORAGE_DIR / "broken_0.webp").symlink_to("/nonexistent/x.webp")
    orphan = write_image(settings.CHUNK_STORAGE_DIR / "orphan_0.webp", age_days=10)

    maintenance_module.clean_chunk_images()

    assert not orphan.exists()
    assert (settings.CHUNK_STORAGE_DIR / "dir_0.webp").is_dir()


def test_clean_chunk_images_skips_while_another_run_holds_the_lock(db_session):
    orphan = write_image(settings.CHUNK_STORAGE_DIR / "orphan_0.webp", age_days=10)

    with distributed_lock(maintenance_module.CLEAN_CHUNK_IMAGES_LOCK, 60):
        result = maintenance_module.clean_chunk_images()

    assert result == {"status": "locked"}
    assert orphan.exists()


@pytest.mark.parametrize("source_type", sorted(ACCESS_CONTROLLED_SOURCE_MODELS))
def test_get_items_for_source_handles_every_access_controlled_source(
    db_session, source_type
):
    """Every source the dispatch listener can name has a branch here, so a
    reconciliation job for it never dies on "Unknown source type"."""
    assert list(get_items_for_source(db_session, source_type, 0)) == []


def test_get_items_for_source_rejects_unknown_source_type(db_session):
    with pytest.raises(ValueError, match="Unknown source type"):
        get_items_for_source(db_session, "not_a_source", 0)


LATIN1_RAW = """From: a@example.com
Subject: Caf\u00e9
Content-Type: text/plain; charset=iso-8859-1
Content-Transfer-Encoding: quoted-printable

Caf=E9 cr=E8me"""


UTF8_8BIT_RAW = """From: a@example.com
Subject: x
Content-Type: text/plain; charset=utf-8
Content-Transfer-Encoding: 8bit

会議は明日です"""


@pytest.mark.parametrize(
    "content, parsed_body, fixed, reparsed",
    [
        # Decoded as UTF-8 before the charset fix.
        (LATIN1_RAW, "Caf\ufffd cr\ufffdme", "Café crème", True),
        # 8bit text above U+00FF came out as raw-unicode-escape text.
        (UTF8_8BIT_RAW, "\\u4f1a\\u8b70\\u306f\\u660e\\u65e5\\u3067\\u3059", "会議は明日です", True),
        # Above U+FFFF, as \UXXXXXXXX.
        (UTF8_8BIT_RAW.replace("会議は明日です", "Thanks \U0001f64f"), "Thanks \\U0001f64f", "Thanks \U0001f64f", True),
        # Already right: no Voyage spend.
        (LATIN1_RAW, "Café crème", "Café crème", False),
    ],
)
def test_reparse_mail_bodies_fixes_mis_decoded_bodies(db_session, content, parsed_body, fixed, reparsed):
    message = MailMessage(sha256=b"reparse" + bytes(25), modality="mail", content=content, parsed_body=parsed_body)
    db_session.add(message)
    db_session.commit()

    with patch.object(reingest_item, "delay") as reingest:
        result = reparse_mail_bodies()

    db_session.refresh(message)
    assert (message.parsed_body, result["reparsed"]) == (fixed, int(reparsed))
    assert reingest.call_args_list == [call(str(message.id), "mail_message")] * reparsed


def test_reparse_mail_bodies_skips_a_message_it_cannot_parse(db_session):
    messages = [
        MailMessage(sha256=bytes([n]) * 32, modality="mail", content=LATIN1_RAW, parsed_body="Caf\ufffd cr\ufffdme")
        for n in (1, 2)
    ]
    db_session.add_all(messages)
    db_session.commit()
    parsed = [RecursionError(), parse_email_message(LATIN1_RAW)]

    with patch.object(reingest_item, "delay"), patch(
        "memory.workers.tasks.maintenance.parse_email_message", side_effect=parsed
    ):
        result = reparse_mail_bodies()

    assert result["reparsed"] == 1


def test_clean_incoming_uploads_removes_only_day_old_staging_files():
    incoming = settings.FILE_STORAGE_DIR / "incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    abandoned, arriving = incoming / "abandoned", incoming / "arriving"
    abandoned.write_bytes(b"x")
    arriving.write_bytes(b"x")
    two_days_ago = time.time() - 2 * 86400
    os.utime(abandoned, (two_days_ago, two_days_ago))

    result = maintenance_module.clean_incoming_uploads()

    assert (result["deleted"], abandoned.exists(), arriving.exists()) == (1, False, True)
    arriving.unlink()
