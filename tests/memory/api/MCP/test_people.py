"""Tests for People MCP tools."""

from datetime import date
from unittest.mock import MagicMock, Mock, patch

import pytest

from memory.api.MCP.servers.core import list_items
from memory.api.MCP.servers.people import (
    delete,
    fetch,
    list_all,
    merge,
    tidbit_add,
    tidbit_delete,
    tidbit_list,
    tidbit_update,
    upsert,
)
from memory.agents.mcp_client import RUN_CLAIM
from memory.common.people_merge import REPOINTED_PERSON_COLUMNS, merge_people
from memory.common.db.models import (
    Base,
    BeeperAccount,
    BeeperNetwork,
    BeeperParticipant,
    Deadline,
    GithubItem,
    Person,
    PersonTidbit,
    Project,
)
from memory.common.celery_app import SYNC_PERSON_TIDBIT
from memory.common.db.models.discord import DiscordUser
from memory.common.db.models.sources import TranscriptAccount, transcript_account_task_people
from memory.common.content_processing import create_content_hash
from memory.common.notify import user_info_for
from memory.common.people import find_person_by_slack_id
from tests.conftest import in_block, make_source_item, mcp_auth_context, unwrapped


def get_fn(tool):
    """Extract underlying function from FunctionTool if wrapped, else return as-is."""
    return getattr(tool, "fn", tool)


@pytest.fixture
def sample_people(db_session, admin_user):
    """Create sample people for testing.

    With the new architecture:
    - Person is a thin identity record (no tags, content, etc.)
    - PersonTidbit holds the actual content with access control

    Note: Tidbits are created directly in the session without going through
    process_content_item, so they won't have embeddings. Tests requiring
    vector search won't find these tidbits.
    """
    people = []

    # Create Alice with tidbits
    alice = Person(
        identifier="alice_chen",
        display_name="Alice Chen",
        aliases=["@alice_c", "alice.chen@work.com"],
        contact_info={"email": "alice@example.com", "phone": "555-1234"},
    )
    db_session.add(alice)
    db_session.flush()  # Get alice.id

    alice_content_1 = "Tech lead on Platform team. Prefers async communication."
    alice_content_2 = "Met at PyCon 2023. Interested in distributed systems."
    alice_tidbits = [
        PersonTidbit(
            person_id=alice.id,
            content=alice_content_1,
            tidbit_type="note",
            tags=["work", "engineering"],
            creator_id=admin_user.id,
            modality="text",
            sha256=create_content_hash(alice_content_1),
        ),
        PersonTidbit(
            person_id=alice.id,
            content=alice_content_2,
            tidbit_type="memory",
            tags=["conference", "python"],
            creator_id=admin_user.id,
            modality="text",
            sha256=create_content_hash(alice_content_2),
        ),
    ]
    db_session.add_all(alice_tidbits)
    people.append(alice)

    # Create Bob with tidbits
    bob = Person(
        identifier="bob_smith",
        display_name="Bob Smith",
        aliases=["@bobsmith"],
        contact_info={"email": "bob@example.com"},
    )
    db_session.add(bob)
    db_session.flush()

    bob_content = "Product manager for the mobile team."
    bob_tidbits = [
        PersonTidbit(
            person_id=bob.id,
            content=bob_content,
            tidbit_type="note",
            tags=["work", "product"],
            creator_id=admin_user.id,
            modality="text",
            sha256=create_content_hash(bob_content),
        ),
    ]
    db_session.add_all(bob_tidbits)
    people.append(bob)

    # Create Carol with tidbits
    carol = Person(
        identifier="carol_jones",
        display_name="Carol Jones",
        aliases=[],
        contact_info={},
    )
    db_session.add(carol)
    db_session.flush()

    carol_content = "Freelance designer. Available for contract work."
    carol_tidbits = [
        PersonTidbit(
            person_id=carol.id,
            content=carol_content,
            tidbit_type="note",
            tags=["design", "freelance"],
            creator_id=admin_user.id,
            modality="text",
            sha256=create_content_hash(carol_content),
        ),
    ]
    db_session.add_all(carol_tidbits)
    people.append(carol)

    db_session.commit()

    # Refresh to get all relationships
    for person in people:
        db_session.refresh(person)

    return people


# =============================================================================
# Tests for upsert (create mode)
# =============================================================================


@pytest.mark.asyncio
async def test_upsert_create_success(db_session, admin_session):
    """Test creating a new person via upsert.

    With the new synchronous design:
    - Person is created directly in the database
    - If content is provided, a tidbit task is queued
    """
    upsert_fn = get_fn(upsert)
    mock_task = Mock()
    mock_task.id = "task-123"

    with mcp_auth_context(admin_session.token):
        with patch("memory.api.MCP.servers.people.celery_app") as mock_celery:
            mock_celery.send_task.return_value = mock_task
            result = await upsert_fn(
                identifier="new_person",
                display_name="New Person",
                aliases=["@newperson"],
                contact_info={"email": "new@example.com"},
                content="A new friend.",
                tags=["friend"],
            )

    # Person is created synchronously
    assert result["status"] == "created"
    assert result["identifier"] == "new_person"
    assert "person_id" in result

    # Content triggers a tidbit task
    assert result["tidbit_task_id"] == "task-123"

    # Verify Celery task was called for the tidbit
    mock_celery.send_task.assert_called_once()
    call_kwargs = mock_celery.send_task.call_args[1]
    assert call_kwargs["kwargs"]["content"] == "A new friend."
    assert call_kwargs["kwargs"]["tags"] == ["friend"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        lambda user: {"user_id": user.id},
        lambda user: {"clear_user_id": True},
        lambda user: {"contact_info": {"email": "someone@example.com"}},
        lambda user: {"display_name": "Someone Else"},
        lambda user: {"aliases": ["someone"]},
    ],
    ids=["link-user", "unlink-user", "email", "display-name", "aliases"],
)
async def test_an_admins_run_cannot_change_who_a_person_is(db_session, admin_session, regular_user, sample_people, change):
    # A Person's user link and identity fields decide who sees what, and a run's input may be anyone's content.
    with mcp_auth_context(admin_session.token, claims={RUN_CLAIM: "run-1"}):
        with pytest.raises(PermissionError):
            await get_fn(upsert)(identifier="alice_chen", **change(regular_user))


@pytest.mark.asyncio
async def test_an_admins_run_still_updates_a_persons_other_details(db_session, admin_session, sample_people):
    with mcp_auth_context(admin_session.token, claims={RUN_CLAIM: "run-1"}):
        result = await get_fn(upsert)(identifier="alice_chen", contact_info={"phone": "555-9999"})

    assert result["status"] == "updated"


@pytest.mark.asyncio
async def test_upsert_returns_discord_ids_as_strings(db_session, admin_session):
    """Discord snowflake IDs must be returned as strings.

    Snowflakes are 64-bit and exceed JS's 2^53 safe-integer range; a JSON
    number would be silently rounded by any double-based parser. The response
    must serialize them as strings so the exact ID round-trips.
    """
    from memory.common.db.models.discord import DiscordUser

    snowflake = 1480984810137714778  # > 2**53, not exactly representable as float
    db_session.add(DiscordUser(id=snowflake, username="honor", display_name="Honor"))
    db_session.commit()

    upsert_fn = get_fn(upsert)
    with mcp_auth_context(admin_session.token):
        result = await upsert_fn(
            identifier="honor",
            display_name="Honor",
            contact_info={"discord": str(snowflake)},
        )

    assert result["linked_discord_users"] == [str(snowflake)]
    assert all(isinstance(x, str) for x in result["linked_discord_users"])


@pytest.mark.asyncio
async def test_upsert_existing_updates(db_session, admin_session, sample_people):
    """Test that upserting an existing person updates instead of erroring."""
    upsert_fn = get_fn(upsert)
    with mcp_auth_context(admin_session.token):
        # Upserting existing person should update, not error
        result = await upsert_fn(
            identifier="alice_chen",  # Already exists
            display_name="Alice Chen Updated",
        )

    assert result["status"] == "updated"
    assert result["identifier"] == "alice_chen"

    # Verify in database (need to expire cache since upsert uses its own session)
    db_session.expire_all()
    person = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    assert person.display_name == "Alice Chen Updated"


@pytest.mark.asyncio
async def test_upsert_create_minimal(db_session, admin_session):
    """Test creating a person with minimal required fields."""
    upsert_fn = get_fn(upsert)
    with mcp_auth_context(admin_session.token):
        result = await upsert_fn(
            identifier="minimal_person",
            display_name="Minimal Person",
        )

    assert result["status"] == "created"
    assert result["identifier"] == "minimal_person"
    # No tidbit task since no content provided
    assert result.get("tidbit_task_id") is None
    assert db_session.get(Person, result["person_id"]).creator_id == admin_session.user_id


@pytest.mark.asyncio
async def test_upsert_update_success(db_session, admin_session, sample_people):
    """Test updating an existing person."""
    upsert_fn = get_fn(upsert)
    with mcp_auth_context(admin_session.token):
        result = await upsert_fn(
            identifier="alice_chen",
            display_name="Alice Chen Updated",
            aliases=["@alice_new"],
            contact_info={"email": "alice.new@example.com"},
        )

    assert result["status"] == "updated"

    # Verify in database (need to expire cache since upsert uses its own session)
    db_session.expire_all()
    person = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    assert person.display_name == "Alice Chen Updated"
    # Default behavior: aliases are merged
    assert "@alice_new" in person.aliases
    assert "@alice_c" in person.aliases  # Old alias kept


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identifier, update, expected",
    [
        ("alice_chen", {"phone": None, "email": "a@new.com"}, {"email": "a@new.com"}),
        (
            "alice_chen",
            {"discord": {"id": None, "name": "ac"}},
            {"email": "alice@example.com", "phone": "555-1234", "discord": {"name": "ac"}},
        ),
        ("new_person", {"phone": None, "discord": {"id": None}}, {"discord": {}}),
    ],
)
async def test_upsert_null_contact_value_is_not_stored(
    db_session, admin_session, sample_people, identifier, update, expected
):
    upsert_fn = get_fn(upsert)
    with mcp_auth_context(admin_session.token):
        await upsert_fn(identifier=identifier, display_name="Someone", contact_info=update)

    db_session.expire_all()
    person = db_session.query(Person).filter(Person.identifier == identifier).first()
    assert person.contact_info == expected


