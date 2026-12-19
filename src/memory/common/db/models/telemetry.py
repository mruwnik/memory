"""
Database models for telemetry collection.

Stores OpenTelemetry metrics and events for usage analysis,
cost tracking, and pattern identification.
"""

from __future__ import annotations
from datetime import datetime, timezone
from typing import Any, TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    text,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship, Mapped, mapped_column

from memory.common.db.models.base import Base

if TYPE_CHECKING:
    from memory.common.db.models.users import User


class TelemetryEvent(Base):
    """
    Raw OTLP events.

    Stores both metrics (counters/gauges) and log events in a unified table.

    Event types:
    - 'metric': Counter/gauge values (token.usage, cost.usage, session.count, etc.)
    - 'log': Structured events (user_prompt, tool_result, api_request, api_error)
    """

    __tablename__ = "telemetry_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    # User who reported this event
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    user: Mapped[User] = relationship("User", lazy="select")

    # The API key that sent the event; None for session-token and server-side writes
    api_key_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )

    # Event classification
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)  # 'metric' or 'log'
    name: Mapped[str] = mapped_column(String(100), nullable=False)  # e.g., 'token.usage', 'user_prompt'

    # Numeric value (for counters/gauges)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)

    # Session tracking - stores session UUID as string
    session_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)

    # Common dimensions extracted for efficient querying
    source: Mapped[str | None] = mapped_column(String(100), nullable=True)  # e.g., model name, tool name
    tool_name: Mapped[str | None] = mapped_column(String(100), nullable=True)

    # Full OTLP attributes (token_type, cost_type, etc.)
    attributes: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)

    # For log events: body content (prompt hash, error message, etc.)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)

    # How many raw metric rows an hourly rollup summed into this one; NULL for a raw row.
    samples: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        Index("idx_telemetry_events_timestamp", "timestamp"),
        Index("idx_telemetry_events_user_ts", "user_id", "timestamp"),
        Index("idx_telemetry_events_name_ts", "name", "timestamp"),
        Index("idx_telemetry_events_type_name", "event_type", "name"),
        Index("idx_telemetry_events_session", "session_id", "timestamp"),
        Index("idx_telemetry_events_source", "source", "timestamp"),
        Index(
            "idx_telemetry_events_api_key",
            "api_key_id",
            "timestamp",
            postgresql_where=text("api_key_id IS NOT NULL"),
        ),
        # Lets the rollup find raw metrics without rescanning rolled-up history.
        Index(
            "idx_telemetry_events_unrolled",
            "name",
            "timestamp",
            postgresql_where=text("event_type = 'metric' AND samples IS NULL"),
        ),
        # GIN index for JSONB attribute queries
        Index("idx_telemetry_events_attrs", "attributes", postgresql_using="gin"),
        # Span delivery is at-least-once; this makes a redelivery a no-op insert.
        Index(
            "telemetry_events_span_uniq",
            "user_id",
            text("(attributes ->> 'trace_id')"),
            text("(attributes ->> 'span_id')"),
            unique=True,
            postgresql_where=text("event_type = 'span'"),
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<TelemetryEvent(id={self.id}, type={self.event_type}, "
            f"name={self.name}, value={self.value})>"
        )
