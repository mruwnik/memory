"""MCP subserver for team management."""

import logging
import re
import unicodedata
from typing import Any

from fastmcp import FastMCP
from sqlalchemy import Text, cast, or_, select
from sqlalchemy.dialects.postgresql import ARRAY as PG_ARRAY
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, scoped_session, selectinload

from memory.agents.mcp_client import refuse_in_run
from memory.api.MCP.access import get_mcp_current_user
from memory.api.MCP.audit import audit_call
from memory.api.MCP.visibility import READ_ONLY, require_scopes, visible_when, writes
from memory.common.access_control import (
    UserLike,
    filter_projects_query,
    filter_teams_query,
    has_admin_scope,
)
from memory.common.scopes import SCOPE_TEAMS, SCOPE_TEAMS_WRITE
from memory.common.db.connection import make_session
from memory.common.db.models import (
    Person,
    Project,
    Team,
)
from memory.common.people import find_person
from memory.common.db.models.sources import (
    GithubRepo,
    team_members,
)

logger = logging.getLogger(__name__)

teams_mcp = FastMCP("memory-teams")

_UNSET = "__UNSET__"


def resolve_person(
    session: Session | scoped_session[Session],
    identifier: str | int,
) -> Person | None:
    """Resolve a person by int ID or fuzzy name/email/alias/identifier."""
    if isinstance(identifier, int) or (isinstance(identifier, str) and identifier.isdigit()):
        return session.query(Person).filter(Person.id == int(identifier)).first()
    return find_person(session, str(identifier))


def team_roles(session: Session | scoped_session[Session], team_id: int) -> dict[int, str]:
    """Each member's role in the team, by person id."""
    rows = session.execute(
        select(team_members.c.person_id, team_members.c.role).where(team_members.c.team_id == team_id)
    )
    return {row.person_id: row.role for row in rows}


def team_to_dict(
    team: Team,
    include_members: bool = False,
    include_projects: bool = False,
    member_roles: dict[int, str] | None = None,
) -> dict[str, Any]:
    """Convert a Team model to a dictionary for API responses.

    Args:
        team: The Team model instance
        include_members: Whether to include member list
        include_projects: Whether to include project list
        member_roles: Optional dict mapping person_id -> role (from junction table)
    """
    result = {
        "id": team.id,
        "name": team.name,
        "slug": team.slug,
        "description": team.description,
        "owner_id": team.owner_id,
        "owner": person_summary(team.owner) if team.owner else None,
        "tags": list(team.tags or []),
        "is_active": team.is_active,
        "created_at": team.created_at.isoformat() if team.created_at else None,
        "archived_at": team.archived_at.isoformat() if team.archived_at else None,
    }
    if include_members:
        if member_roles:
            result["members"] = [
                {
                    "id": p.id,
                    "identifier": p.identifier,
                    "display_name": p.display_name,
                    "contributor_status": p.contributor_status,
                    "role": member_roles.get(p.id, "member"),
                }
                for p in team.members
            ]
        else:
            result["members"] = [
                {"id": p.id, "identifier": p.identifier, "display_name": p.display_name}
                for p in team.members
            ]
        result["member_count"] = len(team.members)
    if include_projects:
        result["projects"] = [project_summary(p) for p in team.projects]
        result["project_count"] = len(team.projects)
    return result


def find_team(query: Any, team: str | int) -> Team | None:
    """The team with this id, else this slug: a slug may be all digits too."""
    found = query.filter(Team.id == int(team)).first() if str(team).isdigit() else None
    return found or query.filter(Team.slug == str(team)).first()


def person_summary(person: Person) -> dict[str, Any]:
    """Brief person summary for team membership responses."""
    return {
        "id": person.id,
        "identifier": person.identifier,
        "display_name": person.display_name,
        "contributor_status": person.contributor_status,
        "has_account": person.user_id is not None,
    }


# ============== Team CRUD ==============


