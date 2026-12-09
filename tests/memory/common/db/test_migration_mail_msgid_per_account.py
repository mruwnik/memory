import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

MIGRATION = Path(__file__).parents[4] / "db/migrations/versions/20270104_mail_msgid_per_account.py"


def migration():
    spec = importlib.util.spec_from_file_location("mail_message_id_per_account", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Instances older than the complete-schema baseline may name the global unique differently.
@pytest.mark.parametrize(
    "global_unique",
    [
        "ALTER TABLE mail_message ADD CONSTRAINT mail_message_message_id_key UNIQUE (message_id)",
        "ALTER TABLE mail_message ADD CONSTRAINT mail_message_msgid UNIQUE (message_id)",
        "CREATE UNIQUE INDEX idx_mail_message_id ON mail_message (message_id)",
        "SELECT 1",
    ],
)
def test_message_ids_become_unique_per_account(db_session, global_unique):
    db = db_session.connection()
    db.execute(text("CREATE SCHEMA mail_message_id_migration_test"))
    db.execute(text("SET LOCAL search_path TO mail_message_id_migration_test"))
    db.execute(text("CREATE TABLE mail_message (id int PRIMARY KEY, email_account_id bigint, message_id text)"))
    db.execute(text("CREATE UNIQUE INDEX other_unique ON mail_message (email_account_id, id)"))
    db.execute(text(global_unique))

    with Operations.context(MigrationContext.configure(db)):
        migration().upgrade()
    db.execute(text("INSERT INTO mail_message VALUES (1, 1, '<m@x>'), (2, 2, '<m@x>')"))
    indexes = set(db.execute(text("SELECT indexname FROM pg_indexes WHERE tablename = 'mail_message' AND schemaname = current_schema()")).scalars())
    db_session.rollback()

    assert indexes == {"mail_message_pkey", "other_unique", "mail_account_message_id_key"}
