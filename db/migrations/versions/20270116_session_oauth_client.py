"""Record on each session the OAuth client it was issued to.

A session's client caps its scopes. Refreshed sessions have no authorization of
their own, so the client was found through the refresh token issued with them,
which rotation removes. Existing sessions are backfilled from their authorization,
else from their paired refresh token.

Revision ID: 20270116_session_oauth_client
Revises: 20270115_oauth_client_scopes
Create Date: 2026-12-09
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "20270116_session_oauth_client"
down_revision: Union[str, None] = "20270115_oauth_client_scopes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("user_sessions", sa.Column("oauth_client_id", sa.String(), nullable=True))
    op.execute(
        """
        UPDATE user_sessions s SET oauth_client_id = o.client_id
        FROM oauth_states o WHERE o.id = s.oauth_state_id
        """
    )
    op.execute(
        """
        UPDATE user_sessions s SET oauth_client_id = r.client_id
        FROM oauth_refresh_tokens r
        WHERE r.access_token_session_id = s.id AND s.oauth_client_id IS NULL
        """
    )
    op.create_foreign_key(
        "fk_user_sessions_oauth_client_id",
        "user_sessions",
        "oauth_client",
        ["oauth_client_id"],
        ["client_id"],
        ondelete="CASCADE",
    )
    op.create_index("ix_user_sessions_oauth_client_id", "user_sessions", ["oauth_client_id"])


def downgrade() -> None:
    op.drop_index("ix_user_sessions_oauth_client_id", table_name="user_sessions")
    op.drop_constraint("fk_user_sessions_oauth_client_id", "user_sessions", type_="foreignkey")
    op.drop_column("user_sessions", "oauth_client_id")
