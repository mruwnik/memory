"""API endpoints for availability polls (LettuceMeet-style scheduling).

Public endpoints for poll responses. Authenticated poll management is done
via MCP tools in memory.api.MCP.servers.polling.
"""

from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session as DBSession

from memory.api.auth import get_session_user
from memory.common.crypto import same_secret
from memory.common.db.connection import get_session
from memory.common.db.models import (
    AvailabilityPoll,
    AvailabilityPollPayload,
    PollResponse,
    PollAvailability,
    AvailabilityLevel,
    SlotAggregation,
)
from memory.common.db.models.users import hash_token
from memory.common.rate_limit import check_rate_limit_spec, rate_limit_key

router = APIRouter(prefix="/api/polls", tags=["polls"])

# Public poll endpoints (no auth) need DoS guards. The slug isn't a secret —
# it's typically shared via Slack/Discord/email — so anyone can spam responses
# unless we cap them. Per-request availability count is bounded so a single
# call can't insert thousands of rows; per-IP rate-limit bounds total writes.
MAX_POLL_AVAILABILITIES_PER_REQUEST = 200
# A respondent available throughout sends every slot, so no poll may offer more than one response holds.
MAX_POLL_SLOTS = MAX_POLL_AVAILABILITIES_PER_REQUEST
# Counting a poll's slots walks every slot of its range, so the range is bounded.
MAX_POLL_DAYS = 366
# Bounds a poll's rows, and so what its public pages read, whatever the senders' addresses.
MAX_POLL_RESPONSES = 300
POLL_RESPONSE_RATE_LIMIT = "10/minute"


def enforce_poll_response_rate_limit(request: Request, slug: str) -> None:
    """Per-(IP, slug) rate limit on public poll-response writes.

    Keyed on ``rate_limit_key``, which honors ``X-Forwarded-For`` only
    when the immediate TCP peer is in ``RATE_LIMIT_TRUSTED_PROXIES``, so a
    client rotating XFF can't mint a fresh bucket per request.
    """
    ip = rate_limit_key(request)
    if not check_rate_limit_spec(f"poll_resp:{ip}:{slug}", POLL_RESPONSE_RATE_LIMIT):
        raise HTTPException(
            status_code=429,
            detail="Too many poll responses. Please wait a minute and try again.",
        )


def reject_oversized_poll_request(data: "PollResponseRequest") -> None:
    if len(data.availabilities) > MAX_POLL_AVAILABILITIES_PER_REQUEST:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Too many availability slots: {len(data.availabilities)} "
                f"(max {MAX_POLL_AVAILABILITIES_PER_REQUEST})"
            ),
        )


# Request schemas


class AvailabilitySlot(BaseModel):
    """A single time slot selection (all times in UTC)."""

    slot_start: datetime
    slot_end: datetime
    availability_level: int = AvailabilityLevel.AVAILABLE.value


class PollResponseRequest(BaseModel):
    """Request to submit or update availability."""

    respondent_name: str | None = None
    respondent_email: str | None = None
    availabilities: list[AvailabilitySlot]


# Helper functions


def get_poll_by_slug_or_404(slug: str, db: DBSession) -> AvailabilityPoll:
    """Get a poll by its public slug, or raise 404."""
    poll = db.query(AvailabilityPoll).filter(AvailabilityPoll.slug == slug).first()
    if not poll:
        raise HTTPException(status_code=404, detail="Poll not found")
    return poll


def add_availabilities(
    response_id: int, 
    slots: list[AvailabilitySlot], 
    db: DBSession,
) -> None:
    """Add availability records for a response."""
    for slot in slots:
        db.add(PollAvailability(
            response_id=response_id,
            slot_start=slot.slot_start,
            slot_end=slot.slot_end,
            availability_level=slot.availability_level,
        ))


def poll_to_payload(poll: AvailabilityPoll) -> AvailabilityPollPayload:
    """Convert poll model to API payload."""
    return AvailabilityPollPayload(
        id=poll.id,
        slug=poll.slug,
        title=poll.title,
        description=poll.description,
        status=poll.status,
        datetime_start=poll.datetime_start,
        datetime_end=poll.datetime_end,
        slot_duration_minutes=poll.slot_duration_minutes,
        window_timezone=poll.window_timezone,
        window_start_hour=poll.window_start_hour,
        window_end_hour=poll.window_end_hour,
        response_count=poll.response_count,
        created_at=poll.created_at,
        closes_at=poll.closes_at,
        finalized_at=poll.finalized_at,
        finalized_time=poll.finalized_time,
    )


