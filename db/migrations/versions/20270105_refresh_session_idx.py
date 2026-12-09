"""Index oauth_refresh_tokens.access_token_session_id.

Every request on a refreshed OAuth session looks up the refresh token issued
with it, to check that its client is still permitted.

Revision ID: 20270105_refresh_session_idx
Revises: 20270104_mail_msgid_per_account
Create Date: 2026-12-07
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20270105_refresh_session_idx"
down_revision: Union[str, None] = "20270104_mail_msgid_per_account"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEX = "ix_oauth_refresh_tokens_access_token_session_id"


def upgrade() -> None:
    op.create_index(INDEX, "oauth_refresh_tokens", ["access_token_session_id"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index(INDEX, table_name="oauth_refresh_tokens", if_exists=True)