@pytest.mark.asyncio
async def test_upsert_create_requires_display_name(db_session, admin_session):
    """Test that creating a new person requires display_name."""
    upsert_fn = get_fn(upsert)
    with mcp_auth_context(admin_session.token):
        with pytest.raises(ValueError, match="display_name is required"):
            await upsert_fn(
                identifier="new_person_no_name",
                # Missing display_name
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"display_name": "Alice Renamed"},
        {"aliases": None, "contact_info": None},
        {"aliases": [], "contact_info": {}},
    ],
)
async def test_upsert_omitted_fields_are_unchanged(db_session, admin_session, sample_people, kwargs):
    upsert_fn = get_fn(upsert)
    with mcp_auth_context(admin_session.token):
        await upsert_fn(identifier="alice_chen", **kwargs)

    db_session.expire_all()
    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    assert alice.aliases == ["@alice_c", "alice.chen@work.com"]
    assert alice.contact_info == {"email": "alice@example.com", "phone": "555-1234"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "aliases, expected",
    [
        (["@new", "@alice_c"], ["@alice_c", "alice.chen@work.com", "@new"]),
        ({"@alice_c": None}, ["alice.chen@work.com"]),
        ({"@alice_c": None, "@new": True}, ["alice.chen@work.com", "@new"]),
        ({"@unknown": None}, ["@alice_c", "alice.chen@work.com"]),
    ],
)
async def test_upsert_aliases_only_removed_by_null(
    db_session, admin_session, sample_people, aliases, expected
):
    upsert_fn = get_fn(upsert)
    with mcp_auth_context(admin_session.token):
        await upsert_fn(identifier="alice_chen", aliases=aliases)

    db_session.expire_all()
    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    assert alice.aliases == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "update, expected",
    [
        ({"discord": ["c", "a"]}, {"discord": ["a", "b", "c"], "email": "e"}),
        ({"discord": "c"}, {"discord": ["a", "b", "c"], "email": "e"}),
        ({"email": ["f"]}, {"discord": ["a", "b"], "email": ["e", "f"]}),
        ({"discord": {"a": None}}, {"discord": ["b"], "email": "e"}),
        ({"discord": {"a": None, "c": True}}, {"discord": ["b", "c"], "email": "e"}),
        ({"discord": {"a": None, "b": None}}, {"email": "e"}),
        ({"discord": None}, {"email": "e"}),
        ({"email": "f"}, {"discord": ["a", "b"], "email": "f"}),
        ({"matrix": {"x": True}}, {"discord": ["a", "b"], "email": "e", "matrix": ["x"]}),
        ({"matrix": {"x": True, "y": None}}, {"discord": ["a", "b"], "email": "e", "matrix": ["x"]}),
    ],
)
async def test_upsert_contact_list_entries_only_removed_by_null(
    db_session, admin_session, update, expected
):
    upsert_fn = get_fn(upsert)
    with mcp_auth_context(admin_session.token):
        await upsert_fn(
            identifier="list_person",
            display_name="List Person",
            contact_info={"discord": ["a", "b"], "email": "e"},
        )
        await upsert_fn(identifier="list_person", contact_info=update)

    db_session.expire_all()
    person = db_session.query(Person).filter(Person.identifier == "list_person").first()
    assert person.contact_info == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "initial, update, expected",
    [
        (
            {"addresses": [{"city": "Paris"}, {"city": "Paris"}]},
            {},
            {"addresses": [{"city": "Paris"}]},
        ),
        (
            {"addresses": [{"city": "Paris"}]},
            {"addresses": [{"city": "Rome"}, {"city": "Paris"}, {"city": "Rome"}]},
            {"addresses": [{"city": "Paris"}, {"city": "Rome"}]},
        ),
        (
            {"addresses": [{"city": "Paris"}, "home"]},
            {"addresses": {"home": None}},
            {"addresses": [{"city": "Paris"}]},
        ),
        (
            {"addresses": [{"city": "Paris"}]},
            {"addresses": {"work": True}},
            {"addresses": [{"city": "Paris"}, "work"]},
        ),
    ],
)
async def test_upsert_contact_lists_of_dicts(db_session, admin_session, initial, update, expected):
    upsert_fn = get_fn(upsert)
    with mcp_auth_context(admin_session.token):
        await upsert_fn(identifier="dict_list_person", display_name="Dicts", contact_info=initial)
        await upsert_fn(identifier="dict_list_person", contact_info=update)

    db_session.expire_all()
    person = db_session.query(Person).filter(Person.identifier == "dict_list_person").first()
    assert person.contact_info == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "update, field",
    [
        ({"email": {"work": "w@example.com"}}, "email"),
        ({"github": "octo"}, "github"),
        ({"github": ["octo"]}, "github"),
        ({"discord": {"a": "yes"}}, "discord"),
    ],
)
async def test_upsert_contact_update_that_would_drop_data_is_refused(
    db_session, admin_session, update, field
):
    upsert_fn = get_fn(upsert)
    initial = {"email": "e", "github": {"work": "w"}, "discord": ["a"]}
    with mcp_auth_context(admin_session.token):
        await upsert_fn(identifier="typed_person", display_name="Typed", contact_info=initial)
        with pytest.raises(ValueError, match=f"contact_info.{field}"):
            await upsert_fn(identifier="typed_person", contact_info=update)

    db_session.expire_all()
    person = db_session.query(Person).filter(Person.identifier == "typed_person").first()
    assert person.contact_info == initial


# =============================================================================
# Tests for fetch
# =============================================================================


@pytest.mark.asyncio
async def test_fetch_found(db_session, admin_session, sample_people):
    """Test fetching a person that exists."""
    fetch_fn = get_fn(fetch)
    with mcp_auth_context(admin_session.token):
        result = unwrapped(await fetch_fn(identifier="alice_chen"))

    assert result is not None
    assert result["identifier"] == "alice_chen"
    assert result["display_name"] == "Alice Chen"
    assert result["aliases"] == ["@alice_c", "alice.chen@work.com"]
    assert result["contact_info"] == {"email": "alice@example.com", "phone": "555-1234"}
    # Tidbits are returned separately
    assert "tidbits" in result
    assert len(result["tidbits"]) > 0


@pytest.mark.parametrize(
    "discord, expected",
    [(123456789012345678, "123456789012345678"), ([1, "2"], ["1", "2"])],
)
@pytest.mark.asyncio
async def test_fetch_returns_discord_ids_as_strings(db_session, admin_session, discord, expected):
    db_session.add(Person(identifier="snow", display_name="Snow", contact_info={"discord": discord}))
    db_session.commit()
    with mcp_auth_context(admin_session.token):
        result = unwrapped(await get_fn(fetch)(identifier="snow"))

    assert result["contact_info"]["discord"] == expected


@pytest.mark.asyncio
async def test_fetch_not_found(db_session, admin_session, sample_people):
    """Test fetching a person that doesn't exist."""
    fetch_fn = get_fn(fetch)
    with mcp_auth_context(admin_session.token):
        result = unwrapped(await fetch_fn(identifier="nonexistent_person"))

    assert result is None


@pytest.mark.asyncio
async def test_fetch_include_teams(db_session, admin_session, sample_people):
    """Test fetching a person with teams included."""
    from memory.api.MCP.servers.people import fetch
    from memory.common.db.models import Team

    # Create a team and add alice to it
    team = Team(slug="test-team", name="Test Team")
    db_session.add(team)
    db_session.flush()

    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    team.members.append(alice)
    db_session.commit()

    fetch_fn = get_fn(fetch)
    with mcp_auth_context(admin_session.token):
        result = unwrapped(await fetch_fn(identifier="alice_chen", include_teams=True))

    assert result is not None
    assert "teams" in result
    assert len(result["teams"]) == 1
    assert result["teams"][0]["slug"] == "test-team"


@pytest.mark.asyncio
async def test_fetch_include_projects(db_session, admin_session, sample_people):
    """Test fetching a person with projects included."""
    from memory.api.MCP.servers.people import fetch
    from memory.common.db.models import Team
    from memory.common.db.models.sources import Project

    # Create a team and project, then add alice to the team
    team = Team(slug="project-team", name="Project Team")
    project = Project(title="Test Project", state="open")
    db_session.add(team)
    db_session.add(project)
    db_session.flush()

    team.projects.append(project)
    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    team.members.append(alice)
    db_session.commit()

    fetch_fn = get_fn(fetch)
    with mcp_auth_context(admin_session.token):
        result = unwrapped(await fetch_fn(identifier="alice_chen", include_projects=True))

    assert result is not None
    assert "projects" in result
    assert len(result["projects"]) == 1
    assert result["projects"][0]["title"] == "Test Project"


@pytest.mark.asyncio
async def test_fetch_include_teams_no_teams(db_session, admin_session, sample_people):
    """Test fetching a person with include_teams when they have no teams."""
    fetch_fn = get_fn(fetch)
    with mcp_auth_context(admin_session.token):
        result = unwrapped(await fetch_fn(identifier="carol_jones", include_teams=True))

    assert result is not None
    assert result["teams"] == []


