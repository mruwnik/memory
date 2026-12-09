"""The three implementations of the read-access rule agree: the per-item Python
check, the SQL filter and the Qdrant filter chunk search applies."""

import hashlib
import uuid

import pytest

from memory.api.search.embeddings import qdrant_access_filter
from memory.common.access_control import apply_access_filter_to_query, build_access_filter, user_can_access
from memory.common.content_processing import process_content_item
from memory.common.db.models import Note, Person, SourceItem
from memory.common.db.models.sources import GithubAccount, GithubRepo, Project

# name: (project, sensitivity, created by the user, the user's person linked)
ITEMS = {
    "own project, basic": ("mine", "basic", False, False),
    "own project, internal": ("mine", "internal", False, False),
    "own project, confidential": ("mine", "confidential", False, False),
    "other project, basic": ("other", "basic", False, False),
    "no project": (None, "basic", False, False),
    "public": ("other", "public", False, False),
    "created by the user": ("other", "confidential", True, False),
    "linked to the user's person": ("other", "confidential", False, True),
    "hidden, created by the user": ("mine", "hidden", True, False),
}


@pytest.fixture
def projects(db_session, regular_user):
    account = GithubAccount(user_id=regular_user.id, name="acct", auth_type="pat", access_token="t")
    db_session.add(account)
    db_session.flush()
    repo = GithubRepo(account_id=account.id, github_id=1, owner="o", name="r")
    db_session.add(repo)
    db_session.flush()
    made = {
        key: Project(repo_id=repo.id, github_id=n, number=n, title=key, state="open")
        for n, key in enumerate(["mine", "other"], start=1)
    }
    db_session.add_all(made.values())
    db_session.commit()
    return made


@pytest.fixture
def items(db_session, qdrant, regular_user, projects):
    person = Person(identifier=f"parity-{uuid.uuid4().hex[:8]}", display_name="Parity", user_id=regular_user.id)
    db_session.add(person)
    db_session.commit()
    made = {}
    for name, (project, sensitivity, created, linked) in ITEMS.items():
        note = Note(
            content=f"Parity note: {name}. " * 5,
            modality="text",
            sha256=hashlib.sha256(f"parity-{name}-{uuid.uuid4()}".encode()).digest(),
            project_id=projects[project].id if project else None,
            sensitivity=sensitivity,
            creator_id=regular_user.id if created else None,
            people=[person] if linked else [],
        )
        process_content_item(note, db_session)
        made[note.id] = name
    db_session.refresh(regular_user)
    return made


def visible_in_qdrant(qdrant, access_filter, ids) -> set[int]:
    scroll_filter = qdrant_access_filter(access_filter)
    if scroll_filter is None:
        return set()
    points = qdrant.scroll(collection_name="text", scroll_filter=scroll_filter, with_payload=True, limit=1000)[0]
    return {p.payload["source_id"] for p in points} & set(ids)


@pytest.mark.parametrize("role", ["contributor", "manager", "admin", None])
@pytest.mark.parametrize("admin_scope", [False, True])
def test_python_sql_and_qdrant_grant_the_same_items(db_session, qdrant, regular_user, projects, items, role, admin_scope):
    regular_user.scopes = ["*"] if admin_scope else ["read"]
    roles = {projects["mine"].id: role} if role else {}
    access_filter = build_access_filter(regular_user, roles)
    rows = {
        row.id: row for row in db_session.query(SourceItem).filter(SourceItem.id.in_(items))
    }

    python = {items[i] for i, row in rows.items() if user_can_access(regular_user, row, roles)}
    sql = {
        items[i]
        for (i,) in apply_access_filter_to_query(
            db_session.query(SourceItem.id).filter(SourceItem.id.in_(items)), access_filter
        )
    }
    vector = {items[i] for i in visible_in_qdrant(qdrant, access_filter, items)}

    # Every case can see at least the public item, so agreeing on nothing would be a broken setup.
    assert python == sql == vector != set()
