"""Tests for search result types."""

import pytest
from datetime import datetime, timezone
from unittest.mock import Mock

from memory.api.search.types import SearchResult, chunk_score, elide_content
from memory.common import settings
from memory.common.db.models import (
    BeeperAccount,
    BeeperChat,
    BeeperNetwork,
    Chunk,
    DiscordChannel,
    DiscordMessage,
    DiscordUser,
    CalendarEvent,
    MailMessage,
    Meeting,
    SlackChannel,
    SlackMessage,
    SourceItem,
    Task,
)
from memory.common.db.models.source_items import BeeperMessage


def test_elide_short_content():
    """Short content should not be elided."""
    content = "short text"
    assert elide_content(content, 100) == "short text"


def test_elide_long_content():
    """Long content should be truncated with ellipsis."""
    content = "a" * 150
    result = elide_content(content, 100)
    assert result == "a" * 100 + "..."
    assert len(result) == 103


def test_elide_empty_content():
    """Empty content should return empty."""
    assert elide_content("", 100) == ""


def test_elide_exact_length():
    """Content at exact max length should not be elided."""
    content = "a" * 100
    assert elide_content(content, 100) == content


def mock_chunk(relevance_score: float, content: str = "chunk") -> Mock:
    """Create a mock chunk with given relevance score."""
    chunk = Mock()
    chunk.relevance_score = relevance_score
    chunk.content = content
    chunk.boost = 0.0
    return chunk


def mock_source_item(**kwargs) -> Mock:
    """Create a mock source item."""
    defaults = {
        "id": 1,
        "size": 1000,
        "mime_type": "text/plain",
        "content": "test content",
        "readable_content": "test content",
        "filename": "test.txt",
        "tags": ["tag1", "tag2"],
        "display_contents": {"key": "value"},
        "inserted_at": datetime.now(timezone.utc),
    }
    defaults.update(kwargs)

    source = Mock()
    for key, value in defaults.items():
        setattr(source, key, value)
    return source


def test_search_score_single_chunk():
    """Single chunk should use its relevance score directly."""
    source = mock_source_item()
    chunks = [mock_chunk(0.9)]

    result = SearchResult.from_source_item(source, chunks)
    assert result.search_score == 0.9


def test_search_score_multiple_chunks_uses_max():
    """Multiple chunks should use max of relevance scores.

    Using max finds documents with at least one highly relevant section,
    which is better for 'half-remembered' searches where users recall one detail.
    """
    source = mock_source_item()
    chunks = [
        mock_chunk(0.9),
        mock_chunk(0.7),
        mock_chunk(0.8),
    ]

    result = SearchResult.from_source_item(source, chunks)
    # Max of 0.9, 0.7, 0.8 = 0.9
    assert result.search_score == pytest.approx(0.9)


def test_search_score_empty_chunks():
    """Empty chunk list should result in None or 0 score."""
    source = mock_source_item()
    chunks = []

    result = SearchResult.from_source_item(source, chunks)
    # With no chunks, score should be 0 or None
    assert result.search_score == 0 or result.search_score is None


def test_search_score_not_biased_by_chunk_count():
    """Documents with more chunks should not rank higher by default."""
    source = mock_source_item()

    # Document A: 2 chunks with average score 0.7
    chunks_a = [mock_chunk(0.7), mock_chunk(0.7)]
    result_a = SearchResult.from_source_item(source, chunks_a)

    # Document B: 10 chunks with average score 0.6
    chunks_b = [mock_chunk(0.6) for _ in range(10)]
    result_b = SearchResult.from_source_item(source, chunks_b)

    # A should rank higher than B (0.7 > 0.6)
    assert result_a.search_score is not None
    assert result_b.search_score is not None
    assert result_a.search_score > result_b.search_score


def test_basic_result_fields():
    """Test that basic fields are populated correctly."""
    source = mock_source_item(
        id=42,
        size=5000,
        mime_type="application/pdf",
        filename="doc.pdf",
        tags=["important"],
    )
    chunks = [mock_chunk(0.5, "chunk content")]

    result = SearchResult.from_source_item(source, chunks)

    assert result.id == 42
    assert result.size == 5000
    assert result.mime_type == "application/pdf"
    assert result.filename == "doc.pdf"
    assert result.tags == ["important"]
    assert len(result.chunks) == 1


def test_chunk_content_elided():
    """Chunk content should be elided if too long."""
    source = mock_source_item()
    long_content = "x" * 5000
    chunks = [mock_chunk(0.5, long_content)]

    result = SearchResult.from_source_item(source, chunks)

    # Chunk content should be truncated
    assert len(result.chunks[0]) < len(long_content)
    assert result.chunks[0].endswith("...")


def make_source(content: str = "test content") -> SourceItem:
    return SourceItem(
        id=1, sha256=b"x", content=content, modality="text", mime_type="text/plain", size=1, tags=[]
    )


def make_chunk(score: float, boost: float = 0.0) -> Chunk:
    chunk = Chunk(content="chunk", relevance_score=score)
    chunk.boost = boost
    return chunk


