"""Telemetry metrics can be rolled up hourly: samples counts the raw rows a rolled row sums.

Revision ID: 20270120_telemetry_rollup
Revises: 20270119_telemetry_span_dedupe
Create Date: 2026-12-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "20270120_telemetry_rollup"
down_revision: Union[str, None] = "20270119_telemetry_span_dedupe"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("telemetry_events", sa.Column("samples", sa.Integer(), nullable=True))
    # CONCURRENTLY: a plain build blocks telemetry inserts while it scans the table.
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_telemetry_events_unrolled")
        op.execute(
            "CREATE INDEX CONCURRENTLY idx_telemetry_events_unrolled ON telemetry_events "
            "(name, timestamp) WHERE event_type = 'metric' AND samples IS NULL"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_telemetry_events_unrolled")
    op.drop_column("telemetry_events", "samples")
