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
    # CONCURRENTLY: telemetry_events can be the largest table, and a plain build
    # blocks every telemetry insert while it scans. A failed concurrent build
    # leaves an invalid index behind, so drop any leftover before building.
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS telemetry_events_span_uniq")
        op.execute(
            "CREATE UNIQUE INDEX CONCURRENTLY telemetry_events_span_uniq ON telemetry_events "
            "(user_id, (attributes->>'trace_id'), (attributes->>'span_id')) "
            "WHERE event_type = 'span'"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS telemetry_events_span_uniq")
