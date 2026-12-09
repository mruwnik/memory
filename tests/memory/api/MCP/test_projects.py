"""Tests for Projects MCP tools with access control."""

import contextlib
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock, patch

import pytest
from fastmcp.server.auth.auth import AccessToken

from memory.api.MCP.error_middleware import EXPECTED_ERRORS
from memory.api.MCP.servers.projects import delete, fetch, list_all, upsert
from memory.common.access_control import user_can_administer_project
from memory.common.db import connection as db_connection
from memory.common.db.models import (
    GithubItem,
    HumanUser,
    Person,
    Project,
    SourceItem,
    Team,
    UserSession,
)
from memory.common.db.models.sources import (
    GithubAccount,
    GithubRepo,
    project_teams,
    team_members,
)
from memory.common.db.models.users import hash_token
from memory.common.github import GithubClient, GithubCredentials, GithubRateLimited
from memory.common.project import creation
from memory.common.project.client import ensure_github_repo
from memory.common.project.errors import (
    MilestoneMissingError,
    MilestoneNotFoundOnGithubError,
    ProjectAccessDeniedError,
    RepoArchivedError,
    RepoMissingError,
)
from memory.common.project.sync import refresh_from_github
from tests.conftest import unique_sha256


async def refusal(call) -> str:
    """The message of the refusal `call` raises, which the error middleware passes to the client."""
    with pytest.raises(EXPECTED_ERRORS) as e:
        await call
    return str(e.value)


@pytest.fixture
def regular_user(db_session):
    """Create a regular user with projects scope."""
    user = HumanUser(
        name="Regular User",
        email="regular@example.com",
        password_hash="bcrypt_hash_placeholder",
        scopes=["projects"],  # Projects scope
    )
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture
def teams_and_projects(db_session, regular_user):
    """Create sample teams, projects, and memberships for testing access control."""
    # Create persons
    person1 = Person(identifier="person1", display_name="Person One")
    db_session.add(person1)
    db_session.flush()

    # Link regular_user to person1
    regular_user.person = person1
    db_session.flush()

    # Create teams
    team_alpha = Team(
        name="Team Alpha",
        slug="team-alpha",
        description="First team",
        tags=["engineering"],
        is_active=True,
    )
    team_beta = Team(
        name="Team Beta",
        slug="team-beta",
        description="Second team",
        tags=["design"],
        is_active=True,
    )
    team_gamma = Team(
        name="Team Gamma",
        slug="team-gamma",
        description="Third team - user not a member",
        tags=["marketing"],
        is_active=True,
    )
    db_session.add_all([team_alpha, team_beta, team_gamma])
    db_session.flush()

    # Add person1 (regular_user's person) to team_alpha and team_beta
    db_session.execute(
        team_members.insert().values(team_id=team_alpha.id, person_id=person1.id, role="member")
    )
    db_session.execute(
        team_members.insert().values(team_id=team_beta.id, person_id=person1.id, role="lead")
    )

    # Create projects (standalone projects use negative IDs)
    project_one = Project(id=-1, title="Project One", description="First project", state="open")
    project_two = Project(id=-2, title="Project Two", description="Second project", state="open")
    project_three = Project(id=-3, title="Project Three", description="Third project", state="open")
    project_child = Project(id=-4, title="Child Project", description="Child of project one", state="open", parent_id=-1)
    db_session.add_all([project_one, project_two, project_three, project_child])
    db_session.flush()

    # Assign teams to projects
    db_session.execute(project_teams.insert().values(project_id=-1, team_id=team_alpha.id))
    db_session.execute(project_teams.insert().values(project_id=-2, team_id=team_beta.id))
    db_session.execute(project_teams.insert().values(project_id=-3, team_id=team_gamma.id))
    db_session.execute(project_teams.insert().values(project_id=-4, team_id=team_alpha.id))

    db_session.commit()

    return {
        "person1": person1,
        "team_alpha": team_alpha,
        "team_beta": team_beta,
        "team_gamma": team_gamma,
        "project_one": project_one,
        "project_two": project_two,
        "project_three": project_three,
        "project_child": project_child,
    }


def make_mock_access_token(session_id: str | None):
    """An access token carrying the session user's scopes, as production issues."""
    if session_id is None:
        return None
    with db_connection.make_session() as session:
        user_session = session.get(UserSession, hash_token(session_id))
        scopes = list(user_session.user.scopes or []) if user_session else []
    return AccessToken(token=session_id, client_id="test-client", scopes=scopes)


def get_fn(tool):
    """Extract underlying function from FunctionTool if wrapped, else return as-is."""
    return getattr(tool, "fn", tool)


# =============================================================================
# project_list access control tests
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "use_admin,expected_min_count,must_include,must_exclude",
    [
        pytest.param(False, 3, {"Project One", "Project Two", "Child Project"}, {"Project Three"}, id="regular_user_sees_accessible_projects"),
        pytest.param(True, 4, {"Project One", "Project Two", "Project Three", "Child Project"}, set(), id="admin_sees_all_projects"),
    ],
)
async def test_project_list_access_control(
    db_session, user_session, admin_session, teams_and_projects,
    use_admin, expected_min_count, must_include, must_exclude
):
    """Test that project_list respects access control."""

    session_id = admin_session.token if use_admin else user_session.token
    mock_token = make_mock_access_token(session_id)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        result = await get_fn(list_all)()

    assert "projects" in result, f"Expected 'projects' in result, got: {result}"
    project_titles = {p["title"] for p in result["projects"]}
    assert must_include <= project_titles, f"Expected {must_include} to be subset of {project_titles}"
    for excluded in must_exclude:
        assert excluded not in project_titles, f"Expected {excluded} to not be in {project_titles}"
    assert result["count"] >= expected_min_count


@pytest.mark.asyncio
async def test_project_list_pages_are_disjoint_when_titles_repeat(db_session, admin_session):
    """Every milestone is a project, so titles like "Sprint 3" repeat across repos."""

    ids = [-301, -302, -303, -304, -305, -306]
    db_session.add_all([Project(id=i, title="Sprint 3", state="open") for i in ids])
    db_session.commit()

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=make_mock_access_token(admin_session.token)),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        pages = [await get_fn(list_all)(search="Sprint 3", limit=2, offset=o) for o in (0, 2, 4)]

    assert [p["id"] for page in pages for p in page["projects"]] == sorted(ids)


@pytest.mark.asyncio
async def test_project_list_search_takes_wildcards_literally(db_session, admin_session):
    db_session.add_all([Project(id=-311, title="100% done", state="open"), Project(id=-312, title="Other", state="open")])
    db_session.commit()

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=make_mock_access_token(admin_session.token)),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        found = await get_fn(list_all)(search="%")

    assert [p["id"] for p in found["projects"]] == [-311]


@pytest.mark.asyncio
async def test_project_tree_counts_and_pages_root_nodes(db_session, admin_session):
    db_session.add_all([
        Project(id=-321, title="Tree A", state="open"),
        Project(id=-322, title="Tree A child", state="open", parent_id=-321),
        Project(id=-323, title="Tree B", state="open"),
    ])
    db_session.commit()

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=make_mock_access_token(admin_session.token)),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        page = await get_fn(list_all)(search="Tree", as_tree=True, limit=1)

    assert ([n["id"] for n in page["tree"]], page["count"], page["total"]) == ([-321], 1, 2)


@pytest.mark.asyncio
async def test_project_list_filter_by_state(db_session, user_session, teams_and_projects):
    """Test filtering projects by state."""

    mock_token = make_mock_access_token(user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        result = await get_fn(list_all)(state="open")

    assert "projects" in result
    # All our test projects are open
    for p in result["projects"]:
        assert p["state"] == "open"


@pytest.mark.asyncio
async def test_project_list_filter_by_parent(db_session, user_session, teams_and_projects):
    """Test filtering projects by parent_id."""

    mock_token = make_mock_access_token(user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        # Get root projects only
        result = await get_fn(list_all)(parent_id=0)

    assert "projects" in result
    for p in result["projects"]:
        assert p["parent_id"] is None


@pytest.mark.asyncio
async def test_project_list_unauthenticated(db_session):
    """Unauthenticated requests should return an error."""

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=None),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        error = await refusal(get_fn(list_all)())

    assert "Not authenticated" in error


# =============================================================================
# project_get access control tests
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "use_admin,project_id",
    [
        pytest.param(False, -1, id="regular_user_can_access_accessible_project"),
        pytest.param(True, -3, id="admin_can_access_any_project"),
    ],
)
async def test_project_get_access_control_success(
    db_session, user_session, admin_session, teams_and_projects,
    use_admin, project_id
):
    """Test that project_get grants access to authorized projects."""

    session_id = admin_session.token if use_admin else user_session.token
    mock_token = make_mock_access_token(session_id)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        result = await get_fn(fetch)(project_id)

    assert "project" in result, f"Expected project in result, got: {result}"
    assert result["project"]["id"] == project_id


