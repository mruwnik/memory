import hashlib
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock, PropertyMock, patch

import pytest
from memory.common import content_processing, settings

from memory.common.db.models import (
    AgentObservation,
    BlogPost,
    Chunk,
    ChatMessage,
    EmailAttachment,
    ForumPost,
    MailMessage,
    SourceItem,
    SummaryRequest,
)
from memory.common.embedding import EmbeddingError, EmbeddingsNotConfigured
from memory.common.content_processing import (
    check_content_exists,
    clear_item_chunks,
    create_content_hash,
    create_task_result,
    embed_source_item,
    process_content_item,
    push_to_qdrant,
    safe_task_execution,
    by_collection,
)
from tests.conftest import item_events


@pytest.fixture
def mock_uuid4():
    ids = (f"00000000-0000-0000-0000-000000000{i:04d}" for i in range(1, 1000))
    with patch("uuid.uuid4", side_effect=ids):
        yield


@pytest.fixture
def sample_mail_message():
    """Create a standard MailMessage for testing."""
    return MailMessage(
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


@pytest.fixture
def sample_chunks():
    """Create sample chunks for testing."""
    return [
        Chunk(
            id="00000000-0000-0000-0000-000000000001",
            content="chunk 1 content",
            embedding_model="test-model",
        ),
        Chunk(
            id="00000000-0000-0000-0000-000000000002",
            content="chunk 2 content",
            embedding_model="test-model",
        ),
    ]


@pytest.fixture
def mock_chunk():
    """Create a mock chunk with required attributes."""
    chunk = MagicMock()
    chunk.id = "00000000-0000-0000-0000-000000000001"
    chunk.vector = [0.1] * 1024
    chunk.item_metadata = {"source_id": 1, "tags": ["test"]}
    chunk.collection_name = "mail"
    return chunk


@pytest.mark.parametrize(
    "search_attr,search_value,expected_found",
    [
        ("sha256", b"test_hash" + bytes(24), True),
        ("message_id", "<test@example.com>", True),
        ("nonexistent_attr", "value", False),
        ("sha256", b"different_hash" + bytes(24), False),
    ],
)
def test_check_content_exists(
    db_session, sample_mail_message, search_attr, search_value, expected_found
):
    db_session.add(sample_mail_message)
    db_session.commit()

    result = check_content_exists(
        db_session, MailMessage, **{search_attr: search_value}
    )

    if expected_found:
        assert result is not None
        assert result.id == sample_mail_message.id
    else:
        assert result is None


@pytest.mark.parametrize(
    "search_params,should_find",
    [
        (
            {"sha256": b"test_hash" + bytes(24), "message_id": "<test@example.com>"},
            True,
        ),
        (
            {
                "sha256": b"different_hash" + bytes(24),
                "message_id": "<test@example.com>",
            },
            True,
        ),
        ({"subject": "Test Subject", "sender": "sender@example.com"}, True),
        ({"subject": "Wrong Subject", "sender": "wrong@example.com"}, False),
    ],
)
def test_check_content_exists_multiple_attributes(
    db_session, sample_mail_message, search_params, should_find
):
    db_session.add(sample_mail_message)
    db_session.commit()

    result = check_content_exists(db_session, MailMessage, **search_params)

    if should_find:
        assert result is not None
        assert result.id == sample_mail_message.id
    else:
        assert result is None


def test_check_content_exists_no_matches(db_session):
    result = check_content_exists(
        db_session,
        MailMessage,
        sha256=b"nonexistent_hash" + bytes(24),
        message_id="<nonexistent@example.com>",
    )
    assert result is None


@pytest.mark.parametrize(
    "content,additional_data,expected_hash",
    [
        ("test content", (), hashlib.sha256(b"test content").digest()),
        ("test content", ("extra1",), hashlib.sha256(b"test contentextra1").digest()),
        (
            "test content",
            ("extra1", "extra2"),
            hashlib.sha256(b"test contentextra1extra2").digest(),
        ),
        ("", (), hashlib.sha256(b"").digest()),
        ("unicode: 🚀", (), hashlib.sha256("unicode: 🚀".encode()).digest()),
    ],
)
def test_create_content_hash(content, additional_data, expected_hash):
    result = create_content_hash(content, *additional_data)
    assert result == expected_hash


def test_create_content_hash_deterministic():
    content = "test content"
    additional = ("extra1", "extra2")

    hash1 = create_content_hash(content, *additional)
    hash2 = create_content_hash(content, *additional)

    assert hash1 == hash2


@pytest.mark.parametrize(
    "mock_return,expected_count,expected_status",
    [
        ("chunks", 2, "QUEUED"),  # Success case
        ([], 0, "FAILED"),  # No chunks case
        ("exception", 0, "FAILED"),  # Exception case
    ],
)
def test_embed_source_item(
    sample_mail_message, sample_chunks, mock_return, expected_count, expected_status
):
    if mock_return == "chunks":
        mock_value = sample_chunks
    elif mock_return == []:
        mock_value = []
    else:  # exception case
        mock_value = Exception("Embedding failed")

    patch_target = "memory.common.embedding.embed_source_item"

    if mock_return == "exception":
        with patch(patch_target, side_effect=mock_value):
            result = embed_source_item(sample_mail_message)
    else:
        with patch(patch_target, return_value=mock_value):
            result = embed_source_item(sample_mail_message)

    assert result == expected_count
    assert str(sample_mail_message.embed_status) == expected_status
    if mock_return == "chunks":
        assert sample_mail_message.chunks == sample_chunks


def chained(error: Exception, cause: Exception) -> Exception:
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    "error, prior_attempts, expected_error, retry_in",
    [
        (FileNotFoundError("gone.png"), 0, "FileNotFoundError", timedelta(hours=1)),
        (
            chained(EmbeddingError("retries spent"), RuntimeError("429")),
            2,
            "EmbeddingError: RuntimeError",
            timedelta(hours=4),
        ),
    ],
)
def test_embed_failure_schedules_a_backed_off_retry(
    sample_mail_message, error, prior_attempts, expected_error, retry_in
):
    sample_mail_message.embed_attempts = prior_attempts
    before = datetime.now(timezone.utc)

    with patch("memory.common.embedding.embed_source_item", side_effect=error):
        embed_source_item(sample_mail_message)

    assert sample_mail_message.embed_status == "FAILED"
    assert sample_mail_message.embed_attempts == prior_attempts + 1
    assert sample_mail_message.embed_error == expected_error
    assert before + retry_in <= sample_mail_message.embed_retry_at
    assert sample_mail_message.embed_retry_at <= datetime.now(timezone.utc) + retry_in


