"""The migrated schema is the one the models declare."""

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from memory.common.db.autogenerate import include_object
from memory.common.db.models import Base

# Expression indexes, which autogenerate can't compare: the migrations own them.
EXPRESSION_INDEXES = {
    "unique_github_repo_owner_name",
    "people_lower_display_name_idx",
    "people_lower_aliases_idx",
    "people_lower_email_idx",
    "people_contact_info_idx",
    "telemetry_events_span_uniq",
}


def is_expression_index(diff) -> bool:
    return isinstance(diff, tuple) and diff[0] == "remove_index" and diff[1].name in EXPRESSION_INDEXES


def test_the_migrations_build_what_the_models_declare(db_engine):
    with db_engine.connect() as conn:
        context = MigrationContext.configure(
            conn, opts={"include_object": include_object, "compare_type": False}
        )
        diffs = compare_metadata(context, Base.metadata)

    assert [d for d in diffs if not is_expression_index(d)] == []