def unfolded_slug(name: str) -> str:
    """Slug of a name with every non-ASCII character dropped (Équipe → quipe)."""
    slug = re.sub(r"\s+", "-", name.lower().strip())
    slug = re.sub(r"[^a-z0-9-]", "", slug)
    slug = re.sub(r"-+", "-", slug).strip("-")
    return slug


def make_slug(name: str) -> str:
    """Create a URL-safe slug from a team name. Accented letters fold to
    ASCII (Équipe → equipe); characters with no ASCII form are dropped, so
    the slug can be empty."""
    return unfolded_slug(unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode())


def same_team_name(a: str, b: str) -> bool:
    """Whether two team names match, ignoring case and surrounding whitespace."""
    return a.strip().casefold() == b.strip().casefold()


def find_team_by_unfolded_slug(
    session: Session | scoped_session[Session], name: str
) -> Team | None:
    """The team of this name stored under its unfolded slug. Teams created
    before accents were folded into slugs keep that slug."""
    slug = unfolded_slug(name)
    if not slug or slug == make_slug(name):
        return None
    team = session.query(Team).filter(Team.slug == slug).first()
    if team and same_team_name(team.name, name):
        return team
    return None


def upsert_team_record(
    session: Session | scoped_session[Session],
    slug: str,
    name: str,
    description: str | None,
    tags: list[str] | None,
    is_active: bool | None,
    owner_id: int | None = 0,
) -> tuple[Team, str]:
    """Create or update the Team record.

    Args:
        owner_id: 0 = skip (don't change), None = clear, positive int = set.

    Returns:
        Tuple of (team, action) where action is "created" or "updated"
    """
    from datetime import datetime, timezone

    team = session.query(Team).filter(Team.slug == slug).first()

    if team:
        if name:
            team.name = name
        if description is not None:
            team.description = description
        if tags is not None:
            team.tags = tags
        if is_active is not None:
            team.is_active = is_active
            if not is_active and team.archived_at is None:
                team.archived_at = datetime.now(timezone.utc)
        if owner_id != 0:
            team.owner_id = owner_id  # None clears, int sets
        return team, "updated"

    team = Team(
        name=name,
        slug=slug,
        description=description,
        tags=tags or [],
        is_active=is_active if is_active is not None else True,
        owner_id=owner_id or None,
    )
    session.add(team)
    session.flush()
    return team, "created"