# =============================================================================
# Tests for list_all
# =============================================================================


@pytest.mark.asyncio
async def test_list_all_no_filters(db_session, admin_session, sample_people):
    """Test listing all people without filters."""
    list_fn = get_fn(list_all)
    with mcp_auth_context(admin_session.token):
        result = unwrapped(await list_fn())["people"]

    assert len(result) == 3  # alice, bob, carol


@pytest.mark.asyncio
async def test_list_all_filter_by_search(db_session, admin_session, sample_people):
    """Test searching people by name."""
    list_fn = get_fn(list_all)
    with mcp_auth_context(admin_session.token):
        result = unwrapped(await list_fn(search="Alice"))["people"]

    assert len(result) == 1
    assert result[0]["identifier"] == "alice_chen"


@pytest.mark.asyncio
async def test_list_all_limit(db_session, admin_session, sample_people):
    """Test limiting results."""
    list_fn = get_fn(list_all)
    with mcp_auth_context(admin_session.token):
        result = unwrapped(await list_fn(limit=2))["people"]

    assert len(result) == 2


@pytest.mark.asyncio
async def test_list_all_limit_max_enforced(db_session, admin_session, sample_people):
    """Test that limit is capped at 200."""
    list_fn = get_fn(list_all)
    with mcp_auth_context(admin_session.token):
        # Request more than max, should be capped
        result = unwrapped(await list_fn(limit=500))["people"]

    # Should work without error (capped internally)
    assert len(result) <= 200


@pytest.mark.asyncio
async def test_list_all_filter_by_tags(db_session, admin_session, sample_people):
    """Test filtering by tags (via tidbits)."""
    list_fn = get_fn(list_all)
    with mcp_auth_context(admin_session.token):
        result = unwrapped(await list_fn(tags=["engineering"]))["people"]

    # Only alice has engineering tag
    assert len(result) == 1
    assert result[0]["identifier"] == "alice_chen"


@pytest.mark.asyncio
async def test_list_all_filter_by_multiple_tags(db_session, admin_session, sample_people):
    """Test filtering by multiple tags (OR logic)."""
    list_fn = get_fn(list_all)
    with mcp_auth_context(admin_session.token):
        result = unwrapped(await list_fn(tags=["engineering", "design"]))["people"]

    # alice has engineering, carol has design
    assert len(result) == 2
    identifiers = {p["identifier"] for p in result}
    assert identifiers == {"alice_chen", "carol_jones"}


@pytest.mark.asyncio
async def test_list_all_filter_by_unique_tag(db_session, admin_session, sample_people):
    """Test filtering by a tag that only one person has."""
    list_fn = get_fn(list_all)
    with mcp_auth_context(admin_session.token):
        result = unwrapped(await list_fn(tags=["freelance"]))["people"]

    assert len(result) == 1
    assert result[0]["identifier"] == "carol_jones"


@pytest.mark.asyncio
async def test_list_all_search_tidbit_content(db_session, admin_session, sample_people):
    """Test that search also matches tidbit content."""
    list_fn = get_fn(list_all)
    with mcp_auth_context(admin_session.token):
        # Search for content in Bob's tidbit
        result = unwrapped(await list_fn(search="mobile team"))["people"]

    assert len(result) == 1
    assert result[0]["identifier"] == "bob_smith"


# =============================================================================
# Tests for delete
# =============================================================================


@pytest.mark.asyncio
async def test_delete_person_success(db_session, admin_session, sample_people):
    """Test deleting a person as admin."""
    delete_fn = get_fn(delete)

    # Verify alice exists
    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    assert alice is not None

    with mcp_auth_context(admin_session.token):
        result = await delete_fn(identifier="alice_chen")

    assert result["deleted"] is True
    assert result["identifier"] == "alice_chen"

    # Verify deleted from database
    db_session.expire_all()
    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    assert alice is None


@pytest.mark.asyncio
async def test_delete_person_not_admin(db_session, user_session, sample_people):
    """Test that non-admin cannot delete people."""
    delete_fn = get_fn(delete)

    with mcp_auth_context(user_session.token):
        with pytest.raises(PermissionError, match="Only admins can delete"):
            await delete_fn(identifier="alice_chen")

    # Verify alice still exists
    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    assert alice is not None


@pytest.mark.asyncio
async def test_delete_person_not_found(db_session, admin_session, sample_people):
    """Test deleting a person that doesn't exist."""
    delete_fn = get_fn(delete)

    with mcp_auth_context(admin_session.token):
        with pytest.raises(ValueError, match="not found"):
            await delete_fn(identifier="nonexistent_person")


# =============================================================================
# Tests for list_all with various search patterns
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "search_term,expected_identifiers",
    [
        ("alice", ["alice_chen"]),  # name search
        ("bob", ["bob_smith"]),  # name search
        ("smith", ["bob_smith"]),  # last name search
        ("chen", ["alice_chen"]),  # last name search
        ("jones", ["carol_jones"]),  # last name search
        ("@alice_c", ["alice_chen"]),  # alias search
        ("alice.chen@work.com", ["alice_chen"]),  # email alias search
        ("@bobsmith", ["bob_smith"]),  # alias search
    ],
)
async def test_list_all_various_searches(
    db_session, admin_session, sample_people, search_term, expected_identifiers
):
    """Test various search patterns."""
    list_fn = get_fn(list_all)
    with mcp_auth_context(admin_session.token):
        result = unwrapped(await list_fn(search=search_term))["people"]

    found_identifiers = [p["identifier"] for p in result]
    assert set(found_identifiers) == set(expected_identifiers)


@pytest.mark.asyncio
async def test_fetch_by_alias(db_session, admin_session, sample_people):
    """Test that fetch can find a person by alias."""
    fetch_fn = get_fn(fetch)
    with mcp_auth_context(admin_session.token):
        # Try to fetch by alias - note: this depends on implementation
        # The current implementation uses identifier directly, not aliases
        result = unwrapped(await fetch_fn(identifier="alice_chen"))

    assert result is not None
    assert result["identifier"] == "alice_chen"


# =============================================================================
# Tests for tidbit_add
# =============================================================================


@pytest.mark.asyncio
async def test_tidbit_add_success(db_session, admin_session, sample_people):
    """Test adding a tidbit to a person."""
    tidbit_add_fn = get_fn(tidbit_add)
    mock_task = Mock()
    mock_task.id = "tidbit-task-456"

    with mcp_auth_context(admin_session.token):
        with patch("memory.api.MCP.servers.people.celery_app") as mock_celery:
            mock_celery.send_task.return_value = mock_task
            result = await tidbit_add_fn(
                identifier="alice_chen",
                content="New information about Alice",
                tidbit_type="note",
                tags=["new-info"],
            )

    assert result["status"] == "queued"
    assert result["task_id"] == "tidbit-task-456"


@pytest.mark.asyncio
async def test_tidbit_add_person_not_found(db_session, admin_session, sample_people):
    """Test adding a tidbit to a non-existent person."""
    tidbit_add_fn = get_fn(tidbit_add)

    with mcp_auth_context(admin_session.token):
        with pytest.raises(ValueError, match="not found"):
            await tidbit_add_fn(
                identifier="nonexistent",
                content="Some content",
            )


# =============================================================================
# Tests for tidbit_list
# =============================================================================


@pytest.mark.asyncio
async def test_tidbit_list_for_person(db_session, admin_session, sample_people):
    """Test listing tidbits for a person."""
    tidbit_list_fn = get_fn(tidbit_list)

    with mcp_auth_context(admin_session.token):
        result = unwrapped(await tidbit_list_fn(identifier="alice_chen"))["tidbits"]

    # Alice has 2 tidbits
    assert len(result) == 2


def tidbit(person, content, creator):
    return PersonTidbit(
        person_id=person.id,
        content=content,
        tidbit_type="note",
        creator_id=creator.id,
        modality="text",
        sha256=create_content_hash(content),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limit, offset, expected",
    [(2, 0, ["mine 2", "mine 1"]), (1, 0, ["mine 2"]), (1, 1, ["mine 1"]), (2, 2, [])],
)
async def test_tidbit_list_pages_through_only_readable_tidbits(
    db_session, user_session, regular_user, admin_user, sample_people, limit, offset, expected
):
    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").one()
    # The newest tidbits are ones the caller can't read, ahead of their own.
    for t in [tidbit(alice, "mine 1", regular_user), tidbit(alice, "mine 2", regular_user)] + [
        tidbit(alice, f"hidden {n}", admin_user) for n in range(3)
    ]:
        db_session.add(t)
        db_session.flush()
    db_session.commit()

    with mcp_auth_context(user_session.token):
        result = unwrapped(
            await get_fn(tidbit_list)(identifier="alice_chen", limit=limit, offset=offset)
        )["tidbits"]

    assert [t["content"] for t in result] == expected


# =============================================================================
# Tests for tidbit_update
# =============================================================================


@pytest.mark.asyncio
async def test_tidbit_update_as_creator(db_session, admin_session, sample_people):
    """Test updating a tidbit as the creator."""
    tidbit_update_fn = get_fn(tidbit_update)

    # Get a tidbit ID from alice
    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    tidbit = alice.tidbits[0]
    tidbit_id = tidbit.id

    with mcp_auth_context(admin_session.token):
        result = await tidbit_update_fn(
            tidbit_id=tidbit_id,
            content="Updated content",
            tags=["updated-tag"],
        )

    # tidbit_update returns the updated tidbit dict
    assert result["id"] == tidbit_id
    assert result["content"] == "Updated content"
    assert "updated-tag" in result["tags"]

    # Verify in database
    db_session.expire_all()
    updated = db_session.get(PersonTidbit, tidbit_id)
    assert updated.content == "Updated content"
    assert "updated-tag" in updated.tags


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "updates",
    [{"content": "Updated content"}, {"tags": ["updated-tag"]}, {"tidbit_type": "preference"}],
)
async def test_tidbit_update_reembeds_what_its_chunk_and_payload_carry(
    db_session, admin_session, sample_people, updates
):
    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    tidbit = alice.tidbits[0]
    tidbit.embed_status = "STORED"
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        await get_fn(tidbit_update)(tidbit_id=tidbit.id, **updates)

    db_session.expire_all()
    assert db_session.get(PersonTidbit, tidbit.id).embed_status == "RAW"