def test_embed_without_a_voyage_key_spends_no_attempt(sample_mail_message):
    sample_mail_message.embed_attempts = 2

    with patch(
        "memory.common.embedding.embed_source_item",
        side_effect=EmbeddingsNotConfigured(),
    ):
        embed_source_item(sample_mail_message)

    assert sample_mail_message.embed_status == "FAILED"
    assert sample_mail_message.embed_attempts == 2
    assert sample_mail_message.embed_error == "EmbeddingsNotConfigured"
    assert sample_mail_message.embed_retry_at is None


def test_embed_failure_is_logged_with_the_item_and_error_type(
    sample_mail_message, caplog
):
    sample_mail_message.id = 4242

    with patch(
        "memory.common.embedding.embed_source_item",
        side_effect=FileNotFoundError("gone.png"),
    ):
        embed_source_item(sample_mail_message)

    assert [
        (r.levelname, r.getMessage())
        for r in caplog.records
        if r.name == "memory.common.content_processing"
    ] == [("WARNING", "Embedding MailMessage 4242 failed: FileNotFoundError")]


def test_stored_item_forgets_earlier_failures(db_session, qdrant, sample_mail_message):
    sample_mail_message.embed_status = "FAILED"
    sample_mail_message.embed_attempts = 3
    sample_mail_message.embed_error = "EmbeddingError: RuntimeError"
    sample_mail_message.embed_retry_at = datetime.now(timezone.utc)

    result = process_content_item(sample_mail_message, db_session)

    assert result["embed_status"] == "STORED"
    assert (
        sample_mail_message.embed_attempts,
        sample_mail_message.embed_error,
        sample_mail_message.embed_retry_at,
    ) == (0, None, None)


