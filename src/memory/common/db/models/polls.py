"""
Database models for availability polls (LettuceMeet-style meeting scheduling).
"""

from __future__ import annotations

import secrets
import string
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel
from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
    select,
)
from sqlalchemy.orm import Mapped, mapped_column, object_session, relationship

from memory.common.db.models.base import Base
from memory.common.db.models.users import HashedToken

if TYPE_CHECKING:
    from memory.common.db.models.sources import Person
    from memory.common.db.models.users import User


def generate_slug(length: int = 12) -> str:
    """Generate a random URL-safe slug (12 chars = 62^12 ≈ 3×10^21 combinations)."""
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


class PollStatus(str, Enum):
    """Status values for availability polls."""

    OPEN = "open"
    CLOSED = "closed"
    FINALIZED = "finalized"
    CANCELLED = "cancelled"


class AvailabilityLevel(int, Enum):
    """Availability level for a time slot."""

    AVAILABLE = 1
    IF_NEEDED = 2


class AvailabilityPoll(Base):
    """
    An availability poll for scheduling meetings.

    Users create polls with date ranges and time configurations.
    Respondents can submit their availability without authentication.
    """

    __tablename__ = "availability_polls"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    slug: Mapped[str] = mapped_column(String(20), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=PollStatus.OPEN.value
    )

    # Poll time window (stored in UTC - clients handle timezone conversion)
    datetime_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    datetime_end: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    slot_duration_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=30
    )
    # Slots are offered only between these wall-clock hours of each day in this
    # zone. Without them the whole datetime range is offered.
    window_timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    window_start_hour: Mapped[int | None] = mapped_column(Integer, nullable=True)
    window_end_hour: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Creator (optional - polls can be created anonymously via MCP)
    user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    closes_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finalized_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finalized_time: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )  # Selected meeting time

    # Relationships
    user: Mapped[User | None] = relationship("User", backref="availability_polls")
    responses: Mapped[list[PollResponse]] = relationship(
        "PollResponse",
        back_populates="poll",
        cascade="all, delete-orphan",
        # Responses are unbounded in size; the database cascades deletes.
        passive_deletes=True,
    )

    __table_args__ = (
        # slug already indexed via unique=True constraint
        Index("idx_polls_user_id", "user_id"),
        Index("idx_polls_status", "status"),
        Index("idx_polls_created_at", "created_at"),
    )

    def __init__(self, **kwargs: Any) -> None:
        if "slug" not in kwargs:
            kwargs["slug"] = generate_slug()
        super().__init__(**kwargs)

    def __repr__(self) -> str:
        return f"<AvailabilityPoll(id={self.id}, slug={self.slug}, title={self.title})>"

    @property
    def response_count(self) -> int:
        """Counted in SQL, so reading a poll never loads its responses."""
        session = object_session(self)
        if session is None:
            return 0
        return session.scalar(select(func.count(PollResponse.id)).where(PollResponse.poll_id == self.id)) or 0

    @property
    def is_open(self) -> bool:
        if self.status != PollStatus.OPEN.value:
            return False
        if self.closes_at:
            # Defensively handle naive datetimes
            closes_at = self.closes_at
            if closes_at.tzinfo is None:
                closes_at = closes_at.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) > closes_at:
                return False
        return True


class PollResponse(Base):
    """
    A respondent's availability submission for a poll.

    Respondents are identified by name (optional) and can update their responses.
    """

    __tablename__ = "poll_responses"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    poll_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("availability_polls.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Respondent identification (anonymous allowed)
    respondent_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    respondent_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    person_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("people.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Lets a respondent edit their response without an account
    edit_token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    edit_token = HashedToken("edit_token_hash")

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    # Relationships
    poll: Mapped[AvailabilityPoll] = relationship(
        "AvailabilityPoll", back_populates="responses"
    )
    person: Mapped[Person | None] = relationship("Person", backref="poll_responses")
    availabilities: Mapped[list[PollAvailability]] = relationship(
        "PollAvailability",
        back_populates="response",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    __table_args__ = (
        Index("idx_poll_responses_poll_id", "poll_id"),
        Index("idx_poll_responses_edit_token", "edit_token_hash"),
        Index("idx_poll_responses_person_id", "person_id"),
    )

    def __init__(self, **kwargs: Any) -> None:
        if "edit_token" not in kwargs:
            kwargs["edit_token"] = secrets.token_hex(16)
        super().__init__(**kwargs)

    def __repr__(self) -> str:
        name = self.respondent_name or "Anonymous"
        return f"<PollResponse(id={self.id}, poll_id={self.poll_id}, name={name})>"


class PollAvailability(Base):
    """
    A single time slot selection within a poll response.

    Each record represents one time slot that the respondent marked as available.
    """

    __tablename__ = "poll_availabilities"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    response_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("poll_responses.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Time slot (stored in UTC)
    slot_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    slot_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    # Availability level: 1 = available, 2 = if needed
    availability_level: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=AvailabilityLevel.AVAILABLE.value,
    )

    # Relationships
    response: Mapped[PollResponse] = relationship(
        "PollResponse", back_populates="availabilities"
    )

    __table_args__ = (
        Index("idx_poll_availability_response_id", "response_id"),
        Index("idx_poll_availability_slots", "slot_start", "slot_end"),
    )

    def __repr__(self) -> str:
        return f"<PollAvailability(id={self.id}, start={self.slot_start}, level={self.availability_level})>"


# Pydantic models for API responses


class AvailabilityPollPayload(BaseModel):
    """API response for an availability poll."""

    id: int
    slug: str
    title: str
    description: str | None
    status: str
    datetime_start: datetime  # UTC
    datetime_end: datetime  # UTC
    slot_duration_minutes: int
    window_timezone: str | None = None
    window_start_hour: int | None = None
    window_end_hour: int | None = None
    response_count: int
    created_at: datetime
    closes_at: datetime | None
    finalized_at: datetime | None
    finalized_time: datetime | None

    model_config = {"from_attributes": True}


class SlotAggregation(BaseModel):
    """Aggregated availability data for a time slot."""

    slot_start: datetime
    slot_end: datetime
    available_count: int  # Number of respondents who marked "available"
    if_needed_count: int  # Number who marked "if needed"
    total_count: int  # Total responses
    respondents: list[str]  # Names of respondents who are available