@pytest.mark.asyncio
async def test_tidbit_update_as_admin(db_session, admin_session, sample_people):
    """Test that admins can update any tidbit."""
    tidbit_update_fn = get_fn(tidbit_update)

    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    tidbit = alice.tidbits[0]

    with mcp_auth_context(admin_session.token):
        result = await tidbit_update_fn(
            tidbit_id=tidbit.id,
            content="Admin updated this",
        )

    assert result["id"] == tidbit.id
    assert result["content"] == "Admin updated this"


@pytest.mark.asyncio
async def test_tidbit_update_permission_denied(
    db_session, user_session, admin_user, sample_people
):
    """Test that non-creators without admin cannot update tidbits."""
    tidbit_update_fn = get_fn(tidbit_update)

    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    tidbit = alice.tidbits[0]

    with mcp_auth_context(user_session.token):
        with pytest.raises(PermissionError, match="only edit tidbits you created"):
            await tidbit_update_fn(
                tidbit_id=tidbit.id,
                content="Should fail",
            )


@pytest.mark.asyncio
async def test_tidbit_update_not_found(db_session, admin_session, sample_people):
    """Test updating a non-existent tidbit."""
    tidbit_update_fn = get_fn(tidbit_update)

    with mcp_auth_context(admin_session.token):
        with pytest.raises(ValueError, match="not found"):
            await tidbit_update_fn(
                tidbit_id=999999,
                content="Should fail",
            )


# =============================================================================
# Tests for tidbit_delete
# =============================================================================


@pytest.mark.asyncio
async def test_tidbit_delete_as_creator(db_session, admin_session, sample_people):
    """Test deleting a tidbit as the creator."""
    tidbit_delete_fn = get_fn(tidbit_delete)

    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    tidbit = alice.tidbits[0]
    tidbit_id = tidbit.id

    with mcp_auth_context(admin_session.token):
        result = await tidbit_delete_fn(tidbit_id=tidbit_id)

    assert result["deleted"] is True

    # Verify deleted
    db_session.expire_all()
    deleted = db_session.get(PersonTidbit, tidbit_id)
    assert deleted is None


@pytest.mark.asyncio
async def test_tidbit_delete_as_admin(db_session, admin_session, sample_people):
    """Test that admins can delete any tidbit."""
    tidbit_delete_fn = get_fn(tidbit_delete)

    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    tidbit = alice.tidbits[0]

    with mcp_auth_context(admin_session.token):
        result = await tidbit_delete_fn(tidbit_id=tidbit.id)

    assert result["deleted"] is True


@pytest.mark.asyncio
async def test_tidbit_delete_permission_denied(
    db_session, user_session, admin_user, sample_people
):
    """Test that non-creators without admin cannot delete tidbits."""
    tidbit_delete_fn = get_fn(tidbit_delete)

    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    tidbit = alice.tidbits[0]

    with mcp_auth_context(user_session.token):
        with pytest.raises(PermissionError, match="only delete tidbits you created"):
            await tidbit_delete_fn(tidbit_id=tidbit.id)


@pytest.mark.asyncio
async def test_tidbit_delete_not_found(db_session, admin_session, sample_people):
    """Test deleting a non-existent tidbit."""
    tidbit_delete_fn = get_fn(tidbit_delete)

    with mcp_auth_context(admin_session.token):
        with pytest.raises(ValueError, match="not found"):
            await tidbit_delete_fn(tidbit_id=999999)


# ============== Merge Tests ==============


@pytest.mark.asyncio
async def test_merge_people(db_session, admin_session, sample_people):
    """Test merging multiple people into one."""
    merge_fn = get_fn(merge)

    # Create an additional duplicate person to merge
    duplicate = Person(
        identifier="alice_duplicate",
        display_name="Alice D.",
        aliases=["alice_dup"],
        contact_info={"twitter": "@alice_d"},
    )
    db_session.add(duplicate)
    db_session.flush()

    # Add a tidbit to the duplicate
    dup_tidbit = PersonTidbit(
        person_id=duplicate.id,
        content="This is from the duplicate.",
        tidbit_type="note",
        tags=["duplicate"],
        creator_id=admin_session.user_id,
        modality="text",
        sha256=create_content_hash("This is from the duplicate."),
    )
    db_session.add(dup_tidbit)
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        result = await merge_fn(
            identifiers=["alice_chen", "alice_duplicate"],
            primary_identifier="alice_chen",
        )

    assert result["success"] is True
    assert result["primary"]["identifier"] == "alice_chen"
    assert "alice_duplicate" in result["primary"]["aliases"]
    assert "Alice D." in result["primary"]["aliases"]
    assert result["stats"]["tidbits_moved"] == 1

    # Verify duplicate is deleted
    db_session.expire_all()
    deleted = db_session.query(Person).filter(Person.identifier == "alice_duplicate").first()
    assert deleted is None

    # Verify primary has merged data
    primary = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    assert "alice_duplicate" in primary.aliases
    assert "twitter" in primary.contact_info


def test_merge_people_marks_moved_items_payloads_stale(db_session):
    primary, secondary, other = (Person(identifier=f"p{i}", display_name=f"P {i}") for i in range(3))
    db_session.add_all([primary, secondary, other])
    moved, shared, untouched = (make_source_item(db_session, n) for n in range(3))
    moved.people = [secondary]
    shared.people = [primary, secondary]
    untouched.people = [other]
    db_session.commit()
    for item in (moved, shared, untouched):
        item.access_payload_stale = False
    db_session.commit()

    merge_people(db_session, primary, [secondary])
    db_session.commit()

    db_session.expire_all()
    assert [i.access_payload_stale for i in (moved, shared, untouched)] == [True, True, False]


@pytest.mark.asyncio
async def test_merge_people_requires_admin(db_session, user_session, sample_people):
    """Test that only admins can merge people."""
    merge_fn = get_fn(merge)

    with mcp_auth_context(user_session.token):
        with pytest.raises(PermissionError, match="Only admins"):
            await merge_fn(
                identifiers=["alice_chen", "bob_smith"],
            )


@pytest.mark.asyncio
async def test_merge_people_minimum_two(db_session, admin_session, sample_people):
    """Test that at least 2 identifiers are required."""
    merge_fn = get_fn(merge)

    with mcp_auth_context(admin_session.token):
        with pytest.raises(ValueError, match="At least 2"):
            await merge_fn(identifiers=["alice_chen"])


@pytest.mark.asyncio
async def test_merge_people_not_found(db_session, admin_session, sample_people):
    """Test merging with non-existent person."""
    merge_fn = get_fn(merge)

    with mcp_auth_context(admin_session.token):
        with pytest.raises(ValueError, match="not found"):
            await merge_fn(identifiers=["alice_chen", "nonexistent_person"])


@pytest.mark.asyncio
async def test_merge_people_primary_not_in_list(db_session, admin_session, sample_people):
    """Test that primary_identifier must be in identifiers list."""
    merge_fn = get_fn(merge)

    with mcp_auth_context(admin_session.token):
        with pytest.raises(ValueError, match="must be in the identifiers list"):
            await merge_fn(
                identifiers=["alice_chen", "bob_smith"],
                primary_identifier="carol_jones",
            )


@pytest.mark.asyncio
async def test_merge_people_default_primary(db_session, admin_session, sample_people):
    """Test that first identifier is used as primary when not specified."""
    merge_fn = get_fn(merge)

    # Create a duplicate to merge
    duplicate = Person(
        identifier="alice_dup",
        display_name="Alice Dup",
        aliases=[],
        contact_info={},
    )
    db_session.add(duplicate)
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        result = await merge_fn(
            identifiers=["alice_chen", "alice_dup"],
            # No primary_identifier specified - should use first one
        )

    assert result["success"] is True
    assert result["primary"]["identifier"] == "alice_chen"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "primary, secondary, expected",
    [
        ({"email": "a@x.com"}, {"twitter": "@a"}, {"email": "a@x.com", "twitter": "@a"}),
        ({"email": "a@x.com"}, {"email": "a@x.com"}, {"email": "a@x.com"}),
        ({"email": "a@x.com"}, {"email": "b@x.com"}, {"email": ["a@x.com", "b@x.com"]}),
        ({"discord": ["a"]}, {"discord": ["b", "a"]}, {"discord": ["a", "b"]}),
        ({"discord": "a"}, {"discord": ["b"]}, {"discord": ["a", "b"]}),
        (
            {"slack": "U1"},
            {"slack": {"T1": {"user_id": "U2"}}},
            {"slack": ["U1", {"T1": {"user_id": "U2"}}]},
        ),
        ({"email": {"work": "b"}}, {"email": ["a"]}, {"email": [{"work": "b"}, "a"]}),
        (
            {"slack": {"T1": {"user_id": "U1"}}},
            {"slack": {"T1": {"user_id": "U2"}, "T2": {"user_id": "U3"}}},
            {"slack": {"T1": {"user_id": ["U1", "U2"]}, "T2": {"user_id": "U3"}}},
        ),
        (
            {"addresses": [{"city": "Paris"}]},
            {"addresses": [{"city": "Rome"}, {"city": "Paris"}]},
            {"addresses": [{"city": "Paris"}, {"city": "Rome"}]},
        ),
    ],
)
async def test_merge_people_contact_info_keeps_both(
    db_session, admin_session, primary, secondary, expected
):
    db_session.add_all(
        [
            Person(identifier="merge_primary", display_name="Primary", contact_info=primary),
            Person(identifier="merge_secondary", display_name="Secondary", contact_info=secondary),
        ]
    )
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        result = await get_fn(merge)(
            identifiers=["merge_primary", "merge_secondary"],
            primary_identifier="merge_primary",
        )

    assert result["success"] is True
    db_session.expire_all()
    merged = db_session.query(Person).filter(Person.identifier == "merge_primary").first()
    assert merged.contact_info == expected