@pytest.mark.parametrize(
    "content, previews, summary, expected",
    [
        ("a" * 20, False, "s", "a" * 20),  # content that fits wins
        ("a" * 50, False, "s", "s"),
        ("a" * 50, True, "s", "a" * 50),  # fits the longer preview limit
        ("a" * 500, True, "s", "s"),
        ("a" * 50, False, None, "a" * 20 + "..."),  # no summary: cut content
        ("a" * 50, False, "b" * 30, "b" * 20 + "..."),  # summaries obey the limit too
    ],
)
def test_long_content_is_previewed_by_its_summary(
    monkeypatch, content, previews, summary, expected
):
    monkeypatch.setattr(settings, "MAX_PREVIEW_LENGTH", 100)
    monkeypatch.setattr(settings, "MAX_NON_PREVIEW_LENGTH", 20)
    result = SearchResult.from_source_item(
        make_source(content), [make_chunk(0.5)], previews, summary=summary
    )
    assert result.content == expected
    assert "summary" not in result.model_dump()


RAW_MAIL = "Return-Path: <a@example.com>\nDKIM-Signature: v=1; a=rsa-sha256\nSubject: Hi\n\n{body}"


@pytest.mark.parametrize(
    "body, summary, expected",
    [
        ("short body", "s", "short body"),  # the body fits, however long the raw source
        ("b" * 50, "s", "s"),
        ("b" * 50, None, "b" * 20 + "..."),
    ],
)
def test_mail_is_previewed_by_its_body_not_its_raw_source(monkeypatch, body, summary, expected):
    monkeypatch.setattr(settings, "MAX_NON_PREVIEW_LENGTH", 20)
    mail = MailMessage(
        id=1, sha256=b"x", content=RAW_MAIL.format(body=body), message_id="<m@x>", size=1, tags=[]
    )
    result = SearchResult.from_source_item(mail, [make_chunk(0.5)], summary=summary)
    assert result.content == expected


@pytest.mark.parametrize(
    "item, keys",
    [
        (lambda body: Task(id=1, sha256=b"t", task_title="Plan", content=body, size=1, tags=[]), ["description"]),
        (lambda body: CalendarEvent(id=1, sha256=b"e", event_title="Offsite", content=body, size=1, tags=[], start_time=datetime(2026, 1, 1, tzinfo=timezone.utc)), ["description"]),
        (lambda body: Meeting(id=1, sha256=b"m", title="Sync", content=body, summary=body, notes=body, size=1, tags=[]), ["summary", "notes"]),
    ],
)
def test_metadata_text_is_held_to_the_same_limit_as_content(monkeypatch, item, keys):
    monkeypatch.setattr(settings, "MAX_NON_PREVIEW_LENGTH", 20)

    result = SearchResult.from_source_item(item("b" * 500), [make_chunk(0.5)])

    assert [(result.metadata or {}).get(k) for k in keys] == ["b" * 20 + "..."] * len(keys)


@pytest.mark.parametrize("score", [0.5, 0.02, -0.5, 0.0])
@pytest.mark.parametrize("boost", [0.0, 0.1, -0.05])
def test_search_score_scales_the_chunks_boost_by_its_score(score, boost):
    result = SearchResult.from_source_item(make_source(), [make_chunk(score, boost)])
    assert result.search_score == pytest.approx(score + abs(score) * boost)


@pytest.mark.parametrize("score", [0.5, 0.02, -0.5])
def test_a_positive_boost_raises_any_score(score):
    assert chunk_score(make_chunk(score, 0.1)) > chunk_score(make_chunk(score))


SENT = datetime(2026, 11, 5, tzinfo=timezone.utc)
LONG = "lunch? " * 500


@pytest.mark.parametrize(
    "source, title",
    [
        (
            BeeperMessage(
                id=1, sha256=b"x", content=LONG, sender_name="Bob", sent_at=SENT,
                chat=BeeperChat(title="#social", network=BeeperNetwork(network="Slack", account=BeeperAccount())),
            ),
            "[Slack] #social — Bob",
        ),
        (BeeperMessage(id=1, sha256=b"x", content=LONG, sender_name="Bob", sent_at=SENT), "Bob"),
        (
            DiscordMessage(
                id=1, sha256=b"x", content=LONG, sent_at=SENT, author=DiscordUser(username="bob"),
                channel=DiscordChannel(name="social", channel_type="text"),
            ),
            "bob in #social",
        ),
        (
            DiscordMessage(
                id=1, sha256=b"x", content=LONG, sent_at=SENT, author=DiscordUser(username="bob"),
                channel=DiscordChannel(name="bob", channel_type="dm"),
            ),
            "bob",
        ),
        (
            SlackMessage(
                id=1, sha256=b"x", content=LONG, author_name="Bob",
                channel=SlackChannel(name="social", channel_type="channel"),
            ),
            "Bob in #social",
        ),
        (
            SlackMessage(
                id=1, sha256=b"x", content=LONG, author_name="Bob",
                channel=SlackChannel(name="D123", channel_type="dm"),
            ),
            "Bob",
        ),
        (make_source(LONG), None),
    ],
)
def test_a_chat_result_is_titled_by_where_it_was_said_not_what(source, title):
    source.people = []
    result = SearchResult.from_source_item(source, [make_chunk(0.5)])
    assert result.metadata is not None
    assert result.metadata.get("title") == title
