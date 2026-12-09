"""
MCP subserver for availability polling tools (LettuceMeet-style meeting scheduling).
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Literal, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastmcp import FastMCP

from memory.agents.subscription_input import new_tag, preamble, untrusted_value, wrap_fields
from memory.api.MCP.access import get_mcp_current_user
from memory.api.MCP.visibility import READ_ONLY, require_scopes, visible_when, writes
from memory.common.dates import parse_iso_datetime_utc
from memory.common.db.connection import make_session
from memory.common.scopes import SCOPE_POLLING, SCOPE_POLLING_WRITE
from memory.common.db.models import (
    AvailabilityPoll,
    PollStatus,
)
from memory.common.db.models.polls import SlotAggregation
from memory.api.polls import (
    MAX_POLL_DAYS,
    MAX_POLL_SLOTS,
    poll_to_payload,
    aggregate_availability,
    offered_slot_count,
)

logger = logging.getLogger(__name__)

polling_mcp = FastMCP("memory-polling")

# Poll fields their creator wrote; respondents' names come from anyone with the link.
POLL_TEXT_FIELDS = frozenset({"title", "description"})


def wrapped_poll(tag: str, poll: AvailabilityPoll) -> dict:
    return wrap_fields(tag, poll_to_payload(poll).model_dump(), POLL_TEXT_FIELDS)


def wrapped_slot(tag: str, poll_id: int, slot: SlotAggregation) -> dict:
    data = slot.model_dump()
    return data | {"respondents": untrusted_value(tag, poll_id, "respondents", data["respondents"])}


def get_current_user_id() -> int:
    """Get the current user ID from the MCP access token."""
    user = get_mcp_current_user()
    if not user or user.id is None:
        raise ValueError("Not authenticated")
    return user.id


def parse_datetime(s: str | None) -> datetime | None:
    """Parse ISO datetime string with UTC normalization.

    Thin wrapper around :func:`memory.common.dates.parse_iso_datetime_utc`
    that raises rather than returning None when the input is bad —
    polling-tool callers want the noisy failure (it surfaces at the MCP
    boundary as a tool-call error).
    """
    if not s:
        return None
    dt = parse_iso_datetime_utc(s)
    if dt is None:
        raise ValueError(f"Invalid datetime format: {s}")
    return dt


def set_daily_window(
    poll: AvailabilityPoll, zone: str | None, start_hour: int | None, end_hour: int | None
) -> None:
    zone = zone if zone is not None else poll.window_timezone
    start_hour = start_hour if start_hour is not None else poll.window_start_hour
    end_hour = end_hour if end_hour is not None else poll.window_end_hour
    if zone is None or start_hour is None or end_hour is None:
        raise ValueError("window_timezone, window_start_hour and window_end_hour go together")
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"Unknown window_timezone: {zone}")
    if not 0 <= start_hour < end_hour <= 24:
        raise ValueError("window hours need 0 <= window_start_hour < window_end_hour <= 24")
    poll.window_timezone, poll.window_start_hour, poll.window_end_hour = zone, start_hour, end_hour


@polling_mcp.tool(annotations=writes(destructive=True, idempotent=False))
@visible_when(require_scopes(SCOPE_POLLING_WRITE))
async def upsert_poll(
    poll_id: int | None = None,
    title: str | None = None,
    datetime_start: str | None = None,
    datetime_end: str | None = None,
    slot_duration: Literal[15, 30, 60] | None = None,
    description: str | None = None,
    closes_at: str | None = None,
    status: Literal["open", "closed", "finalized", "cancelled"] | None = None,
    finalized_time: str | None = None,
    window_timezone: str | None = None,
    window_start_hour: int | None = None,
    window_end_hour: int | None = None,
) -> dict:
    """
    Create or update an availability poll.

    If poll_id is None, creates a new poll (title and datetime fields required).
    If poll_id is provided, updates the existing poll (only provided fields are updated).

    Use status="closed" to close a poll, status="finalized" with finalized_time
    to finalize it, or status="cancelled" to cancel it. Fields left out or null
    are unchanged; description="" clears the description, closes_at can't be cleared. Changing the
    range drops responses for slots outside the new one from the results.

    All datetimes should be in ISO format with UTC timezone (e.g., "2026-01-15T09:00:00Z").
    The client is responsible for timezone conversion when displaying to users.

    Args:
        poll_id: Poll ID to update (None to create new)
        title: Poll title (required for create)
        datetime_start: Start of poll window in UTC ISO format (required for create)
        datetime_end: End of poll window in UTC ISO format (required for create)
        slot_duration: Slot duration in minutes (default 30 for create; fixed once the poll has responses)
        description: Optional description
        closes_at: Optional deadline in UTC ISO datetime format
        status: Poll status (open/closed/finalized/cancelled)
        finalized_time: Chosen meeting time in UTC, within the poll's range. Required
            to finalize; a poll already finalized keeps its time if it is left out.
        window_timezone: IANA zone of the daily hours, e.g. "Europe/Warsaw"
        window_start_hour: First hour (0-23) offered on each day, in window_timezone
        window_end_hour: Hour (1-24) each day's slots end by, in window_timezone.
            Give all three window fields to offer only those hours each day;
            without them every slot from datetime_start to datetime_end is offered.

    Returns: Poll details including id, slug (for sharing), and configuration.
    """
    user_id = get_current_user_id()

    with make_session() as session:
        # Fetch existing or create new
        if poll_id:
            poll = session.get(AvailabilityPoll, poll_id)
            if not poll or poll.user_id != user_id:
                raise ValueError(f"Poll {poll_id} not found")
        else:
            # Creating new - validate required fields
            if not title or not datetime_start or not datetime_end:
                raise ValueError("title, datetime_start, and datetime_end required to create poll")
            poll = AvailabilityPoll(user_id=user_id)
            session.add(poll)

        # Update fields (use provided values, or keep existing for updates)
        if title is not None:
            poll.title = title
        if description is not None:
            poll.description = description
        if datetime_start is not None:
            poll.datetime_start = cast(datetime, parse_datetime(datetime_start))
        if datetime_end is not None:
            poll.datetime_end = cast(datetime, parse_datetime(datetime_end))
        if slot_duration is not None:
            # Results count only slots of the poll's length, so a change would drop every existing answer.
            if poll_id and slot_duration != poll.slot_duration_minutes and poll.response_count:
                raise ValueError("slot_duration can't change once a poll has responses")
            poll.slot_duration_minutes = slot_duration
        elif poll_id is None:
            poll.slot_duration_minutes = 30  # Default for new polls
        if closes_at is not None:
            poll.closes_at = parse_datetime(closes_at)
        if window_timezone is not None or window_start_hour is not None or window_end_hour is not None:
            set_daily_window(poll, window_timezone, window_start_hour, window_end_hour)

        # Validate datetime range and slot configuration
        if poll.datetime_start and poll.datetime_end:
            if poll.datetime_start >= poll.datetime_end:
                raise ValueError("datetime_start must be before datetime_end")

            # Validate poll has at least one valid slot
            duration_minutes = (poll.datetime_end - poll.datetime_start).total_seconds() / 60
            if duration_minutes < poll.slot_duration_minutes:
                raise ValueError(
                    f"Poll duration ({int(duration_minutes)} min) must be at least "
                    f"one slot duration ({poll.slot_duration_minutes} min)"
                )
            # Checked only when the grid changes, so an older, larger poll can still be renamed or closed.
            grid_changed = any(v is not None for v in (
                datetime_start, datetime_end, slot_duration, window_timezone, window_start_hour, window_end_hour,
            ))
            if grid_changed and poll.datetime_end - poll.datetime_start > timedelta(days=MAX_POLL_DAYS):
                raise ValueError(f"A poll can run for at most {MAX_POLL_DAYS} days")
            slots = offered_slot_count(poll, stop_after=MAX_POLL_SLOTS) if grid_changed else None
            if slots is not None and slots > MAX_POLL_SLOTS:
                raise ValueError(
                    f"The poll would offer more than {MAX_POLL_SLOTS} time slots, more than one "
                    "response can hold. Shorten its dates or daily hours, or use longer slots."
                )
            if slots == 0:
                raise ValueError(
                    "The poll offers no time slots: none fits inside its daily hours. "
                    "Widen the hours or start the dates on the hour."
                )

        if finalized_time is not None and status != "finalized":
            raise ValueError('finalized_time needs status="finalized"')
        if status == "finalized":
            finalize(poll, finalized_time)
        elif status == "closed":
            poll.status = PollStatus.CLOSED.value
        elif status == "open":
            poll.status = PollStatus.OPEN.value
            # Clear finalized fields when reopening
            poll.finalized_at = None
            poll.finalized_time = None
        elif status == "cancelled":
            poll.status = PollStatus.CANCELLED.value

        session.commit()
        session.refresh(poll)

        result = poll_to_payload(poll).model_dump()
        result["share_url"] = f"/polls/respond/{poll.slug}"
        result["results_url"] = f"/polls/results/{poll.slug}"
        return result


def finalize(poll: AvailabilityPoll, finalized_time: str | None) -> None:
    """Fix the poll's meeting time. Without a time, a finalized poll keeps its own, so an
    edit that resends the status doesn't move the meeting."""
    if finalized_time is None:
        if poll.status != PollStatus.FINALIZED.value:
            raise ValueError("finalized_time is required to finalize a poll")
        return
    chosen = cast(datetime, parse_datetime(finalized_time))
    if not poll.datetime_start <= chosen < poll.datetime_end:
        raise ValueError("finalized_time must fall within the poll's window")
    poll.status = PollStatus.FINALIZED.value
    poll.finalized_at = datetime.now(timezone.utc)
    poll.finalized_time = chosen