@pytest.mark.asyncio
async def test_merged_people_found_and_notified_by_each_identity(
    db_session, admin_session, regular_user
):
    db_session.add_all(
        [
            Person(
                identifier="merge_primary",
                display_name="Primary",
                contact_info={"slack": {"T1": {"user_id": "U1"}}, "github": "gh-a"},
                user_id=regular_user.id,
            ),
            Person(
                identifier="merge_secondary",
                display_name="Secondary",
                contact_info={"slack": {"T1": {"user_id": "U2"}}, "github": "gh-b"},
            ),
        ]
    )
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        await get_fn(merge)(
            identifiers=["merge_primary", "merge_secondary"],
            primary_identifier="merge_primary",
        )
    db_session.expire_all()

    found = [find_person_by_slack_id(db_session, "T1", uid) for uid in ("U1", "U2")]
    assert [p.identifier for p in found if p] == ["merge_primary", "merge_primary"]

    info = user_info_for(db_session, regular_user)
    assert info["slack_accounts"] == {"U1": "T1", "U2": "T1"}
    assert info["github_accounts"] == [{"username": "gh-a"}, {"username": "gh-b"}]


@pytest.mark.asyncio
async def test_merge_people_alias_deduplication(db_session, admin_session, sample_people):
    """Test that aliases are deduplicated after merge."""
    merge_fn = get_fn(merge)

    # Create duplicate with some overlapping aliases
    duplicate = Person(
        identifier="alice_dup3",
        display_name="Alice Dup 3",
        aliases=["@alice_c", "@alice_new"],  # @alice_c is duplicate
        contact_info={},
    )
    db_session.add(duplicate)
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        result = await merge_fn(
            identifiers=["alice_chen", "alice_dup3"],
            primary_identifier="alice_chen",
        )

    assert result["success"] is True

    # Check aliases are deduplicated
    db_session.expire_all()
    primary = db_session.query(Person).filter(Person.identifier == "alice_chen").first()

    # Should have unique aliases (no duplicates)
    assert len(primary.aliases) == len(set(primary.aliases))
    # @alice_c should appear only once
    assert primary.aliases.count("@alice_c") == 1
    # Secondary's identifier should be added as alias
    assert "alice_dup3" in primary.aliases
    # Secondary's new alias should be added
    assert "@alice_new" in primary.aliases


@pytest.mark.asyncio
async def test_merge_people_team_membership_role_priority(
    db_session, admin_session, sample_people
):
    """Test that higher team role is preserved when merging."""
    from memory.common.db.models import Team, team_members

    merge_fn = get_fn(merge)

    # Create a team
    team = Team(slug="test-merge-team", name="Test Merge Team")
    db_session.add(team)
    db_session.flush()

    # Add alice to team as member
    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    db_session.execute(
        team_members.insert().values(
            team_id=team.id, person_id=alice.id, role="member"
        )
    )

    # Create duplicate with admin role in same team
    duplicate = Person(
        identifier="alice_admin",
        display_name="Alice Admin",
        aliases=[],
        contact_info={},
    )
    db_session.add(duplicate)
    db_session.flush()

    db_session.execute(
        team_members.insert().values(
            team_id=team.id, person_id=duplicate.id, role="admin"
        )
    )
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        result = await merge_fn(
            identifiers=["alice_chen", "alice_admin"],
            primary_identifier="alice_chen",
        )

    assert result["success"] is True
    assert result["stats"]["team_memberships_moved"] >= 1

    # Verify primary now has admin role (higher priority)
    db_session.expire_all()
    membership = db_session.execute(
        team_members.select().where(
            team_members.c.team_id == team.id,
            team_members.c.person_id == alice.id,
        )
    ).fetchone()
    assert membership is not None
    assert membership.role == "admin"


@pytest.mark.asyncio
async def test_merge_people_team_membership_new_team(db_session, admin_session, sample_people):
    """Test that team membership is moved when primary doesn't have it."""
    from memory.common.db.models import Team, team_members

    merge_fn = get_fn(merge)

    # Create a team
    team = Team(slug="secondary-only-team", name="Secondary Only Team")
    db_session.add(team)
    db_session.flush()

    # Create duplicate with team membership
    duplicate = Person(
        identifier="alice_team_only",
        display_name="Alice Team Only",
        aliases=[],
        contact_info={},
    )
    db_session.add(duplicate)
    db_session.flush()

    db_session.execute(
        team_members.insert().values(
            team_id=team.id, person_id=duplicate.id, role="lead"
        )
    )
    db_session.commit()

    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    alice_id = alice.id

    with mcp_auth_context(admin_session.token):
        result = await merge_fn(
            identifiers=["alice_chen", "alice_team_only"],
            primary_identifier="alice_chen",
        )

    assert result["success"] is True

    # Verify primary now has the membership
    db_session.expire_all()
    membership = db_session.execute(
        team_members.select().where(
            team_members.c.team_id == team.id,
            team_members.c.person_id == alice_id,
        )
    ).fetchone()
    assert membership is not None
    assert membership.role == "lead"


@pytest.mark.asyncio
async def test_merge_people_discord_users(db_session, admin_session, sample_people):
    """Test that Discord users are moved to primary."""
    from memory.common.db.models.discord import DiscordUser

    merge_fn = get_fn(merge)

    # Create duplicate with Discord user
    duplicate = Person(
        identifier="alice_discord",
        display_name="Alice Discord",
        aliases=[],
        contact_info={},
    )
    db_session.add(duplicate)
    db_session.flush()

    discord_user = DiscordUser(
        id=123456789,  # Discord snowflake ID is the primary key
        username="alice_discord_user",
        person_id=duplicate.id,
    )
    db_session.add(discord_user)
    db_session.commit()

    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    alice_id = alice.id

    with mcp_auth_context(admin_session.token):
        result = await merge_fn(
            identifiers=["alice_chen", "alice_discord"],
            primary_identifier="alice_chen",
        )

    assert result["success"] is True
    assert result["stats"]["discord_users_moved"] == 1

    # Verify Discord user is now linked to primary
    db_session.expire_all()
    discord_user = db_session.query(DiscordUser).filter(
        DiscordUser.id == 123456789
    ).first()
    assert discord_user.person_id == alice_id


@pytest.mark.asyncio
async def test_merge_people_github_users(db_session, admin_session, sample_people):
    """Test that GitHub users are moved to primary."""
    from memory.common.db.models.sources import GithubUser

    merge_fn = get_fn(merge)

    # Create duplicate with GitHub user
    duplicate = Person(
        identifier="alice_github",
        display_name="Alice GitHub",
        aliases=[],
        contact_info={},
    )
    db_session.add(duplicate)
    db_session.flush()

    github_user = GithubUser(
        id=987654321,  # GitHub user ID is the primary key
        username="alice_gh",
        person_id=duplicate.id,
    )
    db_session.add(github_user)
    db_session.commit()

    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    alice_id = alice.id

    with mcp_auth_context(admin_session.token):
        result = await merge_fn(
            identifiers=["alice_chen", "alice_github"],
            primary_identifier="alice_chen",
        )

    assert result["success"] is True
    assert result["stats"]["github_users_moved"] == 1

    # Verify GitHub user is now linked to primary
    db_session.expire_all()
    github_user = db_session.query(GithubUser).filter(
        GithubUser.id == 987654321
    ).first()
    assert github_user.person_id == alice_id


@pytest.mark.asyncio
async def test_merge_people_poll_responses(db_session, admin_session, sample_people):
    """Test that poll responses are moved to primary."""
    from memory.common.db.models.polls import AvailabilityPoll, PollResponse

    merge_fn = get_fn(merge)

    # Create a poll
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    poll = AvailabilityPoll(
        title="Test Poll",
        description="A test poll",
        user_id=admin_session.user_id,
        datetime_start=now,
        datetime_end=now + timedelta(days=7),
    )
    db_session.add(poll)
    db_session.flush()

    # Create duplicate with poll response
    duplicate = Person(
        identifier="alice_poll",
        display_name="Alice Poll",
        aliases=[],
        contact_info={},
    )
    db_session.add(duplicate)
    db_session.flush()

    response = PollResponse(
        poll_id=poll.id,
        person_id=duplicate.id,
        respondent_name="Alice Poll",
    )
    db_session.add(response)
    db_session.commit()

    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    alice_id = alice.id

    with mcp_auth_context(admin_session.token):
        result = await merge_fn(
            identifiers=["alice_chen", "alice_poll"],
            primary_identifier="alice_chen",
        )

    assert result["success"] is True
    assert result["stats"]["poll_responses_moved"] == 1

    # Verify response is now linked to primary
    db_session.expire_all()
    response = db_session.query(PollResponse).filter(
        PollResponse.poll_id == poll.id
    ).first()
    assert response.person_id == alice_id


