"""Build what the models declare: oauth_states.state indexed but not unique,
user_sessions cascading with their user, the people identifier index under the
model's name.

Instances older than the complete-schema baseline may name the user_sessions
foreign key, the oauth_states.state unique key and the people index
differently, so they are found by what they cover rather than by name.

Revision ID: 20270110_model_drift
Revises: 20270109_calendar_id
Create Date: 2026-12-08
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20270110_model_drift"
down_revision: Union[str, None] = "20270109_calendar_id"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

USER_SESSION_FKS = """
    SELECT c.conname FROM pg_constraint c
    JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
    WHERE c.conrelid = 'user_sessions'::regclass AND c.contype = 'f'
      AND a.attname = 'user_id' AND cardinality(c.conkey) = 1
"""


def replace_user_session_fk(on_delete: str) -> None:
    op.execute(
        f"""
        DO $$
        DECLARE fk text;
        BEGIN
            FOR fk IN {USER_SESSION_FKS} LOOP
                EXECUTE format('ALTER TABLE user_sessions DROP CONSTRAINT %I', fk);
            END LOOP;
        END $$
        """
    )
    op.execute(
        "ALTER TABLE user_sessions ADD CONSTRAINT user_sessions_user_id_fkey "
        f"FOREIGN KEY (user_id) REFERENCES users (id) {on_delete}"
    )


DROP_STATE_UNIQUE = """
DO $$
DECLARE
    state_col int2 := (
        SELECT attnum FROM pg_attribute
        WHERE attrelid = 'oauth_states'::regclass AND attname = 'state'
    );
    name text;
BEGIN
    FOR name IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'oauth_states'::regclass AND contype = 'u'
          AND conkey = ARRAY[state_col]
    LOOP
        EXECUTE format('ALTER TABLE oauth_states DROP CONSTRAINT %I', name);
    END LOOP;
    FOR name IN
        SELECT indexrelid::regclass::text FROM pg_index
        WHERE indrelid = 'oauth_states'::regclass AND indisunique
          AND indnatts = 1 AND indkey[0] = state_col
    LOOP
        EXECUTE format('DROP INDEX %s', name);
    END LOOP;
END $$;
"""


def upgrade() -> None:
    op.execute(DROP_STATE_UNIQUE)
    op.execute("CREATE INDEX IF NOT EXISTS ix_oauth_states_state ON oauth_states (state)")

    replace_user_session_fk("ON DELETE CASCADE")

    op.execute(
        """
        DO $$
        BEGIN
            IF to_regclass('ix_people_identifier') IS NULL THEN
                ALTER INDEX IF EXISTS ix_people_new_identifier RENAME TO ix_people_identifier;
            ELSE
                DROP INDEX IF EXISTS ix_people_new_identifier;
            END IF;
        END $$
        """
    )


def downgrade() -> None:
    op.execute("ALTER INDEX IF EXISTS ix_people_identifier RENAME TO ix_people_new_identifier")
    replace_user_session_fk("")
    op.execute("DROP INDEX IF EXISTS ix_oauth_states_state")
