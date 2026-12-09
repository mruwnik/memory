"""Sign-ins pending at the upgrade, keyed by their client's state, can't complete after it."""
import importlib.util
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

MIGRATION = Path(__file__).parents[4] / "db/migrations/versions/20270114_oauth_client_state.py"


def test_pending_sign_ins_are_dropped_and_completed_ones_kept(db_session):
    spec = importlib.util.spec_from_file_location("oauth_client_state", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db = db_session.connection()
    db.execute(text("CREATE SCHEMA oauth_client_state_migration_test"))
    db.execute(text("SET LOCAL search_path TO oauth_client_state_migration_test"))
    db.execute(text("CREATE TABLE oauth_states (id int PRIMARY KEY, state text, user_id int, code text)"))
    db.execute(text(
        "INSERT INTO oauth_states VALUES (1, 'pending', NULL, NULL), (2, 'signed-in', 7, 'code_x'), "
        "(3, 'exchanged', 7, NULL)"
    ))

    with Operations.context(MigrationContext.configure(db)):
        module.upgrade()
    states = db.execute(text("SELECT state FROM oauth_states ORDER BY id")).scalars().all()
    db_session.rollback()

    assert states == ["signed-in", "exchanged"]
