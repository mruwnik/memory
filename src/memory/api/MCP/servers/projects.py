"""MCP subserver for project management.

Refusals raise: ProjectError from `memory.common.project`, and ValueError,
LookupError or PermissionError here, which reach the client as tool errors.
"""

import asyncio
import logging
from datetime import datetime, timezone
from collections import Counter
from typing import Any, Literal, cast

from fastmcp import FastMCP
from sqlalchemy import func, select
from sqlalchemy.orm import Session as DBSession, selectinload

from memory.agents.mcp_client import refuse_in_run
from memory.api.MCP.access import get_mcp_current_user
from memory.api.search.filters import escape_like
from memory.api.MCP.visibility import READ_ONLY, require_scopes, visible_when, writes
from memory.common.access_control import (
    filter_projects_query,
    user_can_administer_project,
)
from memory.common.scopes import SCOPE_GITHUB_WRITE, SCOPE_PROJECTS, SCOPE_PROJECTS_WRITE, has_scope
from memory.common.db.connection import make_session, released
from memory.common.db.models import Project, Team
from memory.common.db.models.sources import GithubAccount
from memory.common.db.models.base import Base
from memory.common.db.models.journal import JournalEntry, build_journal_access_filter
from memory.common.project import (
    ProjectCreationResult,
    create_milestone_project,
    create_repo_project,
    create_standalone_project,
    find_existing_project_by_repo,
    get_github_client,
    handle_attach,
    handle_clear_milestone,
    handle_clear_repo,
    handle_promote_to_milestone,
    mark_repo_inactive,
    sync_milestone_due_date,
)
from memory.common.project.client import account_client, github_account
from memory.common.project.sync import apply_github_state, fetch_github_state
from memory.common.project.errors import (
    RepoArchivedError,
    RepoMissingError,
)
from memory.api.MCP.servers.serializers import build_tree, project_to_dict
from memory.api.MCP.servers.validation import (
    parse_due_on,
    validate_doc_url,
    validate_owner,
    validate_parent_project,
    validate_teams_for_project,
)

logger = logging.getLogger(__name__)

projects_mcp = FastMCP("memory-projects")

# Sentinel for "not provided" on string fields (doc_url). We use a string sentinel
# here because MCP tool parameters are JSON -- object sentinels aren't viable.
# Numeric fields (owner_id) use 0 as their sentinel instead because their domain is
# positive integers, and 0 is unambiguous. The two conventions coexist intentionally;
# unifying them would add complexity without benefit.
_UNSET = "__UNSET__"


def children_count(session: DBSession, project_id: int) -> int:
    return session.query(func.count(Project.id)).filter(Project.parent_id == project_id).scalar() or 0


def project_response(session: DBSession, project: Project, include_teams: bool = False) -> dict:
    return {
        "success": True,
        "created": False,
        "project": project_to_dict(
            project, include_teams=include_teams, children_count=children_count(session, project.id)
        ),
    }


def _creation_result_to_dict(
    result: ProjectCreationResult,
    *,
    kind: str = "standalone",
) -> dict:
    """Convert a `ProjectCreationResult` to the MCP response dict.

    Args:
        kind: One of "standalone", "repo", "milestone". Determines which
            extra keys (`github_repo_created`, `tracking_created`,
            `milestone_created`) are always present in the response.
    """
    response: dict[str, Any] = {
        "success": True,
        "created": result.created,
        "project": project_to_dict(result.project, include_teams=True),
    }
    if kind == "repo":
        response["github_repo_created"] = result.github_repo_created
        response["tracking_created"] = result.tracking_created
    elif kind == "milestone":
        response["github_repo_created"] = result.github_repo_created
        response["milestone_created"] = result.milestone_created
    return response


# ============== Project CRUD ==============


