"""Upgrading turns sending off on every email account and makes off the default."""

import importlib.util
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text


def load_migration():
    path = (
        Path(__file__).parents[4] / "db/migrations/versions/20270115_email_send_off.py"
    )
    spec = importlib.util.spec_from_file_location("email_send_off_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_upgrade_turns_sending_off_for_existing_and_new_accounts(db_session):
    module = load_migration()
    db = db_session.connection()
    db.execute(text("CREATE SCHEMA email_send_off_migration_test"))
    db.execute(text("SET LOCAL search_path TO email_send_off_migration_test"))
    db.execute(
        text(
            "CREATE TABLE email_accounts (id int PRIMARY KEY, send_enabled boolean NOT NULL DEFAULT true)"
        )
    )
    db.execute(text("INSERT INTO email_accounts VALUES (1, true), (2, false)"))

    with Operations.context(MigrationContext.configure(db)):
        module.upgrade()
    db.execute(text("INSERT INTO email_accounts (id) VALUES (3)"))
    rows = db.execute(
        text("SELECT id, send_enabled FROM email_accounts ORDER BY id")
    ).all()
    db_session.rollback()

    assert rows == [(1, False), (2, False), (3, False)]
