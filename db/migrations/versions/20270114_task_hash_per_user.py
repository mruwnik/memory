"""Tasks created through organizer_create_task are deduplicated on a hash of the
creator and the title. Rows still on the older title-only hash are rehashed so
create_task and update_task find them.

Revision ID: 20270114_task_hash_per_user
Revises: 20270113_held_back
Create Date: 2026-12-09
"""

import hashlib
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "20270114_task_hash_per_user"
down_revision: Union[str, None] = "20270113_held_back"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    db = op.get_bind()
    rows = db.execute(
        sa.text(
            "SELECT t.id, t.task_title, s.creator_id, s.sha256 "
            "FROM task t JOIN source_item s ON s.id = t.id"
        )
    ).all()
    updates = [
        {"id": id_, "sha": hashlib.sha256(f"task\0{creator_id}\0{title}".encode()).digest()}
        for id_, title, creator_id, sha in rows
        if bytes(sha) == hashlib.sha256(f"task:{title}".encode()).digest()
    ]
    if updates:
        db.execute(sa.text("UPDATE source_item SET sha256 = :sha WHERE id = :id"), updates)


def downgrade() -> None:
    pass