def test_embed_source_item_skipped_when_should_embed_false(sample_mail_message):
    """Test that embed_source_item sets SKIPPED when should_embed returns False."""
    from unittest.mock import PropertyMock

    # Use PropertyMock for safer property patching that won't affect parallel tests
    with patch.object(
        MailMessage, "should_embed", new_callable=PropertyMock, return_value=False
    ):
        result = embed_source_item(sample_mail_message)

    assert result == 0
    assert sample_mail_message.embed_status == "SKIPPED"
    assert sample_mail_message.chunks == []


def test_push_to_qdrant_success(qdrant):
    # Create items with different statuses
    item1 = MailMessage(
        sha256=b"test_hash1" + bytes(23),
        tags=["test"],
        size=100,
        mime_type="message/rfc822",
        embed_status="QUEUED",
        message_id="<test1@example.com>",
        subject="Test Subject 1",
        sender="sender@example.com",
        recipients=["recipient@example.com"],
        content="Test content 1",
        folder="INBOX",
        modality="mail",
    )

    item2 = MailMessage(
        sha256=b"test_hash2" + bytes(23),
        tags=["test"],
        size=100,
        mime_type="message/rfc822",
        embed_status="QUEUED",
        message_id="<test2@example.com>",
        subject="Test Subject 2",
        sender="sender@example.com",
        recipients=["recipient@example.com"],
        content="Test content 2",
        folder="INBOX",
        modality="mail",
    )

    # Create mock chunks
    mock_chunk1 = MagicMock()
    mock_chunk1.id = "00000000-0000-0000-0000-000000000001"
    mock_chunk1.vector = [0.1] * 1024
    mock_chunk1.item_metadata = {"source_id": 1, "tags": ["test"]}
    mock_chunk1.collection_name = "mail"

    mock_chunk2 = MagicMock()
    mock_chunk2.id = "00000000-0000-0000-0000-000000000002"
    mock_chunk2.vector = [0.2] * 1024
    mock_chunk2.item_metadata = {"source_id": 2, "tags": ["test"]}
    mock_chunk2.collection_name = "mail"

    # Assign chunks directly (bypassing SQLAlchemy relationship)
    item1.chunks = [mock_chunk1]
    item2.chunks = [mock_chunk2]

    push_to_qdrant([item1, item2])

    assert str(item1.embed_status) == "STORED"
    assert str(item2.embed_status) == "STORED"


@pytest.mark.parametrize(
    "item1_status,item1_has_chunks,item2_status,item2_has_chunks,expected_item1_status,expected_item2_status",
    [
        ("RAW", False, "QUEUED", False, "RAW", "QUEUED"),  # Wrong status and no chunks
        ("QUEUED", True, "RAW", False, "STORED", "RAW"),  # Mixed scenarios
    ],
)
def test_push_to_qdrant_no_processing(
    item1_status,
    item1_has_chunks,
    item2_status,
    item2_has_chunks,
    expected_item1_status,
    expected_item2_status,
):
    def create_item(suffix, status, has_chunks):
        item = MailMessage(
            sha256=f"test_hash{suffix}".encode()
            + bytes(24 - len(f"test_hash{suffix}")),
            tags=["test"],
            size=100,
            mime_type="message/rfc822",
            embed_status=status,
            message_id=f"<test{suffix}@example.com>",
            subject=f"Test Subject {suffix}",
            sender="sender@example.com",
            recipients=["recipient@example.com"],
            content=f"Test content {suffix}",
            folder="INBOX",
            modality="mail",
        )
        if has_chunks:
            mock_chunk = MagicMock()
            mock_chunk.id = f"00000000-0000-0000-0000-00000000000{suffix}"
            mock_chunk.vector = [0.1] * 1024
            mock_chunk.item_metadata = {"source_id": int(suffix), "tags": ["test"]}
            mock_chunk.collection_name = "mail"
            item.chunks = [mock_chunk]
        else:
            item.chunks = []
        return item

    item1 = create_item("1", item1_status, item1_has_chunks)
    item2 = create_item("2", item2_status, item2_has_chunks)

    with patch("memory.common.content_processing.qdrant.upsert_vectors"):
        push_to_qdrant([item1, item2])

    assert str(item1.embed_status) == expected_item1_status
    assert str(item2.embed_status) == expected_item2_status


