"""Agent definitions list the worker-only definitions their runs may start. Every
list starts empty, so runs stop starting worker-only children until their owner
fills it.

Revision ID: 20270118_agent_may_start
Revises: 20270117_email_send_off
Create Date: 2026-12-09
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "20270118_agent_may_start"
down_revision: Union[str, None] = "20270117_email_send_off"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "agent_definitions",
        sa.Column(
            "may_start",
            postgresql.ARRAY(sa.Integer()),
            nullable=False,
            server_default="{}",
        ),
    )


def downgrade() -> None:
    op.drop_column("agent_definitions", "may_start")
