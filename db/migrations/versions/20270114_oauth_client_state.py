"""Pending OAuth authorizations are keyed by a server-generated state; the
client's own state is kept apart, to be echoed back on the redirect.

Sign-ins still waiting at the login page are keyed by their client's state, so
they are dropped; their clients start again.

Revision ID: 20270114_oauth_client_state
Revises: 20270114_task_hash_per_user
Create Date: 2026-12-09
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "20270114_oauth_client_state"
down_revision: Union[str, None] = "20270114_task_hash_per_user"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("oauth_states", sa.Column("client_state", sa.String(), nullable=True))
    op.execute("DELETE FROM oauth_states WHERE user_id IS NULL AND code IS NULL")


def downgrade() -> None:
    op.drop_column("oauth_states", "client_state")