def test_push_to_qdrant_exception(sample_mail_message, mock_chunk):
    sample_mail_message.embed_status = "QUEUED"
    sample_mail_message.chunks = [mock_chunk]

    with patch(
        "memory.common.content_processing.qdrant.upsert_vectors",
        side_effect=Exception("Qdrant error"),
    ):
        with pytest.raises(Exception, match="Qdrant error"):
            push_to_qdrant([sample_mail_message])

    assert str(sample_mail_message.embed_status) == "FAILED"


@pytest.mark.parametrize(
    "item_factory,status,additional_fields,expected_id_key",
    [
        (
            lambda: MailMessage(
                id=123,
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
            ),
            "processed",
            {},
            "mailmessage_id",
        ),
        (
            lambda: ChatMessage(
                id=456,
                sha256=b"test_hash" + bytes(24),
                tags=["test"],
                size=100,
                mime_type="text/plain",
                embed_status="FAILED",
                platform="discord",
                channel_id="123456",
                author="user123",
                content="Test chat message",
                modality="chat",
            ),
            "failed",
            {"error": "test error"},
            "chatmessage_id",
        ),
        (
            lambda: BlogPost(
                id=789,
                sha256=b"test_hash" + bytes(24),
                tags=["test"],
                size=100,
                mime_type="text/html",
                embed_status="STORED",
                url="https://example.com/post",
                title="Test Blog Post",
                author="Author Name",
                content="Test blog content",
                modality="blog",
            ),
            "processed",
            {"url": "https://example.com"},
            "blogpost_id",
        ),
    ],
)
def test_create_task_result(item_factory, status, additional_fields, expected_id_key):
    item = item_factory()
    item.chunks = [MagicMock(), MagicMock()]  # Mock 2 chunks

    result = create_task_result(item, status, **additional_fields)

    expected_keys = {expected_id_key, "title", "status", "chunks_count", "embed_status"}
    expected_keys.update(additional_fields.keys())

    assert set(result.keys()) == expected_keys
    assert result["status"] == status
    assert result["chunks_count"] == 2
    assert result["embed_status"] == str(item.embed_status)
    assert result[expected_id_key] == item.id


def test_clear_item_chunks_deletes_vectors_from_each_chunks_collection(
    db_session, qdrant
):
    observation = AgentObservation(
        sha256=b"clear_obs" + bytes(23),
        content="User prefers tea",
        subject="drinks",
        observation_type="preference",
        agent_model="test",
        modality="observation",
    )
    db_session.add(observation)
    db_session.flush()
    embed_source_item(observation)
    push_to_qdrant([observation])
    db_session.flush()
    chunk_ids = [str(c.id) for c in observation.chunks]
    collections = {c.collection_name for c in observation.chunks}
    assert collections >= {"semantic", "temporal"}

    assert clear_item_chunks(observation, db_session) == len(chunk_ids)

    left = [p.id for name in collections for p in qdrant.retrieve(name, ids=chunk_ids)]
    assert left == []
    assert db_session.query(Chunk).filter(Chunk.source_id == observation.id).count() == 0


def test_clear_item_chunks_keeps_the_rows_when_qdrant_refuses(db_session, monkeypatch):
    observation = AgentObservation(
        sha256=b"keep_obs" + bytes(24),
        content="User prefers tea",
        subject="drinks",
        observation_type="preference",
        agent_model="test",
        modality="observation",
    )
    db_session.add(observation)
    db_session.flush()
    embed_source_item(observation)
    db_session.flush()
    count = len(observation.chunks)

    def refuse(chunks):
        raise IOError("qdrant down")

    monkeypatch.setattr(content_processing, "delete_chunk_vectors", refuse)

    # Dropping the rows anyway would orphan their vectors as duplicate search results.
    with pytest.raises(IOError):
        clear_item_chunks(observation, db_session)
    assert db_session.query(Chunk).filter(Chunk.source_id == observation.id).count() == count


def test_reprocessing_an_edited_item_drops_its_old_vectors(db_session, qdrant):
    observation = AgentObservation(
        sha256=b"edit_obs" + bytes(24),
        content="User prefers tea",
        subject="drinks",
        observation_type="preference",
        agent_model="test",
        modality="observation",
    )
    process_content_item(observation, db_session)
    old = [(c.collection_name, str(c.id)) for c in observation.chunks]

    observation.content = "User prefers coffee"
    process_content_item(observation, db_session, changes=["edited"])

    assert [p.id for name, chunk_id in old for p in qdrant.retrieve(name, ids=[chunk_id])] == []
    assert observation.chunks


