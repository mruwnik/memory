"""
Database models for the knowledge base system.
"""

from __future__ import annotations

import logging
import math
import pathlib
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Annotated, Mapping, Sequence, TypedDict, cast
import uuid

from PIL import Image
from sqlalchemy import (
    ARRAY,
    UUID,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    event,
    func,
    text,
    UniqueConstraint,
    update,
)
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.dialects.postgresql import BYTEA, JSONB
from sqlalchemy import orm
from sqlalchemy.orm import Mapped, Session, mapped_column, object_session, relationship, validates
from sqlalchemy.types import Numeric

from memory.common import paths, settings
from memory.common.images import open_image
import memory.common.extract as extract
import memory.common.collections as collections
import memory.common.chunker as chunker
import memory.common.summarizer as summarizer
from memory.common.db.models.base import Base
from memory.common.db.models.provider_keys import LLMKeyChoice
from memory.common.scopes import STORABLE_SENSITIVITY_CHECK_SQL
from memory.common.scopes import SensitivityLevelLiteral as SensitivityLevel

logger = logging.getLogger(__name__)

PREVIEW_MAX_LENGTH = 300


def truncate_preview(text: str | None, limit: int = PREVIEW_MAX_LENGTH) -> str | None:
    """Truncate text to a preview-friendly length, adding ellipsis if needed."""
    if not text:
        return None
    return (text[:limit] + "...") if len(text) > limit else text

if TYPE_CHECKING:
    from memory.common.db.models.journal import JournalEntry
    from memory.common.db.models.sources import Person


class SourceItemPayload(TypedDict):
    source_id: Annotated[int, "Unique identifier of the source item"]
    tags: Annotated[list[str], "List of tags for categorization"]
    size: Annotated[int | None, "Size of the content in bytes"]
    people: Annotated[list[int], "IDs of associated Person records"]
    project_id: Annotated[int | None, "ID of the associated project"]
    sensitivity: Annotated[SensitivityLevel, "Sensitivity level: basic, internal, or confidential"]
    creator_id: Annotated[int | None, "ID of the user who brought the item in"]


@event.listens_for(Session, "before_flush")
def handle_duplicate_sha256(session, flush_context, instances):
    """Drop duplicate-sha256 ``SourceItem`` rows from the session before flush.

    Fires on every ``Session.flush()`` (including those implicit in commits)
    across the entire codebase. Items in ``session.new`` whose sha256 is
    either repeated within the same batch or already present in the DB are
    expunged so the flush only writes net-new content. Uses a single
    ``IN (...)`` query rather than per-item lookups.

    The list of expunged objects is attached to
    ``session.info["expunged_dupes"]`` (overwritten on each flush). Bulk
    ingest paths that count len(committed) or rely on ``item.id`` being
    populated post-flush should consult that list — silent expunge with no
    caller signal previously made successful-looking commits silently drop
    rows.
    """
    # Find all SourceItem objects being added
    new_items = [obj for obj in session.new if isinstance(obj, SourceItem)]
    if not new_items:
        # Reset so a previous flush's list isn't mistaken for this one's.
        session.info["expunged_dupes"] = []
        return

    expunged: list[SourceItem] = []
    items: dict[bytes, SourceItem] = {}
    for item in new_items:
        # ``getattr`` with default eliminates the AttributeError path
        # entirely (a missing ``sha256`` attribute now silently skips,
        # which is the correct behaviour: rows without a hash can't
        # collide). Anything else raised from the descriptor (a broken
        # subclass with custom logic, etc.) propagates and aborts the
        # flush — those errors *should* be loud, since they signal a
        # real bug. Parvati flagged in PR #77 that the old try/except
        # shape mixed both cases; this is the cleaner version they
        # suggested.
        sha256 = getattr(item, "sha256", None)
        if sha256 is None:
            continue

        if sha256 in items:
            # Intra-batch duplicate: keep the first, drop the rest.
            session.expunge(item)
            expunged.append(item)
            continue

        items[sha256] = item

    # Bug fix: previously this branch checked `new_items` (recomputed at the
    # top and never modified inside the loop) rather than `items`, so it never
    # short-circuited and we always issued ``SourceItem.sha256.in_({})`` —
    # a needless DB roundtrip on every flush whose new items have sha256=None.
    if not items:
        session.info["expunged_dupes"] = expunged
        return

    # Query database for existing items with these sha256 values in a single query
    existing_sha256s = set(
        row[0]
        for row in session.query(SourceItem.sha256).filter(
            SourceItem.sha256.in_(items.keys())
        )
    )

    # Remove objects with duplicate sha256 values from the session
    for sha256 in existing_sha256s:
        if sha256 in items:
            session.expunge(items[sha256])
            expunged.append(items[sha256])

    session.info["expunged_dupes"] = expunged


