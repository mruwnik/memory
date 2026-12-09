"""UIDVALIDITY per IMAP folder on email accounts.

Revision ID: 20270107_imap_uidvalidity
Revises: 20270106_poll_daily_window
Create Date: 2026-12-08
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB


revision: str = "20270107_imap_uidvalidity"
down_revision: Union[str, None] = "20270106_poll_daily_window"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "email_accounts",
        sa.Column("imap_uidvalidity", JSONB(), nullable=False, server_default="{}"),
    )


def downgrade() -> None:
    op.drop_column("email_accounts", "imap_uidvalidity")