@projects_mcp.tool(annotations=READ_ONLY)
@visible_when(require_scopes(SCOPE_PROJECTS))
async def list_all(
    state: Literal["open", "closed"] | None = None,
    parent_id: int | None = None,
    search: str | None = None,
    include_teams: bool = False,
    as_tree: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> dict:
    """
    List all projects the user can access.

    Access is determined by team membership:
    - Users see projects that have at least one team they belong to
    - Admins see all projects

    Args:
        state: Filter by state ('open' or 'closed')
        parent_id: Filter by parent (use 0 for root-level only)
        search: Filter by title (case-insensitive substring match; % and _ are literal)
        include_teams: If true, include team list for each project (not in a tree)
        as_tree: If true, return projects as a nested tree structure. limit, offset,
            count and total then count root nodes; a project whose parent is
            filtered out (by search or state) is a root.
        limit: Maximum number of projects to return (default: 100)
        offset: Number of projects to skip (default: 0)

    Returns:
        List of projects with count (this page) and total (all matching).
    """
    with make_session() as session:
        user = get_mcp_current_user(session)
        if not user:
            raise PermissionError("Not authenticated")

        query = session.query(Project)

        # Apply visibility filtering based on team membership
        query = filter_projects_query(session, user, query)

        if include_teams:
            query = query.options(
                selectinload(Project.teams).selectinload(Team.members)
            )

        query = query.options(selectinload(Project.owner))

        # Ensure no duplicates from joins
        query = query.distinct()

        if state:
            query = query.filter(Project.state == state)

        if search:
            query = query.filter(Project.title.ilike(f"%{escape_like(search)}%", escape="\\"))

        if parent_id is not None:
            if parent_id == 0:
                # Root level projects only
                query = query.filter(Project.parent_id.is_(None))
            else:
                query = query.filter(Project.parent_id == parent_id)

        # Get total count before pagination
        total_count = query.count()

        # Titles repeat (every milestone is a project), and callers page by offset
        query = query.order_by(Project.title, Project.id)

        # For tree view, we need all projects (no pagination at query level)
        # Pagination will be applied to root nodes
        if as_tree:
            tree = build_tree(query.all())
            paginated_tree = tree[offset : offset + limit]
            return {
                "tree": paginated_tree,
                "count": len(paginated_tree),
                "total": len(tree),
                "limit": limit,
                "offset": offset,
            }

        # Apply pagination
        projects = query.offset(offset).limit(limit).all()

        # Get children counts
        project_ids = [p.id for p in projects]
        children_counts: dict[int, int] = {}
        if project_ids:
            counts = (
                session.query(Project.parent_id, func.count(Project.id))
                .filter(Project.parent_id.in_(project_ids))
                .group_by(Project.parent_id)
                .all()
            )
            children_counts = {pid: count for pid, count in counts}

        return {
            "projects": [
                project_to_dict(
                    p,
                    include_teams=include_teams,
                    include_owner=True,
                    children_count=children_counts.get(cast(int, p.id), 0),
                )
                for p in projects
            ],
            "count": len(projects),
            "total": total_count,
            "limit": limit,
            "offset": offset,
        }


@projects_mcp.tool(annotations=READ_ONLY)
@visible_when(require_scopes(SCOPE_PROJECTS))
async def fetch(
    project_id: int,
    include_teams: bool = True,
    include_owner: bool = True,
    include_journal: bool = False,
) -> dict:
    """
    Get a single project by ID.

    Args:
        project_id: The project ID
        include_teams: Whether to include team list (default: true)
        include_owner: Whether to include owner details (default: true)
        include_journal: Whether to include journal entries (default: false)

    Returns:
        Project data with optional team list, or error if not found/accessible
    """
    with make_session() as session:
        user = get_mcp_current_user(session)
        if not user:
            raise PermissionError("Not authenticated")

        # Build query with optional eager loading
        query = session.query(Project).filter(Project.id == project_id)
        if include_teams:
            query = query.options(
                selectinload(Project.teams).selectinload(Team.members)
            )
        if include_owner:
            query = query.options(selectinload(Project.owner))

        # Apply access filtering
        query = filter_projects_query(session, user, query)
        project = query.first()

        if not project:
            raise LookupError(f"Project not found: {project_id}")

        result: dict[str, Any] = {
            "project": project_to_dict(
                project, include_teams, include_owner, children_count(session, project_id)
            )
        }

        # Fetch journal entries if requested
        if include_journal:
            journal_query = session.query(JournalEntry).filter(
                JournalEntry.target_type == "project",
                JournalEntry.target_id == project_id,
            )
            access_filter = build_journal_access_filter(user, user.id)
            if access_filter is not True:
                journal_query = journal_query.filter(access_filter)
            entries = journal_query.order_by(JournalEntry.created_at.asc()).all()
            result["journal_entries"] = [e.as_payload() for e in entries]

        return result


@projects_mcp.tool(annotations=writes(destructive=True, idempotent=False, open_world=True))
@visible_when(require_scopes(SCOPE_PROJECTS_WRITE))
async def upsert(
    title: str | None = None,
    team_ids: list[int] | None = None,
    project_id: int | None = None,
    description: str | None = None,
    state: Literal["open", "closed"] | None = None,
    parent_id: int | None = None,
    clear_parent: bool = False,
    owner_id: int | str | None = _UNSET,
    due_on: str | None = None,
    clear_due_on: bool = False,
    doc_url: str | None = _UNSET,
    repo: str | None = None,
    milestone: str | None = None,
    clear_repo: bool = False,
    clear_milestone: bool = False,
    force: bool = False,
    create_repo: bool = False,
    create_milestone: bool = False,
    private: bool = True,
) -> dict:
    """
    Create or update a project at various levels of the hierarchy.

    Project Hierarchy:
    - **Client level**: Standalone project (no repo) - top-level organizational unit
    - **Repo level**: Project linked to a GitHub repo - represents a product/codebase
    - **Milestone level**: Project linked to a specific milestone - represents a feature/sprint

    Usage patterns:

    1. **Client project** (standalone): Provide title and team_ids only
    2. **Repo project**: Provide repo (and optionally title). Creates tracking entry.
    3. **Milestone project**: Provide repo and milestone; add create_milestone=True
       to create a milestone that doesn't exist yet.
    4. **Update existing**: Provide project_id. Giving repo without project_id
       also updates the project already tracking that repo (team_ids then
       replaces its teams) instead of creating one.

    Args:
        title: Project title. Required for standalone projects; refused like description
               on GitHub-backed ones.
               For repo projects, defaults to repo name. For milestone projects,
               defaults to milestone title.
        team_ids: List of team IDs to assign. Required for new projects.
                  On update, replaces all existing team assignments.
        project_id: ID of existing project to update (omit for create). Changing an
                    existing project, including through repo/milestone, needs lead or
                    admin role on one of its teams.
        description: Optional project description; "" clears it. Refused for a GitHub-backed project
                     (or with repo/milestone in the same call): GitHub owns it.
        state: Project state ('open' or 'closed'). Refused like description.
        parent_id: Optional parent project ID for hierarchy
        clear_parent: If true, removes the parent (sets to NULL)
        owner_id: Person ID to assign as project owner. An explicit null clears it, so
                  omit it rather than sending null to leave it unchanged.
        due_on: Project due date in ISO 8601 format (e.g., "2024-12-31T23:59:59Z").
                On a milestone-backed project the new date is written to the GitHub
                milestone first, which needs the github:write scope, as do
                create_repo and create_milestone.
        clear_due_on: If true, removes the due date (sets to NULL)
        doc_url: URL to the project's documentation (e.g., Google Doc, Notion page, wiki).
                 An explicit null clears it, like owner_id.
        repo: GitHub repo path (e.g., "owner/name").
        milestone: GitHub milestone title. Used with repo to create a milestone-level
                   project. Must exist on GitHub unless create_milestone is True.
        create_repo: If True and repo doesn't exist on GitHub, creates it (default: False)
        private: Whether to create repo as private if creating (default: True)
        clear_repo: If True, detach this project from its GitHub repo. Project
                    becomes standalone. Refused if linked GithubItems exist
                    unless force=True. Cannot combine with repo.
        clear_milestone: If True, demote a milestone-level project to repo-level.
                         Refused if linked GithubItems exist unless force=True.
                         Cannot combine with milestone.
        force: When set with clear_repo or clear_milestone, allow detach even
               if linked GithubItems exist. Items will keep their project_id
               but the project will no longer be GitHub-backed.
        create_milestone: If True and milestone doesn't exist on GitHub, create it.
                          Default False: a missing milestone is an error, and
                          nothing is written to GitHub.

    Returns:
        Created/updated project data, or error if validation fails
    """
    refuse_in_run()
    # Edits of GitHub-backed projects call GitHub synchronously; keep them off the event loop.
    return await asyncio.to_thread(
        save_project,
        title=title,
        team_ids=team_ids,
        project_id=project_id,
        description=description,
        state=state,
        parent_id=parent_id,
        clear_parent=clear_parent,
        owner_id=owner_id,
        due_on=due_on,
        clear_due_on=clear_due_on,
        doc_url=doc_url,
        repo=repo,
        milestone=milestone,
        clear_repo=clear_repo,
        clear_milestone=clear_milestone,
        force=force,
        create_repo=create_repo,
        create_milestone=create_milestone,
        private=private,
    )


def save_project(
    *,
    title: str | None,
    team_ids: list[int] | None,
    project_id: int | None,
    description: str | None,
    state: Literal["open", "closed"] | None,
    parent_id: int | None,
    clear_parent: bool,
    owner_id: int | str | None,
    due_on: str | None,
    clear_due_on: bool,
    doc_url: str | None,
    repo: str | None,
    milestone: str | None,
    clear_repo: bool,
    clear_milestone: bool,
    force: bool,
    create_repo: bool,
    create_milestone: bool,
    private: bool,
) -> dict:
    with make_session() as session:
        user = get_mcp_current_user(session)
        if not user:
            raise PermissionError("Not authenticated")
        if create_repo or create_milestone:
            require_github_write(user)

        # If milestone provided without repo, require explicit project_id
        if project_id is None and milestone is not None and repo is None:
            raise ValueError(
                "project_id is required when specifying milestone without repo "
                "(milestones can have the same name across different repos)"
            )

        # If no project_id but repo provided, try to find existing project
        if project_id is None and repo is not None:
            existing = find_existing_project_by_repo(session, repo, milestone)
            if existing:
                project_id = existing.id
                logger.info(
                    f"MCP: Found existing project {project_id} for repo={repo}, milestone={milestone}"
                )
            else:
                logger.debug(
                    f"MCP: No existing project found for repo={repo}, milestone={milestone}"
                )

        # Resolve owner_id: _UNSET = skip, None = clear, int = set
        resolved_owner_id: int | None = 0  # 0 = skip (don't change)
        if owner_id is None:
            resolved_owner_id = None  # Explicitly clear
        elif owner_id is not _UNSET:
            try:
                resolved_owner_id = int(owner_id)
            except (ValueError, TypeError) as e:
                raise ValueError(f"owner_id must be an integer, got: {owner_id!r}") from e

        # Resolve doc_url: _UNSET = skip, None = clear, str = set
        resolved_doc_url: str | None = _UNSET
        if doc_url is not _UNSET:
            if doc_url is not None:
                validate_doc_url(doc_url)
            resolved_doc_url = doc_url

        # UPDATE path
        if project_id is not None:
            return update_project(
                session,
                user,
                project_id,
                title,
                team_ids,
                description,
                state,
                parent_id,
                clear_parent,
                resolved_owner_id,
                due_on,
                clear_due_on,
                resolved_doc_url,
                repo=repo,
                milestone=milestone,
                clear_repo=clear_repo,
                clear_milestone=clear_milestone,
                force=force,
                create_repo=create_repo,
                create_milestone=create_milestone,
                private=private,
            )

        # For create paths, convert sentinel to None (new projects don't need "skip")
        create_owner_id = None if resolved_owner_id == 0 else resolved_owner_id
        create_doc_url = None if resolved_doc_url is _UNSET else resolved_doc_url

        if repo is None and not title:
            raise ValueError("title is required for standalone projects (or provide repo)")
        teams = validate_teams_for_project(session, user, team_ids)
        validate_parent_project(session, user, parent_id)
        validate_owner(session, create_owner_id)
        due_on_dt = parse_due_on(due_on)
        if repo is None:
            kind = "standalone"
            result = create_standalone_project(
                session, teams, cast(str, title), description, state or "open",
                parent_id, create_owner_id, due_on_dt, create_doc_url,
            )
        elif milestone is None:
            kind = "repo"
            result = create_repo_project(
                session, user, teams, repo, description, state or "open", parent_id,
                title, create_owner_id, due_on_dt, create_doc_url,
                create_repo=create_repo, private=private,
            )
        else:
            kind = "milestone"
            result = create_milestone_project(
                session, user, teams, repo, milestone, description, parent_id,
                title, create_owner_id, due_on_dt, create_doc_url,
                create_repo=create_repo, private=private, create_milestone=create_milestone,
            )
        return _creation_result_to_dict(result, kind=kind)


def update_project(
    session: Any,
    user: Any,
    project_id: int,
    title: str | None,
    team_ids: list[int] | None,
    description: str | None,
    state: str | None,
    parent_id: int | None,
    clear_parent: bool,
    owner_id: int | None = 0,
    due_on: str | None = None,
    clear_due_on: bool = False,
    doc_url: str | None = _UNSET,
    *,
    repo: str | None = None,
    milestone: str | None = None,
    clear_repo: bool = False,
    clear_milestone: bool = False,
    force: bool = False,
    create_repo: bool = False,
    create_milestone: bool = False,
    private: bool = True,
) -> dict:
    """Update an existing project.

    Args:
        owner_id: 0 = skip (don't change), None = clear, positive int = set.
        doc_url: _UNSET = skip (don't change), None = clear, str = set.
    """
    # Fetch project with access check
    query = filter_projects_query(
        session, user, session.query(Project).filter(Project.id == project_id)
    )
    query = query.options(selectinload(Project.owner))
    project = query.first()

    if not project:
        raise LookupError(f"Project not found: {project_id}")
    if not user_can_administer_project(session, user, project.id):
        raise PermissionError(
            "Forbidden: changing a project requires lead or admin role on one "
            "of its teams."
        )

    # clear_* commits and returns early, so anything else in the call would be dropped.
    if clear_repo or clear_milestone:
        verb = "clear_repo" if clear_repo else "clear_milestone"
        for target, value in (("repo", repo), ("milestone", milestone)):
            if value is not None:
                raise ValueError(f"Cannot combine {verb}=True with {target}=...")
        if (
            title is not None
            or description is not None
            or state is not None
            or team_ids is not None
            or parent_id is not None
            or clear_parent
            or owner_id != 0
            or due_on is not None
            or clear_due_on
            or doc_url is not _UNSET
        ):
            raise ValueError(
                f"Cannot combine {verb}=True with other field changes. "
                f"Run {verb} as a standalone call, then update other fields."
            )
        # Runs before sync-on-mutate, which would fail on the GitHub link being dropped.
        detach = handle_clear_repo if clear_repo else handle_clear_milestone
        detach(session, project, force)
        session.commit()
        session.refresh(project)
        return project_response(session, project)

    is_standalone = project.repo_id is None

    # `repo`/`milestone` args mean a github-backing change is being applied
    # in this call. Title/description/state edits are only valid for fully
    # standalone projects that are STAYING standalone.
    pending_github_attach = repo is not None or milestone is not None
    if not is_standalone or pending_github_attach:
        if title is not None or description is not None or state is not None:
            raise ValueError(
                "Cannot modify title/description/state of GitHub-backed projects. "
                "These are synced from GitHub."
            )

    # Validate parent if changing
    if parent_id is not None:
        if parent_id == project_id:
            raise ValueError("Project cannot be its own parent")

        validate_parent_project(session, user, parent_id)
        parent = cast(Project, session.get(Project, parent_id))

        # Visited set and depth cap, so a cycle already in the data (one not through
        # project_id) can't loop forever. Real hierarchies are <10 deep.
        MAX_PARENT_DEPTH = 100
        visited: set[int] = {project_id}
        current = parent
        depth = 0
        while current.parent_id is not None:
            if current.parent_id in visited:
                raise ValueError("Circular parent reference detected")
            visited.add(cast(int, current.parent_id))
            depth += 1
            if depth >= MAX_PARENT_DEPTH:
                raise ValueError(
                    f"Project hierarchy too deep (>{MAX_PARENT_DEPTH}); "
                    "the parent chain may be corrupted."
                )
            current = session.get(Project, current.parent_id)
            if not current:
                break

    # Validate owner if changing (0 = skip)
    if owner_id not in (0, None):
        validate_owner(session, owner_id)

    due_on_dt = parse_due_on(due_on)
    teams = None if team_ids is None else validate_teams_for_project(session, user, team_ids)

    # Validate doc_url before any mutation. (`upsert` validates the user-supplied
    # value upfront, but `update_project` may be called by non-MCP paths; keep
    # one validation site here so the function is safe in isolation.)
    if doc_url is not _UNSET and doc_url is not None:
        validate_doc_url(doc_url)

    # Attach / promote / rebind branch
    just_attached = False
    repo_was_just_created = False
    if repo is not None or milestone is not None:
        # milestone alone on a standalone project is an error
        if repo is None and milestone is not None and is_standalone:
            raise ValueError(
                "Cannot set milestone on a standalone project without also "
                "specifying repo."
            )

        # repo set: validate format up front so a malformed `repo=` (e.g. no
        # slash) fails with a clear error instead of falling through into the
        # already-attached comparison and producing a misleading
        # "use clear_repo" message.
        if repo is not None and "/" not in repo:
            raise ValueError(f"Invalid repo path '{repo}'. Expected format: owner/name")

        # repo set: validate against current attachment
        if repo is not None and not is_standalone:
            assert project.repo is not None  # is_standalone False ⇒ repo attached
            target_owner, target_name = repo.split("/", 1)
            if (
                project.repo.owner.lower() != target_owner.lower()
                or project.repo.name.lower() != target_name.lower()
            ):
                raise ValueError(
                    f"Project is already attached to "
                    f"{project.repo.owner}/{project.repo.name}. "
                    "Use clear_repo=True first to detach."
                )

        # Attach if standalone
        if repo is not None and is_standalone:
            repo_was_just_created = handle_attach(session, user, project, repo, create_repo, private)
            is_standalone = False
            just_attached = True

        # Re-pinning the same milestone promotes again, so a GitHub-side rename is picked up.
        if milestone is not None:
            assert project.repo is not None  # repo must be attached to promote
            try:
                promote_client, _ = get_github_client(
                    session,
                    f"{project.repo.owner}/{project.repo.name}",
                    user.id,
                )
            except ValueError as e:
                raise ValueError(f"Could not get GitHub client: {e}") from e
            # If we just created the repo on GitHub, skip the post-promote
            # `get_repo` round-trip — eventual consistency means it would
            # return None and falsely deactivate the freshly-created repo.
            handle_promote_to_milestone(
                session,
                promote_client,
                project,
                milestone,
                create_milestone,
                skip_refresh=repo_was_just_created,
            )
            just_attached = True

    # Sync-on-mutate: refresh from GitHub before applying user edits
    # (skip when detaching, since GitHub may be broken — that's why user is detaching)
    # (skip when just_attached, because handle_attach already refreshed)
    if not is_standalone and not just_attached:
        assert project.repo is not None  # is_standalone False ⇒ repo attached
        owner, name, number = project.repo.owner, project.repo.name, project.number
        try:
            account, _ = github_account(session, f"{owner}/{name}", user.id)
        except ValueError as e:
            raise ValueError(f"Could not get GitHub client: {e}") from e
        try:
            # Nothing is written yet, so committing first changes no outcome
            with released(session):
                try:
                    client = account_client(account)
                except ValueError as e:
                    raise ValueError(f"Could not get GitHub client: {e}") from e
                repo_data, milestone_data = fetch_github_state(client, owner, name, number)
                # Pushed while nothing is written, so a refusal saves nothing
                if number is not None and milestone_data is not None:
                    push_due_on(user, account, owner, name, number, milestone_data["due_on"], due_on_dt, clear_due_on)
            apply_github_state(project, repo_data, milestone_data)
        except (RepoArchivedError, RepoMissingError):
            # Persist an archived repo's deactivation explicitly so periodic
            # sync sees the inactivation; make_session rolls back the rest.
            #
            # Note: this only flips repo.active=False. The periodic sync
            # (`workers/tasks/github.py:close_open_repo_projects`) is what
            # transitions all open child projects of an inactive repo to
            # state="closed". The MCP path here doesn't fan out that
            # cleanup — child projects converge to closed on the next
            # periodic sync cycle. If MCP-path symmetry is ever needed,
            # call `close_open_repo_projects` here.
            if project.repo is not None and project.repo.active is False:
                mark_repo_inactive(session, project.repo)
            raise

    # Attach and promote have already called GitHub in this transaction, and
    # their writes must roll back with a refused push, so it can't be released.
    if just_attached and project.repo is not None and project.number is not None:
        push_due_on(
            user,
            project.repo.account, project.repo.owner, project.repo.name, project.number,
            project.due_on, due_on_dt, clear_due_on,
        )

    # A milestone's due date is a day: GitHub stores midnight Pacific, so the
    # same day sent at another time is no change, and keeps the stored time.
    milestone_backed = not is_standalone and project.repo and project.number
    if milestone_backed and due_on_dt is not None and same_day(project.due_on, due_on_dt):
        due_on_dt = None

    # Apply updates
    if clear_parent:
        project.parent_id = None
    elif parent_id is not None:
        project.parent_id = parent_id

    # Owner: 0 = skip, None = clear, int = set
    if owner_id is None:
        project.owner_id = None
    elif owner_id != 0:
        project.owner_id = owner_id

    # Due date can be updated for both standalone and GitHub-backed projects
    if clear_due_on:
        project.due_on = None
    elif due_on_dt is not None:
        project.due_on = due_on_dt

    # Doc URL: _UNSET = skip, None = clear, str = set.
    if doc_url is not _UNSET:
        project.doc_url = doc_url

    if is_standalone:
        if title is not None:
            project.title = title
        if description is not None:
            project.description = description
        if state is not None:
            project.state = state

    if teams is not None:
        project.teams.clear()
        for team in teams:
            project.teams.append(team)

    session.commit()
    session.refresh(project)
    return project_response(session, project, include_teams=team_ids is not None)

def linked_to_project(session: Any, project_id: int) -> dict[str, int]:
    """Rows of other tables that deleting the project would unlink (their
    ON DELETE SET NULL references), counted per table."""
    references = [
        fk.parent
        for table in Base.metadata.sorted_tables
        if table is not Project.__table__
        for fk in table.foreign_keys
        if fk.column.table is Project.__table__ and fk.ondelete == "SET NULL"
    ]
    counts = Counter[str]()
    for column in references:
        counts[column.table.name] += session.execute(
            select(func.count()).select_from(column.table).where(column == project_id)
        ).scalar_one()
    return {name: count for name, count in counts.items() if count}


@projects_mcp.tool(annotations=writes(destructive=True, idempotent=True))
@visible_when(require_scopes(SCOPE_PROJECTS_WRITE))
async def delete(
    project_id: int,
    force: bool = False,
) -> dict:
    """
    Delete a standalone project.

    Requires the lead or admin role on a team assigned to the project, or the
    admin scope. Other team members can read the project but not delete it.

    GitHub-backed projects cannot be deleted (they are synced from GitHub).
    Children of deleted projects will have their parent_id set to NULL.

    A project that still holds items or sources (emails, notes, accounts,
    channels, journal entries...) is refused, with their counts under `linked`.
    Move them to another project first. With force=True they are unlinked
    instead: they lose the project, so its teams can no longer see them (only
    admins and their creators can), and the sources keep ingesting without one.

    Args:
        project_id: The project ID to delete
        force: Delete even though items or sources still belong to the project

    Returns:
        Deletion status, or error if not found/accessible/GitHub-backed/in use
    """
    refuse_in_run()
    logger.info(f"MCP: Deleting project: {project_id}")

    with make_session() as session:
        user = get_mcp_current_user(session)
        if not user:
            raise PermissionError("Not authenticated")

        # Fetch project with access check
        query = filter_projects_query(
            session, user, session.query(Project).filter(Project.id == project_id)
        )
        project = query.first()

        if not project:
            raise LookupError(f"Project not found: {project_id}")

        if project.repo_id is not None:
            raise ValueError("Cannot delete GitHub-backed projects. Close them in GitHub instead.")

        # Authority check: read access via team membership is necessary but
        # not sufficient for delete. Require lead/admin on a current team
        # (or global admin scope). See user_can_administer_project.
        if not user_can_administer_project(session, user, project.id):
            logger.warning(
                "Project delete rejected: user %s lacks lead/admin role on any "
                "team of project %s",
                getattr(user, "id", "?"),
                project_id,
            )
            raise PermissionError(
                "Forbidden: deleting a project requires lead or admin role on at least one of its teams."
            )

        linked = linked_to_project(session, project_id)
        if linked and not force:
            counts = ", ".join(f"{table}: {count}" for table, count in sorted(linked.items()))
            raise ValueError(
                f"Project {project_id} still holds content ({counts}); move it to another "
                "project first, or pass force=True to unlink it"
            )

        # Children will have parent_id set to NULL via ON DELETE SET NULL
        session.delete(project)
        session.commit()

        return {"success": True, "deleted_id": project_id}


def require_github_write(user: Any) -> None:
    if not has_scope(user.scopes, SCOPE_GITHUB_WRITE):
        raise PermissionError(f"Changing a repo or milestone on GitHub needs the {SCOPE_GITHUB_WRITE} scope")


def push_due_on(
    user: Any,
    account: GithubAccount | None,
    owner: str,
    name: str,
    number: int,
    current: datetime | None,
    due_on: datetime | None,
    clear_due_on: bool,
) -> None:
    """Send GitHub the milestone's new due date, if this upsert changes it."""
    if clear_due_on:
        if current is not None:
            require_github_write(user)
            sync_milestone_due_date(account, owner, name, number, None)
        return
    if due_on is not None and not same_day(current, due_on):
        require_github_write(user)
        sync_milestone_due_date(account, owner, name, number, due_on)


def same_day(stored: datetime | None, sent: datetime) -> bool:
    return stored is not None and stored.astimezone(timezone.utc).date() == sent.astimezone(timezone.utc).date()
