"""Upgrading rehashes tasks still on the title-only hash to the per-user one."""
import hashlib
import importlib.util
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from memory.api.MCP.servers.organizer import task_hash


def load_migration():
    path = Path(__file__).parents[4] / "db/migrations/versions/20270114_task_hash_per_user.py"
    spec = importlib.util.spec_from_file_location("task_hash_per_user_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def legacy(title: str) -> bytes:
    return hashlib.sha256(f"task:{title}".encode()).digest()


def test_upgrade_rehashes_only_title_only_task_hashes(db_session):
    module = load_migration()
    db = db_session.connection()
    db.execute(text("CREATE SCHEMA task_hash_migration_test"))
    db.execute(text("SET LOCAL search_path TO task_hash_migration_test"))
    db.execute(text("CREATE TABLE source_item (id bigint PRIMARY KEY, sha256 bytea, creator_id bigint)"))
    db.execute(text("CREATE TABLE task (id bigint PRIMARY KEY, task_title text NOT NULL)"))
    meeting_hash = hashlib.sha256(b"meeting action item").digest()
    rows = [
        (1, legacy("Pay rent"), 7, "Pay rent"),
        (2, legacy("Call mum"), None, "Call mum"),
        (3, task_hash(7, "Already new"), 7, "Already new"),
        (4, meeting_hash, 7, "From a meeting"),
    ]
    for id_, sha, creator, title in rows:
        db.execute(
            text("INSERT INTO source_item VALUES (:id, :sha, :creator)"),
            {"id": id_, "sha": sha, "creator": creator},
        )
        db.execute(text("INSERT INTO task VALUES (:id, :title)"), {"id": id_, "title": title})

    with Operations.context(MigrationContext.configure(db)):
        module.upgrade()
    hashes = db.execute(text("SELECT id, sha256 FROM source_item ORDER BY id")).all()
    db_session.rollback()

    assert [(id_, bytes(sha)) for id_, sha in hashes] == [
        (1, task_hash(7, "Pay rent")),
        (2, task_hash(None, "Call mum")),
        (3, task_hash(7, "Already new")),
        (4, meeting_hash),
    ]
