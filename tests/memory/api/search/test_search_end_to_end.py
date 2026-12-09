# pyright: reportFunctionMemberAccess=false
"""core_search as wired: items ingested into Postgres and Qdrant, searched by a user
whose access comes from their team roles, through both arms, fusion and the final merge."""

import hashlib
import importlib

import pytest

from memory.api.MCP.servers.core import list_items, search
from memory.common.content_processing import process_content_item
from memory.common.db.models import MailMessage, Note, Person, Team
from memory.common.db.models.sources import Project, project_teams, team_members
from tests.conftest import mcp_auth_context

TEXT = "harbour budget review for the quarterly planning meeting"


def note(db, name: str, people: list[Person] | None = None, **fields) -> Note:
    item = Note(
        content=f"{TEXT} ({name})",
        modality="text",
        sha256=hashlib.sha256(name.encode()).digest(),
        **fields,
    )
    item.people = people or []
    process_content_item(item, db)
    return item


def mail(db, name: str, subject: str, **fields) -> MailMessage:
    item = MailMessage(
        content=f"Subject: {subject}\n\n{TEXT} ({name})",
        parsed_body=f"{TEXT} ({name})",
        subject=subject,
        sender="sender@example.com",
        recipients=["member@example.com"],
        folder="INBOX",
        message_id=f"<{name}@example.com>",
        sha256=hashlib.sha256(name.encode()).digest(),
        **fields,
    )
    process_content_item(item, db)
    return item


@pytest.fixture(autouse=True)
def patient_embedding_arm(monkeypatch):
    """The arm's timeout is wall-clock, so on a loaded machine Qdrant can overrun it,
    and a dropped arm changes what the access assertions see."""
    # The package re-exports a function named search over its module.
    search_module = importlib.import_module("memory.api.search.search")
    arm = search_module.search_chunks_embeddings
    monkeypatch.setattr(
        search_module,
        "search_chunks_embeddings",
        lambda queries, modalities, limit, filters, timeout: arm(queries, modalities, limit, filters, 300),
    )


@pytest.fixture
def library(db_session, qdrant, regular_user, user_session, admin_session):
    """A member of Alpha's team (contributor there: public and basic) and an admin."""
    alpha, beta = Project(title="Alpha", state="open"), Project(title="Beta", state="open")
    team = Team(name="Alpha team", slug="alpha-team")
    person = Person(identifier="member", display_name="Member", user_id=regular_user.id)
    stranger = Person(identifier="stranger", display_name="Stranger")
    db_session.add_all([alpha, beta, team, person, stranger])
    db_session.flush()
    db_session.execute(project_teams.insert().values(project_id=alpha.id, team_id=team.id))
    db_session.execute(
        team_members.insert().values(team_id=team.id, person_id=person.id, role="member")
    )
    db_session.commit()

    items = {
        "alpha_basic": note(db_session, "alpha_basic", project_id=alpha.id, sensitivity="basic", tags=["ops"]),
        "alpha_confidential": note(db_session, "alpha_confidential", project_id=alpha.id, sensitivity="confidential", tags=["ops", "board"]),
        "beta_basic": note(db_session, "beta_basic", project_id=beta.id, sensitivity="basic", tags=["ops"]),
        "beta_public": note(db_session, "beta_public", project_id=beta.id, sensitivity="public"),
        "unfiled": note(db_session, "unfiled", project_id=None, sensitivity="basic"),
        "own": note(db_session, "own", project_id=beta.id, sensitivity="confidential", creator_id=regular_user.id),
        "linked": note(db_session, "linked", [person], project_id=beta.id, sensitivity="confidential"),
        "strangers": note(db_session, "strangers", [stranger], project_id=beta.id, sensitivity="confidential"),
        "alpha_mail": mail(db_session, "alpha_mail", "Harbour invoice", project_id=alpha.id, sensitivity="basic"),
        "beta_mail": mail(db_session, "beta_mail", "Harbour invoice", project_id=beta.id, sensitivity="basic"),
    }
    db_session.commit()
    return {
        "items": items,
        "tokens": {"member": user_session.token, "admin": admin_session.token},
        "person": person.id,
    }


