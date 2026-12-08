"""Cap each OAuth client's tokens to the system scopes granted to the client.

Clients registered before this keep their users' full scopes (``*``), so nothing in
use loses access; new registrations get the mcp_client_default_scopes setting.

Revision ID: 20270106_oauth_client_scopes
Revises: 20270105_refresh_session_idx
Create Date: 2026-12-08
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "20270106_oauth_client_scopes"
down_revision: Union[str, None] = "20270105_refresh_session_idx"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "oauth_client",
        sa.Column(
            "granted_scopes",
            postgresql.ARRAY(sa.String()),
            nullable=False,
            server_default=sa.text("ARRAY['*']::varchar[]"),
        ),
    )
    # Only the backfill should default to full access, never a new insert.
    op.alter_column("oauth_client", "granted_scopes", server_default=None)


def downgrade() -> None:
    op.drop_column("oauth_client", "granted_scopes")
