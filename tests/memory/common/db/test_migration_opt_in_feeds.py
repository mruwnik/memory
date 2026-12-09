"""LessWrong is off after the upgrade, whatever it was before."""

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from memory.common.db.models import ForumPost, ForumSyncConfig

MIGRATION = Path(__file__).parents[4] / "db/migrations/versions/20270112_opt_in_feeds.py"


def run_upgrade(db_session) -> None:
    spec = importlib.util.spec_from_file_location("opt_in_feeds_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(db_session.connection())):
        module.upgrade()


@pytest.mark.parametrize(
    "synced, has_posts, active",
    [
        (False, False, True),
        (True, False, True),
        (False, True, True),
        (True, True, True),
        (True, True, False),
    ],
)
def test_lesswrong_is_switched_off(db_session, synced, has_posts, active):
    # merge: the migration chain that built the test DB may have seeded this row
    db_session.merge(
        ForumSyncConfig(
            forum="lesswrong", active=active, last_sync_at=datetime(2026, 1, 1, tzinfo=timezone.utc) if synced else None
        )
    )
    db_session.add_all(
        [ForumPost(url="https://www.lesswrong.com/posts/x", sha256=b"p" * 32, modality="forum", title="x")] if has_posts else []
    )
    db_session.commit()

    run_upgrade(db_session)

    assert db_session.execute(text("SELECT active FROM forum_sync_configs")).scalar() is False


def test_a_forum_config_made_on_first_use_starts_off(db_session):
    db_session.execute(text("DELETE FROM forum_sync_configs"))
    assert ForumSyncConfig.load(db_session, "lesswrong").active is False