@pytest.mark.asyncio
async def test_project_get_access_control_denied(
    db_session, user_session, teams_and_projects
):
    """Test that project_get denies access to projects the user cannot see."""

    mock_token = make_mock_access_token(user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        error = await refusal(get_fn(fetch)(-3))

    assert "Project not found" in error


@pytest.mark.asyncio
async def test_project_get_includes_teams(db_session, user_session, teams_and_projects):
    """project_get should include teams when include_teams=True."""

    mock_token = make_mock_access_token(user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        result = await get_fn(fetch)(-1, include_teams=True)

    assert "project" in result
    assert "teams" in result["project"]
    team_slugs = {t["slug"] for t in result["project"]["teams"]}
    assert "team-alpha" in team_slugs


@pytest.mark.asyncio
async def test_project_get_children_count(db_session, user_session, teams_and_projects):
    """project_get should return children_count."""

    mock_token = make_mock_access_token(user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        result = await get_fn(fetch)(-1)

    assert "project" in result
    assert result["project"]["children_count"] == 1


# =============================================================================
# project_create tests
# =============================================================================


@pytest.mark.asyncio
async def test_project_create_requires_non_empty_team_ids(db_session, user_session, teams_and_projects):
    """project_create should require a non-empty team_ids list."""

    mock_token = make_mock_access_token(user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        error = await refusal(get_fn(upsert)("New Project", team_ids=[]))

    assert "non-empty" in error.lower()


@pytest.mark.asyncio
async def test_project_create_validates_team_ids(db_session, user_session, teams_and_projects):
    """project_create should validate that team_ids exist."""

    mock_token = make_mock_access_token(user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        error = await refusal(get_fn(upsert)("New Project", team_ids=[99999]))

    assert "invalid" in error.lower() or "do not exist" in error.lower()


@pytest.mark.asyncio
async def test_project_create_requires_team_access_for_non_admin(
    db_session, user_session, teams_and_projects
):
    """Non-admin users can only create projects with teams they belong to."""

    mock_token = make_mock_access_token(user_session.token)
    team_gamma_id = teams_and_projects["team_gamma"].id

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        error = await refusal(get_fn(upsert)("New Project", team_ids=[team_gamma_id]))

    assert "access" in error.lower()


@pytest.mark.asyncio
async def test_project_create_success(db_session, user_session, teams_and_projects):
    """Successful project creation with valid team_ids."""

    mock_token = make_mock_access_token(user_session.token)
    team_alpha_id = teams_and_projects["team_alpha"].id
    team_beta_id = teams_and_projects["team_beta"].id

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        result = await get_fn(upsert)(
            "New Project",
            team_ids=[team_alpha_id, team_beta_id],
            description="Test description",
            state="open",
        )

    assert result.get("success") is True, f"Expected success, got: {result}"
    assert "project" in result
    assert result["project"]["title"] == "New Project"
    assert result["project"]["description"] == "Test description"
    assert len(result["project"]["teams"]) == 2


@pytest.mark.asyncio
async def test_project_create_admin_can_use_any_team(db_session, admin_session, teams_and_projects):
    """Admin can create projects with any team."""

    mock_token = make_mock_access_token(admin_session.token)
    team_gamma_id = teams_and_projects["team_gamma"].id

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        result = await get_fn(upsert)(
            "Admin Project",
            team_ids=[team_gamma_id],
        )

    assert result.get("success") is True, f"Expected success, got: {result}"


# =============================================================================
# project_update tests
# =============================================================================


@pytest.mark.asyncio
async def test_project_update_access_control(
    db_session, user_session, teams_and_projects
):
    """Test that project_update respects access control."""

    mock_token = make_mock_access_token(user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        # Try to update inaccessible project
        error = await refusal(get_fn(upsert)(title="Updated Title", project_id=-3))

    assert "Project not found" in error


@pytest.mark.asyncio
async def test_project_update_success(db_session, user_session, teams_and_projects):
    """A team lead updates their project."""

    mock_token = make_mock_access_token(user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        result = await get_fn(upsert)(title="Updated Title", project_id=-2, description="Updated desc")

    assert result.get("success") is True, f"Expected success, got: {result}"
    assert result["project"]["title"] == "Updated Title"
    assert result["project"]["description"] == "Updated desc"


@pytest.mark.asyncio
async def test_project_update_clear_parent(db_session, admin_session, teams_and_projects):
    """project_update with clear_parent=True removes the parent."""

    mock_token = make_mock_access_token(admin_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        result = await get_fn(upsert)(title="Child Project", project_id=-4, clear_parent=True)

    assert result.get("success") is True
    assert result["project"]["parent_id"] is None


@pytest.mark.asyncio
async def test_project_update_prevents_circular_parent(db_session, admin_session, teams_and_projects):
    """project_update should prevent circular parent references."""

    mock_token = make_mock_access_token(admin_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        # Try to make parent (-1) a child of its child (-4)
        error = await refusal(get_fn(upsert)(title="Project One", project_id=-1, parent_id=-4))

    assert "circular" in error.lower()


def test_circular_parent_walk_terminates_on_orphan_cycle():
    """Pure-unit regression: simulate an existing A→B→C→A cycle (none of
    which is the project being updated) and verify the walk inside
    update_project terminates with an error instead of looping.

    We bypass the surrounding upsert by constructing the smallest fake
    state the loop reads: a chain of objects with `.parent_id`, and a
    `session.get(Project, id)` that returns them.
    """

    # Build the cycle: A(id=-50, parent=-52), B(id=-51, parent=-50), C(id=-52, parent=-51)
    a = MagicMock(id=-50, parent_id=-52)
    b = MagicMock(id=-51, parent_id=-50)
    c = MagicMock(id=-52, parent_id=-51)
    by_id = {-50: a, -51: b, -52: c}

    fake_session = MagicMock()
    fake_session.get.side_effect = lambda model, pk: by_id.get(pk)

    # Simulate the loop logic from update_project. project_id is the row
    # being updated (-1, NOT in the cycle). parent is c (which is in the
    # cycle). The pre-fix loop would walk c→b→a→c→b→... forever; the
    # post-fix loop terminates on the visited-set hit.
    project_id = -1
    parent = c

    # Inline copy of the new logic (kept tiny so the test pins the
    # algorithm independently of any source-tree changes).
    MAX_PARENT_DEPTH = 100
    visited: set[int] = {project_id}
    current = parent
    depth = 0
    error = None
    while current.parent_id is not None:
        if current.parent_id in visited:
            error = "Circular parent reference detected"
            break
        visited.add(current.parent_id)
        depth += 1
        if depth >= MAX_PARENT_DEPTH:
            error = "too deep"
            break
        current = fake_session.get("Project", current.parent_id)
        if not current:
            break

    assert error == "Circular parent reference detected"
    # And it terminated within the cycle length (3 hops), nowhere near
    # MAX_PARENT_DEPTH.
    assert depth < 5


@pytest.mark.asyncio
async def test_project_update_detects_orphan_cycle_in_existing_data(
    db_session, admin_session, teams_and_projects
):
    """Regression: a cycle in the parent chain that doesn't include the
    project being updated must be detected, not infinite-looped.

    Pre-fix: the walk only exited when the chain hit `project_id` or the
    root. A cycle A→B→C→A in the existing data would loop forever for
    *any* upsert pointing into it. Now we track every ancestor visited
    and bail on a repeat.
    """

    # Create a cycle in raw rows: A→B→C→A (none of these is project -1).
    project_a = Project(id=-50, title="Cycle A", state="open")
    project_b = Project(id=-51, title="Cycle B", state="open", parent_id=-50)
    project_c = Project(id=-52, title="Cycle C", state="open", parent_id=-51)
    db_session.add_all([project_a, project_b, project_c])
    db_session.flush()
    # Close the cycle by pointing A at C.
    project_a.parent_id = -52
    db_session.commit()

    # Project -1 has no parent yet. Try to attach it to C (which is in the
    # cycle). Pre-fix this hung forever; now it must surface a clean error.
    mock_token = make_mock_access_token(admin_session.token)
    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        error = await refusal(get_fn(upsert)(
            title="Project One", project_id=-1, parent_id=-52
        ))

    err = error.lower()
    # Either the cycle-detection or depth-cap message is acceptable; both
    # are non-hang outcomes which is the regression we care about.
    assert "circular" in err or "too deep" in err


# =============================================================================
# project_delete tests
# =============================================================================


@pytest.mark.asyncio
async def test_project_delete_access_control(db_session, user_session, teams_and_projects):
    """Test that project_delete respects access control."""

    mock_token = make_mock_access_token(user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        error = await refusal(get_fn(delete)(-3))

    assert "Project not found" in error


@pytest.mark.asyncio
async def test_project_delete_success(db_session, user_session, teams_and_projects):
    """Successful project deletion."""

    mock_token = make_mock_access_token(user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        result = await get_fn(delete)(-2)

    assert result.get("success") is True
    assert result["deleted_id"] == -2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "force, expectation, remaining",
    [
        (False, pytest.raises(ValueError, match=r"still holds content \(source_item: 1\)"), 1),
        (True, contextlib.nullcontext(), 0),
    ],
)
async def test_project_delete_with_content_needs_force(
    db_session, user_session, teams_and_projects, force, expectation, remaining
):
    """Deleting a project unlinks everything filed in it, out of its teams' reach."""

    item = SourceItem(modality="text", sha256=unique_sha256("project"), content="x", project_id=-2)
    db_session.add(item)
    db_session.commit()

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=make_mock_access_token(user_session.token)),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        with expectation:
            await get_fn(delete)(-2, force=force)

    db_session.expire_all()
    assert db_session.query(Project).filter(Project.id == -2).count() == remaining


@pytest.mark.asyncio
async def test_project_delete_rejects_bare_member(
    db_session, user_session, teams_and_projects
):
    """Regression: a contributor (team `member`) on one of the project's teams
    must NOT be able to delete the project. Previously delete only checked
    that filter_projects_query found the row — i.e. that the caller had
    read access — which let any contributor on any assigned team destroy
    the project. The new authority check requires lead/admin on a current
    team (or global admin scope).
    """

    # regular_user is a `member` on team_alpha which owns project_one (-1).
    # That gives read access but not authority to delete.
    mock_token = make_mock_access_token(user_session.token)
    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        error = await refusal(get_fn(delete)(-1))

    assert "Forbidden" in error or "lead or admin" in error
    # The project must NOT have been deleted.
    db_session.expire_all()
    assert (
        db_session.query(Project).filter(Project.id == -1).first() is not None
    )


@pytest.mark.asyncio
async def test_project_delete_allowed_for_admin_scope(
    db_session, admin_session, teams_and_projects
):
    """Global admin scope must keep the bypass — admins can delete any project."""

    mock_token = make_mock_access_token(admin_session.token)
    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        # project_one — admin has no team membership but global scope wins.
        result = await get_fn(delete)(-1)

    assert result.get("success") is True
    assert result["deleted_id"] == -1


@pytest.mark.asyncio
async def test_project_upsert_rejects_team_replacement_by_bare_member(
    db_session, user_session, teams_and_projects
):
    """Regression: a contributor on team_alpha must not be able to call
    upsert(team_ids=[only_their_team]) on a project where they only have
    `member`/`contributor` role. Wholesale-replacing the team list is the
    hijack vector — kicks every other team off the project.
    """

    # project_one (-1) has team_alpha. regular_user is `member` on team_alpha
    # — read access yes, administer authority no.
    team_alpha_id = teams_and_projects["team_alpha"].id

    mock_token = make_mock_access_token(user_session.token)
    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        error = await refusal(get_fn(upsert)(
            project_id=-1, team_ids=[team_alpha_id]
        ))

    err = error.lower()
    assert "forbidden" in err or "lead or admin" in err

    # Team list must be unchanged.
    db_session.expire_all()
    project_one = db_session.query(Project).filter(Project.id == -1).first()
    assert project_one is not None
    current_team_ids = {t.id for t in project_one.teams}
    assert team_alpha_id in current_team_ids


@pytest.mark.asyncio
async def test_project_upsert_team_replacement_allowed_for_lead(
    db_session, user_session, teams_and_projects
):
    """A user with lead/manager role on a current team can replace the team
    list. regular_user is `lead` on team_beta (project_two), so they can
    administer project_two.
    """

    team_beta_id = teams_and_projects["team_beta"].id

    mock_token = make_mock_access_token(user_session.token)
    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        result = await get_fn(upsert)(project_id=-2, team_ids=[team_beta_id])

    assert result["success"]


@pytest.mark.parametrize(
    "scopes,project_role,expected",
    [
        # Global admin scope wins regardless of project role
        (["*"], None, True),
        (["*"], "contributor", True),
        # No admin scope: only manager/admin grant authority
        ([], "contributor", False),
        ([], "manager", True),
        ([], "admin", True),
        # No project membership at all → no authority
        ([], None, False),
        # Other scopes don't grant project authority either
        (["projects:write"], "contributor", False),
        (["projects:write"], "manager", True),
    ],
)
def test_user_can_administer_project_unit(scopes, project_role, expected):
    """Pure-unit test of the role gate: admin scope OR manager/admin project role."""


    user = MagicMock()
    user.scopes = scopes

    project_roles = {} if project_role is None else {42: project_role}
    fake_session = MagicMock()
    with patch(
        "memory.common.access_control.get_user_project_roles",
        return_value=project_roles,
    ):
        assert user_can_administer_project(fake_session, user, 42) is expected


# =============================================================================
# project_tree tests
# =============================================================================


@pytest.mark.asyncio
async def test_project_tree_access_control(
    db_session, user_session, admin_session, teams_and_projects
):
    """Test that project_tree respects access control."""

    mock_token = make_mock_access_token(user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        result = await get_fn(list_all)(as_tree=True)

    assert "tree" in result
    # Regular user should not see Project Three
    project_titles = []

    def collect_titles(nodes):
        for node in nodes:
            project_titles.append(node["title"])
            collect_titles(node.get("children", []))

    collect_titles(result["tree"])
    assert "Project Three" not in project_titles
    assert "Project One" in project_titles
    assert "Child Project" in project_titles


@pytest.mark.asyncio
async def test_project_tree_nesting(db_session, user_session, teams_and_projects):
    """Test that project_tree correctly nests children."""

    mock_token = make_mock_access_token(user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        result = await get_fn(list_all)(as_tree=True)

    assert "tree" in result
    # Find Project One and verify Child Project is nested under it
    project_one = next((p for p in result["tree"] if p["title"] == "Project One"), None)
    assert project_one is not None, "Project One should be in the tree"
    assert len(project_one["children"]) == 1
    assert project_one["children"][0]["title"] == "Child Project"


# =============================================================================
# Repo-level project tests (new functionality)
# =============================================================================


@pytest.fixture
def github_user(db_session):
    """Create a user specifically for GitHub tests to avoid conflicts."""
    unique_id = uuid.uuid4().hex[:8]
    user = HumanUser(
        name="GitHub Test User",
        email=f"github-test-{unique_id}@example.com",
        password_hash="bcrypt_hash_placeholder",
        scopes=["*"],
    )
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture
def github_user_session(db_session, github_user):
    """Create a session for the GitHub test user."""
    unique_id = uuid.uuid4().hex[:8]
    session = UserSession(
        token=f"github-test-session-{unique_id}",
        user_id=github_user.id,
        expires_at=datetime.now() + timedelta(days=1),
    )
    db_session.add(session)
    db_session.commit()
    return session


@pytest.fixture
def github_account(db_session, github_user):
    """Create a GitHub account for testing repo-level projects."""

    account = GithubAccount(
        user_id=github_user.id,
        name="Test GitHub Account",
        auth_type="pat",
        active=True,
    )
    account.access_token = "ghp_test_token_12345"  # Uses setter to encrypt
    db_session.add(account)
    db_session.commit()
    return account


@pytest.fixture
def github_repo(db_session, github_account):
    """Create a GithubRepo for testing."""

    repo = GithubRepo(
        account_id=github_account.id,
        github_id=12345,
        owner="testorg",
        name="testrepo",
        track_issues=True,
        track_prs=True,
        active=True,
    )
    db_session.add(repo)
    db_session.commit()
    return repo


@pytest.mark.asyncio
async def test_repo_project_create_with_existing_repo(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """Creating a repo-level project with an existing tracked repo."""

    mock_token = make_mock_access_token(github_user_session.token)
    team_alpha_id = teams_and_projects["team_alpha"].id

    mock_client = MagicMock()

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch("memory.api.MCP.servers.projects.get_github_client") as mock_get_client,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        mock_get_client.return_value = (mock_client, github_repo)

        result = await get_fn(upsert)(
            repo="testorg/testrepo",
            team_ids=[team_alpha_id],
            description="Repo-level project",
        )

    assert result.get("success") is True, f"Expected success, got: {result}"
    assert result["created"] is True
    assert result["project"]["title"] == "testrepo"  # Defaults to repo name
    assert result["project"]["repo_path"] == "testorg/testrepo"
    assert result["project"]["number"] is None  # No milestone


@pytest.mark.asyncio
async def test_repo_project_create_with_title_override(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """Creating a repo-level project with a custom title."""

    mock_token = make_mock_access_token(github_user_session.token)
    team_alpha_id = teams_and_projects["team_alpha"].id

    mock_client = MagicMock()

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch("memory.api.MCP.servers.projects.get_github_client") as mock_get_client,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        mock_get_client.return_value = (mock_client, github_repo)

        result = await get_fn(upsert)(
            title="Custom Product Name",
            repo="testorg/testrepo",
            team_ids=[team_alpha_id],
        )

    assert result.get("success") is True, f"Expected success, got: {result}"
    assert result["project"]["title"] == "Custom Product Name"


@pytest.mark.asyncio
async def test_repo_project_requires_create_repo_flag_for_untracked(
    db_session, github_user_session, teams_and_projects, github_account
):
    """Repo must exist or create_repo=True must be set."""

    mock_token = make_mock_access_token(github_user_session.token)
    team_alpha_id = teams_and_projects["team_alpha"].id

    mock_client = MagicMock()
    # Repo doesn't exist on GitHub either
    mock_client.fetch_repository_info.return_value = None

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch("memory.api.MCP.servers.projects.get_github_client") as mock_get_client,
        patch(
            "memory.common.project.client.get_github_client"
        ) as mock_get_client_helpers,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        mock_get_client.return_value = (mock_client, None)  # No tracked repo in DB
        mock_get_client_helpers.return_value = (mock_client, None)

        error = await refusal(get_fn(upsert)(
            repo="neworg/newrepo",
            team_ids=[team_alpha_id],
            create_repo=False,  # Don't create
        ))

    assert "not found" in error.lower()
    assert "create_repo=True" in error


@pytest.mark.asyncio
async def test_repo_project_with_create_repo_flag(
    db_session, github_user_session, teams_and_projects, github_account
):
    """Creating a repo-level project with create_repo=True creates the repo on GitHub."""

    mock_token = make_mock_access_token(github_user_session.token)
    team_alpha_id = teams_and_projects["team_alpha"].id

    mock_client = MagicMock()
    # Repo doesn't exist initially, then gets created via ensure_repository
    mock_client.fetch_repository_info.return_value = None
    mock_client.ensure_repository.return_value = (
        {"github_id": 99999, "owner": "neworg", "name": "newrepo"},
        True,  # was_created
    )

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch("memory.api.MCP.servers.projects.get_github_client") as mock_get_client,
        patch(
            "memory.common.project.client.get_github_client"
        ) as mock_get_client_helpers,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        mock_get_client.return_value = (mock_client, None)  # No tracked repo initially
        mock_get_client_helpers.return_value = (mock_client, None)

        result = await get_fn(upsert)(
            repo="neworg/newrepo",
            team_ids=[team_alpha_id],
            create_repo=True,
            private=True,
        )

    assert result.get("success") is True, f"Expected success, got: {result}"
    assert result["github_repo_created"] is True
    assert result["tracking_created"] is True

    # Verify the repo was actually created in the database
    created_repo = db_session.query(GithubRepo).filter_by(owner="neworg", name="newrepo").first()
    assert created_repo is not None
    assert created_repo.github_id == 99999


@pytest.mark.asyncio
async def test_repo_project_idempotent_update(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """Calling upsert on existing repo-level project updates it."""

    mock_token = make_mock_access_token(github_user_session.token)
    team_alpha_id = teams_and_projects["team_alpha"].id
    team_beta_id = teams_and_projects["team_beta"].id

    # Create an existing repo-level project
    existing_project = Project(
        id=-100,
        repo_id=github_repo.id,
        github_id=github_repo.github_id,
        number=None,  # Repo-level, no milestone
        title="testrepo",
        state="open",
    )
    db_session.add(existing_project)
    db_session.flush()  # Ensure project exists before adding team relationship
    db_session.execute(project_teams.insert().values(project_id=-100, team_id=team_alpha_id))
    db_session.commit()

    mock_client = MagicMock()
    mock_client.get_repo.return_value = {
        "archived": False,
        "id": 12345,
        "owner": {"login": "testorg"},
        "name": "testrepo",
    }

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch("memory.api.MCP.servers.projects.get_github_client") as mock_get_client,
        patch("memory.api.MCP.servers.projects.account_client", return_value=mock_client),
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        mock_get_client.return_value = (mock_client, github_repo)

        # Upsert should find existing and update teams
        # Note: description update is not allowed for GitHub-backed projects
        result = await get_fn(upsert)(
            repo="testorg/testrepo",
            team_ids=[team_alpha_id, team_beta_id],
        )

    assert result.get("success") is True, f"Expected success, got: {result}"
    assert result["created"] is False  # Found existing
    assert result["project"]["id"] == -100
    assert len(result["project"]["teams"]) == 2


# =============================================================================
# Milestone project with create_repo tests
# =============================================================================


@pytest.mark.asyncio
async def test_milestone_project_with_create_repo(
    db_session, github_user_session, teams_and_projects, github_account
):
    """Creating milestone project with create_repo=True creates repo first."""

    mock_token = make_mock_access_token(github_user_session.token)
    team_alpha_id = teams_and_projects["team_alpha"].id

    mock_client = MagicMock()
    # Repo doesn't exist initially, then gets created via ensure_repository
    mock_client.fetch_repository_info.return_value = None
    mock_client.ensure_repository.return_value = (
        {"github_id": 88888, "owner": "neworg", "name": "newrepo"},
        True,  # was_created
    )
    mock_client.ensure_milestone.return_value = (
        {
            "number": 1,
            "title": "v1.0",
            "description": None,
            "github_id": 111111,
            "state": "open",
            "due_on": None,
        },
        True,  # was_created
    )

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch("memory.api.MCP.servers.projects.get_github_client") as mock_get_client,
        patch(
            "memory.common.project.client.get_github_client"
        ) as mock_get_client_helpers,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        mock_get_client.return_value = (mock_client, None)  # No tracked repo
        mock_get_client_helpers.return_value = (mock_client, None)

        result = await get_fn(upsert)(
            repo="neworg/newrepo",
            milestone="v1.0",
            team_ids=[team_alpha_id],
            create_repo=True,
            create_milestone=True,
        )

    assert result.get("success") is True, f"Expected success, got: {result}"
    assert result["github_repo_created"] is True
    assert result["milestone_created"] is True
    assert result["project"]["title"] == "v1.0"

    # Verify repo was created in database
    created_repo = db_session.query(GithubRepo).filter_by(owner="neworg", name="newrepo").first()
    assert created_repo is not None
    assert created_repo.github_id == 88888


# =============================================================================
# ensure_github_repo helper tests
# =============================================================================


def test_ensure_github_repo_finds_existing(db_session, github_account, github_repo):
    """ensure_github_repo returns existing tracking entry."""

    mock_client = MagicMock()

    repo_obj, github_created, tracking_created = ensure_github_repo(
        db_session,
        mock_client,
        github_account.id,
        "testorg",
        "testrepo",
        github_account.user,
    )

    assert repo_obj is not None
    assert repo_obj.id == github_repo.id
    assert github_created is False
    assert tracking_created is False
    # Client should not have been called
    mock_client.fetch_repository_info.assert_not_called()


def test_ensure_github_repo_creates_tracking_for_existing_github_repo(
    db_session, github_account
):
    """ensure_github_repo creates tracking entry for repo that exists on GitHub."""

    mock_client = MagicMock()
    mock_client.fetch_repository_info.return_value = {
        "github_id": 77777,
        "name": "existingrepo",
        "owner": "testorg",
        "description": "Existing repo",
    }

    repo_obj, github_created, tracking_created = ensure_github_repo(
        db_session,
        mock_client,
        github_account.id,
        "testorg",
        "existingrepo",
        github_account.user,
    )

    assert repo_obj is not None
    assert repo_obj.owner == "testorg"
    assert repo_obj.name == "existingrepo"
    assert github_created is False  # Already existed on GitHub
    assert tracking_created is True  # New tracking entry


def test_ensure_github_repo_returns_none_when_not_found_and_no_create(
    db_session, github_account
):
    """ensure_github_repo returns None if repo doesn't exist and create_if_missing=False."""

    mock_client = MagicMock()
    mock_client.fetch_repository_info.return_value = None  # Not found

    repo_obj, github_created, tracking_created = ensure_github_repo(
        db_session,
        mock_client,
        github_account.id,
        "testorg",
        "nonexistent",
        github_account.user,
        create_if_missing=False,
    )

    assert repo_obj is None
    assert github_created is False
    assert tracking_created is False


def test_ensure_github_repo_creates_repo_when_missing(db_session, github_account):
    """ensure_github_repo creates repo on GitHub when create_if_missing=True."""

    mock_client = MagicMock()
    mock_client.fetch_repository_info.return_value = None  # Not found initially
    mock_client.ensure_repository.return_value = (
        {
            "github_id": 55555,
            "name": "newrepo",
            "owner": "testorg",
            "description": "New repo",
        },
        True,  # was_created
    )

    repo_obj, github_created, tracking_created = ensure_github_repo(
        db_session,
        mock_client,
        github_account.id,
        "testorg",
        "newrepo",
        github_account.user,
        description="New repo",
        create_if_missing=True,
        private=True,
    )

    assert repo_obj is not None
    assert repo_obj.owner == "testorg"
    assert repo_obj.name == "newrepo"
    assert github_created is True
    assert tracking_created is True
    mock_client.ensure_repository.assert_called_once_with(
        "testorg", "newrepo", description="New repo", private=True
    )


# =============================================================================
# GithubClient repository methods tests
# =============================================================================


def test_github_client_fetch_repository_info():
    """Test GithubClient.fetch_repository_info."""

    mock_response = {
        "repository": {
            "id": "R_123",
            "databaseId": 12345,
            "name": "testrepo",
            "owner": {"login": "testorg"},
            "description": "Test repo",
            "isPrivate": True,
            "isFork": False,
            "isArchived": False,
            "defaultBranchRef": {"name": "main"},
            "createdAt": "2024-01-01T00:00:00Z",
            "updatedAt": "2024-01-02T00:00:00Z",
        }
    }

    with patch.object(GithubClient, "_graphql", return_value=(mock_response, None)):
        credentials = GithubCredentials(auth_type="pat", access_token="fake")
        client = GithubClient(credentials)
        result = client.fetch_repository_info("testorg", "testrepo")

    assert result is not None
    assert result["github_id"] == 12345
    assert result["name"] == "testrepo"
    assert result["owner"] == "testorg"
    assert result["is_private"] is True


def test_github_client_fetch_repository_info_not_found():
    """Test GithubClient.fetch_repository_info when repo doesn't exist."""

    with patch.object(GithubClient, "_graphql", return_value=({"repository": None}, None)):
        credentials = GithubCredentials(auth_type="pat", access_token="fake")
        client = GithubClient(credentials)
        result = client.fetch_repository_info("testorg", "nonexistent")

    assert result is None


def test_github_client_create_repository():
    """Test GithubClient.create_repository."""

    mock_response = Mock()
    mock_response.ok = True
    mock_response.json.return_value = {
        "id": 12345,
        "node_id": "R_123",
        "name": "newrepo",
        "owner": {"login": "testorg"},
        "description": "New repo",
        "private": True,
        "default_branch": "main",
        "html_url": "https://github.com/testorg/newrepo",
    }

    credentials = GithubCredentials(auth_type="pat", access_token="fake")
    client = GithubClient(credentials)

    with patch.object(client.session, "post", return_value=mock_response):
        result = client.create_repository(
            name="newrepo",
            description="New repo",
            private=True,
            org="testorg",
        )

    assert result is not None
    assert result["github_id"] == 12345
    assert result["name"] == "newrepo"
    assert result["owner"] == "testorg"
    assert result["is_private"] is True


def test_github_client_ensure_repository_finds_existing():
    """Test GithubClient.ensure_repository when repo exists."""

    mock_repo_info = {
        "github_id": 12345,
        "name": "testrepo",
        "owner": "testorg",
    }

    credentials = GithubCredentials(auth_type="pat", access_token="fake")
    client = GithubClient(credentials)

    with patch.object(client, "fetch_repository_info", return_value=mock_repo_info):
        result, was_created = client.ensure_repository("testorg", "testrepo")

    assert result == mock_repo_info
    assert was_created is False


def test_github_client_ensure_repository_creates_when_missing():
    """Test GithubClient.ensure_repository creates repo when missing."""

    mock_created_repo = {
        "github_id": 99999,
        "name": "newrepo",
        "owner": "testorg",
    }

    credentials = GithubCredentials(auth_type="pat", access_token="fake")
    client = GithubClient(credentials)

    with (
        patch.object(client, "fetch_repository_info", return_value=None),
        patch.object(client, "create_repository", return_value=mock_created_repo),
    ):
        result, was_created = client.ensure_repository(
            "testorg", "newrepo", description="New", private=True
        )

    assert result == mock_created_repo
    assert was_created is True


def test_github_client_ensure_milestone_reuses_one_with_the_title():
    """A retried create after a failure that came after GitHub made the milestone
    attaches to it instead of making another."""
    milestone = {"number": 3, "title": "v1.0", "github_id": 77, "state": "open"}
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="fake"))

    with (
        patch.object(client, "fetch_milestones", return_value=[milestone]),
        patch.object(client, "create_milestone") as create,
    ):
        found, was_created = client.ensure_milestone("testorg", "testrepo", "v1.0")

    assert (found, was_created, create.called) == ({**milestone, "description": None, "due_on": None}, False, False)


# =============================================================================
# GitHub milestone due_on sync tests
# =============================================================================


@pytest.fixture
def github_milestone_project(db_session):
    """Create a GitHub-backed milestone project for testing due_on sync.

    This fixture creates its own isolated user, account, repo, and session to avoid
    test isolation issues with shared fixtures (ObjectDeletedError when running
    tests in sequence).
    """

    unique_id = uuid.uuid4().hex[:8]

    # Create isolated user for this fixture
    user = HumanUser(
        name="Milestone Test User",
        email=f"milestone-test-{unique_id}@example.com",
        password_hash="bcrypt_hash_placeholder",
        scopes=["*"],
    )
    db_session.add(user)
    db_session.flush()

    # Create isolated session for this fixture
    session = UserSession(
        token=f"milestone-test-session-{unique_id}",
        user_id=user.id,
        expires_at=datetime.now() + timedelta(days=1),
    )
    db_session.add(session)
    db_session.flush()

    # Create isolated GitHub account
    account = GithubAccount(
        user_id=user.id,
        name="Milestone Test GitHub Account",
        auth_type="pat",
        active=True,
    )
    account.access_token = "ghp_milestone_test_token"
    db_session.add(account)
    db_session.flush()

    # Create isolated GitHub repo
    repo = GithubRepo(
        account_id=account.id,
        github_id=99999,
        owner="testorg",
        name="testrepo",
        track_issues=True,
        track_prs=True,
        active=True,
    )
    db_session.add(repo)
    db_session.flush()

    # Create a team for the project
    team = Team(
        name="Milestone Team",
        slug=f"milestone-team-{unique_id}",
        description="Team for milestone project",
        is_active=True,
    )
    db_session.add(team)
    db_session.flush()

    # Create milestone project (uses positive ID to mimic GitHub milestone)
    project = Project(
        id=uuid.uuid4().int & ((1 << 62) - 1),  # Positive ID for GitHub-backed
        repo_id=repo.id,
        github_id=111,
        number=5,  # Milestone number on GitHub
        title="v1.0 Release",
        description="First major release",
        state="open",
    )
    db_session.add(project)
    db_session.flush()

    # Assign team to project
    db_session.execute(
        project_teams.insert().values(
            project_id=project.id,
            team_id=team.id,
        )
    )
    db_session.commit()

    # Attach session_id to the project so tests can use it for auth
    project._test_session_id = session.token  # pyright: ignore[reportAttributeAccessIssue]
    project._test_repo = repo  # pyright: ignore[reportAttributeAccessIssue]

    return project


def milestone_github_client() -> MagicMock:
    client = MagicMock()
    client.update_milestone.return_value = {"number": 5}
    client.get_repo.return_value = {"archived": False}
    fixed_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    client.fetch_milestone.return_value = {
        "github_id": 111, "number": 5, "title": "v1.0 Release", "description": None,
        "state": "open", "due_on": None, "github_created_at": fixed_time,
        "github_updated_at": fixed_time, "closed_at": None,
    }
    return client


def lead_of_milestone_project(db_session, project) -> str:
    """The project's session token, its user made lead of the project's team."""
    token = project._test_session_id
    user = db_session.get(UserSession, hash_token(token)).user
    lead = Person(identifier=f"lead-{uuid.uuid4().hex[:8]}", display_name="Lead")
    db_session.add(lead)
    db_session.flush()
    user.person = lead
    team_id = db_session.execute(
        project_teams.select().where(project_teams.c.project_id == project.id)
    ).one().team_id
    db_session.execute(team_members.insert().values(team_id=team_id, person_id=lead.id, role="lead"))
    db_session.commit()
    return token


@contextmanager
def milestone_upsert_as(db_session, token: str, scopes: list[str], client: MagicMock):
    with (
        patch(
            "memory.api.MCP.access.get_access_token",
            return_value=AccessToken(token=token, client_id="test-client", scopes=scopes),
        ),
        patch("memory.api.MCP.servers.projects.make_session", lambda: contextlib.nullcontext(db_session)),
        patch("memory.common.project.client.GithubClient", return_value=client),
    ):
        yield


@pytest.mark.asyncio
async def test_a_milestone_due_date_reaches_github_with_github_write(db_session, github_milestone_project):
    token = lead_of_milestone_project(db_session, github_milestone_project)
    client = milestone_github_client()

    with milestone_upsert_as(db_session, token, ["projects:write", "github:write"], client):
        await get_fn(upsert)(project_id=github_milestone_project.id, due_on="2026-06-15T12:00:00+00:00")

    assert client.update_milestone.called


@pytest.mark.asyncio
async def test_a_milestone_due_date_change_is_refused_without_github_write(db_session, github_milestone_project):
    token = lead_of_milestone_project(db_session, github_milestone_project)
    client = milestone_github_client()

    with milestone_upsert_as(db_session, token, ["projects:write"], client):
        error = await refusal(
            get_fn(upsert)(project_id=github_milestone_project.id, due_on="2026-06-15T12:00:00+00:00")
        )

    db_session.expire_all()
    assert ("github:write" in error, client.update_milestone.called) == (True, False)
    assert github_milestone_project.due_on is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"repo": "neworg/newrepo", "create_repo": True},
        {"repo": "neworg/newrepo", "milestone": "v2.0", "create_milestone": True},
    ],
)
async def test_creating_on_github_needs_github_write(
    db_session, github_user_session, teams_and_projects, github_account, kwargs
):
    token = AccessToken(token=github_user_session.token, client_id="test-client", scopes=["projects:write"])

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=token),
        patch("memory.api.MCP.servers.projects.get_github_client") as tool_client,
        patch("memory.common.project.client.get_github_client") as helper_client,
    ):
        error = await refusal(
            get_fn(upsert)(team_ids=[teams_and_projects["team_alpha"].id], **kwargs)
        )

    assert "github:write" in error
    assert (tool_client.called, helper_client.called) == (False, False)


@pytest.mark.asyncio
# GitHub keeps a milestone's date in Pacific time, where midnight UTC is the day before.
@pytest.mark.parametrize("due_date", ["2026-06-15T12:00:00+00:00", "2026-06-15T00:00:00+00:00"])
async def test_update_github_project_due_on_syncs_to_milestone(
    db_session, github_milestone_project, due_date
):
    """Updating due_on on a GitHub-backed milestone project sends GitHub noon UTC of
    that day, off the event loop."""

    mock_token = make_mock_access_token(github_milestone_project._test_session_id)

    github_threads = []
    mock_github_client = MagicMock()
    mock_github_client.update_milestone.side_effect = lambda **_: (
        github_threads.append(threading.get_ident()) or {"number": 5, "due_on": due_date}
    )
    mock_github_client.get_repo.return_value = {
        "archived": False,
        "id": 99999,
        "owner": {"login": "testorg"},
        "name": "testrepo",
    }
    fixed_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    mock_github_client.fetch_milestone.return_value = {
        "github_id": 111,
        "number": 5,
        "title": "v1.0 Release",
        "description": "First major release",
        "state": "open",
        "due_on": None,
        "github_created_at": fixed_time,
        "github_updated_at": fixed_time,
        "closed_at": None,
    }

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.common.project.client.GithubClient") as mock_client_class,
        patch(
            "memory.api.MCP.servers.projects.get_github_client",
            return_value=(mock_github_client, github_milestone_project._test_repo),
        ),
        patch(
            "memory.common.project.client.get_github_client",
            return_value=(mock_github_client, github_milestone_project._test_repo),
        ),
    ):
        mock_client_class.return_value = mock_github_client

        result = await get_fn(upsert)(
            project_id=github_milestone_project.id,
            due_on=due_date,
        )

    assert result.get("success") is True, f"Expected success, got: {result}"
    assert result["project"]["due_on"] == due_date

    # Verify update_milestone was called with correct args
    mock_github_client.update_milestone.assert_called_once_with(
        owner="testorg",
        repo="testrepo",
        milestone_number=5,
        due_on="2026-06-15T12:00:00Z",
    )
    assert threading.get_ident() not in github_threads


@pytest.mark.asyncio
async def test_update_github_project_calls_github_outside_the_transaction(
    db_session, github_milestone_project
):
    """Sync-on-mutate and the due-date push wait on GitHub; Postgres kills a
    connection idle in a transaction for a minute."""

    open_during = []

    def recording(result):
        return lambda *args, **kwargs: open_during.append(db_session.in_transaction()) or result

    fixed_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    client = MagicMock()
    client.get_repo.side_effect = recording({"archived": False})
    client.fetch_milestone.side_effect = recording({
        "github_id": 111, "number": 5, "title": "v1.0 Release", "description": None,
        "state": "open", "due_on": None, "github_created_at": fixed_time,
        "github_updated_at": fixed_time, "closed_at": None,
    })
    client.update_milestone.side_effect = recording({"number": 5})

    # GithubClient is built, not looked up: an App account fetches its token then.
    with (
        patch(
            "memory.api.MCP.access.get_access_token",
            return_value=make_mock_access_token(github_milestone_project._test_session_id),
        ),
        patch("memory.api.MCP.servers.projects.make_session", lambda: contextlib.nullcontext(db_session)),
        patch("memory.common.project.client.GithubClient", side_effect=recording(client)),
    ):
        result = await get_fn(upsert)(
            project_id=github_milestone_project.id, due_on="2026-06-15T12:00:00+00:00"
        )

    assert result.get("success") is True, result
    assert open_during == [False] * 5


@pytest.mark.asyncio
async def test_update_github_project_when_rate_limited_reports_it_and_keeps_the_repo(
    db_session, github_milestone_project
):
    mock_github_client = MagicMock()
    mock_github_client.get_repo.side_effect = GithubRateLimited(1800)
    mock_github_client.fetch_milestone.side_effect = GithubRateLimited(1800)
    lookup = (mock_github_client, github_milestone_project._test_repo)

    with (
        patch(
            "memory.api.MCP.access.get_access_token",
            return_value=make_mock_access_token(github_milestone_project._test_session_id),
        ),
        patch("memory.api.MCP.servers.projects.account_client", return_value=mock_github_client),
        patch("memory.common.project.client.get_github_client", return_value=lookup),
    ):
        error = await refusal(get_fn(upsert)(
            project_id=github_milestone_project.id, due_on="2026-06-15T12:00:00+00:00"
        ))

    assert "rate limit" in error
    db_session.expire_all()
    assert github_milestone_project.due_on is None
    assert github_milestone_project._test_repo.active is True


@pytest.mark.asyncio
async def test_update_github_project_clear_due_on_syncs_to_milestone(
    db_session, github_milestone_project
):
    """Clearing due_on on a GitHub-backed milestone project syncs null to GitHub."""

    # Set initial due date on the project
    initial_due = datetime(2026, 3, 1, tzinfo=timezone.utc)
    github_milestone_project.due_on = initial_due
    db_session.commit()

    mock_token = make_mock_access_token(github_milestone_project._test_session_id)

    mock_github_client = MagicMock()
    mock_github_client.update_milestone.return_value = {"number": 5, "due_on": None}
    mock_github_client.get_repo.return_value = {
        "archived": False,
        "id": 99999,
        "owner": {"login": "testorg"},
        "name": "testrepo",
    }
    fixed_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    mock_github_client.fetch_milestone.return_value = {
        "github_id": 111,
        "number": 5,
        "title": "v1.0 Release",
        "description": "First major release",
        "state": "open",
        "due_on": initial_due,
        "github_created_at": fixed_time,
        "github_updated_at": fixed_time,
        "closed_at": None,
    }

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.common.project.client.GithubClient") as mock_client_class,
        patch(
            "memory.api.MCP.servers.projects.get_github_client",
            return_value=(mock_github_client, github_milestone_project._test_repo),
        ),
        patch(
            "memory.common.project.client.get_github_client",
            return_value=(mock_github_client, github_milestone_project._test_repo),
        ),
    ):
        mock_client_class.return_value = mock_github_client

        result = await get_fn(upsert)(
            project_id=github_milestone_project.id,
            clear_due_on=True,
        )

    assert result.get("success") is True, f"Expected success, got: {result}"
    assert result["project"]["due_on"] is None

    # Verify update_milestone was called with None to clear due_on
    mock_github_client.update_milestone.assert_called_once_with(
        owner="testorg",
        repo="testrepo",
        milestone_number=5,
        due_on=None,
    )


@pytest.mark.asyncio
async def test_update_github_project_due_on_fails_gracefully(
    db_session, github_milestone_project
):
    """When GitHub API fails to update milestone, the operation returns an error."""

    mock_token = make_mock_access_token(github_milestone_project._test_session_id)
    due_date = "2026-06-15T12:00:00+00:00"

    mock_github_client = MagicMock()
    mock_github_client.update_milestone.return_value = None  # Simulate failure
    mock_github_client.get_repo.return_value = {
        "archived": False,
        "id": 99999,
        "owner": {"login": "testorg"},
        "name": "testrepo",
    }
    fixed_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    mock_github_client.fetch_milestone.return_value = {
        "github_id": 111,
        "number": 5,
        "title": "v1.0 Release",
        "description": "First major release",
        "state": "open",
        "due_on": None,
        "github_created_at": fixed_time,
        "github_updated_at": fixed_time,
        "closed_at": None,
    }

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.common.project.client.GithubClient") as mock_client_class,
        patch(
            "memory.api.MCP.servers.projects.get_github_client",
            return_value=(mock_github_client, github_milestone_project._test_repo),
        ),
        patch(
            "memory.common.project.client.get_github_client",
            return_value=(mock_github_client, github_milestone_project._test_repo),
        ),
    ):
        mock_client_class.return_value = mock_github_client

        error = await refusal(get_fn(upsert)(
            project_id=github_milestone_project.id,
            due_on=due_date,
        ))

    assert "Failed to update GitHub milestone" in error


def due_date_refusing_client(title: str) -> MagicMock:
    """A GitHub client that knows milestone 7 as ``title`` and refuses every due-date change."""
    fixed_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    milestone = {
        "github_id": 555, "number": 7, "title": title, "description": None, "state": "open",
        "due_on": None, "github_created_at": fixed_time, "github_updated_at": fixed_time, "closed_at": None,
    }
    client = MagicMock()
    client.get_repo.return_value = {"archived": False, "id": 12345, "owner": {"login": "testorg"}, "name": "testrepo"}
    client.ensure_milestone.return_value = (milestone, False)
    client.fetch_milestone.return_value = milestone
    client.update_milestone.return_value = None
    return client


@pytest.mark.asyncio
async def test_a_refused_due_date_after_a_promote_saves_nothing(
    db_session, github_user_session, teams_and_projects, github_repo
):
    project = Project(repo_id=github_repo.id, title="repo-level", state="open")
    project.teams.append(teams_and_projects["team_alpha"])
    db_session.add(project)
    db_session.commit()
    client = due_date_refusing_client("v2.0")

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=make_mock_access_token(github_user_session.token)),
        patch("memory.api.MCP.servers.projects.make_session", lambda: contextlib.nullcontext(db_session)),
        patch("memory.api.MCP.servers.projects.get_github_client", return_value=(client, github_repo)),
        patch("memory.common.project.client.GithubClient", return_value=client),
    ):
        error = await refusal(get_fn(upsert)(
            project_id=project.id, milestone="v2.0", create_milestone=True, due_on="2026-06-15T12:00:00+00:00"
        ))
    db_session.rollback()

    stored = db_session.get(Project, project.id)
    assert "Failed to update GitHub milestone" in error
    assert stored is not None
    assert (stored.number, stored.github_id, stored.title, stored.due_on) == (None, None, "repo-level", None)


@pytest.mark.asyncio
async def test_a_refused_due_date_saves_neither_the_refresh_nor_other_edits(db_session, github_milestone_project):
    client = due_date_refusing_client("Renamed on GitHub")

    with (
        patch(
            "memory.api.MCP.access.get_access_token",
            return_value=make_mock_access_token(github_milestone_project._test_session_id),
        ),
        patch("memory.api.MCP.servers.projects.make_session", lambda: contextlib.nullcontext(db_session)),
        patch("memory.common.project.client.GithubClient", return_value=client),
    ):
        await refusal(get_fn(upsert)(
            project_id=github_milestone_project.id, due_on="2026-06-15T12:00:00+00:00", doc_url="https://example.com/doc"
        ))
    db_session.rollback()

    stored = db_session.get(Project, github_milestone_project.id)
    assert stored is not None
    assert (stored.title, stored.due_on, stored.doc_url) == ("v1.0 Release", None, None)


@pytest.mark.asyncio
async def test_update_github_project_owner_does_not_call_github(
    db_session, github_milestone_project, teams_and_projects
):
    """Updating owner on a GitHub-backed project does NOT call GitHub API."""

    mock_token = make_mock_access_token(github_milestone_project._test_session_id)
    person = teams_and_projects["person1"]

    mock_github_client = MagicMock()
    mock_github_client.get_repo.return_value = {
        "archived": False,
        "id": 99999,
        "owner": {"login": "testorg"},
        "name": "testrepo",
    }
    fixed_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    mock_github_client.fetch_milestone.return_value = {
        "github_id": 111,
        "number": 5,
        "title": "v1.0 Release",
        "description": "First major release",
        "state": "open",
        "due_on": None,
        "github_created_at": fixed_time,
        "github_updated_at": fixed_time,
        "closed_at": None,
    }

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.common.project.client.GithubClient") as mock_client_class,
        patch(
            "memory.api.MCP.servers.projects.get_github_client",
            return_value=(mock_github_client, github_milestone_project._test_repo),
        ),
        patch(
            "memory.common.project.client.get_github_client",
            return_value=(mock_github_client, github_milestone_project._test_repo),
        ),
    ):
        mock_client_class.return_value = mock_github_client

        result = await get_fn(upsert)(
            project_id=github_milestone_project.id,
            owner_id=person.id,
        )

    assert result.get("success") is True, f"Expected success, got: {result}"
    # Verify update_milestone was NOT called (owner is local-only)
    mock_github_client.update_milestone.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sent",
    [
        "2026-06-15T08:00:00+00:00",
        # The edit form sends the day it shows as midnight UTC.
        "2026-06-15T00:00:00Z",
        "2026-06-15T12:00:00+00:00",
    ],
)
async def test_update_github_project_same_due_on_does_not_call_github(
    db_session, github_milestone_project, sent
):
    """Setting due_on to the day it already is does NOT call GitHub or move the stored time."""

    # GitHub's midnight Pacific
    initial_due = datetime(2026, 6, 15, 8, 0, 0, tzinfo=timezone.utc)
    github_milestone_project.due_on = initial_due
    db_session.commit()

    mock_token = make_mock_access_token(github_milestone_project._test_session_id)

    mock_github_client = MagicMock()
    mock_github_client.get_repo.return_value = {
        "archived": False,
        "id": 99999,
        "owner": {"login": "testorg"},
        "name": "testrepo",
    }
    fixed_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    mock_github_client.fetch_milestone.return_value = {
        "github_id": 111,
        "number": 5,
        "title": "v1.0 Release",
        "description": "First major release",
        "state": "open",
        "due_on": initial_due,
        "github_created_at": fixed_time,
        "github_updated_at": fixed_time,
        "closed_at": None,
    }

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.common.project.client.GithubClient") as mock_client_class,
        patch(
            "memory.api.MCP.servers.projects.get_github_client",
            return_value=(mock_github_client, github_milestone_project._test_repo),
        ),
        patch(
            "memory.common.project.client.get_github_client",
            return_value=(mock_github_client, github_milestone_project._test_repo),
        ),
    ):
        mock_client_class.return_value = mock_github_client

        result = await get_fn(upsert)(
            project_id=github_milestone_project.id,
            due_on=sent,
        )

    assert result.get("success") is True, f"Expected success, got: {result}"
    assert result["project"]["due_on"] == "2026-06-15T08:00:00+00:00"
    mock_github_client.update_milestone.assert_not_called()


