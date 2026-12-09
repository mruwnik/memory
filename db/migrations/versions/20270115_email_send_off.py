"""Email accounts no longer send by default, and every existing account stops
sending until its owner turns Send back on.

Revision ID: 20270115_email_send_off
Revises: 20270114_oauth_client_state
Create Date: 2026-12-09
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "20270115_email_send_off"
down_revision: Union[str, None] = "20270114_oauth_client_state"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column("email_accounts", "send_enabled", server_default=sa.text("false"))
    op.execute("UPDATE email_accounts SET send_enabled = false")


def downgrade() -> None:
    op.alter_column("email_accounts", "send_enabled", server_default=sa.text("true"))
