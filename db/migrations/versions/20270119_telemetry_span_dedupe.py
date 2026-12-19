"""Telemetry spans are unique per user by trace and span id, so at-least-once
redeliveries (Claude Console telemetry destinations) are stored once.

Revision ID: 20270119_telemetry_span_dedupe
Revises: 20270118_agent_may_start
Create Date: 2026-12-19
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20270119_telemetry_span_dedupe"
down_revision: Union[str, None] = "20270118_agent_may_start"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "CREATE UNIQUE INDEX telemetry_events_span_uniq ON telemetry_events "
        "(user_id, (attributes->>'trace_id'), (attributes->>'span_id')) "
        "WHERE event_type = 'span'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX telemetry_events_span_uniq")