# =============================================================================
# Conflict checks for clear_repo / clear_milestone (Task 1)
# =============================================================================


@pytest.mark.asyncio
async def test_update_rejects_clear_repo_and_repo_together(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """clear_repo=True and repo=... together must error."""

    project = Project(
        repo_id=github_repo.id,
        github_id=999,
        number=1,
        title="ms",
        state="open",
    )
    db_session.add(project)
    db_session.commit()

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        error = await refusal(get_fn(upsert)(
            project_id=project.id,
            clear_repo=True,
            repo="testorg/testrepo",
        ))

    assert "clear_repo" in error.lower()


@pytest.mark.asyncio
async def test_update_rejects_clear_milestone_and_milestone_together(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """clear_milestone=True and milestone=... together must error."""

    project = Project(
        repo_id=github_repo.id,
        github_id=999,
        number=1,
        title="ms",
        state="open",
    )
    db_session.add(project)
    db_session.commit()

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        error = await refusal(get_fn(upsert)(
            project_id=project.id,
            clear_milestone=True,
            milestone="v2.0",
        ))

    assert "clear_milestone" in error.lower()


@pytest.mark.asyncio
async def test_detach_standalone_project_is_noop(
    db_session, user_session, teams_and_projects
):
    """clear_repo=True on a standalone project succeeds without changes."""

    project = teams_and_projects["project_two"]
    assert project.repo_id is None
    mock_token = make_mock_access_token(user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        result = await get_fn(upsert)(
            project_id=project.id,
            clear_repo=True,
        )

    assert result.get("success") is True


@pytest.mark.asyncio
async def test_detach_github_project_no_items_succeeds(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """Detaching a GitHub-backed project with no linked items clears the link."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=github_repo.id,
        github_id=999,
        number=1,
        title="ms",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()
    project_id = project.id

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        result = await get_fn(upsert)(
            project_id=project_id,
            clear_repo=True,
        )

    assert result.get("success") is True
    db_session.refresh(project)
    assert project.repo_id is None
    assert project.github_id is None
    assert project.number is None


@pytest.mark.asyncio
async def test_detach_with_linked_items_refused_without_force(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """Detach is refused when GithubItems point at the project."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=github_repo.id,
        github_id=999,
        number=1,
        title="ms",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()

    item = GithubItem(
        modality="github",
        sha256=b"x" * 32,
        kind="issue",
        repo_path=github_repo.repo_path,
        repo_id=github_repo.id,
        number=42,
        title="hello",
        state="open",
        author="alice",
        labels=[],
        assignees=[],
        project_id=project.id,
        size=10,
        mime_type="text/markdown",
        content="hello",
    )
    db_session.add(item)
    db_session.commit()

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        error = await refusal(get_fn(upsert)(
            project_id=project.id,
            clear_repo=True,
        ))

    assert "linked items" in error.lower() or "linked" in error.lower()
    assert "force" in error.lower()


@pytest.mark.asyncio
async def test_detach_with_linked_items_succeeds_with_force(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """Detach with force=True succeeds even with linked items."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=github_repo.id,
        github_id=999,
        number=1,
        title="ms",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()

    item = GithubItem(
        modality="github",
        sha256=b"y" * 32,
        kind="issue",
        repo_path=github_repo.repo_path,
        repo_id=github_repo.id,
        number=43,
        title="hi",
        state="open",
        author="bob",
        labels=[],
        assignees=[],
        project_id=project.id,
        size=10,
        mime_type="text/markdown",
        content="hi",
    )
    db_session.add(item)
    db_session.commit()

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        result = await get_fn(upsert)(
            project_id=project.id,
            clear_repo=True,
            force=True,
        )

    assert result.get("success") is True
    db_session.refresh(project)
    assert project.repo_id is None


@pytest.mark.asyncio
async def test_clear_milestone_demotes_to_repo_level(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """clear_milestone clears github_id/number but keeps repo_id."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=github_repo.id,
        github_id=999,
        number=1,
        title="ms",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        result = await get_fn(upsert)(
            project_id=project.id,
            clear_milestone=True,
        )

    assert result.get("success") is True
    db_session.refresh(project)
    assert project.repo_id == github_repo.id
    assert project.github_id is None
    assert project.number is None


@pytest.mark.asyncio
async def test_clear_milestone_on_repo_level_is_noop(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """clear_milestone on a repo-level project (no milestone) is a no-op."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=github_repo.id,
        github_id=None,
        number=None,
        title="repo-level",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        result = await get_fn(upsert)(
            project_id=project.id,
            clear_milestone=True,
        )

    assert result.get("success") is True
    db_session.refresh(project)
    assert project.repo_id == github_repo.id


@pytest.mark.asyncio
async def test_clear_milestone_with_linked_items_refused_without_force(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """clear_milestone is refused when GithubItems are linked."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=github_repo.id,
        github_id=999,
        number=1,
        title="ms",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()

    item = GithubItem(
        modality="github",
        sha256=b"z" * 32,
        kind="issue",
        repo_path=github_repo.repo_path,
        repo_id=github_repo.id,
        number=44,
        title="t",
        state="open",
        author="c",
        labels=[],
        assignees=[],
        project_id=project.id,
        size=1,
        mime_type="text/markdown",
        content="t",
    )
    db_session.add(item)
    db_session.commit()

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        error = await refusal(get_fn(upsert)(
            project_id=project.id,
            clear_milestone=True,
        ))

    assert "force" in error.lower()


def test_refresh_from_github_repo_archived_deactivates_repo(
    db_session, github_repo
):
    """When GitHub reports archived=True, refresh marks repo inactive (in
    memory — caller decides whether to commit) and raises RepoArchivedError."""

    project = Project(
        repo_id=github_repo.id,
        github_id=None,
        number=None,
        title="repo-level",
        state="open",
    )
    db_session.add(project)
    db_session.commit()

    mock_client = MagicMock()
    mock_client.get_repo.return_value = {
        "archived": True,
        "id": 12345,
        "owner": {"login": "testorg"},
        "name": "testrepo",
    }

    with pytest.raises(RepoArchivedError) as exc_info:
        refresh_from_github(db_session, mock_client, project)

    assert "archived" in str(exc_info.value).lower()
    # Mutate-only contract: deactivation is in memory until caller commits.
    assert github_repo.active is False


def test_refresh_from_github_repo_not_found_keeps_the_repo_and_says_it_may_be_hidden(
    db_session, github_repo
):
    """GitHub answers 404 for a private repo the App or token lost access to, as for a deleted one."""

    project = Project(
        repo_id=github_repo.id,
        github_id=None,
        number=None,
        title="repo-level",
        state="open",
    )
    db_session.add(project)
    db_session.commit()

    mock_client = MagicMock()
    mock_client.get_repo.return_value = None

    with pytest.raises(RepoMissingError) as exc_info:
        refresh_from_github(db_session, mock_client, project)

    assert str(exc_info.value).startswith(
        f"GitHub returns not-found for {github_repo.owner}/{github_repo.name}: "
        "memory's GitHub access can't see it, or it was renamed or deleted."
    )
    assert github_repo.active is True


def test_refresh_from_github_milestone_pulls_fresh_state(
    db_session, github_repo
):
    """When milestone state on GitHub differs, refresh applies it."""

    project = Project(
        repo_id=github_repo.id,
        github_id=999,
        number=1,
        title="OLD",
        state="open",
        description="old desc",
    )
    db_session.add(project)
    db_session.commit()

    mock_client = MagicMock()
    mock_client.get_repo.return_value = {
        "archived": False,
        "id": 12345,
        "owner": {"login": "testorg"},
        "name": "testrepo",
    }
    fixed_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    mock_client.fetch_milestone.return_value = {
        "github_id": 999,
        "number": 1,
        "title": "NEW",
        "description": "new desc",
        "state": "closed",
        "due_on": None,
        "github_created_at": fixed_time,
        "github_updated_at": fixed_time,
        "closed_at": fixed_time,
    }

    # Returns None on success
    result = refresh_from_github(db_session, mock_client, project)

    assert result is None
    # Mutate-only contract: overlay is in memory until caller commits.
    assert project.title == "NEW"
    assert project.state == "closed"
    assert project.description == "new desc"


def test_refresh_from_github_missing_milestone_returns_error(
    db_session, github_repo
):
    """When the milestone is gone (returns None), refresh raises but does not deactivate the repo."""

    project = Project(
        repo_id=github_repo.id,
        github_id=999,
        number=42,
        title="ms",
        state="open",
    )
    db_session.add(project)
    db_session.commit()

    mock_client = MagicMock()
    mock_client.get_repo.return_value = {
        "archived": False,
        "id": 12345,
        "owner": {"login": "testorg"},
        "name": "testrepo",
    }
    mock_client.fetch_milestone.return_value = None

    with pytest.raises(MilestoneMissingError) as exc_info:
        refresh_from_github(db_session, mock_client, project)

    assert "milestone" in str(exc_info.value).lower()
    # repo not deactivated for a missing milestone (mutate-only contract:
    # repo.active is unchanged in memory)
    assert github_repo.active is True


@pytest.mark.asyncio
async def test_update_github_project_refreshes_state_first(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """Updating a GitHub-backed project pulls fresh state from GitHub first."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=github_repo.id,
        github_id=999,
        number=1,
        title="STALE",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()

    mock_client = MagicMock()
    mock_client.get_repo.return_value = {
        "archived": False,
        "id": 12345,
        "owner": {"login": "testorg"},
        "name": "testrepo",
    }
    fixed_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    mock_client.fetch_milestone.return_value = {
        "github_id": 999,
        "number": 1,
        "title": "FRESH",
        "description": None,
        "state": "open",
        "due_on": None,
        "github_created_at": fixed_time,
        "github_updated_at": fixed_time,
        "closed_at": None,
    }

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch(
            "memory.api.MCP.servers.projects.get_github_client",
            return_value=(mock_client, github_repo),
        ),
        patch(
            "memory.api.MCP.servers.projects.account_client",
            return_value=mock_client,
        ),
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        # Just touching the project (e.g., clear_parent) triggers sync-on-mutate
        result = await get_fn(upsert)(
            project_id=project.id,
            clear_parent=True,
        )

    assert result.get("success") is True
    db_session.refresh(project)
    assert project.title == "FRESH"


ARCHIVED = {"archived": True, "id": 12345, "owner": {"login": "testorg"}, "name": "testrepo"}


@pytest.mark.asyncio
@pytest.mark.parametrize("repo_data, said, active", [(ARCHIVED, "archived", False), (None, "not-found", True)])
async def test_update_against_an_unusable_repo_errors_and_deactivates_only_an_archived_one(
    db_session, github_user_session, teams_and_projects, github_repo, repo_data, said, active
):
    """GitHub answers 404 for a private repo the App or token lost access to, as for a deleted one."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=github_repo.id,
        github_id=None,
        number=None,
        title="repo",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()

    mock_client = MagicMock()
    mock_client.get_repo.return_value = repo_data

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch(
            "memory.api.MCP.servers.projects.get_github_client",
            return_value=(mock_client, github_repo),
        ),
        patch(
            "memory.api.MCP.servers.projects.account_client",
            return_value=mock_client,
        ),
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        error = await refusal(get_fn(upsert)(
            project_id=project.id,
            clear_parent=True,
        ))

    assert said in error
    db_session.refresh(github_repo)
    assert github_repo.active is active


@pytest.mark.asyncio
async def test_detach_skips_sync_on_mutate(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """clear_repo=True must work even if GitHub side is broken — does not call refresh."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=github_repo.id,
        github_id=999,
        number=1,
        title="ms",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()

    mock_client = MagicMock()
    # Even if GitHub says repo is gone, detach should succeed
    mock_client.get_repo.return_value = None

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch(
            "memory.api.MCP.servers.projects.get_github_client",
            return_value=(mock_client, github_repo),
        ),
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        result = await get_fn(upsert)(
            project_id=project.id,
            clear_repo=True,
        )

    assert result.get("success") is True
    # get_repo should NOT have been called for detach
    mock_client.get_repo.assert_not_called()


@pytest.mark.asyncio
async def test_attach_standalone_project_to_existing_repo(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """Attach a standalone project to an existing tracked GithubRepo."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=None,
        github_id=None,
        number=None,
        title="Standalone",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()

    mock_client = MagicMock()
    mock_client.get_repo.return_value = {
        "archived": False,
        "id": 12345,
        "owner": {"login": "testorg"},
        "name": "testrepo",
    }

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch("memory.api.MCP.servers.projects.get_github_client") as mock_get_client,
        patch(
            "memory.common.project.client.get_github_client"
        ) as mock_get_client_helpers,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        mock_get_client.return_value = (mock_client, github_repo)
        mock_get_client_helpers.return_value = (mock_client, github_repo)

        result = await get_fn(upsert)(
            project_id=project.id,
            repo="testorg/testrepo",
        )

    assert result.get("success") is True
    db_session.refresh(project)
    assert project.repo_id == github_repo.id


@pytest.mark.asyncio
async def test_attach_with_invalid_due_on_does_not_persist_attach(
    db_session, github_user_session, github_repo
):
    """Regression for the validation-after-attach bug.

    `update_project` used to run attach/promote/refresh BEFORE validating
    `due_on`/`owner_id`/`parent_id`/`team_ids`/`title-on-github-backed`.
    When validation rejected after the attach, the function returned an
    error dict — but `make_session`'s clean-exit commit then persisted
    the in-memory mutation from `handle_attach`. The fix moves all cheap
    validations BEFORE any DB-mutating call.

    To make this test reproduce the original bug (without the fix), it
    deliberately uses a `make_session` mock whose `__exit__` actually
    commits the wrapped session, mirroring production semantics. Other
    tests in this file patch `make_session` with a non-committing mock,
    which is why they did not catch this regression.
    """


    project = Project(
        repo_id=None,
        github_id=None,
        number=None,
        title="Standalone",
        state="open",
    )
    db_session.add(project)
    db_session.commit()
    project_id = project.id

    @contextmanager
    def committing_session():
        """Mimic real `make_session` semantics: commit on clean exit."""
        try:
            yield db_session
            db_session.commit()
        except Exception:
            db_session.rollback()
            raise

    mock_token = make_mock_access_token(github_user_session.token)

    mock_client = MagicMock()
    mock_client.get_repo.return_value = {
        "archived": False,
        "id": 12345,
        "owner": {"login": "testorg"},
        "name": "testrepo",
    }

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch(
            "memory.api.MCP.servers.projects.make_session",
            side_effect=lambda: committing_session(),
        ),
        patch(
            "memory.api.MCP.servers.projects.get_github_client",
            return_value=(mock_client, github_repo),
        ),
        patch(
            "memory.common.project.client.get_github_client",
            return_value=(mock_client, github_repo),
        ),
    ):
        error = await refusal(get_fn(upsert)(
            project_id=project_id,
            repo="testorg/testrepo",
            due_on="not-a-real-date",
        ))

    assert "due_on" in error.lower() or "iso" in error.lower()

    # Key assertion: the project must NOT have been attached to the repo
    # despite the error. Validation must run before any mutation.
    db_session.expire_all()
    refreshed = db_session.get(Project, project_id)
    assert refreshed is not None
    assert refreshed.repo_id is None, (
        "Validation must run before attach; otherwise an invalid arg "
        "silently commits the partial attach."
    )


@pytest.mark.asyncio
async def test_attach_rejects_repo_when_already_attached_to_different_repo(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """Cannot attach to a different repo without first detaching."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=github_repo.id,
        github_id=None,
        number=None,
        title="repo-level",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()

    mock_client = MagicMock()
    mock_client.get_repo.return_value = {
        "archived": False,
        "id": 12345,
        "owner": {"login": "testorg"},
        "name": "testrepo",
    }

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch(
            "memory.api.MCP.servers.projects.get_github_client",
            return_value=(mock_client, github_repo),
        ),
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        error = await refusal(get_fn(upsert)(
            project_id=project.id,
            repo="otherorg/otherrepo",
        ))

    assert "already attached" in error.lower()
    assert "clear_repo" in error.lower()


@pytest.mark.asyncio
async def test_attach_with_same_repo_is_noop_for_link(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """Passing repo equal to current attachment is a no-op for the link."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=github_repo.id,
        github_id=None,
        number=None,
        title="repo-level",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()
    original_repo_id = project.repo_id

    mock_client = MagicMock()
    mock_client.get_repo.return_value = {
        "archived": False,
        "id": 12345,
        "owner": {"login": "testorg"},
        "name": "testrepo",
    }

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch(
            "memory.api.MCP.servers.projects.get_github_client",
            return_value=(mock_client, github_repo),
        ),
        patch(
            "memory.api.MCP.servers.projects.account_client",
            return_value=mock_client,
        ),
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        result = await get_fn(upsert)(
            project_id=project.id,
            repo="testorg/testrepo",
        )

    assert result.get("success") is True
    db_session.refresh(project)
    assert project.repo_id == original_repo_id


@pytest.mark.asyncio
async def test_attach_creates_repo_if_missing_with_create_repo_true(
    db_session, github_user_session, teams_and_projects, github_account
):
    """Attach to a repo that doesn't have a tracking entry, with create_repo=True, creates it."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=None,
        title="Standalone",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()

    mock_client = MagicMock()
    mock_client.get_repo.return_value = None
    mock_client.fetch_repository_info.return_value = None
    mock_client.ensure_repository.return_value = (
        {"github_id": 99, "owner": "neworg", "name": "newrepo"},
        True,
    )

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch("memory.api.MCP.servers.projects.get_github_client") as mock_get_client,
        patch(
            "memory.common.project.client.get_github_client"
        ) as mock_get_client_helpers,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        mock_get_client.return_value = (mock_client, None)
        mock_get_client_helpers.return_value = (mock_client, None)

        result = await get_fn(upsert)(
            project_id=project.id,
            repo="neworg/newrepo",
            create_repo=True,
        )

    assert result.get("success") is True
    db_session.refresh(project)
    assert project.repo_id is not None
    new_repo = db_session.query(GithubRepo).filter_by(owner="neworg", name="newrepo").first()
    assert new_repo is not None


@pytest.mark.asyncio
async def test_attach_refuses_when_repo_missing_and_create_repo_false(
    db_session, github_user_session, teams_and_projects, github_account
):
    """Attach refuses if the repo doesn't exist and create_repo isn't set."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=None,
        title="Standalone",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()

    mock_client = MagicMock()
    mock_client.fetch_repository_info.return_value = None

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch("memory.api.MCP.servers.projects.get_github_client") as mock_get_client,
        patch(
            "memory.common.project.client.get_github_client"
        ) as mock_get_client_helpers,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        mock_get_client.return_value = (mock_client, None)
        mock_get_client_helpers.return_value = (mock_client, None)

        error = await refusal(get_fn(upsert)(
            project_id=project.id,
            repo="neworg/newrepo",
            create_repo=False,
        ))

    assert "not found" in error.lower() or "does not exist" in error.lower()


@pytest.mark.asyncio
async def test_promote_repo_level_to_milestone(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """milestone=X on a repo-level project promotes it to milestone-level."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=github_repo.id,
        github_id=None,
        number=None,
        title="repo-level",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()

    mock_client = MagicMock()
    mock_client.get_repo.return_value = {
        "archived": False,
        "id": 12345,
        "owner": {"login": "testorg"},
        "name": "testrepo",
    }
    mock_client.ensure_milestone.return_value = (
        {
            "github_id": 555,
            "number": 7,
            "title": "v2.0",
            "description": None,
            "state": "open",
            "due_on": None,
        },
        False,
    )
    fixed_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    mock_client.fetch_milestone.return_value = {
        "github_id": 555,
        "number": 7,
        "title": "v2.0",
        "description": None,
        "state": "open",
        "due_on": None,
        "github_created_at": fixed_time,
        "github_updated_at": fixed_time,
        "closed_at": None,
    }

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch(
            "memory.api.MCP.servers.projects.get_github_client",
            return_value=(mock_client, github_repo),
        ),
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        result = await get_fn(upsert)(
            project_id=project.id,
            milestone="v2.0",
            create_milestone=True,
        )

    assert result.get("success") is True, f"Expected success, got: {result}"
    db_session.refresh(project)
    assert project.number == 7
    assert project.title == "v2.0"


@pytest.mark.asyncio
async def test_attach_with_milestone_in_one_step(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """repo=X, milestone=Y on a standalone project attaches + promotes."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=None,
        title="Standalone",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()

    mock_client = MagicMock()
    mock_client.get_repo.return_value = {
        "archived": False,
        "id": 12345,
        "owner": {"login": "testorg"},
        "name": "testrepo",
    }
    mock_client.ensure_milestone.return_value = (
        {
            "github_id": 555,
            "number": 7,
            "title": "v2.0",
            "description": None,
            "state": "open",
            "due_on": None,
        },
        False,
    )
    fixed_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    mock_client.fetch_milestone.return_value = {
        "github_id": 555,
        "number": 7,
        "title": "v2.0",
        "description": None,
        "state": "open",
        "due_on": None,
        "github_created_at": fixed_time,
        "github_updated_at": fixed_time,
        "closed_at": None,
    }

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch(
            "memory.api.MCP.servers.projects.get_github_client",
            return_value=(mock_client, github_repo),
        ),
        patch(
            "memory.common.project.client.get_github_client",
            return_value=(mock_client, github_repo),
        ),
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        result = await get_fn(upsert)(
            project_id=project.id,
            repo="testorg/testrepo",
            milestone="v2.0",
            create_milestone=True,
        )

    assert result.get("success") is True, f"Expected success, got: {result}"
    db_session.refresh(project)
    assert project.repo_id == github_repo.id
    assert project.number == 7


@pytest.mark.asyncio
async def test_milestone_without_repo_on_standalone_errors(
    db_session, github_user_session, teams_and_projects
):
    """milestone=X on a standalone project (no repo specified) errors."""

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=None,
        title="Standalone",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        error = await refusal(get_fn(upsert)(
            project_id=project.id,
            milestone="v2.0",
        ))

    assert "repo" in error.lower()


@pytest.mark.asyncio
async def test_attach_failed_refresh_leaves_project_standalone(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """If `refresh_from_github` reports the repo as archived right after a
    successful attach, the project must remain standalone. Regression
    against the bug where `refresh_from_github` committed internally,
    making the in-memory rollback in `_handle_attach` a no-op against
    persisted state.
    """

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=None,
        github_id=None,
        number=None,
        title="Standalone",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()
    project_id = project.id

    mock_client = MagicMock()
    # First (and only) `get_repo` call comes from refresh_from_github after
    # the link is assigned. Simulate the repo getting archived in the gap.
    mock_client.get_repo.return_value = {
        "archived": True,
        "id": github_repo.github_id,
        "owner": {"login": github_repo.owner},
        "name": github_repo.name,
    }

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch(
            "memory.api.MCP.servers.projects.get_github_client",
            return_value=(mock_client, github_repo),
        ),
        patch(
            "memory.common.project.client.get_github_client",
            return_value=(mock_client, github_repo),
        ),
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        error = await refusal(get_fn(upsert)(
            project_id=project_id,
            repo=f"{github_repo.owner}/{github_repo.name}",
        ))

    assert "archived" in error.lower()

    # Re-fetch from the database (not just refresh) to confirm the
    # standalone state actually persisted across the failed attach.
    db_session.expire_all()
    refreshed = db_session.get(Project, project_id)
    assert refreshed is not None
    assert refreshed.repo_id is None, (
        "Project must stay standalone after a failed refresh during attach"
    )
    # _mark_repo_inactive's commit must persist the deactivation.
    refreshed_repo = db_session.get(GithubRepo, github_repo.id)
    assert refreshed_repo is not None
    assert refreshed_repo.active is False, (
        "Repo must be deactivated when a failed attach detects archival"
    )


@pytest.mark.asyncio
async def test_promote_failed_refresh_leaves_project_at_repo_level(
    db_session, github_user_session, teams_and_projects, github_repo
):
    """If `refresh_from_github` reports the repo as missing right after a
    successful milestone promote, the project must stay at repo-level.
    Regression against the same internal-commit bug in `refresh_from_github`.
    """

    team = teams_and_projects["team_alpha"]
    project = Project(
        repo_id=github_repo.id,
        github_id=None,
        number=None,
        title="repo-level",
        state="open",
    )
    project.teams.append(team)
    db_session.add(project)
    db_session.commit()
    project_id = project.id

    mock_client = MagicMock()
    # The milestone create itself succeeds...
    mock_client.ensure_milestone.return_value = (
        {
            "github_id": 555,
            "number": 7,
            "title": "v2.0",
            "description": None,
            "state": "open",
            "due_on": None,
        },
        False,
    )
    # ...but the post-promote `get_repo` call (inside refresh_from_github)
    # returns None, simulating the repo being deleted between the create and
    # the refresh.
    mock_client.get_repo.return_value = None

    mock_token = make_mock_access_token(github_user_session.token)

    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch(
            "memory.api.MCP.servers.projects.get_github_client",
            return_value=(mock_client, github_repo),
        ),
    ):
        mock_make_session.return_value.__enter__.return_value = db_session

        error = await refusal(get_fn(upsert)(
            project_id=project_id,
            milestone="v2.0",
            create_milestone=True,
        ))

    assert "not-found" in error

    db_session.expire_all()
    refreshed = db_session.get(Project, project_id)
    assert refreshed is not None
    assert refreshed.number is None, (
        "Project must stay at repo-level after a failed refresh during promote"
    )
    assert refreshed.github_id is None
    # Not-found may only be lost access, so the repo stays tracked.
    refreshed_repo = db_session.get(GithubRepo, github_repo.id)
    assert refreshed_repo is not None
    assert refreshed_repo.active is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"title": "Renamed"},
        {"description": "Rewritten"},
        {"state": "closed"},
        {"clear_parent": True},
        {"parent_id": -2},
        {"owner_id": None},
        {"due_on": "2030-01-01T00:00:00Z"},
        {"clear_due_on": True},
        {"doc_url": "https://example.com/doc"},
        {"clear_repo": True},
        {"clear_milestone": True},
        {"repo": "testorg/testrepo"},
        {},
    ],
)
async def test_project_upsert_refuses_contributor_changes(
    db_session, user_session, teams_and_projects, changes
):
    """A team `member` (project contributor) can read a project but not change it."""

    # project_child (-4) belongs to team_alpha, where regular_user is a `member`.
    mock_token = make_mock_access_token(user_session.token)
    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
        patch("memory.api.MCP.servers.projects.handle_attach") as mock_attach,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        error = await refusal(get_fn(upsert)(project_id=-4, **changes))

    assert "Forbidden" in error
    mock_attach.assert_not_called()
    db_session.expire_all()
    child = db_session.get(Project, -4)
    assert (child.title, child.state, child.parent_id, child.doc_url) == (
        "Child Project",
        "open",
        -1,
        None,
    )


@pytest.mark.asyncio
async def test_project_upsert_refuses_parent_the_caller_cannot_see(
    db_session, user_session, teams_and_projects
):
    """A lead re-parenting under a project outside their teams gets 'not found'."""

    # regular_user leads team_beta (project -2); project -3 is team_gamma's.
    mock_token = make_mock_access_token(user_session.token)
    with (
        patch("memory.api.MCP.access.get_access_token", return_value=mock_token),
        patch("memory.api.MCP.servers.projects.make_session") as mock_make_session,
    ):
        mock_make_session.return_value.__enter__.return_value = db_session
        error = await refusal(get_fn(upsert)(project_id=-2, parent_id=-3))

    assert error == "Parent project not found: -3"
    db_session.expire_all()
    assert db_session.get(Project, -2).parent_id is None


def milestone_client(github_repo, milestones_on_github):
    client = MagicMock()
    client.fetch_milestones.return_value = milestones_on_github
    client.ensure_milestone.return_value = ({"number": 7, "github_id": 99, "title": "m1"}, True)
    ensured = (client, github_repo, False, False, "testorg", "testrepo")
    return client, patch.object(creation, "_ensure_repo_for_create", return_value=ensured)


def create_m1(session, user, teams, create_milestone):
    return creation.create_milestone_project(
        session, user, teams, "testorg/testrepo", "m1",
        None, None, None, None, None, None, create_milestone=create_milestone,
    )


@pytest.mark.parametrize(
    "create_milestone, milestones_on_github, wrote",
    [(True, [], True), (False, [{"title": "m1", "number": 7, "github_id": 99}], False)],
)
def test_milestone_project_writes_to_github_only_when_asked(
    db_session, admin_user, teams_and_projects, github_repo,
    create_milestone, milestones_on_github, wrote,
):
    client, ensured = milestone_client(github_repo, milestones_on_github)
    with ensured:
        result = create_m1(db_session, admin_user, [teams_and_projects["team_alpha"]], create_milestone)

    assert (client.ensure_milestone.called, result.project.number) == (wrote, 7)


def test_milestone_project_for_a_missing_milestone_is_refused_without_create_milestone(
    db_session, admin_user, teams_and_projects, github_repo
):
    client, ensured = milestone_client(github_repo, [])
    with ensured, pytest.raises(MilestoneNotFoundOnGithubError):
        create_m1(db_session, admin_user, [teams_and_projects["team_alpha"]], False)

    assert not client.ensure_milestone.called


def recreate_repo_project(session, user, teams):
    return creation.create_repo_project(
        session, user, teams, "testorg/testrepo", None, "open", None, None, None, None, None
    )


def recreate_milestone_project(session, user, teams):
    return creation.create_milestone_project(
        session, user, teams, "testorg/testrepo", "m1", None, None, None, None, None, None,
        create_milestone=True,
    )


@pytest.mark.parametrize(
    "recreate,number",
    [(recreate_repo_project, None), (recreate_milestone_project, 7)],
)
def test_create_project_existing_branch_refuses_contributor(
    db_session, regular_user, teams_and_projects, github_repo, recreate, number
):
    """Re-creating a repo/milestone project that exists replaces its teams, so it
    needs the same role as changing the project."""

    team_alpha = teams_and_projects["team_alpha"]
    team_gamma = teams_and_projects["team_gamma"]
    existing = Project(id=-60, title="m1", state="open", repo_id=github_repo.id, number=number)
    existing.teams = [team_alpha]
    db_session.add(existing)
    db_session.commit()

    client = MagicMock()
    client.ensure_milestone.return_value = ({"number": 7, "github_id": 99, "title": "m1"}, False)
    ensured = (client, github_repo, False, False, "testorg", "testrepo")
    with (
        patch.object(creation, "_ensure_repo_for_create", return_value=ensured),
        pytest.raises(ProjectAccessDeniedError),
    ):
        recreate(db_session, regular_user, [team_gamma])

    db_session.expire_all()
    assert [t.id for t in db_session.get(Project, -60).teams] == [team_alpha.id]
