"""Index the case-insensitive Person lookups ingest runs per address and user.

Name, alias, email and Slack id lookups each scanned the whole people table
(and alias matching loaded every Person into Python).

Revision ID: 20270108_people_lookup_idx
Revises: 20270107_imap_uidvalidity
Create Date: 2026-12-08
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20270108_people_lookup_idx"
down_revision: Union[str, None] = "20270107_imap_uidvalidity"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION people_lower_aliases(aliases text[]) RETURNS text[]
        LANGUAGE sql IMMUTABLE PARALLEL SAFE
        AS $$ SELECT coalesce(array_agg(lower(a)), '{}') FROM unnest(aliases) AS a $$
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS people_lower_display_name_idx ON people (lower(display_name))"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS people_lower_aliases_idx ON people "
        "USING gin (people_lower_aliases(aliases))"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS people_lower_email_idx ON people "
        "USING gin ((lower((contact_info -> 'email')::text)::jsonb) jsonb_path_ops)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS people_contact_info_idx ON people "
        "USING gin (contact_info jsonb_path_ops)"
    )


def downgrade() -> None:
    for index in (
        "people_contact_info_idx",
        "people_lower_email_idx",
        "people_lower_aliases_idx",
        "people_lower_display_name_idx",
    ):
        op.execute(f"DROP INDEX IF EXISTS {index}")
    op.execute("DROP FUNCTION IF EXISTS people_lower_aliases(text[])")