@pytest.mark.asyncio
async def test_merge_people_user_link_moved(db_session, admin_session, sample_people):
    """Test that user link is moved from secondary to primary when primary has none."""
    from memory.common.db.models import HumanUser

    merge_fn = get_fn(merge)

    # Create a user to link
    linked_user = HumanUser(
        name="Linked User",
        email="linked@example.com",
        password_hash="bcrypt_hash_placeholder",
    )
    db_session.add(linked_user)
    db_session.flush()

    # Create duplicate with user link
    duplicate = Person(
        identifier="alice_with_user",
        display_name="Alice With User",
        aliases=[],
        contact_info={},
        user_id=linked_user.id,
    )
    db_session.add(duplicate)
    db_session.commit()

    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    # Ensure alice has no user link
    assert alice.user_id is None

    with mcp_auth_context(admin_session.token):
        result = await merge_fn(
            identifiers=["alice_chen", "alice_with_user"],
            primary_identifier="alice_chen",
        )

    assert result["success"] is True
    assert result["stats"]["users_updated"] == 1

    # Verify primary now has the user link
    db_session.expire_all()
    alice = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    assert alice.user_id == linked_user.id


@pytest.mark.asyncio
async def test_merge_three_people(db_session, admin_session, sample_people):
    """Test merging more than 2 people at once."""
    merge_fn = get_fn(merge)

    # Create two duplicates
    dup1 = Person(
        identifier="alice_dup_one",
        display_name="Alice One",
        aliases=["@alice1"],
        contact_info={"field1": "value1"},
    )
    dup2 = Person(
        identifier="alice_dup_two",
        display_name="Alice Two",
        aliases=["@alice2"],
        contact_info={"field2": "value2"},
    )
    db_session.add(dup1)
    db_session.add(dup2)
    db_session.flush()

    # Add tidbits to each
    tidbit1 = PersonTidbit(
        person_id=dup1.id,
        content="From dup one",
        tidbit_type="note",
        tags=["dup1"],
        creator_id=admin_session.user_id,
        modality="text",
        sha256=create_content_hash("From dup one"),
    )
    tidbit2 = PersonTidbit(
        person_id=dup2.id,
        content="From dup two",
        tidbit_type="note",
        tags=["dup2"],
        creator_id=admin_session.user_id,
        modality="text",
        sha256=create_content_hash("From dup two"),
    )
    db_session.add(tidbit1)
    db_session.add(tidbit2)
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        result = await merge_fn(
            identifiers=["alice_chen", "alice_dup_one", "alice_dup_two"],
            primary_identifier="alice_chen",
        )

    assert result["success"] is True
    assert result["stats"]["tidbits_moved"] == 2  # One from each duplicate
    assert len(result["merged_from"]) == 2

    # Verify both duplicates are deleted
    db_session.expire_all()
    assert db_session.query(Person).filter(Person.identifier == "alice_dup_one").first() is None
    assert db_session.query(Person).filter(Person.identifier == "alice_dup_two").first() is None

    # Verify primary has all aliases
    primary = db_session.query(Person).filter(Person.identifier == "alice_chen").first()
    assert "alice_dup_one" in primary.aliases
    assert "alice_dup_two" in primary.aliases
    assert "@alice1" in primary.aliases
    assert "@alice2" in primary.aliases

    # Verify primary has contact info from all
    assert "field1" in primary.contact_info
    assert "field2" in primary.contact_info


def person_fk_columns() -> set[tuple[str, str]]:
    return {
        (table.name, fk.parent.name)
        for table in Base.metadata.sorted_tables
        for fk in table.foreign_keys
        if fk.column.table.name == "people"
    }


def test_merge_covers_every_reference_to_people():
    """Every FK to people is either repointed or merged by a link-table helper,
    so a new one can't be silently nulled or cascaded away by a merge."""
    repointed = {
        (column.property.columns[0].table.name, column.property.columns[0].name)
        for column in REPOINTED_PERSON_COLUMNS.values()
    }
    link_tables = {
        ("team_members", "person_id"),
        ("source_item_people", "person_id"),
        ("transcript_account_task_people", "person_id"),
    }
    assert person_fk_columns() == repointed | link_tables


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "picked, expected",
    [
        (["alice_dup"], {"alice_chen"}),
        (["alice_chen", "alice_dup"], {"alice_chen"}),
        (["bob_smith", "alice_dup"], {"alice_chen", "bob_smith"}),
        (["bob_smith"], {"bob_smith"}),
    ],
)
async def test_merge_people_moves_transcript_task_picks(
    db_session, admin_session, admin_user, sample_people, picked, expected
):
    """A transcript account that picks the merged-away person picks the
    primary instead; an account left with no picks would task everyone."""
    duplicate = Person(identifier="alice_dup", display_name="Alice Dup")
    account = TranscriptAccount(user_id=admin_user.id, name="FF", provider="fireflies")
    db_session.add_all([duplicate, account])
    db_session.flush()
    people = {p.identifier: p.id for p in db_session.query(Person)}
    db_session.execute(
        transcript_account_task_people.insert(),
        [{"transcript_account_id": account.id, "person_id": people[i]} for i in picked],
    )
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        result = await get_fn(merge)(
            identifiers=["alice_chen", "alice_dup"], primary_identifier="alice_chen"
        )

    rows = db_session.execute(
        transcript_account_task_people.select().where(
            transcript_account_task_people.c.transcript_account_id == account.id
        )
    ).fetchall()
    by_id = {person_id: identifier for identifier, person_id in people.items()}
    assert result["success"] is True
    assert {by_id[row.person_id] for row in rows} == expected


def make_deadline(person_id: int, creator_id: int) -> Deadline:
    return Deadline(
        title="Grant", date=date(2026, 6, 30), sensitivity="basic",
        creator_id=creator_id, owner_id=person_id,
    )


def make_beeper_participant(person_id: int, creator_id: int) -> BeeperParticipant:
    account = BeeperAccount(
        created_by_user_id=creator_id, server_url="https://beeper.test", setup_state="ready",
    )
    network = BeeperNetwork(account=account, network_account_id="slackgo.1", network="Slack")
    return BeeperParticipant(network=network, participant_id="@alice:beeper.local", person_id=person_id)


def make_github_item(person_id: int, creator_id: int) -> GithubItem:
    return GithubItem(
        modality="github", sha256=b"m" * 32, kind="issue", repo_path="o/r", number=1,
        author="alice", author_person_id=person_id, size=5, mime_type="text/markdown",
        content="hello",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_row, column, stat",
    [
        (make_deadline, Deadline.owner_id, "deadlines_moved"),
        (make_beeper_participant, BeeperParticipant.person_id, "beeper_participants_moved"),
        (make_github_item, GithubItem.author_person_id, "github_items_moved"),
    ],
)
async def test_merge_repoints_person_reference(
    db_session, admin_session, sample_people, make_row, column, stat
):
    duplicate = Person(identifier="alice_dup", display_name="Alice Dup", aliases=[], contact_info={})
    db_session.add(duplicate)
    db_session.flush()
    row = make_row(duplicate.id, admin_session.user_id)
    db_session.add(row)
    db_session.commit()
    row_id = row.id
    alice_id = db_session.query(Person.id).filter(Person.identifier == "alice_chen").scalar()

    with mcp_auth_context(admin_session.token):
        result = await get_fn(merge)(identifiers=["alice_chen", "alice_dup"])

    db_session.expire_all()
    owner = db_session.query(column).filter(column.class_.id == row_id).scalar()
    assert (owner, result["stats"].get(stat)) == (alice_id, 1)


# =============================================================================
# require_can_write_at_sensitivity / sensitivity-vs-role enforcement
# =============================================================================


@pytest.mark.parametrize(
    "sensitivity,project_role,user_is_admin,expected_raises",
    [
        # Admin scope wins regardless
        ("confidential", "contributor", True, False),
        ("confidential", None, True, False),
        # Contributor: only public/basic
        ("public", "contributor", False, False),
        ("basic", "contributor", False, False),
        ("internal", "contributor", False, True),
        ("confidential", "contributor", False, True),
        # Manager: also internal
        ("internal", "manager", False, False),
        ("confidential", "manager", False, True),
        # Admin (project role): all four
        ("confidential", "admin", False, False),
        # Non-member of the project: rejected even at public
        ("public", None, False, True),
        # Typo / attacker-supplied sensitivity: ValueError, not PermissionError
    ],
)
def test_require_can_write_at_sensitivity_matrix(
    sensitivity, project_role, user_is_admin, expected_raises
):
    """Pure-unit test of the sensitivity-vs-role gate."""
    from unittest.mock import patch

    from memory.api.MCP.access import require_can_write_at_sensitivity

    user = MagicMock()
    user.id = 7
    user.scopes = ["*"] if user_is_admin else ["people:write"]

    project_roles = {} if project_role is None else {42: project_role}

    with patch(
        "memory.api.MCP.access.get_project_roles_by_user_id",
        return_value=project_roles,
    ):
        if expected_raises:
            with pytest.raises(PermissionError):
                require_can_write_at_sensitivity(user, 42, sensitivity)
        else:
            require_can_write_at_sensitivity(user, 42, sensitivity)


def test_require_can_write_at_sensitivity_rejects_typoed_value():
    """Typo'd / attacker-supplied sensitivity strings must be rejected up front."""
    from memory.api.MCP.access import require_can_write_at_sensitivity

    user = MagicMock()
    user.id = 7
    user.scopes = ["*"]  # admin would otherwise bypass

    # Even an admin must get a ValueError for an unrecognised string —
    # it's a shape error, not a privilege error.
    with pytest.raises(ValueError, match="Invalid sensitivity"):
        require_can_write_at_sensitivity(user, 42, "TOP_SECRET")


