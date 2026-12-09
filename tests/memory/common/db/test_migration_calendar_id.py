"""Events stored before calendars were recorded have none."""
import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text


@pytest.fixture
def module():
    path = Path(__file__).parents[4] / "db/migrations/versions/20270109_calendar_id.py"
    spec = importlib.util.spec_from_file_location("calendar_id_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_calendar_id_migration_records_no_calendars_for_stored_events(db_session, module):
    db = db_session.connection()
    db.execute(text("CREATE SCHEMA calendar_id_migration_test"))
    db.execute(text("SET LOCAL search_path TO calendar_id_migration_test"))
    db.execute(text("CREATE TABLE calendar_event (id integer PRIMARY KEY, calendar_account_id integer, external_id text)"))
    db.execute(text("INSERT INTO calendar_event VALUES (1, 1, 'meeting'), (2, NULL, 'meeting')"))

    with Operations.context(MigrationContext.configure(db)):
        module.upgrade()
    db.execute(text("INSERT INTO calendar_event (id, calendar_account_id, external_id) VALUES (3, 1, 'other')"))

    assert db.execute(text("SELECT calendar_ids FROM calendar_event ORDER BY id")).scalars().all() == [[], [], []]
    db_session.rollback()