def clean_filename(filename: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]", "_", filename).strip("_")[:30]


MAX_WEBP_SIDE = 16383

# Failed embeds are retried EMBED_RETRY_BASE, then 2x, 4x... later: about five
# days of retries before an item is left FAILED for good.
MAX_EMBED_ATTEMPTS = 8
EMBED_RETRY_BASE = timedelta(hours=1)
CHUNK_IMAGE_QUALITY = 85


def shrink_for_embedding(image: Image.Image) -> bool:
    """Downscale `image` in place to fit Voyage's pixels and WebP's side; whether it was."""
    width, height = image.size
    scale = min(
        math.sqrt(extract.MAX_CHUNK_IMAGE_PIXELS / (width * height)),
        MAX_WEBP_SIDE / max(width, height),
    )
    if scale >= 1:
        return False
    image.thumbnail((max(1, int(width * scale)), max(1, int(height * scale))))
    return True


def save_chunk_image(image: Image.Image, stem: str) -> pathlib.Path:
    path = settings.CHUNK_STORAGE_DIR / f"{stem}.webp"
    image.save(path, "WEBP", quality=CHUNK_IMAGE_QUALITY)
    return path


def capped_chunks(item_id: int | None, chunks: Sequence[extract.DataChunk]) -> list[extract.DataChunk]:
    """The first MAX_EMBEDDED_CHUNKS_PER_ITEM chunks, summaries always kept:
    every chunk is embedded on the server's key, whoever sent the text."""
    limit = settings.MAX_EMBEDDED_CHUNKS_PER_ITEM
    if len(chunks) <= limit:
        return list(chunks)
    summaries = [c for c in chunks if c.metadata.get("type") == "summary"]
    rest = [c for c in chunks if c.metadata.get("type") != "summary"]
    kept = rest[: max(limit - len(summaries), 0)]
    logger.warning(
        f"Item {item_id}: embedding {len(kept)} of {len(rest)} chunks (MAX_EMBEDDED_CHUNKS_PER_ITEM)"
    )
    return kept + summaries


def image_filenames(chunk_id: str, images: Sequence[Image.Image]) -> list[str]:
    for i, image in enumerate(images):
        # A shrunk image no longer matches the file it was read from.
        if shrink_for_embedding(image) or not getattr(image, "filename", None):
            image.filename = str(save_chunk_image(image, f"{chunk_id}_{i}"))  # type: ignore

    return [image.filename for image in images]  # type: ignore


def add_pics(chunk: str, images: Sequence[Image.Image]) -> list[extract.MulitmodalChunk]:
    return [chunk] + [
        i
        for i in images
        if getattr(i, "filename", None) and i.filename in chunk  # type: ignore
    ]


def chunk_mixed(content: str, image_paths: Sequence[str]) -> list[extract.DataChunk]:
    if not content.strip():
        return []

    # A post whose downloaded image went missing is still worth finding by its text.
    paths = [settings.FILE_STORAGE_DIR / image for image in image_paths]
    images = [open_image(path) for path in paths if path.is_file()]

    is_long = summarizer.needs_summary(content)
    result = summarizer.summarize_or_defer(content, {} if is_long else None)
    summary, tags = result or ("", [])
    full_text: extract.DataChunk = extract.DataChunk(
        data=[content.strip(), *images], metadata={"tags": tags}
    )

    chunks: list[extract.DataChunk] = [full_text]
    if is_long:
        chunks += [
            extract.DataChunk(data=add_pics(c, images), metadata={"tags": tags})
            for c in chunker.chunk_text(content)
        ]
    if is_long and summary:
        chunks.append(extract.summary_chunk(summary, tags, {}, None))

    return [c for c in chunks if c.data]