@teams_mcp.tool(annotations=writes(destructive=True, idempotent=False))
@visible_when(require_scopes(SCOPE_TEAMS_WRITE))
@audit_call(level=logging.INFO)
async def upsert(
    name: str,
    slug: str | None = None,
    description: str | None = None,
    tags: list[str] | None = None,
    # Ownership
    owner: str | int | None = _UNSET,
    members: list[str] | None = None,
    is_active: bool | None = None,
    create_only: bool = False,
) -> dict:
    """
    Create or update a team.

    Args:
        name: Team display name
        slug: URL-safe identifier. Derived from name when omitted; a derived slug
              that belongs to a team with a different name is refused.
        description: Optional description of the team's purpose
        tags: Tags for categorization (e.g., ["engineering", "core"])
        owner: Person responsible for this team: their id, identifier, email, name
               or alias. Set to null to clear the owner.
        members: If provided, set team to exactly these members, as new members
                 with role "member". Each entry is a person's id, identifier, email,
                 name or alias; if any matches no one, nothing changes (create people
                 with people_upsert first). Pass [] to remove all members, None to
                 leave them unchanged.
        is_active: Active status (set to false to archive team)
        create_only: Fail instead of updating when a team with the slug exists

    If a team with the slug exists it is updated, otherwise created. A non-admin
    who creates a team leads it (added if `members` leaves them out), which is
    what lets them change it later; they need a person record linked to their account.

    Returns:
        Dict with team data and membership changes
    """
    refuse_in_run()
    derived_slug = not slug
    slug = slug or make_slug(name)
    if not slug:
        raise ValueError("Can't derive a slug from this name: pass `slug` explicitly")

    logger.info(f"MCP: Upserting team: {slug}")

    result: dict[str, Any] = {
        "success": True,
        "action": None,
        "team": None,
        "membership_changes": {},
        "warnings": [],
    }

    with make_session() as session:
        user = get_mcp_current_user(session)
        if not user:
            raise PermissionError("Not authenticated")

        # For existing teams, require lead/admin to prevent arbitrary modification.
        # (Creating a new team is allowed for any teams:write user.)
        existing_team = session.query(Team).filter(Team.slug == slug).first()
        if not existing_team and derived_slug:
            existing_team = find_team_by_unfolded_slug(session, name)
            slug = existing_team.slug if existing_team else slug
        if existing_team and create_only:
            raise ValueError(f"A team with the slug '{existing_team.slug}' already exists")
        if existing_team and derived_slug and not same_team_name(existing_team.name, name):
            raise ValueError(
                f"The slug '{slug}' derived from this name belongs to a team with "
                "another name: pass `slug` explicitly to create a new team, or that "
                "team's slug to update it"
            )
        caller_role = None
        creator = None
        if existing_team:
            caller_role = get_caller_team_role(session, user, existing_team.id)
            if caller_role not in ("lead", "admin"):
                raise PermissionError("Only team leads and admins can modify an existing team")
        elif not has_admin_scope(user):
            # A non-admin can only reach a team through its membership, so they must lead it.
            creator = session.query(Person).filter(Person.user_id == user.id).first()
            if creator is None:
                raise ValueError("Your account has no person record to lead the team: ask an admin to link one")

        # Resolve owner: _UNSET = skip, None = clear, str/int = resolve person
        owner_id: int | None = 0  # 0 = skip
        if owner is None:
            owner_id = None  # Explicitly clear
        elif owner is not _UNSET:
            owner_person = resolve_person(session, owner)
            if not owner_person:
                raise LookupError(f"Owner not found: {owner}")
            owner_id = owner_person.id

        team, action = upsert_team_record(session, slug, name, description, tags, is_active, owner_id)
        result["action"] = action

        # Capture team.id immediately - before any queries that might trigger autoflush
        # and expire the object (DetachedInstanceError with scoped_session)
        team_id = team.id

        if members is not None:
            team = (
                session.query(Team)
                .options(selectinload(Team.members))
                .filter(Team.id == team_id)
                .first()
            )
            if team:
                # Its OutrankedRemoval/UnknownMembers propagate, so make_session
                # rolls back the team record changes too.
                result["membership_changes"] = set_team_members(session, team, members, caller_role)

        if creator is not None:
            make_lead(session, team_id, creator.id)

        session.commit()

        # Re-query with relationships to avoid lazy-load issues
        team = (
            session.query(Team)
            .options(selectinload(Team.members), selectinload(Team.owner))
            .filter(Team.id == team_id)
            .first()
        )
        if team:
            result["team"] = team_to_dict(team, include_members=True)

    return result


class OutrankedRemoval(ValueError):
    pass


class UnknownMembers(ValueError):
    pass


def set_team_members(
    session: Session | scoped_session[Session],
    team: Team,
    member_identifiers: list[str],
    caller_role: str | None,
) -> dict[str, Any]:
    """Set team to exactly these members.

    Raises, before changing membership, UnknownMembers if an identifier matches no
    Person, and OutrankedRemoval if that would remove a member whose role outranks
    ``caller_role``. Returns dict with added/removed counts and any warnings.
    """
    current_member_list = list(team.members)
    current_member_ids = {p.id for p in current_member_list}

    resolved = {identifier: resolve_person(session, identifier) for identifier in member_identifiers}
    if unknown := [identifier for identifier, person in resolved.items() if person is None]:
        raise UnknownMembers(
            f"No person matches {', '.join(unknown)}: use a person's id, identifier, email, "
            "name or alias (people_upsert creates new people)"
        )
    target_people = {person.id: person for person in resolved.values() if person is not None}
    result: dict[str, Any] = {"added": [], "removed": [], "warnings": []}

    to_add_ids = set(target_people) - current_member_ids
    to_remove_ids = current_member_ids - set(target_people)

    roles = team_roles(session, team.id)
    if outranked := [
        p.identifier for p in current_member_list
        if p.id in to_remove_ids and outranks(roles.get(p.id), caller_role)
    ]:
        raise OutrankedRemoval(f"Can't remove {', '.join(outranked)}: their team role outranks yours")

    for person in current_member_list:
        if person.id in to_remove_ids:
            team.members.remove(person)
            result["removed"].append(person.identifier)

    for person_id in to_add_ids:
        person = target_people[person_id]
        team.members.append(person)
        result["added"].append(person.identifier)

    session.flush()

    # Warning for clearing all members
    if not target_people and current_member_list:
        result["warnings"].append(f"Removed all {len(to_remove_ids)} members from team")

    return result