@polling_mcp.tool(annotations=READ_ONLY)
@visible_when(require_scopes(SCOPE_POLLING))
async def list_polls(
    status: Literal["open", "closed", "finalized", "cancelled"] | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """
    List availability polls created by the current user.

    Args:
        status: Filter by status (open, closed, finalized, cancelled). Default: all
        limit: Maximum number of polls to return (default 50, max 200)
        offset: Number of polls to skip (default 0)

    Returns: {"untrusted": how to read the text blocks, "polls": [...]}, each poll
    with id, slug, title, status, response_count, etc.
    """
    limit = min(max(limit, 1), 200)
    offset = max(offset, 0)
    user_id = get_current_user_id()

    with make_session() as session:
        query = session.query(AvailabilityPoll).filter(
            AvailabilityPoll.user_id == user_id
        )

        if status:
            query = query.filter(AvailabilityPoll.status == status)

        query = query.order_by(AvailabilityPoll.created_at.desc())
        polls = query.offset(offset).limit(limit).all()

        tag = new_tag()
        return {"untrusted": preamble(tag), "polls": [wrapped_poll(tag, p) for p in polls]}


@polling_mcp.tool(annotations=writes(destructive=True, idempotent=True))
@visible_when(require_scopes(SCOPE_POLLING_WRITE))
async def delete_poll(poll_id: int) -> dict:
    """
    Delete an availability poll permanently.

    This removes the poll and all associated responses from the database.
    This action cannot be undone.

    Args:
        poll_id: The poll ID to delete

    Returns: Confirmation of deletion with poll_id.
    """
    user_id = get_current_user_id()

    with make_session() as session:
        poll = session.get(AvailabilityPoll, poll_id)
        if not poll or poll.user_id != user_id:
            raise ValueError(f"Poll {poll_id} not found")

        poll_title = poll.title
        session.delete(poll)
        session.commit()

        return {
            "deleted": True,
            "poll_id": poll_id,
            "title": poll_title,
        }


@polling_mcp.tool(annotations=READ_ONLY)
@visible_when(require_scopes(SCOPE_POLLING))
async def fetch(poll_id: int | None = None, slug: str | None = None) -> dict:
    """
    Get poll details and aggregated results by ID or slug.

    Shows which time slots have the most availability and who is available.
    Use poll_id to get your own polls, or slug to get any poll publicly.

    Args:
        poll_id: The poll ID (requires ownership)
        slug: The poll's public slug, for any poll (still needs a signed-in caller)

    Returns: Poll details with aggregated availability per slot and best_slots, up to
    5 of the slots most respondents can make; the poll's title and description and
    respondents' names are in untrusted blocks.
    """
    if poll_id is None and slug is None:
        raise ValueError("Must provide either poll_id or slug")
    if poll_id is not None and slug is not None:
        raise ValueError("Cannot provide both poll_id and slug")

    user_id = get_current_user_id()

    with make_session() as session:
        if poll_id is not None:
            poll = session.get(AvailabilityPoll, poll_id)
            if not poll or poll.user_id != user_id:
                raise ValueError(f"Poll {poll_id} not found")
        else:
            poll = (
                session.query(AvailabilityPoll)
                .filter(AvailabilityPoll.slug == slug)
                .first()
            )
            if not poll:
                raise ValueError(f"Poll with slug '{slug}' not found")

        aggregated = aggregate_availability(session, poll)

        # Find best slots
        if aggregated:
            max_available = max(s.available_count for s in aggregated)
            best_slots = [s for s in aggregated if s.available_count == max_available]
        else:
            best_slots = []

        tag = new_tag()
        return {
            "untrusted": preamble(tag),
            "poll": wrapped_poll(tag, poll),
            "response_count": poll.response_count,
            "aggregated": [wrapped_slot(tag, poll.id, s) for s in aggregated],
            "best_slots": [wrapped_slot(tag, poll.id, s) for s in best_slots[:5]],
        }


