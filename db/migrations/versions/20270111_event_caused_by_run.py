"""The agent run whose tool call wrote an item event, so routing never feeds a
subscription what its own runs wrote.

Revision ID: 20270111_event_run
Revises: 20270110_model_drift
Create Date: 2026-12-08
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "20270111_event_run"
down_revision: Union[str, None] = "20270110_model_drift"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("events", sa.Column("caused_by_run", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("events", "caused_by_run")