class Chunk(Base):
    """Stores content chunks with their vector embeddings."""

    __tablename__ = "chunk"
    __allow_unmapped__ = True

    # The ID is also used as the vector ID in the vector database
    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.uuid_generate_v4()
    )
    source_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("source_item.id", ondelete="CASCADE"), nullable=False
    )
    file_paths: Mapped[list[str] | None] = mapped_column(
        ARRAY(Text), nullable=True
    )  # Path to content if stored as a file
    content: Mapped[str | None] = mapped_column(Text)  # Direct content storage
    embedding_model: Mapped[str | None] = mapped_column(Text)
    collection_name: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # Written by the chunk_search_vector_trigger from content, never by the app.
    search_vector: Mapped[Any | None] = mapped_column(TSVECTOR)
    is_summary: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    # Populated by backref from SourceItem.chunks relationship
    source: SourceItem

    # Transient attributes (not stored in DB) - initialized per-instance to avoid
    # shared mutable state across instances
    vector: list[float]
    item_metadata: dict[str, Any]
    images: list[Image.Image]
    relevance_score: float
    # Raw embedding similarity (max cosine across collections) from the vector
    # search, preserved through fusion so reranking can fall back to it for
    # chunks the text cross-encoder cannot score (e.g. image/page chunks).
    embedding_score: float
    # Fraction of |relevance_score| the search boosts add (see search.types.chunk_score).
    # Kept apart from the score because reranking and LLM scoring replace the score.
    boost: float
    # The source's title, set by the search boosts for the reranker.
    source_title: str | None

    def __init__(self, **kwargs: Any) -> None:
        # Initialize transient mutable attributes per-instance
        self.vector = kwargs.pop("vector", [])
        self.item_metadata = kwargs.pop("item_metadata", {})
        self.images = kwargs.pop("images", [])
        self.relevance_score = kwargs.pop("relevance_score", 0.0)
        self.embedding_score = kwargs.pop("embedding_score", 0.0)
        self.boost = kwargs.pop("boost", 0.0)
        self.source_title = kwargs.pop("source_title", None)
        super().__init__(**kwargs)

    @orm.reconstructor
    def init_on_load(self) -> None:
        """Initialize transient attributes when loading from database.

        SQLAlchemy doesn't call __init__ when loading objects from DB,
        so transient attributes need to be initialized here.
        """
        self.vector = []
        self.item_metadata = {}
        self.images = []
        self.relevance_score = 0.0
        self.embedding_score = 0.0
        self.boost = 0.0
        self.source_title = None

    # One of file_path or content must be populated
    __table_args__ = (
        CheckConstraint("(file_paths IS NOT NULL) OR (content IS NOT NULL)"),
        Index("chunk_source_idx", "source_id"),
        Index("chunk_collection_idx", "collection_name"),
        Index("chunk_search_vector_idx", "search_vector", postgresql_using="gin"),
    )

    @property
    def chunks(self) -> list[extract.MulitmodalChunk]:
        chunks: list[extract.MulitmodalChunk] = []
        if self.content:
            chunks = [self.content]
        if self.images:
            chunks += self.images
        elif self.file_paths:
            chunks += [open_image(pathlib.Path(cp)) for cp in self.file_paths]
        return chunks

    @property
    def data(self) -> list[bytes | str | Image.Image]:
        items: list[bytes | str | Image.Image] = []
        if self.content:
            items = [self.content]

        if not self.file_paths:
            return items

        paths = [pathlib.Path(p) for p in self.file_paths]
        files = [path for path in paths if path.exists()]

        for file_path in files:
            if file_path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp"}:
                if file_path.exists():
                    items.append(open_image(file_path))
            elif file_path.suffix == ".bin":
                items.append(file_path.read_bytes())
            else:
                items.append(file_path.read_text())
        return items


def item_summaries(db: Session, source_ids: Sequence[int]) -> dict[int, str]:
    """The text of each item's summary chunk, for the items that have one."""
    rows = (
        db.query(Chunk.source_id, Chunk.content)
        .filter(Chunk.source_id.in_(source_ids), Chunk.is_summary, Chunk.content.isnot(None))
        .all()
    )
    return {source_id: content for source_id, content in rows}


class SummaryRequest(Base):
    """A summary+tags LLM call for a source item, resolved via the Message Batches API
    on the key that pays for it.

    Rows are created at embed time (pending), stamped with the batch id on
    submission (submitted), and deleted once the result has been applied.
    ``failed`` rows are kept for inspection after exhausting their attempts.
    """

    __tablename__ = "summary_request"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("source_item.id", ondelete="CASCADE"), nullable=False
    )
    provider_key_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("llm_provider_keys.id", ondelete="CASCADE"), nullable=False
    )
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    # Metadata of the summary chunk to create; NULL = only the tags are wanted
    chunk_metadata: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    modality: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="pending", server_default="pending"
    )
    batch_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    # When it was claimed for its batch
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    source: Mapped["SourceItem"] = relationship(
        "SourceItem", back_populates="summary_requests"
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','submitted','failed')",
            name="summary_request_status_check",
        ),
        Index("summary_request_status_idx", "status"),
        Index("summary_request_batch_idx", "batch_id"),
        Index("summary_request_source_idx", "source_id"),
        Index("summary_request_key_idx", "provider_key_id"),
    )


