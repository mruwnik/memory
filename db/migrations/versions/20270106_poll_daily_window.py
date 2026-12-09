"""Daily hour window on availability polls.

Revision ID: 20270106_poll_daily_window
Revises: 20270105_refresh_session_idx
Create Date: 2026-12-08
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "20270106_poll_daily_window"
down_revision: Union[str, None] = "20270105_refresh_session_idx"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("availability_polls", sa.Column("window_timezone", sa.String(64), nullable=True))
    op.add_column("availability_polls", sa.Column("window_start_hour", sa.Integer(), nullable=True))
    op.add_column("availability_polls", sa.Column("window_end_hour", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("availability_polls", "window_end_hour")
    op.drop_column("availability_polls", "window_start_hour")
    op.drop_column("availability_polls", "window_timezone")