@teams_mcp.tool(annotations=READ_ONLY)
@visible_when(require_scopes(SCOPE_TEAMS))
async def fetch(
    team: str | int,
    include_members: bool = True,
    include_projects: bool = False,
) -> dict:
    """
    Get team details by slug or ID.

    Args:
        team: Team slug (e.g., "engineering-core") or numeric ID
        include_members: Whether to include member list with roles (default: true)
        include_projects: Whether to include project list (default: false)

    Returns:
        Team data with optional member and project lists, raising LookupError if not found/accessible
    """
    with make_session() as session:
        user = get_mcp_current_user(session)
        if not user:
            raise PermissionError("Not authenticated")

        query = session.query(Team).options(
            selectinload(Team.members),
            selectinload(Team.owner),
        )

        # Apply access control filtering
        query = filter_teams_query(session, user, query)

        if include_projects:
            query = query.options(selectinload(Team.projects))

        team_obj = find_team(query, team)

        if not team_obj:
            raise LookupError(f"Team not found: {team}")

        member_roles = team_roles(session, team_obj.id) if include_members else None

        return {
            "team": team_to_dict(
                team_obj,
                include_members=include_members,
                include_projects=include_projects,
                member_roles=member_roles,
            )
        }


@teams_mcp.tool(annotations=READ_ONLY)
@visible_when(require_scopes(SCOPE_TEAMS))
async def list_all(
    tags: list[str] | None = None,
    match_any_tag: bool = False,
    include_inactive: bool = False,
    include_projects: bool = False,
) -> dict:
    """
    List all teams the user can access.

    Args:
        tags: Filter to teams by tags
        match_any_tag: If true, match teams with ANY of the tags. If false (default),
                       match only teams with ALL tags.
        include_inactive: Include archived/inactive teams (default: false)
        include_projects: Include projects assigned to each team (default: false)

    Returns:
        List of teams (filtered to teams the user has access to)
    """
    with make_session() as session:
        user = get_mcp_current_user(session)
        if not user:
            raise PermissionError("Not authenticated")

        query = session.query(Team).options(
            selectinload(Team.members),
            selectinload(Team.owner),
        )

        # Apply access control filtering (non-admins only see their teams)
        query = filter_teams_query(session, user, query)

        if include_projects:
            query = query.options(selectinload(Team.projects))

        if not include_inactive:
            query = query.filter(Team.is_active == True)  # noqa: E712

        if tags:
            if match_any_tag:
                # Teams must have ANY of the specified tags
                conditions = [Team.tags.op("@>")(cast([tag], PG_ARRAY(Text))) for tag in tags]
                query = query.filter(or_(*conditions))
            else:
                # Teams must have ALL specified tags (PostgreSQL array contains)
                query = query.filter(Team.tags.op("@>")(cast(tags, PG_ARRAY(Text))))

        teams = query.order_by(Team.name).all()

        return {
            "teams": [team_to_dict(t, include_members=False, include_projects=include_projects) for t in teams],
            "count": len(teams),
        }


# ============== Team Membership ==============