class ConfidenceScore(Base):
    """
    Stores structured confidence scores for source items.
    Provides detailed confidence dimensions instead of a single score.
    """

    __tablename__ = "confidence_score"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source_item_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("source_item.id", ondelete="CASCADE"), nullable=False
    )
    confidence_type: Mapped[str] = mapped_column(
        Text, nullable=False
    )  # e.g., "observation_accuracy", "interpretation", "predictive_value"
    score: Mapped[Decimal] = mapped_column(Numeric(3, 2), nullable=False)  # 0.0-1.0

    # Relationship back to source item
    source_item: Mapped[SourceItem] = relationship(
        "SourceItem", back_populates="confidence_scores"
    )

    __table_args__ = (
        Index("confidence_source_idx", "source_item_id"),
        Index("confidence_type_idx", "confidence_type"),
        Index("confidence_score_idx", "score"),
        CheckConstraint("score >= 0.0 AND score <= 1.0", name="score_range_check"),
        # Ensure each source_item can only have one score per confidence_type
        UniqueConstraint(
            "source_item_id", "confidence_type", name="unique_source_confidence_type"
        ),
    )

    def __repr__(self) -> str:
        return f"<ConfidenceScore(type={self.confidence_type}, score={self.score})>"


# Junction table for SourceItem <-> Person many-to-many relationship
# Used for associating content with people (e.g., meeting attendees, email recipients)
source_item_people = Table(
    "source_item_people",
    Base.metadata,
    Column(
        "source_item_id",
        BigInteger,
        ForeignKey("source_item.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "person_id",
        BigInteger,
        ForeignKey("people.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Index("source_item_people_source_idx", "source_item_id"),
    Index("source_item_people_person_idx", "person_id"),
)


class AccessControlMixin:
    """Provides project_id / sensitivity / creator_id columns + class-level defaults.

    Apply to any model that should be filterable by `build_access_filter` +
    `apply_access_filter_to_query` in `memory.common.access_control`. The three
    columns are the contract between models and the AC filter; per-table
    indexes and the sensitivity CHECK constraint stay with each table.

    Caveat: do NOT declare ``Index``, ``UniqueConstraint``, or
    ``CheckConstraint`` on this mixin without ``declared_attr`` — SQLAlchemy
    would share the same constraint object across every subclass and reject
    the metadata at bind time. Per-table indexes and checks live in each
    subclass's ``__table_args__``.
    """

    project_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True
    )
    sensitivity: Mapped[str] = mapped_column(
        String(20), nullable=False, default="basic", server_default="basic"
    )
    creator_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    # Whether project_id / sensitivity hold a *resolved* (inherited) value
    # rather than an explicit override. True (the default) means the column
    # was filled by inheritance resolution (data-source chain / class
    # default) and the maintenance task may overwrite it as the source
    # moves. False means a caller assigned the value directly — an explicit
    # override that resolution must not touch. The `set` event listeners
    # registered by `register_access_control_inheritance_tracking` flip
    # these to False on direct assignment, so callers never have to
    # remember. Note: (project_id=NULL, project_id_inherited=True) means
    # "no project found via the chain", which is semantically distinct from
    # (project_id=NULL, project_id_inherited=False) — an explicit NULL.
    project_id_inherited: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    sensitivity_inherited: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )

    # Subclasses can override these (e.g., Book / BlogPost default to "public").
    default_project_id: int | None = None
    default_sensitivity: str = "basic"


def chain_placement(chain: Sequence[Any]) -> tuple[int | None, str | None]:
    """The project and sensitivity a data-source chain (most specific source
    first) gives its content: each field independently takes the first value
    set along the chain."""
    project_id = next(
        (source.project_id for source in chain if getattr(source, "project_id", None) is not None),
        None,
    )
    sensitivity = next(
        (source.sensitivity for source in chain if getattr(source, "sensitivity", None)), None
    )
    return project_id, sensitivity


class SourceItem(AccessControlMixin, Base):
    """Base class for all content in the system using SQLAlchemy's joined table inheritance."""

    __tablename__ = "source_item"
    __allow_unmapped__ = True

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    modality: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[bytes] = mapped_column(BYTEA, nullable=False, unique=True)
    inserted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=func.now(),
        onupdate=func.now(),
    )
    tags: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False, server_default="{}")
    size: Mapped[int | None] = mapped_column(Integer)
    mime_type: Mapped[str | None] = mapped_column(Text)

    # Content is stored in the database if it's small enough and text
    content: Mapped[str | None] = mapped_column(Text)
    # Otherwise the content is stored on disk
    filename: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Chunks relationship
    embed_status: Mapped[str] = mapped_column(Text, nullable=False, server_default="RAW")
    embed_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # The exception type of the last failed embed, never its message (item text).
    embed_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    embed_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    chunks: Mapped[list[Chunk]] = relationship(
        "Chunk", backref="source", cascade="all, delete-orphan"
    )

    summary_requests: Mapped[list[SummaryRequest]] = relationship(
        "SummaryRequest",
        back_populates="source",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    # Confidence scores relationship
    confidence_scores: Mapped[list[ConfidenceScore]] = relationship(
        "ConfidenceScore", back_populates="source_item", cascade="all, delete-orphan"
    )

    # Discriminator column for SQLAlchemy inheritance
    type: Mapped[str | None] = mapped_column(String(50))

    # Orphan verification tracking
    last_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    verification_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )

    # Access control columns (project_id / sensitivity / creator_id) and the
    # default_* ClassVars come from `AccessControlMixin`.
    # Whether the chunks' Qdrant payloads may lag those columns. Lets the
    # reconcile sweep write Qdrant only for rows that need it: rewriting every
    # payload each sweep saturates Qdrant's disk.
    access_payload_stale: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )

    # Person associations (for filtering content by person)
    # Many-to-many relationship via source_item_people junction table
    # Using lazy="select" (default) to avoid eager loading on every query.
    # Callers needing person data should use joinedload() or selectinload() explicitly.
    people: Mapped[list["Person"]] = relationship(
        "Person",
        secondary=source_item_people,
        lazy="select",
    )

    # Journal entries (append-only notes attached to this item)
    # Uses polymorphic target: JournalEntry.target_type='source_item' + target_id=id
    journal_entries: Mapped[list["JournalEntry"]] = relationship(
        "JournalEntry",
        primaryjoin="and_(SourceItem.id == foreign(JournalEntry.target_id), "
        "JournalEntry.target_type == 'source_item')",
        cascade="all, delete-orphan",
        order_by="JournalEntry.created_at",
        viewonly=True,  # Polymorphic relationship - use helper functions to create entries
    )

    __mapper_args__: dict[str, Any] = {
        "polymorphic_on": type,
        "polymorphic_identity": "source_item",
    }

    # Add table-level constraint and indexes
    __table_args__ = (
        CheckConstraint("embed_status IN ('RAW','QUEUED','STORED','FAILED','SKIPPED')"),
        CheckConstraint(
            "verification_failures >= 0", name="verification_failures_non_negative"
        ),
        CheckConstraint(
            STORABLE_SENSITIVITY_CHECK_SQL,
            name="valid_sensitivity_level",
        ),
        Index("source_modality_idx", "modality"),
        Index("source_status_idx", "embed_status"),
        Index("source_tags_idx", "tags", postgresql_using="gin"),
        Index("source_filename_idx", "filename"),
        Index(
            "source_note_filename_key",
            "filename",
            unique=True,
            postgresql_where=text("type = 'note'"),
        ),
        Index("source_verified_at_idx", "type", "last_verified_at"),
        Index("source_project_idx", "project_id"),
        Index("source_sensitivity_idx", "sensitivity"),
        Index("source_creator_idx", "creator_id"),
        # Drives the recent-tier access-control reconciliation sweep
        # (reconcile_access_control filters on updated_at >= cutoff).
        Index("source_updated_at_idx", "updated_at"),
        # Newest-first item browsing, overall and per item type; id breaks ties
        # so offset pages are stable. Scanned backwards for DESC.
        Index("source_inserted_at_idx", "inserted_at", "id"),
        Index("source_type_inserted_at_idx", "type", "inserted_at", "id"),
    )

    @validates("filename")
    def validate_filename(self, key: str, filename: str | None) -> str | None:
        """``filename`` is a path under this type's storage dir, served by /files."""
        if filename is None:
            return None
        return paths.check_item_filename(self.__mapper__.polymorphic_identity, filename)

    @property
    def vector_ids(self):
        """Get vector IDs from associated chunks."""
        return [chunk.id for chunk in self.chunks]

    @property
    def confidence_dict(self) -> dict[str, float]:
        return {
            score.confidence_type: float(score.score)
            for score in self.confidence_scores
        }

    def update_confidences(self, confidence_updates: dict[str, float]) -> None:
        """
        Update confidence scores for this source item.
        Merges new scores with existing ones, overwriting duplicates.

        Args:
            confidence_updates: Dict mapping confidence_type to score (0.0-1.0)
        """
        if not confidence_updates:
            return

        current = {s.confidence_type: s for s in self.confidence_scores}

        for confidence_type, score in confidence_updates.items():
            if current_score := current.get(confidence_type):
                current_score.score = score  # type: ignore[assignment]
            else:
                new_score = ConfidenceScore(
                    source_item_id=self.id, confidence_type=confidence_type, score=score
                )
                self.confidence_scores.append(new_score)

    def _chunk_contents(self) -> Sequence[extract.DataChunk]:
        if self.content:
            chunks = extract.extract_text(self.content)
        else:
            chunks = []

        if self.filename and self.mime_type and self.mime_type.startswith("image/"):
            chunks.append(extract.DataChunk(data=[open_image(self.filename)]))
        return chunks

    def make_chunk(
        self, data: extract.DataChunk, metadata: dict[str, Any] | None = None
    ) -> Chunk:
        metadata = metadata or {}
        chunk_id = str(uuid.uuid4())
        text = "\n\n".join(c for c in data.data if isinstance(c, str) and c.strip())
        images = [c for c in data.data if isinstance(c, Image.Image)]
        image_names = image_filenames(chunk_id, images)

        modality = data.modality if data.modality else self.modality
        chunk = Chunk(
            id=chunk_id,
            source=self,
            content=text or None,
            images=images,
            file_paths=image_names,
            collection_name=modality,
            embedding_model=collections.collection_model(modality, text, images),
            item_metadata=extract.merge_metadata(
                dict(self.as_payload()), data.metadata, metadata
            ),
            is_summary=data.metadata.get("type") == "summary",
        )
        return chunk

    def embed_failed(self, error: str, *, counts: bool = True) -> None:
        """Mark FAILED; a counted failure schedules the next retry, backing off."""
        self.embed_status = "FAILED"
        self.embed_error = error
        if not counts:
            return
        self.embed_attempts = (self.embed_attempts or 0) + 1
        self.embed_retry_at = datetime.now(timezone.utc) + EMBED_RETRY_BASE * 2 ** (
            self.embed_attempts - 1
        )

    def embed_stored(self, payload: Mapping[str, Any]) -> None:
        """Mark STORED once vectors carrying ``payload`` are in Qdrant."""
        self.embed_status = "STORED"
        self.embed_attempts = 0
        self.embed_error = None
        self.embed_retry_at = None
        self.payload_written(payload)

    def payload_written(self, payload: Mapping[str, Any]) -> None:
        """Clear ``access_payload_stale`` now that ``payload`` is in Qdrant.

        Conditional on the row still holding the payload's values, so an
        access change committed after the payload was built leaves the row
        stale rather than being lost.
        """
        session = object_session(self)
        if session is None:
            return
        # The row's own pending changes must land first, or the WHERE checks stale values.
        session.flush()
        session.execute(
            update(SourceItem)
            .where(
                SourceItem.id == self.id,
                SourceItem.project_id.is_not_distinct_from(payload.get("project_id")),
                SourceItem.sensitivity == payload.get("sensitivity"),
                SourceItem.creator_id.is_not_distinct_from(payload.get("creator_id")),
            )
            .values(access_payload_stale=False)
            .execution_options(synchronize_session="fetch")
        )

    def data_chunks(self, metadata: dict[str, Any] | None = None) -> Sequence[Chunk]:
        metadata = metadata or {}
        return [self.make_chunk(data, metadata) for data in capped_chunks(self.id, self._chunk_contents())]

    def as_payload(self) -> SourceItemPayload:
        """
        Return payload dict for this item.

        Note: Accessing `self.people` triggers a lazy load if not already loaded.
        For bulk operations, callers should use `selectinload(SourceItem.people)`
        or `joinedload(SourceItem.people)` when querying to avoid N+1 queries.
        """
        # Use "basic" as fallback since SQLAlchemy defaults may not apply before flush
        sensitivity = cast(SensitivityLevel, self.sensitivity or "basic")
        return SourceItemPayload(
            source_id=self.id,
            tags=self.tags,
            size=self.size,
            people=[p.id for p in self.people],
            project_id=self.project_id,
            sensitivity=sensitivity,
            creator_id=self.creator_id,
        )

    @classmethod
    def get_collections(cls) -> list[str]:
        """Return the list of Qdrant collections this SourceItem type can be stored in."""
        raise NotImplementedError(f"{cls.__name__} must declare its collections")

    @property
    def popularity(self) -> float:
        """
        Return a popularity score for this item.

        Default is 1.0. Subclasses can override to provide custom popularity
        metrics (e.g., karma, view count, citations).
        """
        return 1.0

    @property
    def should_embed(self) -> bool:
        """
        Return whether this item should be embedded.

        Default is True. Subclasses can override to skip embedding for
        content that isn't suitable (e.g., very short messages, empty content).

        When False, the item's embed_status should be set to SKIPPED rather
        than attempting embedding and getting FAILED.
        """
        return True

    @property
    def readable_content(self) -> str | None:
        """The item's text as a reader sees it, e.g. a mail's body rather than its raw source."""
        return self.content

    @property
    def preview_text(self) -> str | None:
        """Short text preview for listings. Subclasses can override."""
        return truncate_preview(self.readable_content)

    @property
    def title(self) -> str | None:
        """
        Return a display title for this item.

        Subclasses should override to return their specific title field
        (e.g., subject for emails, title for blog posts).
        """
        return self.filename

    @property
    def display_title(self) -> str | None:
        """A short title for search results, where ``title`` would repeat the content."""
        return None

    @property
    def display_contents(self) -> dict | None:
        payload = self.as_payload()
        payload.pop("source_id", None)  # type: ignore
        title = self.display_title
        return {
            **({"title": title} if title else {}),
            **payload,
            "tags": self.tags,
            "content": self.readable_content,
            "filename": self.filename,
            "mime_type": self.mime_type,
        }

    def get_data_source(self) -> Any:
        """
        Get the primary data source for this item (e.g., EmailAccount, SlackWorkspace).

        Subclasses override to return their specific data source.
        Used for resolving inherited project_id, sensitivity and creator_id
        (the latter via the source's ``content_owner_id``).

        Note: prefer overriding :meth:`get_data_source_chain` when the item
        has a hierarchy (e.g. channel→workspace) so the channel's
        sensitivity override doesn't get silently dropped just because
        ``project_id`` was set at the workspace level.

        Returns:
            The data source object, or None if no data source.
        """
        return None

    def get_data_source_chain(self) -> list[Any]:
        """Return the ordered chain of data sources for access-control resolution.

        Most specific first. The default delegates to :meth:`get_data_source`
        so subclasses that only have a single source keep working without
        change. Subclasses with hierarchical sources (Slack: channel→
        workspace, Discord: channel→server) should override this method to
        return every level — :meth:`resolve_access_control` then picks
        ``project_id`` and ``sensitivity`` *independently*, so a channel
        can carry an explicit confidential sensitivity override while
        letting the workspace supply ``project_id`` for example.
        """
        source = self.get_data_source()
        return [source] if source is not None else []

    def resolve_access_control(self) -> tuple[int | None, str]:
        """
        Resolve project_id and sensitivity from item, data sources, or class defaults.

        Resolution order (first non-None / non-empty wins, evaluated
        independently for each field):
        1. Item's own *explicit* project_id/sensitivity (``*_inherited`` is
           False). A value the row merely inherited on a previous run is
           NOT a candidate here — it is re-resolved from the chain so a
           source that moved to a different project propagates.
        2. Each level of the data-source chain (e.g. channel, then workspace)
        3. Class-level defaults (default_project_id, default_sensitivity)

        Resolving the two fields independently is what fixes the
        access-control regression where a channel's explicit
        ``sensitivity=confidential`` was silently dropped because the
        channel had no ``project_id`` and the chain consumer picked the
        workspace as the single source for both fields.

        Returns:
            Tuple of (resolved_project_id, resolved_sensitivity)
        """
        chain_project_id, chain_sensitivity = chain_placement(self.get_data_source_chain())

        # An inherited value is treated as absent so it gets re-resolved
        # (the source may have moved between projects).
        project_id = None if self.project_id_inherited else self.project_id
        if project_id is None:
            project_id = chain_project_id
        if project_id is None:
            project_id = self.default_project_id

        # The sensitivity column is NOT NULL with server_default="basic", but
        # SQLAlchemy may not apply defaults until flush, so for in-memory
        # pre-commit objects it can be None or empty.
        sensitivity = None if self.sensitivity_inherited else self.sensitivity
        return project_id, sensitivity or chain_sensitivity or self.default_sensitivity

    @property
    def llm_key_holder(self) -> LLMKeyChoice | None:
        """The source whose LLM key setting governs this item: the first along its chain.

        Parent items (an attachment's message, a task's meeting) defer to their own chain.
        """
        holders = (
            getattr(source, "llm_key_holder", None) for source in self.get_data_source_chain()
        )
        return next((h for h in holders if h is not None), None)

    @property
    def llm_registrant_id(self) -> int | None:
        """Who pays by default when neither a creator nor a source's registrant is known."""
        return None

    def resolve_creator_id(self) -> int | None:
        """The item's own creator, else the first owner along the source chain.

        Unlike ``project_id`` / ``sensitivity``, a creator is never
        re-resolved once set: it records who brought the item in (the MCP
        caller, the uploader, or the owner of the account it was synced
        from), so an explicit creator always wins and an inherited one stays
        put if the source's owner later changes.
        """
        if self.creator_id is not None:
            return self.creator_id
        owners = (
            getattr(source, "content_owner_id", None)
            for source in self.get_data_source_chain()
        )
        return next((owner for owner in owners if owner is not None), None)

    @property
    def content_owner_id(self) -> int | None:
        """Owner that items derived from this one (tasks, attachments) inherit."""
        return self.resolve_creator_id()

    def apply_inherited_access_control(self) -> tuple[int | None, str]:
        """Resolve access control and persist inherited values onto this row.

        Calls :meth:`resolve_access_control`, then writes the result back to
        ``project_id`` / ``sensitivity`` for whichever fields are still
        inherited (``*_inherited`` is True). Explicit overrides are left
        untouched. The ``*_inherited`` flags are re-asserted to True because
        the ``set`` event listeners flip them to False on assignment. A
        missing ``creator_id`` is filled from :meth:`resolve_creator_id`.

        Writes are skipped when the value is unchanged, so calling this on
        an already-resolved row does not mark it dirty.

        Returns the effective ``(project_id, sensitivity)`` now on the row —
        suitable for writing to the Qdrant payload.
        """
        project_id, sensitivity = self.resolve_access_control()

        # Each assignment below synchronously fires the `set` listener, which
        # flips the *_inherited flag to False — so the flag must be re-set to
        # True on the line after. Order matters; don't reorder these pairs.
        if self.project_id_inherited and self.project_id != project_id:
            self.project_id = project_id
            self.project_id_inherited = True

        if self.sensitivity_inherited and self.sensitivity != sensitivity:
            self.sensitivity = sensitivity
            self.sensitivity_inherited = True

        if self.creator_id is None:
            creator_id = self.resolve_creator_id()
            if creator_id is not None:
                self.creator_id = creator_id

        return project_id, sensitivity


