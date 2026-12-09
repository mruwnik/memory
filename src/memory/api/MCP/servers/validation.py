"""Validation helpers for project MCP tools.

Pure validation/parse functions extracted from `projects.py` so they can be
reused by sibling helper modules without circular imports.
"""

from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from memory.common.dates import parse_iso_datetime
from memory.common.access_control import (
    get_user_team_ids,
    has_admin_scope,
    user_can_access_project,
)
from memory.common.db.models import Project, Team
from memory.common.db.models.sources import Person


ALLOWED_DOC_URL_SCHEMES = {"http", "https"}


def validate_doc_url(url: str) -> None:
    try:
        parsed = urlparse(url)
    except ValueError as e:
        raise ValueError(f"Invalid doc_url: {url!r}") from e
    if parsed.scheme not in ALLOWED_DOC_URL_SCHEMES:
        raise ValueError(f"doc_url must use http or https scheme, got: {parsed.scheme!r}")
    if not parsed.netloc:
        raise ValueError(f"doc_url must include a host, got: {url!r}")


def validate_teams_for_project(
    session: Any,
    user: Any,
    team_ids: list[int] | None,
    require_non_empty: bool = True,
) -> list[Team]:
    """The teams team_ids names; raises unless they all exist and a non-admin is in one."""
    if require_non_empty and not team_ids:
        raise ValueError("team_ids must be a non-empty list: projects need at least one team")

    if not team_ids:
        return []

    teams = session.query(Team).filter(Team.id.in_(team_ids)).all()
    missing_ids = set(team_ids) - {t.id for t in teams}
    if missing_ids:
        raise LookupError(f"Invalid team_ids: teams {missing_ids} do not exist")

    if not has_admin_scope(user) and not set(team_ids) & get_user_team_ids(session, user):
        raise PermissionError("You do not have access to any of the specified teams")

    return teams


def validate_parent_project(session: Any, user: Any, parent_id: int | None) -> None:
    if parent_id is None:
        return
    # One message for missing and unreadable, so it doesn't reveal which projects exist.
    if not session.get(Project, parent_id) or (
        not has_admin_scope(user) and not user_can_access_project(session, user, parent_id)
    ):
        raise LookupError(f"Parent project not found: {parent_id}")


def validate_owner(session: Any, owner_id: int | None) -> Person | None:
    if owner_id is None:
        return None
    owner = session.get(Person, owner_id)
    if not owner:
        raise LookupError(f"Owner not found: {owner_id}")
    return owner


def parse_due_on(due_on_str: str | None) -> datetime | None:
    if due_on_str is None:
        return None
    parsed = parse_iso_datetime(due_on_str)
    if parsed is None:
        raise ValueError("Invalid due_on format. Use ISO 8601.")
    return parsed