@teams_mcp.tool(annotations=writes(destructive=False, idempotent=True))
@visible_when(require_scopes(SCOPE_TEAMS_WRITE))
@audit_call(level=logging.INFO)
async def team_add_member(
    team: str | int,
    person: str | int,
    role: str = "member",
) -> dict:
    """
    Add a person to a team.

    Args:
        team: Team slug or ID
        person: Person identifier or ID
        role: Team role - "member", "lead", or "admin" (default: "member")

    A person already in the team keeps their role: to change it, remove them and
    add them again with the new one.

    Returns:
        Result; raises LookupError if the team is not found/accessible
    """
    refuse_in_run()
    logger.info(f"MCP: Adding {person} to team {team}")

    if role not in ("member", "lead", "admin"):
        raise ValueError(f"Invalid role: {role}. Must be 'member', 'lead', or 'admin'")

    with make_session() as session:
        user = get_mcp_current_user(session)
        if not user:
            raise PermissionError("Not authenticated")

        # Find team with access control
        query = filter_teams_query(session, user, session.query(Team).options(selectinload(Team.members)))

        team_obj = find_team(query, team)

        if not team_obj:
            raise LookupError(f"Team not found: {team}")

        # Find person
        person_obj = resolve_person(session, person)

        if not person_obj:
            raise LookupError(f"Person not found: {person}")

        # Verify caller has lead/admin role in the team — members cannot add others.
        # Admins (has_admin_scope) are implicitly "admin" and always pass.
        caller_role = get_caller_team_role(session, user, team_obj.id)
        if caller_role not in ("lead", "admin"):
            raise PermissionError("Only team leads and admins can add members")

        if outranks(role, caller_role):
            raise PermissionError(f"Cannot assign role '{role}' — your team role is '{caller_role}'")

        # Check if already a member
        if person_obj in team_obj.members:
            return {
                "success": True,
                "message": f"{person_obj.identifier} is already a member of {team_obj.slug}; "
                "their role is unchanged",
                "already_member": True,
            }

        # Add to team with explicit role via junction table insert
        # (Using relationship.append() would only set the server default "member" role)
        session.execute(
            team_members.insert().values(
                team_id=team_obj.id,
                person_id=person_obj.id,
                role=role,
            )
        )
        session.commit()

        return {
            "success": True,
            "team": team_obj.slug,
            "person": person_obj.identifier,
            "role": role,
        }


@teams_mcp.tool(annotations=writes(destructive=True, idempotent=True))
@visible_when(require_scopes(SCOPE_TEAMS_WRITE))
@audit_call(level=logging.INFO)
async def team_remove_member(
    team: str | int,
    person: str | int,
) -> dict:
    """
    Remove a person from a team.

    Args:
        team: Team slug or ID
        person: Person identifier or ID

    Returns:
        Result; raises LookupError if the team is not found/accessible
    """
    refuse_in_run()
    logger.info(f"MCP: Removing {person} from team {team}")

    with make_session() as session:
        user = get_mcp_current_user(session)
        if not user:
            raise PermissionError("Not authenticated")

        # Find team with access control
        query = filter_teams_query(session, user, session.query(Team).options(selectinload(Team.members)))

        team_obj = find_team(query, team)

        if not team_obj:
            raise LookupError(f"Team not found: {team}")

        # Verify caller has lead/admin role before removing members.
        caller_role = get_caller_team_role(session, user, team_obj.id)
        if caller_role not in ("lead", "admin"):
            raise PermissionError("Only team leads and admins can remove members")

        # Find person
        person_obj = resolve_person(session, person)

        if not person_obj:
            raise LookupError(f"Person not found: {person}")

        # Check if member
        if person_obj not in team_obj.members:
            return {
                "success": True,
                "message": f"{person_obj.identifier} is not a member of {team_obj.slug}",
                "was_not_member": True,
            }

        target_role = session.execute(
            select(team_members.c.role).where(
                team_members.c.team_id == team_obj.id, team_members.c.person_id == person_obj.id
            )
        ).scalar_one()
        if outranks(target_role, caller_role):
            raise PermissionError(f"Can't remove a team {target_role} — your team role is '{caller_role}'")

        # Remove from team
        team_obj.members.remove(person_obj)
        session.commit()

        return {
            "success": True,
            "team": team_obj.slug,
            "person": person_obj.identifier,
        }