def register_access_control_inheritance_tracking(cls: type) -> None:
    """Register ``set`` listeners that mark explicit access-control writes.

    For a concrete ``AccessControlMixin`` model, listen for direct
    assignment to ``project_id`` / ``sensitivity`` and flip the matching
    ``*_inherited`` flag to False. This is what lets callers assign
    ``item.project_id = 5`` without separately remembering to record that
    it is an explicit override rather than an inherited value.

    A ``set`` event fires for **constructor kwargs too**: ``Model(project_id=
    x)`` marks the row explicit exactly as ``model.project_id = x`` would.
    Two consequences worth knowing:

    - Ingestion code must NOT pre-fill ``project_id`` / ``sensitivity`` as a
      "helpful" seed — passing the kwarg disables inheritance for that row.
      Inheriting content (mail, slack, ...) must simply omit the kwarg.
    - Passing ``project_id=None`` *explicitly* is distinct from omitting it:
      it yields ``(project_id=NULL, inherited=False)`` — an explicit NULL,
      i.e. superadmin/creator-only — whereas omitting the kwarg leaves
      ``inherited=True`` so the chain is re-resolved.

    ``propagate=True`` so the listener also covers joined-table-inheritance
    subclasses (``MailMessage``, ``SlackMessage``, ...). Call once per
    top-level mapped class — see the ``SourceItem`` call below and the
    ``Deadline`` call in ``deadlines.py``.

    Note: ``set`` events do not fire when SQLAlchemy populates attributes
    while loading a row from the database, so loading an inherited row does
    not spuriously mark it explicit.
    """

    @event.listens_for(cls.project_id, "set", propagate=True)
    def _project_id_set(target, value, oldvalue, initiator):
        target.project_id_inherited = False

    @event.listens_for(cls.sensitivity, "set", propagate=True)
    def _sensitivity_set(target, value, oldvalue, initiator):
        target.sensitivity_inherited = False


register_access_control_inheritance_tracking(SourceItem)


# Writes that skip the ORM (Core UPDATEs, a deleted project's or user's ON
# DELETE SET NULL) bypass this: Core UPDATEs set the flag themselves, and a
# deleted id left in a payload grants nothing, as ids are never reused.
@event.listens_for(SourceItem.project_id, "set", propagate=True, active_history=True)
@event.listens_for(SourceItem.sensitivity, "set", propagate=True, active_history=True)
@event.listens_for(SourceItem.creator_id, "set", propagate=True, active_history=True)
def mark_access_payload_stale(target, value, oldvalue, initiator):
    if value != oldvalue:
        target.access_payload_stale = True
