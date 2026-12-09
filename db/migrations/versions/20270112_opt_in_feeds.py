"""LessWrong sync is opt-in: switch it off on every instance. An admin who
wants it turns it back on.

Comics need nothing here: their switch is the `sync_comics` instance setting,
off unless an admin turns it on.

Revision ID: 20270112_opt_in_feeds
Revises: 20270111_event_run
Create Date: 2026-12-08
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20270112_opt_in_feeds"
down_revision: Union[str, None] = "20270111_event_run"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("UPDATE forum_sync_configs SET active = false WHERE forum = 'lesswrong'")


def downgrade() -> None:
    pass