def make_observation(content: str) -> AgentObservation:
    return AgentObservation(
        sha256=hashlib.sha256(content.encode()).digest(),
        content=content,
        subject="drinks",
        observation_type="preference",
        agent_model="test",
        modality="observation",
    )


@pytest.mark.parametrize(
    "target, failure",
    [
        ("memory.common.embedding.embed_by_model", {"side_effect": EmbeddingError("voyage 5xx")}),
        ("memory.common.embedding.embed_by_model", {"side_effect": EmbeddingsNotConfigured()}),
        ("memory.common.db.models.AgentObservation.data_chunks", {"side_effect": RuntimeError("summariser")}),
        ("memory.common.db.models.AgentObservation.data_chunks", {"return_value": []}),
    ],
    ids=["embedding error", "not configured", "chunking error", "no chunks"],
)
def test_an_edited_item_whose_reembed_fails_keeps_its_old_vectors(db_session, qdrant, target, failure):
    observation = make_observation("User prefers tea")
    process_content_item(observation, db_session)
    old = sorted((c.collection_name, str(c.id)) for c in observation.chunks)

    observation.content = "User prefers coffee"
    with patch(target, **failure):
        process_content_item(observation, db_session, changes=["edited"])

    db_session.expire_all()
    assert sorted((c.collection_name, str(c.id)) for c in observation.chunks) == old
    assert [str(p.id) for name, chunk_id in old for p in qdrant.retrieve(name, ids=[chunk_id])] == [
        chunk_id for _, chunk_id in old
    ]


def test_an_edited_item_too_short_to_embed_drops_its_old_vectors(db_session, qdrant, llm_key):
    # The edit may have removed text the user wants gone, so neither the old chunks nor a
    # summary of the old text still in a batch may keep it searchable.
    observation = make_observation("User prefers tea")
    process_content_item(observation, db_session)
    old = [(c.collection_name, str(c.id)) for c in observation.chunks]
    db_session.add(SummaryRequest(source_id=observation.id, prompt="old text", provider_key_id=llm_key.id))
    db_session.commit()

    observation.content = "tea"
    with patch.object(AgentObservation, "should_embed", new_callable=PropertyMock, return_value=False):
        result = process_content_item(observation, db_session, changes=["edited"])

    db_session.expire_all()
    assert result["status"] == "skipped"
    assert observation.chunks == []
    assert [p.id for name, chunk_id in old for p in qdrant.retrieve(name, ids=[chunk_id])] == []
    assert db_session.query(SummaryRequest).filter_by(source_id=observation.id).all() == []


def test_create_task_result_no_title():
    item = SourceItem(
        id=123,
        sha256=b"test_hash" + bytes(24),
        tags=["test"],
        size=100,
        mime_type="text/plain",
        embed_status="STORED",
        content="Test content",
        modality="text",
    )
    item.chunks = []

    result = create_task_result(item, "processed")

    assert result["title"] is None
    assert result["chunks_count"] == 0


def test_by_collection_empty_chunks():
    result = by_collection([])
    assert result == {}


def test_by_collection_single_chunk():
    chunk = Chunk(
        id="00000000-0000-0000-0000-000000000001",
        content="test content",
        embedding_model="test-model",
        vector=[0.1, 0.2, 0.3],
        item_metadata={"source_id": 1, "tags": ["test"]},
        collection_name="test_collection",
    )

    result = by_collection([chunk])

    assert len(result) == 1
    assert "test_collection" in result
    assert result["test_collection"]["ids"] == ["00000000-0000-0000-0000-000000000001"]
    assert result["test_collection"]["vectors"] == [[0.1, 0.2, 0.3]]
    assert result["test_collection"]["payloads"] == [{"source_id": 1, "tags": ["test"]}]


