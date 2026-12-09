"""The calendars each calendar event was seen in. An event stays one row per
account (a meeting has the same id in every attendee's calendar), and is
judged deleted only once no calendar that may hold it still does.

Revision ID: 20270109_calendar_id
Revises: 20270108_people_lookup_idx
Create Date: 2026-12-08
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "20270109_calendar_id"
down_revision: Union[str, None] = "20270108_people_lookup_idx"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "calendar_event",
        sa.Column(
            "calendar_ids",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )


def downgrade() -> None:
    op.drop_column("calendar_event", "calendar_ids")