def in_daily_window(poll: AvailabilityPoll, slot_start: datetime, slot_end: datetime) -> bool:
    """Whether the slot lies within the poll's daily hours, on one local day."""
    if poll.window_timezone is None or poll.window_start_hour is None or poll.window_end_hour is None:
        return True
    zone = ZoneInfo(poll.window_timezone)
    start = ensure_utc(slot_start).astimezone(zone)
    end = ensure_utc(slot_end).astimezone(zone)
    if start.hour < poll.window_start_hour:
        return False
    if end.date() == start.date():
        return end.time() <= time(poll.window_end_hour % 24) or poll.window_end_hour == 24
    return (
        poll.window_end_hour == 24
        and end.date() == start.date() + timedelta(days=1)
        and end.time() == time(0)
    )


def offered_slot_count(poll: AvailabilityPoll, stop_after: int | None = None) -> int:
    """How many slots the poll offers, counting no further than one past `stop_after`."""
    step = timedelta(minutes=poll.slot_duration_minutes)
    start, end = ensure_utc(poll.datetime_start), ensure_utc(poll.datetime_end)
    count = 0
    while start + step <= end and (stop_after is None or count <= stop_after):
        count += in_daily_window(poll, start, start + step)
        start += step
    return count


def aggregate_availability(db: DBSession, poll: AvailabilityPoll) -> list[SlotAggregation]:
    """Aggregate availability across all responses for each time slot.

    Only slots the poll still offers count: answers saved before its length,
    range or daily hours changed are left out. Reads plain rows, not ORM objects.
    """
    slot_data: dict[tuple[datetime, datetime], dict[str, Any]] = defaultdict(
        lambda: {
            "available": 0,
            "if_needed": 0,
            "respondents": [],
        }
    )

    expected_duration_seconds = poll.slot_duration_minutes * 60
    poll_start = ensure_utc(poll.datetime_start)
    poll_end = ensure_utc(poll.datetime_end)

    answers = (
        db.query(
            PollResponse.respondent_name,
            PollAvailability.slot_start,
            PollAvailability.slot_end,
            PollAvailability.availability_level,
        )
        .join(PollAvailability, PollAvailability.response_id == PollResponse.id)
        .filter(PollResponse.poll_id == poll.id)
        .order_by(PollResponse.id)
    )
    for respondent_name, slot_start, slot_end, level in answers:
        # Skip slots that don't match the poll's configured duration
        slot_duration = (slot_end - slot_start).total_seconds()
        if slot_duration != expected_duration_seconds:
            continue

        # Skip misaligned slots (must start on valid boundary from poll start)
        offset_seconds = (ensure_utc(slot_start) - ensure_utc(poll.datetime_start)).total_seconds()
        if offset_seconds % expected_duration_seconds != 0:
            continue
        if not in_daily_window(poll, slot_start, slot_end):
            continue
        # The poll's range may have been narrowed since this answer
        if ensure_utc(slot_start) < poll_start or ensure_utc(slot_end) > poll_end:
            continue

        key = (slot_start, slot_end)
        if level == AvailabilityLevel.AVAILABLE.value:
            slot_data[key]["available"] += 1
            slot_data[key]["respondents"].append(respondent_name or "Anonymous")
        else:
            slot_data[key]["if_needed"] += 1

    result = []
    for (start, end), data in sorted(slot_data.items()):
        result.append(
            SlotAggregation(
                slot_start=start,
                slot_end=end,
                available_count=data["available"],
                if_needed_count=data["if_needed"],
                total_count=data["available"] + data["if_needed"],
                respondents=data["respondents"],
            )
        )

    return result