def test_by_collection_multiple_chunks_same_collection():
    chunks = [
        Chunk(
            id="00000000-0000-0000-0000-000000000001",
            content="test content 1",
            embedding_model="test-model",
            vector=[0.1, 0.2],
            item_metadata={"source_id": 1},
            collection_name="collection_a",
        ),
        Chunk(
            id="00000000-0000-0000-0000-000000000002",
            content="test content 2",
            embedding_model="test-model",
            vector=[0.3, 0.4],
            item_metadata={"source_id": 2},
            collection_name="collection_a",
        ),
    ]

    result = by_collection(chunks)

    assert len(result) == 1
    assert "collection_a" in result
    assert result["collection_a"]["ids"] == [
        "00000000-0000-0000-0000-000000000001",
        "00000000-0000-0000-0000-000000000002",
    ]
    assert result["collection_a"]["vectors"] == [[0.1, 0.2], [0.3, 0.4]]
    assert result["collection_a"]["payloads"] == [{"source_id": 1}, {"source_id": 2}]


def test_by_collection_multiple_chunks_different_collections():
    chunks = [
        Chunk(
            id="00000000-0000-0000-0000-000000000001",
            content="test content 1",
            embedding_model="test-model",
            vector=[0.1, 0.2],
            item_metadata={"source_id": 1},
            collection_name="collection_a",
        ),
        Chunk(
            id="00000000-0000-0000-0000-000000000002",
            content="test content 2",
            embedding_model="test-model",
            vector=[0.3, 0.4],
            item_metadata={"source_id": 2},
            collection_name="collection_b",
        ),
        Chunk(
            id="00000000-0000-0000-0000-000000000003",
            content="test content 3",
            embedding_model="test-model",
            vector=[0.5, 0.6],
            item_metadata={"source_id": 3},
            collection_name="collection_a",
        ),
    ]

    result = by_collection(chunks)

    assert len(result) == 2
    assert "collection_a" in result
    assert "collection_b" in result

    # Check collection_a
    assert result["collection_a"]["ids"] == [
        "00000000-0000-0000-0000-000000000001",
        "00000000-0000-0000-0000-000000000003",
    ]
    assert result["collection_a"]["vectors"] == [[0.1, 0.2], [0.5, 0.6]]
    assert result["collection_a"]["payloads"] == [{"source_id": 1}, {"source_id": 3}]

    # Check collection_b
    assert result["collection_b"]["ids"] == ["00000000-0000-0000-0000-000000000002"]
    assert result["collection_b"]["vectors"] == [[0.3, 0.4]]
    assert result["collection_b"]["payloads"] == [{"source_id": 2}]


@pytest.mark.parametrize(
    "collection_names,expected_collections",
    [
        (["col1", "col1", "col1"], 1),
        (["col1", "col2", "col3"], 3),
        (["col1", "col2", "col1", "col2"], 2),
        (["single"], 1),
    ],
)
def test_by_collection_various_groupings(collection_names, expected_collections):
    chunks = [
        Chunk(
            id=f"00000000-0000-0000-0000-00000000000{i}",
            content=f"test content {i}",
            embedding_model="test-model",
            vector=[float(i)],
            item_metadata={"index": i},
            collection_name=collection_name,
        )
        for i, collection_name in enumerate(collection_names, 1)
    ]

    result = by_collection(chunks)

    assert len(result) == expected_collections
    # Verify all chunks are accounted for
    total_chunks = sum(len(coll["ids"]) for coll in result.values())
    assert total_chunks == len(chunks)


def test_by_collection_with_none_values():
    chunks = [
        Chunk(
            id="00000000-0000-0000-0000-000000000001",
            content="test content",
            embedding_model="test-model",
            vector=None,  # None vector
            item_metadata=None,  # None metadata
            collection_name="test_collection",
        ),
        Chunk(
            id="00000000-0000-0000-0000-000000000002",
            content="test content 2",
            embedding_model="test-model",
            vector=[0.1, 0.2],
            item_metadata={"key": "value"},
            collection_name="test_collection",
        ),
    ]

    result = by_collection(chunks)

    assert len(result) == 1
    assert "test_collection" in result
    assert result["test_collection"]["ids"] == [
        "00000000-0000-0000-0000-000000000001",
        "00000000-0000-0000-0000-000000000002",
    ]
    assert result["test_collection"]["vectors"] == [None, [0.1, 0.2]]
    assert result["test_collection"]["payloads"] == [None, {"key": "value"}]


