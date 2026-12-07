"""Mail Message-IDs are unique per email account instead of across all accounts.

Drops whatever unique constraint or index covers message_id alone (its name
differs on instances older than the complete-schema baseline) and builds a
unique index on (email_account_id, message_id). The index build blocks writes
to mail_message while it runs. A downgrade fails once two accounts store the
same Message-ID.

Revision ID: 20270104_mail_msgid_per_account
Revises: 20270103_access_payload_stale
Create Date: 2026-12-07
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20270104_mail_msgid_per_account"
down_revision: Union[str, None] = "20270103_access_payload_stale"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


DROP_GLOBAL_UNIQUE = """
DO $$
DECLARE
    message_id_col int2 := (
        SELECT attnum FROM pg_attribute
        WHERE attrelid = 'mail_message'::regclass AND attname = 'message_id'
    );
    name text;
BEGIN
    FOR name IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'mail_message'::regclass AND contype = 'u'
          AND conkey = ARRAY[message_id_col]
    LOOP
        EXECUTE format('ALTER TABLE mail_message DROP CONSTRAINT %I', name);
    END LOOP;
    FOR name IN
        SELECT indexrelid::regclass::text FROM pg_index
        WHERE indrelid = 'mail_message'::regclass AND indisunique
          AND indnatts = 1 AND indkey[0] = message_id_col
    LOOP
        EXECUTE format('DROP INDEX %s', name);
    END LOOP;
END $$;
"""


def upgrade() -> None:
    op.execute(DROP_GLOBAL_UNIQUE)
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS mail_account_message_id_key "
        "ON mail_message (email_account_id, message_id)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS mail_account_message_id_key")
    op.execute("ALTER TABLE mail_message ADD CONSTRAINT mail_message_message_id_key UNIQUE (message_id)")
