"""
MCP subserver for organizational tools: calendar, todos, reminders.
"""

import asyncio
import hashlib
import logging
from datetime import datetime, timezone
from typing import Any, Literal

from fastmcp import FastMCP
from mcp.types import ToolAnnotations
from sqlalchemy.exc import IntegrityError

from memory.agents.subscription_input import new_tag, preamble, wrap_fields
from memory.api.calendar_create import NewEvent
from memory.api.calendar_create import create_event as create_calendar_event
from memory.api.MCP.access import (
    get_mcp_current_user,
    get_project_roles_by_user_id,
)
from memory.api.MCP.visibility import READ_ONLY, has_items, require_scopes, visible_when, writes
from memory.common.access_control import (
    build_access_filter,
    has_admin_scope,
    user_can_access,
    user_can_edit,
)
from memory.common.dates import parse_iso_datetime
from memory.common.scopes import SCOPE_ORGANIZER, SCOPE_ORGANIZER_WRITE
from memory.common.calendar import EventDict, get_events_in_range, parse_date_range
from memory.common.celery_app import REINGEST_ITEM, app as celery_app
from memory.common.db.connection import make_session
from memory.common.db.models import CalendarEvent, Task
from memory.common.db.models.events import item_event
from memory.common.db.models.journal import JournalEntry, build_journal_access_filter
from memory.common.tasks import TaskDict, get_tasks, task_to_dict

logger = logging.getLogger(__name__)

# Lets update_task tell an omitted argument from an explicit None (clear).
_UNSET: Any = "__UNSET__"

organizer_mcp = FastMCP("org")

# Fields written by whoever sent the invite, or extracted from a meeting transcript.
EVENT_TEXT_FIELDS = frozenset(
    {"event_title", "location", "calendar_name", "attendees", "meeting_link"}
)
TASK_TEXT_FIELDS = frozenset({"task_title", "tags"})
JOURNAL_TEXT_FIELDS = frozenset({"content"})
OPEN_TASK_STATUSES = ("pending", "in_progress")


@organizer_mcp.tool(annotations=READ_ONLY)
@visible_when(require_scopes(SCOPE_ORGANIZER), has_items(CalendarEvent))
async def upcoming(
    start_date: str | None = None,
    end_date: str | None = None,
    days: int = 7,
    limit: int = 50,
    user_ids: list[int] | None = None,
) -> dict[str, Any]:
    """
    Get calendar events that overlap a time span, including ones already under way.
    Use to check the user's schedule, find meetings, or plan around events.
    Automatically expands recurring events to show all occurrences in the range.

    Args:
        start_date: ISO date or datetime (e.g., "2024-01-15" or "2024-01-15T09:00:00Z").
                   Defaults to now. A bare date starts that day, and a time without
                   an offset is read, on the user's timezone.
        end_date: ISO date or datetime; a bare date includes that whole day.
                  Defaults to start_date + days.
        days: Number of days from start_date if end_date not specified (default 7, max 365)
        limit: Maximum number of events to return (default 50, max 1000)
        user_ids: If provided, only return events from calendars owned by these users.
                  Only admins may name users other than themselves.

    Returns: {untrusted, events}: events with id, event_title, start_time, end_time,
             all_day, location, calendar_name, recurrence_rule, attendees and
             meeting_link, sorted by start_time. untrusted names the tag of the
             blocks holding text the invite's sender wrote.
    """
    days = min(max(days, 1), 365)
    limit = min(max(limit, 1), 1000)

    tag = new_tag()
    user = get_mcp_current_user()
    if user is None or user.id is None:
        return {"untrusted": preamble(tag), "events": []}

    is_admin = has_admin_scope(user)
    if not is_admin and any(uid != user.id for uid in user_ids or []):
        raise PermissionError("Only admins can view other users' calendars")

    range_start, range_end = parse_date_range(start_date, end_date, days, tz=user.timezone)
    # Expanding recurring events is CPU-bound and can take a while, so it runs
    # in a thread rather than stalling every other request on this server.
    events = await asyncio.to_thread(
        events_in_range_for, user, is_admin, range_start, range_end, limit, user_ids
    )
    return {
        "untrusted": preamble(tag),
        "events": [wrap_fields(tag, e, EVENT_TEXT_FIELDS) for e in events],
    }