def test_by_collection_preserves_order():
    chunks = []
    for i in range(5):
        chunks.append(
            Chunk(
                id=f"00000000-0000-0000-0000-00000000000{i}",
                content=f"test content {i}",
                embedding_model="test-model",
                vector=[float(i)],
                item_metadata={"order": i},
                collection_name="ordered_collection",
            )
        )

    result = by_collection(chunks)

    assert len(result) == 1
    assert result["ordered_collection"]["ids"] == [
        f"00000000-0000-0000-0000-00000000000{i}" for i in range(5)
    ]
    assert result["ordered_collection"]["vectors"] == [[float(i)] for i in range(5)]
    assert result["ordered_collection"]["payloads"] == [{"order": i} for i in range(5)]


@pytest.mark.parametrize(
    "embedding_return,qdrant_error,expected_status,expected_embed_status",
    [
        ("success", False, "processed", "STORED"),
        ("success", True, "failed", "FAILED"),
        ("empty", False, "failed", "FAILED"),
    ],
)
def test_process_content_item(
    db_session,
    qdrant,
    mock_uuid4,
    embedding_return,
    qdrant_error,
    expected_status,
    expected_embed_status,
):
    # Create a fresh mail message for each test to avoid fixture contamination
    mail_message = MailMessage(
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

    if embedding_return == "success":
        # Create real Chunk objects to avoid SQLAlchemy issues
        real_chunk = Chunk(
            id="00000000-0000-0000-0000-000000000001",
            content="test chunk content",
            embedding_model="test-model",
            vector=[0.1] * 1024,
            item_metadata={"source_id": 1, "tags": ["test"]},
            collection_name="mail",
        )
        mock_chunks = [real_chunk]
    else:  # empty
        mock_chunks = []

    # Mock the embedding function to return our chunks
    with patch("memory.common.embedding.embed_source_item", return_value=mock_chunks):
        if qdrant_error:
            with patch(
                "memory.common.content_processing.push_chunks_to_qdrant",
                side_effect=Exception("Qdrant error"),
            ):
                result = process_content_item(mail_message, db_session)
        else:
            result = process_content_item(mail_message, db_session)

    assert result["status"] == expected_status
    assert result["embed_status"] == expected_embed_status
    assert result["mailmessage_id"] == mail_message.id

    # Verify database persistence
    db_item = db_session.query(MailMessage).filter_by(id=mail_message.id).first()
    assert db_item is not None
    assert str(db_item.embed_status) == expected_embed_status
    assert item_events(db_session) == [(mail_message.id, "added", None)]


@pytest.mark.parametrize(
    "size, expected_status, expected_embed_status",
    [(100, "processed", "STORED"), (101, "skipped", "SKIPPED")],
)
def test_process_content_item_skips_email_attachment_over_embed_size(
    db_session, qdrant, sample_mail_message, size, expected_status, expected_embed_status
):
    db_session.add(sample_mail_message)
    db_session.flush()
    attachment = EmailAttachment(
        mail_message_id=sample_mail_message.id,
        size=size,
        content="attachment content",
        modality="text",
        sha256=b"attachment" + bytes(22),
        mime_type="text/plain",
        embed_status="RAW",
    )
    chunk = Chunk(
        id="00000000-0000-0000-0000-000000000001",
        content="attachment content",
        embedding_model="test-model",
        vector=[0.1] * 1024,
        item_metadata={"source_id": 1},
        collection_name="text",
    )

    with (
        patch.object(settings, "MAX_ATTACHMENT_EMBED_SIZE", 100),
        patch("memory.common.embedding.embed_source_item", return_value=[chunk]),
    ):
        result = process_content_item(attachment, db_session)

    assert (result["status"], result["embed_status"]) == (
        expected_status,
        expected_embed_status,
    )


@pytest.mark.parametrize(
    "item",
    [
        ForumPost(
            sha256=b"forum" + bytes(27),
            size=100,
            mime_type="text/markdown",
            modality="forum",
            embed_status="RAW",
            url="https://www.lesswrong.com/posts/abc/slow-embed",
            title="Slow embed",
            content="Forum post content long enough to be chunked and embedded.",
        ),
        MailMessage(
            sha256=b"mail" + bytes(28),
            size=100,
            mime_type="message/rfc822",
            modality="mail",
            embed_status="RAW",
            message_id="<slow-embed@example.com>",
            subject="Slow embed",
            sender="sender@example.com",
            recipients=["recipient@example.com"],
            content="Mail content long enough to be chunked and embedded.",
            folder="INBOX",
        ),
    ],
)
@pytest.mark.transactional_db
@pytest.mark.filterwarnings("error::sqlalchemy.exc.SAWarning")
def test_process_content_item_holds_no_transaction_while_embedding(
    db_session, qdrant, mock_voyage_client, item
):
    # Voyage calls can outlast Postgres' idle_in_transaction_session_timeout,
    # which kills the connection and fails the item.
    in_transaction = []

    def embed(chunks, *args, **kwargs):
        in_transaction.append(db_session.in_transaction())
        return Mock(embeddings=[[0.1] * 1024] * len(chunks))

    mock_voyage_client.embed = embed
    mock_voyage_client.multimodal_embed = embed

    result = process_content_item(item, db_session)

    assert result["status"] == "processed"
    assert set(in_transaction) == {False}


def test_safe_task_execution_success():
    """Test that safe_task_execution passes through successful results."""

    @safe_task_execution
    def test_task(arg1, arg2):
        return {"status": "success", "result": arg1 + arg2}

    result = test_task(1, 2)
    assert result["status"] == "success"
    assert result["result"] == 3


def test_safe_task_execution_reraises_exceptions():
    """Test that safe_task_execution logs but re-raises exceptions for Celery retries."""

    @safe_task_execution
    def test_task():
        raise ValueError("Test error message")

    with pytest.raises(ValueError, match="Test error message"):
        test_task()


def test_safe_task_execution_preserves_function_name():
    @safe_task_execution
    def test_function():
        return {"status": "success"}

    # @wraps(func) should preserve the original function name
    assert test_function.__name__ == "test_function"


def test_safe_task_execution_with_kwargs():
    @safe_task_execution
    def task_with_kwargs(arg1, arg2=None, **kwargs):
        return {"status": "success", "arg1": arg1, "arg2": arg2, "kwargs": kwargs}

    result = task_with_kwargs(1, arg2=2, extra="value")
    assert result == {
        "status": "success",
        "arg1": 1,
        "arg2": 2,
        "kwargs": {"extra": "value"},
    }


def test_safe_task_execution_exception_logging(caplog):
    """Exceptions are logged, with their text in the traceback rather than the message."""

    @safe_task_execution
    def failing_task():
        raise RuntimeError("Test runtime error")

    with pytest.raises(RuntimeError, match="Test runtime error"):
        failing_task()

    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert errors == ["Task failing_task failed"]
    assert "RuntimeError: Test runtime error" in caplog.text


def _retry_exc():
    from celery.exceptions import Retry
    return Retry(message="retrying", when=10)


def _reject_exc():
    from celery.exceptions import Reject
    return Reject("rejecting")


def _ignore_exc():
    from celery.exceptions import Ignore
    return Ignore()


@pytest.mark.parametrize(
    "exc_factory, expected_metric_status",
    [
        (_retry_exc, "retry"),
        (_reject_exc, "success"),
        (_ignore_exc, "success"),
    ],
    ids=["Retry", "Reject", "Ignore"],
)
def test_safe_task_execution_passes_celery_control_exceptions(
    exc_factory, expected_metric_status
):
    """Celery's flow-control exceptions are subclasses of Exception but aren't
    failures. The decorator must propagate them without firing
    notify_task_failure, and must record the right metric status (retry for
    Retry, success-shaped for terminal Reject/Ignore).
    """
    target_exc = exc_factory()
    recorded_metrics: list[dict] = []

    @safe_task_execution
    def control_flow_task():
        raise target_exc

    with patch(
        "memory.common.content_processing.notify_task_failure"
    ) as notify, patch(
        "memory.common.content_processing.record_metric",
        side_effect=lambda *a, **kw: recorded_metrics.append(
            {"args": a, "kwargs": kw}
        ),
    ):
        with pytest.raises(type(target_exc)):
            control_flow_task()

    notify.assert_not_called()
    assert recorded_metrics, "metric was not recorded for control exception"
    assert recorded_metrics[-1]["kwargs"]["status"] == expected_metric_status