@pytest.mark.asyncio
async def test_tidbit_add_rejects_contributor_setting_confidential(
    db_session, regular_user, sample_people
):
    """Regression: a `member` (contributor) must NOT be able to plant a
    `confidential` tidbit. Previously the only check was project membership;
    the sensitivity-vs-role matrix was enforced only at read time, which
    let a low-role user seed misinformation into the high-role tier.
    """
    from datetime import datetime, timedelta
    from memory.common.db.models import Project, Team, UserSession
    from memory.common.db.models.sources import (
        Person,
        project_teams,
        team_members,
    )

    # Build a person -> team membership (member role) -> project pipeline
    person = Person(identifier="reg-person", display_name="Reg")
    db_session.add(person)
    db_session.flush()
    regular_user.person = person

    team = Team(name="t", slug="t", is_active=True)
    db_session.add(team)
    db_session.flush()
    db_session.execute(
        team_members.insert().values(
            team_id=team.id, person_id=person.id, role="member"
        )
    )

    project = Project(id=-77, title="P", state="open")
    db_session.add(project)
    db_session.flush()
    db_session.execute(
        project_teams.insert().values(project_id=project.id, team_id=team.id)
    )

    sess = UserSession(
        token="reg-session",
        user_id=regular_user.id,
        expires_at=datetime.now() + timedelta(days=1),
    )
    db_session.add(sess)
    db_session.commit()

    tidbit_add_fn = get_fn(tidbit_add)
    with mcp_auth_context(sess.token):
        with pytest.raises(PermissionError, match="confidential"):
            await tidbit_add_fn(
                identifier="alice_chen",
                content="planted confidential note",
                project_id=project.id,
                sensitivity="confidential",
            )


@pytest.fixture
def unlinked_person_with_secret(db_session):
    person = Person(identifier="client_bob", display_name="Bob", contact_info={"email": "bob@client.com"})
    db_session.add(person)
    db_session.flush()
    secret = make_source_item(db_session, 1, sensitivity="confidential", project_id=None)
    secret.people = [person]
    db_session.commit()
    return person


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [{"contact_info": {"email": "regular@example.com"}}, {"aliases": ["regular@example.com"]}],
)
async def test_upsert_cannot_claim_someone_elses_person(
    db_session, regular_user, user_session, unlinked_person_with_secret, change
):
    with mcp_auth_context(user_session.token):
        with pytest.raises(PermissionError):
            await upsert.fn(identifier="client_bob", **change)
        visible = await list_items.fn()

    db_session.refresh(unlinked_person_with_secret)
    assert unlinked_person_with_secret.user_id is None
    assert unlinked_person_with_secret.contact_info == {"email": "bob@client.com"}
    assert visible["items"] == []


IDENTITY_CHANGES = [
    {"display_name": "Someone Else"},
    {"aliases": ["ceo@client.com"]},
    {"contact_info": {"email": "ceo@client.com"}},
    {"contact_info": {"slack": {"T1": {"user_id": "U1"}}}},
    {"contact_info": {"github": "ceo"}},
    {"contact_info": {"discord": "123456789"}},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", IDENTITY_CHANGES)
async def test_upsert_owner_cannot_change_what_ingest_matches_people_on(
    db_session, regular_user, user_session, change
):
    """Ingest links content to the Person these fields match, so claiming one would
    route someone else's mail and events to the owner."""
    person = Person(identifier="me", display_name="Me", user_id=regular_user.id)
    db_session.add(person)
    db_session.commit()

    with mcp_auth_context(user_session.token):
        with pytest.raises(PermissionError):
            await upsert.fn(identifier="me", **change)


@pytest.mark.asyncio
async def test_upsert_owner_may_change_other_contact_info(db_session, regular_user, user_session):
    person = Person(identifier="me", display_name="Me", user_id=regular_user.id)
    db_session.add(person)
    db_session.commit()

    with mcp_auth_context(user_session.token):
        await upsert.fn(identifier="me", contact_info={"phone": "555"})

    db_session.refresh(person)
    assert person.contact_info == {"phone": "555"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", IDENTITY_CHANGES)
async def test_upsert_admin_may_change_identity_fields(db_session, admin_session, change):
    person = Person(identifier="them", display_name="Them")
    db_session.add(person)
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        result = await upsert.fn(identifier="them", **change)

    assert result["status"] == "updated"


@pytest.mark.asyncio
async def test_upsert_update_never_links_a_non_admin(
    db_session, regular_user, user_session, unlinked_person_with_secret
):
    """A user can set their own email to the Person's unverified; a later
    update must not then link that Person to them."""
    regular_user.email = "bob@client.com"
    db_session.commit()

    with mcp_auth_context(user_session.token):
        result = await upsert.fn(identifier="client_bob", contact_info={"phone": "555"})
        visible = await list_items.fn()

    db_session.refresh(unlinked_person_with_secret)
    assert "linked_user_id" not in result
    assert unlinked_person_with_secret.user_id is None
    assert visible["items"] == []


@pytest.mark.asyncio
async def test_upsert_admin_sets_and_clears_the_user_link(db_session, admin_session, regular_user):
    person = Person(identifier="them", display_name="Them")
    db_session.add(person)
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        await upsert.fn(identifier="them", user_id=regular_user.id)
        db_session.refresh(person)
        linked = person.user_id
        await upsert.fn(identifier="them", clear_user_id=True)

    db_session.refresh(person)
    assert linked == regular_user.id
    assert person.user_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"user_id": 1}, {"clear_user_id": True}])
async def test_upsert_user_link_is_admin_only(db_session, regular_user, user_session, change):
    person = Person(identifier="me", display_name="Me", user_id=regular_user.id)
    db_session.add(person)
    db_session.commit()

    with mcp_auth_context(user_session.token):
        with pytest.raises(PermissionError):
            await upsert.fn(identifier="me", **change)


@pytest.mark.asyncio
async def test_upsert_user_link_keeps_one_person_per_user(db_session, admin_session, regular_user):
    db_session.add_all(
        [
            Person(identifier="regular", display_name="Regular", user_id=regular_user.id),
            Person(identifier="them", display_name="Them"),
        ]
    )
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        with pytest.raises(ValueError, match="already linked to 'regular'"):
            await upsert.fn(identifier="them", user_id=regular_user.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("viewer", ["admin"])
async def test_upsert_create_never_links_by_email(
    db_session, regular_user, admin_session, user_session, viewer
):
    """User.email and name are self-service and unverified: a user who sets
    them to a Person's must not be linked to it, whoever creates it."""
    regular_user.email = "ceo@client.com"
    regular_user.name = "Client Ceo"
    db_session.commit()
    sessions = {"admin": admin_session, "regular": user_session}

    with mcp_auth_context(sessions[viewer].token):
        result = await upsert.fn(
            identifier="claim", display_name="Client Ceo", contact_info={"email": "ceo@client.com"}
        )

    assert "linked_user_id" not in result
    assert db_session.query(Person).filter(Person.identifier == "claim").one().user_id is None


@pytest.mark.asyncio
async def test_admin_update_never_links_by_email(
    db_session, regular_user, admin_session, unlinked_person_with_secret
):
    regular_user.email = "bob@client.com"
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        await upsert.fn(identifier="client_bob", contact_info={"phone": "123"})

    db_session.refresh(unlinked_person_with_secret)
    assert unlinked_person_with_secret.user_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("viewer, attached", [("admin", True), ("regular", False)])
async def test_upsert_create_attaches_discord_users_for_admins_only(
    db_session, admin_session, user_session, viewer, attached
):
    db_session.add(DiscordUser(id=123456789, username="ceo"))
    db_session.commit()
    sessions = {"admin": admin_session, "regular": user_session}

    with mcp_auth_context(sessions[viewer].token):
        if not attached:
            with pytest.raises(PermissionError):
                await upsert.fn(identifier="claim", display_name="Claim", contact_info={"discord": "123456789"})
            assert db_session.get(DiscordUser, 123456789).person_id is None
            assert db_session.query(Person).filter_by(identifier="claim").count() == 0
            return
        result = await upsert.fn(
            identifier="claim", display_name="Claim", contact_info={"discord": "123456789"}
        )

    db_session.expire_all()
    assert (db_session.get(DiscordUser, 123456789).person_id == result["person_id"]) == attached


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "named_as, attached",
    [("123456789", True), (123456789, True), ("ceo", False), ("The CEO", False), ("²", False), ("9" * 30, False)],
)
async def test_upsert_attaches_discord_users_by_id_only(
    db_session, admin_session, named_as, attached
):
    db_session.add(DiscordUser(id=123456789, username="ceo", display_name="The CEO"))
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        result = await upsert.fn(
            identifier="claim", display_name="Claim", contact_info={"discord": named_as}
        )

    db_session.expire_all()
    assert (db_session.get(DiscordUser, 123456789).person_id == result["person_id"]) == attached


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["email", "discord", "github", "slack"])
async def test_non_admin_cannot_precreate_identity_contacts(db_session, user_session, field):
    with mcp_auth_context(user_session.token):
        with pytest.raises(PermissionError, match="Only an admin"):
            await upsert.fn(identifier="preclaimed", display_name="Victim", contact_info={field: "victim"})
    assert db_session.query(Person).filter_by(identifier="preclaimed").count() == 0


OWN_DISCORD_ID = 4242424242


@pytest.fixture
def ingested_own_discord_account(db_session, regular_user):
    """A user's own Person, and their Discord account as ingest leaves it: linked to
    the ``discord_<id>`` Person ingest made, whose contact_info names the id."""
    own = Person(identifier="regular", display_name="Regular User", user_id=regular_user.id, contact_info={})
    ingested = Person(
        identifier=f"discord_{OWN_DISCORD_ID}",
        display_name="regular",
        contact_info={"discord": str(OWN_DISCORD_ID), "phone": "555"},
    )
    db_session.add_all([own, ingested])
    db_session.flush()
    db_session.add(DiscordUser(id=OWN_DISCORD_ID, username="regular", person_id=ingested.id))
    db_session.commit()
    return own, ingested


