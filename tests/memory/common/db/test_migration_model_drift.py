import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

MIGRATION = Path(__file__).parents[4] / "db/migrations/versions/20270110_model_drift.py"


def migration():
    spec = importlib.util.spec_from_file_location("model_drift", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Instances older than the complete-schema baseline may name these differently.
@pytest.mark.parametrize(
    "people_indexes, user_fk, state_uniques",
    [
        (["ix_people_new_identifier"], "user_sessions_user_id_fkey", []),
        (["ix_people_new_identifier", "ix_people_identifier"], "fk_user_sessions_user", []),
        (["ix_people_identifier"], "user_sessions_user_fk", []),
        (["ix_people_identifier"], "user_sessions_user_fk", ["CREATE UNIQUE INDEX ix_oauth_states_state ON oauth_states (state)"]),
        (["ix_people_identifier"], "user_sessions_user_fk", ["ALTER TABLE oauth_states ADD CONSTRAINT oauth_states_state_key UNIQUE (state)"]),
    ],
)
def test_the_schema_ends_as_the_models_declare_it(db_session, people_indexes, user_fk, state_uniques):
    db = db_session.connection()
    db.execute(text("CREATE SCHEMA model_drift_migration_test"))
    db.execute(text("SET LOCAL search_path TO model_drift_migration_test"))
    db.execute(text("CREATE TABLE users (id int PRIMARY KEY)"))
    db.execute(text("CREATE TABLE user_sessions (id text PRIMARY KEY, user_id int)"))
    db.execute(text(f"ALTER TABLE user_sessions ADD CONSTRAINT {user_fk} FOREIGN KEY (user_id) REFERENCES users (id)"))
    db.execute(text("CREATE TABLE oauth_states (id int PRIMARY KEY, state text)"))
    for statement in state_uniques:
        db.execute(text(statement))
    db.execute(text("CREATE TABLE people (id int PRIMARY KEY, identifier text)"))
    for index in people_indexes:
        db.execute(text(f"CREATE UNIQUE INDEX {index} ON people (identifier)"))
    db.execute(text("INSERT INTO users VALUES (1)"))
    db.execute(text("INSERT INTO user_sessions VALUES ('s', 1)"))
    db.execute(text("INSERT INTO oauth_states VALUES (1, 'a'), (2, 'b')"))

    with Operations.context(MigrationContext.configure(db)):
        migration().upgrade()
    db.execute(text("INSERT INTO oauth_states VALUES (3, 'a')"))
    db.execute(text("DELETE FROM users"))
    sessions = db.execute(text("SELECT count(*) FROM user_sessions")).scalar()
    states = db.execute(text("SELECT id FROM oauth_states ORDER BY id")).scalars().all()
    indexes = set(
        db.execute(
            text("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() AND indexname LIKE 'ix_%'")
        ).scalars()
    )
    db_session.rollback()

    assert (sessions, states) == (0, [1, 2, 3])
    assert indexes == {"ix_people_identifier", "ix_oauth_states_state"}