def ensure_utc(dt: datetime) -> datetime:
    """Normalize a datetime to UTC. Tz-naive datetimes are assumed to be UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def validate_slot(slot: AvailabilitySlot, poll: AvailabilityPoll) -> None:
    """Validate that a slot is within the poll's time window and has valid values."""
    slot_start = ensure_utc(slot.slot_start)
    slot_end = ensure_utc(slot.slot_end)
    poll_start = ensure_utc(poll.datetime_start)
    poll_end = ensure_utc(poll.datetime_end)

    # Ensure slot_start < slot_end
    if slot_start >= slot_end:
        raise HTTPException(
            status_code=400,
            detail="Slot start must be before slot end",
        )

    # Ensure slot is within poll's datetime range
    if slot_start < poll_start or slot_end > poll_end:
        raise HTTPException(
            status_code=400,
            detail=f"Slot {slot_start.isoformat()} is outside poll time range",
        )

    if not in_daily_window(poll, slot_start, slot_end):
        raise HTTPException(
            status_code=400,
            detail=f"Slot {slot_start.isoformat()} is outside the poll's daily hours",
        )

    # Validate slot duration matches poll configuration
    slot_duration = (slot_end - slot_start).total_seconds() / 60
    if slot_duration != poll.slot_duration_minutes:
        raise HTTPException(
            status_code=400,
            detail=f"Slot duration must be {poll.slot_duration_minutes} minutes, got {int(slot_duration)}",
        )

    # Validate slot starts on a valid boundary (aligned to slot duration from poll start)
    offset_from_start = (slot_start - poll_start).total_seconds() / 60
    if offset_from_start % poll.slot_duration_minutes != 0:
        raise HTTPException(
            status_code=400,
            detail=f"Slot must start on a {poll.slot_duration_minutes}-minute boundary from poll start",
        )

    # Validate availability level
    if slot.availability_level not in [AvailabilityLevel.AVAILABLE.value, AvailabilityLevel.IF_NEEDED.value]:
        raise HTTPException(
            status_code=400,
            detail="Invalid availability_level: must be 1 (available) or 2 (if needed)",
        )


MAX_NAME_LENGTH = 255

# RFC 5321 caps an email address (local-part + "@" + domain) at 254 chars.
# Anything longer is either malformed or a DoS / column-overflow attempt.
MAX_EMAIL_LENGTH = 254


def sanitize_name(name: str | None) -> str | None:
    """Trim and length-check a respondent name. It is stored as typed: the UI
    and MCP encode it where they show it, and an escaped copy would be escaped
    again on each edit."""
    if name is None:
        return None
    name = name.strip()
    if not name:
        return None
    if len(name) > MAX_NAME_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Name must be {MAX_NAME_LENGTH} characters or less",
        )
    return name


def sanitize_email(email: str | None) -> str | None:
    """Sanitize respondent email: trim, length-cap, reject smuggling characters.

    The poll respond endpoints are public (no auth), so this field is a
    PII / DoS / injection sink (CWE-20, CWE-79): enforce a length ceiling
    well below the column limit and reject characters no address needs.

    No structural email parsing happens here: RFC-5321/5322 addresses
    are notoriously hard to parse (quoted local-parts, IP-literal hosts,
    bracketed-domain forms, IDN punycode) and any homegrown check
    rejects valid input or accepts invalid input. The threats we
    actually defend against — DoS via huge bodies, header-injection via
    CR/LF, stored-XSS via HTML metacharacters — are covered by the
    length cap and the character rejects below; the structural validity
    of the address is the operator's problem, not this endpoint's.
    """
    if email is None:
        return None
    email = email.strip()
    if not email:
        return None
    if len(email) > MAX_EMAIL_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Email must be {MAX_EMAIL_LENGTH} characters or less",
        )
    # Reject control chars, whitespace, and CRLF — the latter is a header-
    # injection vector if the value ever flows into an outbound mail header.
    if any(c.isspace() or ord(c) < 0x20 for c in email):
        raise HTTPException(
            status_code=400,
            detail="Email contains invalid whitespace or control characters",
        )
    # None of these are valid in an RFC-5321 addr-spec.
    if any(c in "<>&\"'" for c in email):
        raise HTTPException(
            status_code=400,
            detail="Email contains invalid HTML metacharacters",
        )
    return email


def deduplicate_slots(slots: list[AvailabilitySlot]) -> list[AvailabilitySlot]:
    """Remove duplicate slots, keeping the first occurrence of each time range."""
    seen: set[tuple[datetime, datetime]] = set()
    result = []
    for slot in slots:
        key = (slot.slot_start, slot.slot_end)
        if key not in seen:
            seen.add(key)
            result.append(slot)
    return result


# Public endpoints (no auth required)


@router.get("/respond/{slug}")
def get_poll_for_response(
    slug: str,
    db: DBSession = Depends(get_session),
) -> AvailabilityPollPayload:
    """Get poll details for responding (public, no auth)."""
    poll = get_poll_by_slug_or_404(slug, db)
    return poll_to_payload(poll)