MEMBER_SEES = {"alpha_basic", "beta_public", "own", "linked", "alpha_mail"}
EVERYTHING = MEMBER_SEES | {"alpha_confidential", "beta_basic", "unfiled", "strangers", "beta_mail"}
# An item linked to nobody passes a person filter, as in both arms
UNLINKED = EVERYTHING - {"linked", "strangers"}


@pytest.mark.asyncio
@pytest.mark.parametrize("use_bm25", [True, False])
@pytest.mark.parametrize(
    "user, filters, expected",
    [
        ("member", lambda lib: {}, MEMBER_SEES),
        ("admin", lambda lib: {}, EVERYTHING),
        ("member", lambda lib: {"tags": ["ops"]}, {"alpha_basic"}),
        ("admin", lambda lib: {"tags": ["ops"]}, {"alpha_basic", "alpha_confidential", "beta_basic"}),
        ("member", lambda lib: {"exclude_tags": ["ops"]}, {"beta_public", "own", "linked", "alpha_mail"}),
        # A tag only hidden items carry must find nothing, not lift the restriction.
        ("member", lambda lib: {"tags": ["board"]}, set()),
        ("admin", lambda lib: {"tags": ["board"]}, {"alpha_confidential"}),
        ("member", lambda lib: {"person_id": lib["person"]}, MEMBER_SEES),
        ("admin", lambda lib: {"person_id": lib["person"]}, UNLINKED | {"linked"}),
    ],
)
async def test_search_returns_exactly_what_the_caller_may_read(
    library, user, filters, expected, use_bm25
):
    with mcp_auth_context(library["tokens"][user]):
        found = await search.fn(
            query=TEXT,
            filters=filters(library),
            use_bm25=use_bm25,
            use_hyde=False,
            use_reranking=False,
            use_query_analysis=False,
        )

    ids = {result["id"] for result in found["results"]}
    assert ids == {library["items"][name].id for name in expected}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "user, use_bm25, expected",
    [
        ("member", True, {"alpha_mail"}),
        ("admin", True, {"alpha_mail", "beta_mail"}),
        ("member", False, {"alpha_mail"}),
        ("admin", False, {"alpha_mail", "beta_mail"}),
    ],
)
async def test_a_subject_filter_matches_only_readable_mail(library, user, use_bm25, expected):
    # Qdrant can't match a subject substring, so the vector arm must neither
    # widen the results nor drop out
    with mcp_auth_context(library["tokens"][user]):
        found = await search.fn(
            query=TEXT,
            filters={"subject": "invoice"},
            use_bm25=use_bm25,
            use_hyde=False,
            use_reranking=False,
            use_query_analysis=False,
        )

    assert {r["id"] for r in found["results"]} == {library["items"][n].id for n in expected}


@pytest.mark.asyncio
@pytest.mark.parametrize("use_bm25", [True, False])
async def test_scored_search_keeps_what_the_llm_failed_to_score(
    library, llm_key, scripted_llm, serial_llm_charges, use_bm25
):
    # An empty script fails every scoring call; the results keep their fused scores,
    # which without reranking sit far below the LLM's min_score.
    with mcp_auth_context(library["tokens"]["member"]):
        found = await search.fn(
            query=TEXT,
            use_scores=True,
            use_bm25=use_bm25,
            use_hyde=False,
            use_reranking=False,
            use_query_analysis=False,
        )

    assert len(scripted_llm.requests) == len(MEMBER_SEES)
    assert {r["id"] for r in found["results"]} == {library["items"][n].id for n in MEMBER_SEES}


@pytest.mark.asyncio
async def test_mail_is_listed_under_the_mail_modality(library):
    # The mail is built without naming its modality, as a MailMessage defaults it.
    with mcp_auth_context(library["tokens"]["admin"]):
        listed = await list_items.fn(modalities={"mail"})

    assert {i["id"] for i in listed["items"]} == {
        library["items"][n].id for n in ("alpha_mail", "beta_mail")
    }