def events_in_range_for(
    user: Any,
    is_admin: bool,
    range_start: datetime,
    range_end: datetime,
    limit: int,
    user_ids: list[int] | None,
) -> list[EventDict]:
    """The calendar events in the range that ``user`` may see."""
    with make_session() as session:
        access_filter = None
        if not is_admin:
            project_roles = get_project_roles_by_user_id(user.id, session)
            access_filter = build_access_filter(user, project_roles)

        return get_events_in_range(
            session,
            range_start,
            range_end,
            limit,
            user_ids,
            access_filter=access_filter,
            tz=user.timezone,
        )


# =============================================================================
# Task/Todo Tools
# =============================================================================


@organizer_mcp.tool(annotations=READ_ONLY)
@visible_when(require_scopes(SCOPE_ORGANIZER), has_items(Task))
async def list_tasks(
    status: Literal["pending", "in_progress", "done", "cancelled"] | None = None,
    priority: Literal["low", "medium", "high", "urgent"] | None = None,
    include_completed: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """
    List the user's tasks/todos with optional filtering.
    Use to check what tasks are pending, find high-priority items, or review completed work.

    Args:
        status: Filter by status (pending, in_progress, done, cancelled)
        priority: Filter by priority (low, medium, high, urgent)
        include_completed: Include done/cancelled tasks (default False)
        limit: Maximum tasks to return (default 50, max 200)
        offset: Number of results to skip for pagination (default 0, max 10000)

    Returns: {untrusted, tasks}: tasks with id, task_title, due_date, priority,
             status, recurrence, completed_at and tags, sorted by due_date then
             priority. untrusted names the tag of the blocks holding text people
             wrote (titles and tags, which may come from meeting transcripts).
    """
    limit = min(max(limit, 1), 200)
    offset = min(max(offset, 0), 10000)

    tag = new_tag()
    user = get_mcp_current_user()
    if user is None or user.id is None:
        return {"untrusted": preamble(tag), "tasks": []}

    with make_session() as session:
        # Build the standard access filter — admins see everything (None),
        # everyone else gets project + creator + person-override + public
        # bypass conditions threaded through. This is the same filter the
        # search pipeline uses, so list_tasks stays consistent with what
        # the user could already discover via search.
        access_filter = None
        if not has_admin_scope(user):
            project_roles = get_project_roles_by_user_id(user.id, session)
            access_filter = build_access_filter(user, project_roles)

        tasks = get_tasks(
            session,
            status=status,
            priority=priority,
            include_completed=include_completed,
            limit=limit,
            offset=offset,
            access_filter=access_filter,
        )
    return {
        "untrusted": preamble(tag),
        "tasks": [wrap_fields(tag, t, TASK_TEXT_FIELDS) for t in tasks],
    }


@organizer_mcp.tool(annotations=READ_ONLY)
@visible_when(require_scopes(SCOPE_ORGANIZER), has_items(Task))
async def fetch(task_id: int, include_journal: bool = False) -> dict:
    """
    Get a specific task by ID.
    Use to retrieve full details of a single task.

    Args:
        task_id: ID of the task to retrieve
        include_journal: Whether to include journal entries (default False)

    Returns:
        {untrusted, success, task, journal_entries?} with the task's id, task_title,
        due_date, priority, status, recurrence, completed_at and tags. Raises when the
        task is missing or not readable. untrusted names the tag of the blocks holding text people
        wrote (task titles and tags, journal entry content).
    """
    user = get_mcp_current_user()
    if user is None or user.id is None:
        raise PermissionError("Authentication required")

    with make_session() as session:
        task = session.get(Task, task_id)
        if not task:
            raise LookupError(f"Task {task_id} not found")

        # Enforce per-task access control — tasks inherit the standard
        # SourceItem access model (project_id / sensitivity / creator_id /
        # person override). Without this any user with SCOPE_ORGANIZER
        # could read any task by ID enumeration.
        if not has_admin_scope(user):
            project_roles = get_project_roles_by_user_id(user.id, session)
            if not user_can_access(user, task, project_roles):
                # Same error string as "not found" so we don't leak the
                # existence of the row to a user who can't read it.
                raise LookupError(f"Task {task_id} not found")

        tag = new_tag()
        result: dict[str, Any] = {
            "untrusted": preamble(tag),
            "success": True,
            "task": wrap_fields(tag, task_to_dict(task), TASK_TEXT_FIELDS),
        }

        if include_journal:
            user_id = getattr(user, "id", None) if user else None
            # Task is a polymorphic SourceItem (polymorphic_identity="task"),
            # so its rows live in the source_item table. The journal system's
            # CheckConstraint rejects target_type='task' at the DB level
            # ('source_item', 'project', 'team', 'poll' are the only allowed
            # values), so journal entries about a task are stored with
            # target_type='source_item' + target_id=<task_id> — the same
            # convention used by SourceItem.journal_entries elsewhere. The
            # previous filter (`target_type == "task"`) silently returned
            # an empty list.
            journal_query = (
                session.query(JournalEntry)
                .filter(
                    JournalEntry.target_type == "source_item",
                    JournalEntry.target_id == task_id,
                )
            )
            if user is not None and not has_admin_scope(user):
                journal_filter = build_journal_access_filter(user, user_id)
                if journal_filter is not True:
                    journal_query = journal_query.filter(journal_filter)
            journal_entries = journal_query.order_by(JournalEntry.created_at.asc()).all()
            result["journal_entries"] = [
                wrap_fields(tag, e.as_payload(), JOURNAL_TEXT_FIELDS) for e in journal_entries
            ]

        return result


@organizer_mcp.tool(annotations=writes(destructive=False, idempotent=False))
@visible_when(require_scopes(SCOPE_ORGANIZER_WRITE))
async def create_task(
    title: str,
    due_date: str | None = None,
    priority: Literal["low", "medium", "high", "urgent"] | None = None,
    recurrence: str | None = None,
    tags: list[str] | None = None,
) -> TaskDict:
    """
    Create a new task/todo for the user.
    Use when the user asks you to add a task or a to-do reminder.
    For information to keep, use notes_upsert; for a dated milestone with
    attached context, deadlines_upsert; for a ping at a set time,
    meta_notify_user with scheduled_time.

    Args:
        title: The task title/description (required)
        due_date: ISO format due date (e.g., "2024-01-15" or "2024-01-15T09:00:00Z")
        priority: Priority level (low, medium, high, urgent)
        recurrence: RRULE format for recurring tasks (e.g., "FREQ=DAILY;BYDAY=MO,TU,WE,TH,FR")
        tags: List of tags for categorization

    Returns: The created task with id, task_title, due_date, priority, status, etc.
        If the user already has a pending or in-progress task with this title, that
        task is returned unchanged instead.
    """
    parsed_due_date = parse_iso_datetime(due_date)
    if due_date and parsed_due_date is None:
        raise ValueError(f"Invalid due_date format: {due_date}")

    user = get_mcp_current_user()
    if user is None or user.id is None:
        raise ValueError("Authentication required")

    task_sha256 = task_hash(user.id, title)

    with make_session() as session:
        existing = (
            session.query(Task)
            .filter(Task.sha256 == task_sha256, Task.creator_id == user.id)
            .first()
        )
        if existing and existing.status in OPEN_TASK_STATUSES:
            return task_to_dict(existing)
        if existing:
            # A finished task keeps its history but frees its title for the next one
            existing.sha256 = retired_task_hash(existing)
            session.flush()

        task = Task(
            task_title=title,
            due_date=parsed_due_date,
            priority=priority,
            status="pending",
            recurrence=recurrence,
            tags=tags or [],
            sha256=task_sha256,
            creator_id=user.id,
        )
        session.add(task)
        session.commit()
        session.refresh(task)
        return task_to_dict(task)


def task_hash(user_id: int | None, title: str) -> bytes:
    """The same title from the same user is the same task; the user is part of
    the hash so another user's titles neither collide nor show through. NULs
    keep it apart from the title-only "task:<title>" hashes of older rows."""
    return hashlib.sha256(f"task\0{user_id}\0{title}".encode()).digest()


def retired_task_hash(task: Task) -> bytes:
    """A closed task's hash once a new task takes its title; its id keeps it unique."""
    return hashlib.sha256(f"task\0{task.creator_id}\0{task.task_title}\0{task.id}".encode()).digest()


def indexed(task: Task) -> tuple:
    """What the task's chunk text and Qdrant payload are built from."""
    return (task.task_title, task.due_date, task.priority, task.status, list(task.tags or []))


@organizer_mcp.tool(annotations=writes(destructive=True, idempotent=True))
@visible_when(require_scopes(SCOPE_ORGANIZER_WRITE), has_items(Task))
async def update_task(
    task_id: int,
    title: str | None = None,
    due_date: str | None = _UNSET,
    priority: Literal["low", "medium", "high", "urgent"] | None = _UNSET,
    status: Literal["pending", "in_progress", "done", "cancelled"] | None = None,
    tags: list[str] | None = None,
) -> TaskDict:
    """
    Update an existing task.
    Use to modify task details, change priority, or update status.

    Args:
        task_id: ID of the task to update (required)
        title: New task title; refused if another of the creator's tasks has it
        due_date: New due date in ISO format; null removes it, omit to keep it
        priority: New priority (low, medium, high, urgent); null removes it, omit to keep it
        status: New status (pending, in_progress, done, cancelled)
        tags: New tags list

    Returns: The updated task, or error if not found.
    """
    user = get_mcp_current_user()
    if user is None or user.id is None:
        raise ValueError("Authentication required")

    with make_session() as session:
        task = session.get(Task, task_id)
        if not task:
            raise ValueError(f"Task {task_id} not found")

        # First gate: can the caller even SEE this task? If not, behave as
        # if it doesn't exist so we don't leak the row's presence.
        project_roles: dict[int, str] | None = None
        if not has_admin_scope(user):
            project_roles = get_project_roles_by_user_id(user.id, session)
            if not user_can_access(user, task, project_roles):
                raise ValueError(f"Task {task_id} not found")

        # Second gate: edit perm = creator or admin (per user_can_edit).
        # A user who can read the task but didn't create it gets a clear
        # permission error rather than a misleading "not found".
        if not user_can_edit(user, task):
            raise PermissionError(
                "You can only update tasks you created"
            )

        before = indexed(task)
        if title is not None and title != task.task_title:
            renamed = task_hash(task.creator_id, title)
            clash = session.query(Task.id).filter(Task.sha256 == renamed, Task.id != task.id).scalar()
            if clash:
                raise ValueError(f"Your task {clash} is already titled {title!r}")
            task.task_title = title
            task.sha256 = renamed
        if due_date is None:
            task.due_date = None
        elif due_date is not _UNSET:
            parsed = parse_iso_datetime(due_date)
            if parsed is None:
                raise ValueError(f"Invalid due_date format: {due_date}")
            task.due_date = parsed
        if priority is not _UNSET:
            task.priority = priority
        if status is not None and status != task.status:
            session.add(item_event(session, task, ["state"]))
        if status is not None:
            task.status = status
            if status == "done" and not task.completed_at:
                task.completed_at = datetime.now(timezone.utc)
            elif status in ("pending", "in_progress"):
                task.completed_at = None
        if tags is not None:
            task.tags = tags

        try:
            session.commit()
        except IntegrityError:
            # A concurrent rename took the title between the check above and here.
            session.rollback()
            raise ValueError(f"Another task is already titled {title!r}")
        if indexed(task) != before:
            celery_app.send_task(REINGEST_ITEM, args=[task.id, task.type])
        session.refresh(task)
        return task_to_dict(task)


def parse_event_time(value: str, field: str) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except ValueError as e:
        raise ValueError(f"Invalid {field}: expected ISO 8601, got {value!r}") from e


@organizer_mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
# TODO(710b34c9): gate on the dedicated calendar write scope once it lands
@visible_when(require_scopes(SCOPE_ORGANIZER_WRITE))
async def create_event(
    title: str,
    start: str,
    end: str | None = None,
    all_day: bool = False,
    location: str | None = None,
    description: str | None = None,
    attendees: list[str] | None = None,
    account: str | None = None,
    calendar: str | None = None,
) -> dict[str, Any]:
    """
    Create an event in one of the user's own Google or CalDAV calendars.
    Attendees are listed on the event but are not sent an invitation.
    The event appears in organizer_upcoming a few seconds later.

    Args:
        title: The event title.
        start: ISO 8601 start, e.g. "2027-03-01T15:00" (read in the user's timezone
            unless it carries an offset) or "2027-03-01" for an all-day event.
        end: ISO 8601 end. Defaults to an hour after start; for an all-day event,
            the last day (inclusive), defaulting to the start day.
        all_day: Whether the event takes whole days rather than a time span.
        location: Where it happens.
        description: Notes for the event.
        attendees: Email addresses to list on the event.
        account: The calendar account's name or id, when the user has several.
        calendar: The calendar's name or id. Required when more than one writable
            calendar is available: the error lists the choices.

    Returns: {untrusted, id, account, calendar}: the provider's event id, and the
    account and calendar it went into. untrusted names the tag of the block
    holding the calendar's name, which its owner wrote.
    """
    user = get_mcp_current_user()
    if user is None or user.id is None:
        raise ValueError("Authentication required")
    event = NewEvent(
        title=title,
        start=parse_event_time(start, "start"),
        end=parse_event_time(end, "end") if end else None,
        all_day=all_day,
        location=location,
        description=description,
        attendees=attendees or [],
    )
    created = await asyncio.to_thread(create_calendar_event, user.id, event, account, calendar)
    tag = new_tag()
    return {"untrusted": preamble(tag)} | wrap_fields(tag, created, {"calendar"})