@router.post("/respond/{slug}")
def submit_response(
    slug: str,
    data: PollResponseRequest,
    request: Request,
    db: DBSession = Depends(get_session),
) -> dict:
    """Submit availability for a poll (public, no auth)."""
    enforce_poll_response_rate_limit(request, slug)
    reject_oversized_poll_request(data)

    poll = get_poll_by_slug_or_404(slug, db)

    if not poll.is_open:
        raise HTTPException(status_code=400, detail="Poll is closed")
    if poll.response_count >= MAX_POLL_RESPONSES:
        raise HTTPException(
            status_code=409, detail=f"This poll has reached its limit of {MAX_POLL_RESPONSES} responses"
        )

    # Sanitize name and email (public endpoint — must validate strictly)
    sanitized_name = sanitize_name(data.respondent_name)
    sanitized_email = sanitize_email(data.respondent_email)

    # Deduplicate and validate all slots
    unique_slots = deduplicate_slots(data.availabilities)
    for slot in unique_slots:
        validate_slot(slot, poll)

    response = PollResponse(
        poll_id=poll.id,
        respondent_name=sanitized_name,
        respondent_email=sanitized_email,
    )
    db.add(response)
    db.flush()

    add_availabilities(response.id, unique_slots, db)

    db.commit()
    db.refresh(response)

    return {
        "response_id": response.id,
        "edit_token": response.edit_token,
        "status": "created",
    }


@router.get("/respond/{slug}/response")
def get_response_by_token(
    slug: str,
    x_edit_token: str = Header(..., alias="X-Edit-Token"),
    db: DBSession = Depends(get_session),
) -> dict:
    """Get a response by its edit token (for pre-populating edit form)."""
    poll = get_poll_by_slug_or_404(slug, db)
    
    response = (
        db.query(PollResponse)
        .filter(PollResponse.poll_id == poll.id, PollResponse.edit_token_hash == hash_token(x_edit_token))
        .first()
    )
    
    if not response:
        raise HTTPException(status_code=404, detail="Response not found")
    
    return {
        "response_id": response.id,
        "respondent_name": response.respondent_name,
        "respondent_email": response.respondent_email,
        "availabilities": [
            {
                "slot_start": a.slot_start.isoformat(),
                "slot_end": a.slot_end.isoformat(),
                "availability_level": a.availability_level,
            }
            for a in response.availabilities
        ],
    }


@router.put("/respond/{slug}/{response_id}")
def update_response(
    slug: str,
    response_id: int,
    data: PollResponseRequest,
    request: Request,
    x_edit_token: str = Header(..., alias="X-Edit-Token"),
    db: DBSession = Depends(get_session),
) -> dict:
    """Update an existing response (requires X-Edit-Token header)."""
    enforce_poll_response_rate_limit(request, slug)
    reject_oversized_poll_request(data)

    poll = get_poll_by_slug_or_404(slug, db)

    response = db.get(PollResponse, response_id)

    if not response or response.poll_id != poll.id:
        raise HTTPException(status_code=404, detail="Response not found")

    if not same_secret(response.edit_token_hash, hash_token(x_edit_token)):
        raise HTTPException(status_code=403, detail="Invalid edit token")

    if not poll.is_open:
        raise HTTPException(status_code=400, detail="Poll is closed")

    # Deduplicate and validate all slots
    unique_slots = deduplicate_slots(data.availabilities)
    for slot in unique_slots:
        validate_slot(slot, poll)

    # Update respondent info with sanitization
    if data.respondent_name is not None:
        response.respondent_name = sanitize_name(data.respondent_name)
    if data.respondent_email is not None:
        response.respondent_email = sanitize_email(data.respondent_email)

    # Replace availabilities atomically using bulk delete
    db.query(PollAvailability).filter(PollAvailability.response_id == response.id).delete()
    add_availabilities(response.id, unique_slots, db)

    response.updated_at = datetime.now(timezone.utc)
    db.commit()

    return {"status": "updated"}


@router.get("/respond/{slug}/results")
def get_poll_results(
    slug: str,
    request: Request,
    db: DBSession = Depends(get_session),
) -> dict:
    """Get aggregated poll results (public); is_owner tells the frontend whether to show management."""
    poll = get_poll_by_slug_or_404(slug, db)
    viewer = get_session_user(request, db)
    aggregated = aggregate_availability(db, poll)

    # Find best slots (most available respondents)
    if aggregated:
        max_available = max(s.available_count for s in aggregated)
        best_slots = [s for s in aggregated if s.available_count == max_available]
    else:
        best_slots = []

    return {
        "poll": poll_to_payload(poll),
        "response_count": poll.response_count,
        "aggregated": [s.model_dump() for s in aggregated],
        "best_slots": [s.model_dump() for s in best_slots],
        "is_owner": viewer is not None and viewer.id == poll.user_id,
    }