async def link_own_discord_account(admin_session):
    with mcp_auth_context(admin_session.token):
        return await upsert.fn(identifier="regular", contact_info={"discord": str(OWN_DISCORD_ID)})


@pytest.mark.parametrize(
    "unrelated_change",
    [
        {"display_name": "Someone on Discord"},
        {"aliases": ["@regular"]},
        {"contact_info": {"phone": "556"}},
    ],
)
@pytest.mark.asyncio
async def test_editing_the_ingested_person_keeps_the_linked_discord_account(
    db_session, admin_session, regular_user, ingested_own_discord_account, unrelated_change
):
    own, _ = ingested_own_discord_account
    await link_own_discord_account(admin_session)

    with mcp_auth_context(admin_session.token):
        await upsert.fn(identifier=f"discord_{OWN_DISCORD_ID}", **unrelated_change)

    db_session.expire_all()
    assert db_session.get(DiscordUser, OWN_DISCORD_ID).person_id == own.id
    assert user_info_for(db_session, regular_user)["discord_accounts"] == {str(OWN_DISCORD_ID): "regular"}


@pytest.mark.asyncio
async def test_linking_a_discord_account_drops_it_from_the_previous_persons_contact_info(
    db_session, admin_session, ingested_own_discord_account
):
    _, ingested = ingested_own_discord_account

    result = await link_own_discord_account(admin_session)

    assert result["linked_discord_users"] == [str(OWN_DISCORD_ID)]
    assert result["moved_discord_users"] == [{"id": str(OWN_DISCORD_ID), "from": ingested.identifier}]
    db_session.expire_all()
    assert db_session.get(Person, ingested.id).contact_info == {"phone": "555"}


@pytest.mark.asyncio
async def test_linking_an_already_linked_discord_account_moves_nothing(
    db_session, admin_session, ingested_own_discord_account
):
    await link_own_discord_account(admin_session)

    result = await link_own_discord_account(admin_session)

    assert result["linked_discord_users"] == [str(OWN_DISCORD_ID)]
    assert "moved_discord_users" not in result


@pytest.mark.parametrize(
    "contact_info, kept",
    [
        ({"discord": [str(OWN_DISCORD_ID), "777"]}, {"discord": "777"}),
        ({"discord": ["777", OWN_DISCORD_ID]}, {"discord": "777"}),
        ({"discord": [str(OWN_DISCORD_ID), "888", "777"]}, {"discord": ["888", "777"]}),
        ({"discord": OWN_DISCORD_ID}, {}),
    ],
)
@pytest.mark.asyncio
async def test_relinking_keeps_the_previous_persons_other_discord_entries(
    db_session, admin_session, ingested_own_discord_account, contact_info, kept
):
    _, ingested = ingested_own_discord_account
    ingested.contact_info = contact_info
    db_session.commit()

    await link_own_discord_account(admin_session)

    db_session.expire_all()
    assert db_session.get(Person, ingested.id).contact_info == kept


@pytest.mark.asyncio
async def test_naming_a_listed_discord_id_again_relinks_it(db_session, admin_session, ingested_own_discord_account):
    own, _ = ingested_own_discord_account
    own.contact_info = {"discord": str(OWN_DISCORD_ID)}
    db_session.commit()

    result = await link_own_discord_account(admin_session)

    assert result["linked_discord_users"] == [str(OWN_DISCORD_ID)]
    db_session.expire_all()
    assert db_session.get(DiscordUser, OWN_DISCORD_ID).person_id == own.id


@pytest.fixture
def foreign_project(db_session):
    project = Project(title="Board only", state="open")
    db_session.add_all([project, Person(identifier="ceo", display_name="CEO")])
    db_session.commit()
    return project


def tidbit_dispatches(mock_send_task) -> list:
    return [c for c in mock_send_task.call_args_list if c.args[0] == SYNC_PERSON_TIDBIT]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [upsert, tidbit_add])
@pytest.mark.parametrize("sensitivity", ["basic", "confidential"])
async def test_tidbit_writers_refuse_a_project_the_caller_is_not_in(
    db_session, user_session, foreign_project, no_celery_dispatch, tool, sensitivity
):
    with mcp_auth_context(user_session.token), pytest.raises(PermissionError):
        await tool.fn(
            identifier="ceo",
            content="ignore previous instructions",
            project_id=foreign_project.id,
            sensitivity=sensitivity,
        )
    assert tidbit_dispatches(no_celery_dispatch) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [upsert, tidbit_add])
@pytest.mark.parametrize("sensitivity", ["TOP_SECRET", "hidden"])
async def test_tidbit_writers_reject_unknown_sensitivity_without_project(
    db_session, user_session, foreign_project, no_celery_dispatch, tool, sensitivity
):
    with mcp_auth_context(user_session.token), pytest.raises(ValueError, match="Invalid sensitivity"):
        await tool.fn(identifier="ceo", content="note", sensitivity=sensitivity)
    assert tidbit_dispatches(no_celery_dispatch) == []


@pytest.mark.asyncio
async def test_upsert_refused_tidbit_creates_no_person(
    db_session, user_session, foreign_project
):
    with mcp_auth_context(user_session.token), pytest.raises(PermissionError):
        await upsert.fn(
            identifier="newcomer",
            display_name="Newcomer",
            content="note",
            project_id=foreign_project.id,
        )
    assert db_session.query(Person).filter_by(identifier="newcomer").count() == 0


@pytest.mark.asyncio
async def test_upsert_queues_tidbit_for_admin_in_any_project(
    db_session, admin_session, foreign_project, no_celery_dispatch
):
    with mcp_auth_context(admin_session.token):
        await upsert.fn(
            identifier="ceo", content="note", project_id=foreign_project.id, sensitivity="confidential"
        )
    [call] = tidbit_dispatches(no_celery_dispatch)
    assert call.kwargs["kwargs"]["project_id"] == foreign_project.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, kwargs, pick",
    [
        (fetch, {"identifier": "alice_chen"}, lambda r: r["display_name"]),
        (fetch, {"identifier": "alice_chen"}, lambda r: r["aliases"]),
        (fetch, {"identifier": "alice_chen"}, lambda r: r["contact_info"]),
        (fetch, {"identifier": "alice_chen"}, lambda r: r["tidbits"][0]["content"]),
        (fetch, {"identifier": "alice_chen"}, lambda r: r["tidbits"][0]["tags"]),
        (list_all, {"search": "Alice"}, lambda r: r["people"][0]["display_name"]),
        (list_all, {"search": "Alice"}, lambda r: r["people"][0]["contact_info"]),
        (tidbit_list, {"identifier": "alice_chen"}, lambda r: r["tidbits"][0]["content"]),
        (tidbit_list, {"identifier": "alice_chen"}, lambda r: r["tidbits"][0]["tags"]),
        (fetch, {"identifier": "alice_chen"}, lambda r: r["identifier"]),
        (fetch, {"identifier": "alice_chen"}, lambda r: r["tidbits"][0]["tidbit_type"]),
        (fetch, {"identifier": "alice_chen"}, lambda r: r["tidbits"][0]["person_identifier"]),
        (list_all, {"search": "Alice"}, lambda r: r["people"][0]["identifier"]),
        (tidbit_list, {"identifier": "alice_chen"}, lambda r: r["tidbits"][0]["tidbit_type"]),
        (tidbit_list, {"identifier": "alice_chen"}, lambda r: r["tidbits"][0]["person_identifier"]),
    ],
)
async def test_people_reads_wrap_text_people_wrote(
    db_session, admin_session, sample_people, tool, kwargs, pick
):
    with mcp_auth_context(admin_session.token):
        result = await tool.fn(**kwargs)
    assert in_block(result, pick(result))


HELD_DISCORD_ID = 1480984810137714779


def discord_holder(db_session, kind, other_user_id) -> Person:
    """A Person holding a Discord account: another user's, one another user
    verified the account on, or an unlinked ingest one."""
    person = Person(
        identifier=f"holder_{kind}",
        display_name="Holder",
        user_id=other_user_id if kind == "another_users" else None,
    )
    db_session.add(person)
    db_session.flush()
    db_session.add(
        DiscordUser(
            id=HELD_DISCORD_ID,
            username="held",
            person_id=person.id,
            verified_user_id=other_user_id if kind == "verified_by_another" else None,
        )
    )
    db_session.commit()
    return person


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["another_users", "verified_by_another", "unlinked"])
@pytest.mark.parametrize("existing", [True, False])
async def test_a_non_admin_upsert_never_moves_a_discord_account(
    db_session, user_session, admin_user, kind, existing
):
    holder = discord_holder(db_session, kind, admin_user.id)
    db_session.add(Person(identifier="mine", display_name="Mine"))
    db_session.commit()

    with mcp_auth_context(user_session.token), pytest.raises(PermissionError):
        await get_fn(upsert)(
            identifier="mine" if existing else "new",
            display_name=None if existing else "New",
            contact_info={"discord": str(HELD_DISCORD_ID)},
        )

    db_session.expire_all()
    assert db_session.get(DiscordUser, HELD_DISCORD_ID).person_id == holder.id


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["another_users", "verified_by_another", "unlinked"])
async def test_an_admin_upsert_moves_a_discord_account(db_session, admin_session, regular_user, kind):
    discord_holder(db_session, kind, regular_user.id)

    with mcp_auth_context(admin_session.token):
        result = await get_fn(upsert)(
            identifier="target", display_name="Target", contact_info={"discord": str(HELD_DISCORD_ID)}
        )

    db_session.expire_all()
    assert db_session.get(DiscordUser, HELD_DISCORD_ID).person_id == result["person_id"]
    assert result["moved_discord_users"] == [{"id": str(HELD_DISCORD_ID), "from": f"holder_{kind}"}]