# ============== Project-Team Assignment ==============


def project_summary(project: Project) -> dict[str, Any]:
    """Brief project summary for responses."""
    return {
        "id": project.id,
        "title": project.title,
        "slug": project.slug,
        "state": project.state,
    }


@teams_mcp.tool(annotations=READ_ONLY)
@visible_when(require_scopes(SCOPE_TEAMS))
async def project_list_access(
    project: int | str,
) -> dict:
    """
    List the people a project's teams give access to it.

    Only team membership is counted: users with the admin scope (who see every
    project), and people who see single items because they created them or are
    linked to them, are not listed. A person grants access only through a user
    account, so each carries `has_account`; one without can read nothing.

    Args:
        project: Project ID or slug

    Returns:
        Teams with their members, and aggregate list of the people on them,
        raising LookupError if the project is not found/accessible
    """
    with make_session() as session:
        user = get_mcp_current_user(session)
        if not user:
            raise PermissionError("Not authenticated")

        project_obj = find_project_with_access(session, user, project)
        if not project_obj:
            raise LookupError(f"Project not found: {project}")

        # Collect all people with access
        people_with_access: dict[int, Person] = {}
        teams_data = []

        for team in project_obj.teams:
            team_members = []
            for person in team.members:
                people_with_access[person.id] = person
                team_members.append(person_summary(person))
            teams_data.append({
                "team": team.slug,
                "team_name": team.name,
                "members": team_members,
            })

        return {
            "project": project_summary(project_obj),
            "teams": teams_data,
            "all_people": [person_summary(p) for p in people_with_access.values()],
            "total_people_count": len(people_with_access),
        }


# ============== Helper Functions ==============

# Role ordering for privilege checks — higher index = higher privilege.
_ROLE_RANK = {"member": 0, "lead": 1, "admin": 2}


def outranks(role: str | None, other: str | None) -> bool:
    return _ROLE_RANK.get(role or "", -1) > _ROLE_RANK.get(other or "", -1)


def make_lead(session: Session | scoped_session[Session], team_id: int, person_id: int) -> None:
    session.execute(
        pg_insert(team_members)
        .values(team_id=team_id, person_id=person_id, role="lead")
        .on_conflict_do_update(index_elements=["team_id", "person_id"], set_={"role": "lead"})
    )


def get_caller_team_role(
    session: Session | scoped_session[Session], user: UserLike, team_id: int
) -> str | None:
    """Return the caller's role ('member'/'lead'/'admin') in the given team.

    Returns None if the caller has no person record or is not a team member.
    Admins (has_admin_scope) bypass this and are treated as implicit 'admin'.
    """
    if has_admin_scope(user):
        return "admin"

    person = (
        session.query(Person)
        .filter(Person.user_id == user.id)
        .first()
    )
    if person is None:
        return None

    row = session.execute(
        select(team_members.c.role)
        .where(team_members.c.team_id == team_id)
        .where(team_members.c.person_id == person.id)
    ).first()
    return row.role if row else None


def find_project_with_access(session: Session | scoped_session[Session], user: UserLike, project: int | str) -> Project | None:
    """Find a project by ID or slug, with access control filtering."""
    query = session.query(Project).options(selectinload(Project.teams))

    # Apply access control filtering
    query = filter_projects_query(session, user, query)

    if isinstance(project, int):
        return query.filter(Project.id == project).first()

    if project.isdigit():
        return query.filter(Project.id == int(project)).first()

    # Try to parse as slug (owner/repo:number)
    if ":" in project:
        parts = project.rsplit(":", 1)
        if len(parts) == 2 and parts[1].isdigit():
            # This is a slug like "owner/repo:123"
            repo_path = parts[0]  # "owner/repo"
            number = int(parts[1])

            if "/" in repo_path:
                owner, name = repo_path.split("/", 1)
                return (
                    query
                    .join(GithubRepo)
                    .filter(GithubRepo.owner == owner, GithubRepo.name == name, Project.number == number)
                    .first()
                )

    # Try exact title match as fallback
    return query.filter(Project.title == project).first()
