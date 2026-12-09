"""Deliveries record whether a cap deferred them, apart from not_before, which a
failed claim's retry wait also sets.

Pending deliveries that already wait are marked held back, as the old reading
of not_before treated them.

Revision ID: 20270113_held_back
Revises: 20270112_opt_in_feeds
Create Date: 2026-12-08
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "20270113_held_back"
down_revision: Union[str, None] = "20270112_opt_in_feeds"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "deliveries",
        sa.Column("held_back", sa.Boolean(), nullable=False, server_default="false"),
    )
    op.execute(
        "UPDATE deliveries SET held_back = true "
        "WHERE status = 'pending' AND not_before IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_column("deliveries", "held_back")
