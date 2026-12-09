"""Celery tasks for calendar syncing (CalDAV, Google Calendar)."""

import hashlib
import itertools
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, NamedTuple, NotRequired, TypedDict, cast

from caldav.collection import Calendar
from caldav.davclient import DAVClient
from caldav.lib import error as caldav_error
from googleapiclient.discovery import build
from sqlalchemy import and_, or_, select
import httpx
import recurring_ical_events

from memory.common.calendar import (
    MAX_SYNC_WINDOW_DAYS,
    CheckTimedOut,
    check_recurrence,
    interrupt_after,
    strip_rrule_prefix,
)
from memory.common.celery_app import (
    SYNC_CALENDAR_ACCOUNT,
    SYNC_CALENDAR_EVENT,
    app,
)
from memory.common.db.connection import DBSession, make_session, released
from memory.common.db.models import CalendarEvent
from memory.common.db.models.sources import CalendarAccount, GoogleAccount
from memory.parsers.google_drive import refresh_credentials
from memory.common.content_processing import (
    clear_item_chunks,
    create_task_result,
    process_content_item,
)
from memory.common.dates import as_utc
from memory.common.jobs import tracked_task
from memory.common.people import link_people, reconcile_people
from memory.workers.caldav_session import (
    CALDAV_TIMEOUT_SEC,
    CalDAVDeadlineExceeded,
    pin_session,
)

logger = logging.getLogger(__name__)

# URI schemes are case-insensitive, and Exchange writes MAILTO:
MAILTO = re.compile(r"^mailto:", re.IGNORECASE)
# Bounds on what one account's sync may cost the shared worker. Past any of
# them the fetch is incomplete, so nothing unread is judged deleted.
CALDAV_SYNC_SECONDS = 300
# A series past this many occurrences in the window keeps its first ones: a
# FREQ=SECONDLY rule would otherwise expand to millions in the worker
MAX_SERIES_OCCURRENCES = 1000
# Reaching the window walks a rule from its DTSTART, so an old SECONDLY rule
# costs minutes of CPU before its first occurrence; anyone can send one
SERIES_EXPANSION_SECONDS = 1.0
CALDAV_MAX_CALENDARS = 100
MAX_SYNC_EVENTS = 20_000
UNTITLED_EVENT = "Untitled Event"


class EventData(TypedDict):
    """Structured event data for calendar sync."""

    title: str
    start_time: datetime
    end_time: NotRequired[datetime | None]
    all_day: NotRequired[bool]
    description: NotRequired[str]
    location: NotRequired[str | None]
    external_id: NotRequired[str | None]
    # The calendar this copy was read from
    calendar_id: NotRequired[str | None]
    # Every calendar of the account the event was read from (see one_per_event)
    calendar_ids: NotRequired[list[str]]
    calendar_name: NotRequired[str]
    recurrence_rule: NotRequired[str | None]
    attendees: NotRequired[list[str]]
    meeting_link: NotRequired[str | None]


class FetchedEvents(NamedTuple):
    events: list[EventData]
    # Every calendar the account syncs was read in full.
    complete: bool
    # Calendars read in full: one that didn't return a stored event no longer
    # holds it (deleted, cancelled or moved upstream).
    calendars: frozenset[str] = frozenset()


# -----------------------------------------------------------------------------
# Helper functions
# -----------------------------------------------------------------------------


def vevent_value(component: Any, attr: str, default: Any = None) -> Any:
    """A VEVENT property's value: the date or datetime of a date property."""
    value = component.get(attr)
    if value is None:
        return default
    return value.dt if hasattr(value, "dt") else value


def _create_event_hash(account_id: int, event_data: EventData) -> bytes:
    """Create a hash for deduplication based on event content.

    Includes external_id to distinguish recurring events with same content,
    and the account: sha256 is unique across all items, and every invitee's
    account holds its own copy of a shared event.
    """
    content = (
        f"{account_id}:"
        f"{event_data.get('external_id', '')}"
        f"{event_data.get('title', '')}"
        f"{event_data.get('start_time', '')}"
        f"{event_data.get('description', '')}"
    )
    return hashlib.sha256(content.encode()).digest()


def _serialize_event_data(event_data: EventData) -> dict[str, Any]:
    """Serialize event data for Celery task passing (datetime -> ISO string)."""
    serialized: dict[str, Any] = dict(event_data)
    if isinstance(serialized.get("start_time"), datetime):
        serialized["start_time"] = serialized["start_time"].isoformat()
    if isinstance(serialized.get("end_time"), datetime):
        serialized["end_time"] = serialized["end_time"].isoformat()
    return serialized


def _deserialize_event_data(data: dict[str, Any]) -> EventData:
    """Deserialize event data from Celery task (ISO string -> datetime)."""
    result = dict(data)
    if isinstance(result.get("start_time"), str):
        result["start_time"] = datetime.fromisoformat(result["start_time"])
    if isinstance(result.get("end_time"), str):
        result["end_time"] = datetime.fromisoformat(result["end_time"])
    return cast(EventData, result)


def _ensure_timezone(dt: datetime | None) -> datetime | None:
    """Ensure datetime has timezone info, defaulting to UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def event_metadata(event_data: EventData) -> dict[str, Any]:
    """The attendees and meeting link, leaving out what the event lacks."""
    metadata: dict[str, Any] = {}
    if attendees := event_data.get("attendees"):
        metadata["attendees"] = attendees
    if meeting_link := event_data.get("meeting_link"):
        metadata["meeting_link"] = meeting_link
    return metadata


def _create_calendar_event(
    account: CalendarAccount, event_data: EventData
) -> CalendarEvent:
    """Create a CalendarEvent model from parsed event data."""
    account_tags = cast(list[str], account.tags) or []

    check = check_recurrence(event_data.get("recurrence_rule"), event_data["start_time"])
    return CalendarEvent(
        modality="calendar",
        sha256=_create_event_hash(cast(int, account.id), event_data),
        content=event_data.get("description", ""),
        event_title=event_data["title"],
        start_time=event_data["start_time"],
        end_time=event_data.get("end_time"),
        all_day=event_data.get("all_day", False),
        location=event_data.get("location"),
        recurrence_rule=event_data.get("recurrence_rule"),
        recurrence_expandable=check.expandable,
        recurrence_cost_ms=check.cost_ms,
        calendar_account_id=account.id,
        calendar_ids=sorted(event_data.get("calendar_ids", [])),
        calendar_name=event_data.get("calendar_name"),
        external_id=event_data.get("external_id"),
        event_metadata=event_metadata(event_data),
        tags=account_tags,
    )


def _update_existing_event(existing: CalendarEvent, event_data: EventData) -> None:
    """Update an existing CalendarEvent with new data."""
    rule = event_data.get("recurrence_rule")
    if (
        rule != existing.recurrence_rule
        or event_data["start_time"] != existing.start_time
        or (rule and existing.recurrence_expandable is None)
        or (rule and existing.recurrence_expandable and existing.recurrence_cost_ms is None)
    ):
        check = check_recurrence(rule, event_data["start_time"])
        existing.recurrence_expandable = check.expandable
        existing.recurrence_cost_ms = check.cost_ms
    existing.event_title = event_data["title"]
    existing.start_time = event_data["start_time"]
    existing.end_time = event_data.get("end_time")
    existing.all_day = event_data.get("all_day", False)
    existing.location = event_data.get("location")
    existing.content = event_data.get("description", "")
    existing.recurrence_rule = event_data.get("recurrence_rule")
    # A new dict: the column isn't mutation-tracked, so an edited one isn't saved
    existing.event_metadata = event_metadata(event_data)


# -----------------------------------------------------------------------------
# CalDAV parsing
# -----------------------------------------------------------------------------


def parse_vevent(
    component: Any, calendar_id: str, calendar_name: str, external_id: str | None, zone: str = "UTC"
) -> EventData:
    """One VEVENT (a single event or one occurrence of a series) as EventData.

    A floating time (no TZID, no Z) means the wall clock wherever the user is,
    so it is read in their ``zone``."""
    dtstart = vevent_value(component, "dtstart")
    dtend = vevent_value(component, "dtend")

    if dtstart is None:
        raise ValueError("Calendar event missing required start time (dtstart)")

    # All-day events use date objects, timed events use datetime
    all_day = not hasattr(dtstart, "hour")

    if all_day:
        start_time = datetime.combine(dtstart, datetime.min.time()).replace(
            tzinfo=timezone.utc
        )
        end_time = (
            datetime.combine(dtend, datetime.min.time()).replace(tzinfo=timezone.utc)
            if dtend
            else None
        )
    else:
        start_time = as_utc(dtstart, zone)
        end_time = as_utc(dtend, zone) if dtend else None

    raw_attendees = component.get("attendee") or []
    attendee_list = raw_attendees if isinstance(raw_attendees, list) else [raw_attendees]

    return EventData(
        title=str(vevent_value(component, "summary", UNTITLED_EVENT)),
        start_time=start_time,
        end_time=end_time,
        all_day=all_day,
        description=str(vevent_value(component, "description", "")),
        location=vevent_value(component, "location"),
        external_id=external_id,
        calendar_id=calendar_id,
        calendar_name=calendar_name,
        recurrence_rule=None,
        attendees=[MAILTO.sub("", str(a)).strip() for a in attendee_list],
    )


def occurrence_id(uid: str, recurrence_id: Any) -> str:
    """A series occurrence's id: its UID and its original slot, in UTC like
    Google's instance ids, so a moved occurrence keeps its id."""
    if not hasattr(recurrence_id, "hour"):
        return f"{uid}_{recurrence_id:%Y%m%d}"
    slot = _ensure_timezone(recurrence_id) or recurrence_id
    return f"{uid}_{slot.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}"


def caldav_object_events(
    obj: Any, calendar_name: str, calendar_id: str, since: datetime, until: datetime, zone: str = "UTC"
) -> list[EventData]:
    """The events of one CalDAV object in the window.

    A recurring series (RRULE or RDATE on its master, EXDATEs, overridden
    occurrences sharing its UID) is expanded into its occurrences in their own
    time zone, at most MAX_SERIES_OCCURRENCES of them, as Google's
    singleEvents does, so a stored event is always one occurrence. Expanding
    raises CheckTimedOut past SERIES_EXPANSION_SECONDS.
    """
    ical = obj.icalendar_instance
    vevents = [c for c in ical.walk() if c.name == "VEVENT"]
    if not vevents:
        return []
    uid = vevents[0].get("uid")
    recurring = any(
        c.get("rrule") or c.get("rdate") or c.get("recurrence-id") for c in vevents
    )
    # Some exporters omit the UID: such an event is named by its content, so an
    # edit upstream gives it a new id and the old one is judged stale
    event_id = str(uid) if uid else uidless_id(vevents)
    if not recurring:
        return [parse_vevent(vevents[0], calendar_id, calendar_name, event_id, zone)]

    with interrupt_after(SERIES_EXPANSION_SECONDS):
        occurrences = list(
            itertools.islice(
                itertools.takewhile(
                    lambda c: occurrence_start(c) < until,
                    recurring_ical_events.of(ical).after(since),
                ),
                MAX_SERIES_OCCURRENCES + 1,
            )
        )
    if len(occurrences) > MAX_SERIES_OCCURRENCES:
        logger.warning("A CalDAV series has over %d occurrences in the window", MAX_SERIES_OCCURRENCES)
    return [
        parse_vevent(
            c,
            calendar_id,
            calendar_name,
            occurrence_id(event_id, vevent_value(c, "recurrence-id") or vevent_value(c, "dtstart")),
            zone,
        )
        for c in occurrences[:MAX_SERIES_OCCURRENCES]
    ]


# Servers rewrite these without the event changing
VOLATILE_PROPERTIES = frozenset({b"DTSTAMP", b"LAST-MODIFIED", b"SEQUENCE", b"CREATED"})


def uidless_id(vevents: list[Any]) -> str:
    lines = (
        line
        for c in vevents
        for line in c.to_ical().splitlines()
        if re.split(rb"[;:]", line, maxsplit=1)[0] not in VOLATILE_PROPERTIES
    )
    return "nouid-" + hashlib.sha256(b"\n".join(lines)).hexdigest()[:32]


def occurrence_start(component: Any) -> datetime:
    start = vevent_value(component, "dtstart")
    if not hasattr(start, "hour"):
        return datetime.combine(start, datetime.min.time()).replace(tzinfo=timezone.utc)
    return _ensure_timezone(start) or start


class CalDAVSyncError(Exception):
    """A failed CalDAV fetch. Its text is shown to the account's owner, so it
    never carries the server's response or a URL the server named; the
    original exception is chained for the logs."""


def caldav_error_text(exc: Exception) -> str:
    if isinstance(exc, CalDAVDeadlineExceeded):
        return "The CalDAV server took too long to answer"
    if isinstance(exc, caldav_error.AuthorizationError):
        return "The CalDAV server refused the username or password"
    if isinstance(exc, httpx.TransportError):
        return "Could not reach the CalDAV server"
    return "The CalDAV server's response could not be used"


def fetch_caldav_events(
    url: str,
    username: str,
    password: str,
    calendar_ids: list[str],
    since: datetime,
    until: datetime,
    zone: str = "UTC",
) -> FetchedEvents:
    """Fetch events from a CalDAV server, raising CalDAVSyncError on failure."""
    try:
        return read_caldav_events(url, username, password, calendar_ids, since, until, zone)
    except Exception as e:
        raise CalDAVSyncError(caldav_error_text(e)) from e


def read_caldav_events(
    url: str,
    username: str,
    password: str,
    calendar_ids: list[str],
    since: datetime,
    until: datetime,
    zone: str = "UTC",
) -> FetchedEvents:
    """Fetch events from a CalDAV server within the specified date range.

    The server returns each object with an event in the range, a series with
    its rule and exceptions intact; caldav_object_events expands it here, so
    the expansion is bounded.

    A calendar or event that fails to load is skipped and leaves that calendar
    out of the result's fully read ``calendars``. The result is complete only
    if every listed calendar the account syncs was read in full, at least one,
    within CALDAV_MAX_CALENDARS and MAX_SYNC_EVENTS. A configured calendar the
    server no longer lists was deleted. Past
    CALDAV_SYNC_SECONDS the fetch raises CalDAVDeadlineExceeded.
    """
    client = DAVClient(
        url=url,
        username=username,
        password=password,
        timeout=int(CALDAV_TIMEOUT_SEC),
        # Discovery would make requests outside the pinned session.
        enable_rfc6764=False,
    )
    deadline = time.monotonic() + CALDAV_SYNC_SECONDS
    principal = pin_session(client, deadline=deadline).principal()
    events: list[EventData] = []
    read: set[str] = set()
    complete = True

    # caldav annotates calendars() as `list | Coroutine` to support sync+async
    # callers; we use the sync client so the runtime value is always a list.
    for calendar in cast(list[Calendar], principal.calendars()):
        calendar_name = calendar.name or "Unknown"
        calendar_id = str(calendar.id)

        if calendar_ids and calendar_id not in calendar_ids:
            continue
        if len(read) >= CALDAV_MAX_CALENDARS or len(events) >= MAX_SYNC_EVENTS:
            complete = False
            break

        try:
            objects = cast(
                list[Any], calendar.search(start=since, end=until, event=True, expand=False)
            )
        except Exception:
            # caldav may wrap the session's exception, so test the clock itself
            if time.monotonic() > deadline:
                raise CalDAVDeadlineExceeded()
            logger.exception("Unable to fetch events from a CalDAV calendar")
            complete = False
            continue

        calendar_complete = True
        for obj in objects:
            if time.monotonic() > deadline:
                raise CalDAVDeadlineExceeded()
            try:
                events.extend(caldav_object_events(obj, calendar_name, calendar_id, since, until, zone))
            except CheckTimedOut:
                # Left unread, so the calendar isn't judged for stale events
                logger.warning("A CalDAV series took too long to expand; skipped")
                calendar_complete = False
            except Exception:
                logger.exception("Unable to parse a CalDAV event")
                calendar_complete = False
        if calendar_complete:
            read.add(calendar_id)
        complete = complete and calendar_complete

    if len(events) > MAX_SYNC_EVENTS:
        logger.warning("A CalDAV account has over %d events in its window", MAX_SYNC_EVENTS)
        return FetchedEvents(events[:MAX_SYNC_EVENTS], False)
    complete = complete and bool(read)
    return FetchedEvents(events, complete, frozenset(read))


# -----------------------------------------------------------------------------
# Google Calendar parsing
# -----------------------------------------------------------------------------


def google_rrule(recurrence: list[str]) -> str | None:
    """The first RRULE value among a Google event's recurrence lines.

    The list may also hold EXRULE, RDATE and EXDATE lines, in any order.
    """
    rules = (
        strip_rrule_prefix(line)
        for line in recurrence
        if line.upper().startswith("RRULE:")
    )
    return next(rules, None)


def _parse_google_event(
    event: dict[str, Any], calendar_name: str, calendar_id: str | None = None
) -> EventData:
    """Parse a Google Calendar event into EventData format."""
    start = event.get("start", {})
    end = event.get("end", {})
    all_day = "date" in start

    if all_day:
        start_time = datetime.fromisoformat(start["date"]).replace(tzinfo=timezone.utc)
        end_time = (
            datetime.fromisoformat(end["date"]).replace(tzinfo=timezone.utc)
            if end.get("date")
            else None
        )
    else:
        start_time = datetime.fromisoformat(start["dateTime"].replace("Z", "+00:00"))
        end_time = (
            datetime.fromisoformat(end["dateTime"].replace("Z", "+00:00"))
            if end.get("dateTime")
            else None
        )

    # Extract attendee emails
    attendees = [a["email"] for a in event.get("attendees", []) if a.get("email")]

    # Extract meeting link from hangoutLink or conferenceData
    meeting_link = event.get("hangoutLink")
    if not meeting_link and "conferenceData" in event:
        for ep in event["conferenceData"].get("entryPoints", []):
            if ep.get("entryPointType") == "video":
                meeting_link = ep.get("uri")
                break

    recurrence_rule = google_rrule(event.get("recurrence", []))

    return EventData(
        title=event.get("summary", UNTITLED_EVENT),
        start_time=start_time,
        end_time=end_time,
        all_day=all_day,
        description=event.get("description", ""),
        location=event.get("location"),
        external_id=event.get("id"),
        calendar_id=calendar_id,
        calendar_name=calendar_name,
        recurrence_rule=recurrence_rule,
        attendees=attendees,
        meeting_link=meeting_link,
    )


def list_google_calendar_ids(service: Any) -> list[str]:
    """Ids of every calendar on the account's calendar list, across all pages."""
    ids: list[str] = []
    page_token = None
    while True:
        page = service.calendarList().list(pageToken=page_token).execute()
        ids += [cal["id"] for cal in page.get("items", [])]
        page_token = page.get("nextPageToken")
        if not page_token:
            return ids


def _fetch_google_calendar_events(
    account: CalendarAccount,
    calendar_ids: list[str],
    since: datetime,
    until: datetime,
    session: DBSession,
) -> FetchedEvents:
    """Fetch events from Google Calendar using existing GoogleAccount.

    Any failure raises, so the result is complete unless there was no
    calendar to sync.
    """
    account_id = account.id
    google_account = account.google_account
    if not google_account:
        raise ValueError("Google Calendar account requires linked GoogleAccount")

    credentials = refresh_credentials(google_account, session)
    # The fetch can outlast Postgres' idle-in-transaction timeout
    with released(session):
        return read_google_events(
            build("calendar", "v3", credentials=credentials), account_id, calendar_ids, since, until
        )


def read_google_events(
    service: Any, account_id: int, calendar_ids: list[str], since: datetime, until: datetime
) -> FetchedEvents:
    events: list[EventData] = []

    time_min = since.isoformat()
    time_max = until.isoformat()

    # Determine which calendars to sync
    calendars_to_sync = calendar_ids
    if not calendars_to_sync:
        try:
            calendars_to_sync = list_google_calendar_ids(service)
        except Exception:
            logger.exception("Unable to list calendars for account %s", account_id)
            raise

    for calendar_id in calendars_to_sync:
        try:
            # Get calendar display name
            try:
                cal_info = service.calendars().get(calendarId=calendar_id).execute()
                calendar_name = cal_info.get("summary", calendar_id)
            except Exception:
                calendar_name = calendar_id

            # Paginate through all events (Google Calendar API returns max 250 by default)
            page_token = None
            while True:
                events_result = (
                    service.events()
                    .list(
                        calendarId=calendar_id,
                        timeMin=time_min,
                        timeMax=time_max,
                        singleEvents=True,
                        orderBy="startTime",
                        maxResults=2500,  # Maximum allowed by Google API
                        pageToken=page_token,
                    )
                    .execute()
                )

                for event in events_result.get("items", []):
                    try:
                        events.append(_parse_google_event(event, calendar_name, calendar_id))
                    except Exception:
                        logger.exception("Unable to parse a Google event for account %s", account_id)
                        raise
                if len(events) >= MAX_SYNC_EVENTS:
                    logger.warning("Calendar account %s has over %d events in its window", account_id, MAX_SYNC_EVENTS)
                    return FetchedEvents(events[:MAX_SYNC_EVENTS], False)

                page_token = events_result.get("nextPageToken")
                if not page_token:
                    break

        except Exception:
            logger.exception("Unable to fetch Google events for account %s", account_id)
            raise

    return FetchedEvents(events, bool(calendars_to_sync), frozenset(calendars_to_sync))


# -----------------------------------------------------------------------------
# Celery tasks
# -----------------------------------------------------------------------------


# Events this close to the edge of the sync window may be missed or included by
# the server depending on how it bounds the range, so they are never judged stale.
STALE_EVENT_MARGIN = timedelta(days=1)


def delete_stale_events(
    session: DBSession,
    account_id: int,
    fetched: FetchedEvents,
    since: datetime,
    until: datetime,
) -> int:
    """Delete the account's events that the fetch shows were deleted upstream.
    Returns how many were deleted.

    An event is kept in the calendars that returned it, and in those it was
    seen in before that weren't read in full, unless the fetch was complete:
    then every calendar the account syncs was read, so an unread one was
    deselected or deleted upstream. An event left in no calendar is stale.
    One stored before calendars were recorded is stale only when every
    calendar was read and none returned it. Only events starting inside the
    window (less the margin) are judged, and stored series rows (from before
    series were stored as occurrences) whatever their start. Every stored
    event the fetch returned gets its calendars recorded, whatever its
    start: the event task leaves them to this. Every fetched
    event has an id, so an event stored without one (a UID-less CalDAV event
    of an older release) is never seen.
    """
    seen_in: dict[str | None, set[str]] = {}
    for e in fetched.events:
        calendars = seen_in.setdefault(e.get("external_id"), set())
        if calendar_id := e.get("calendar_id"):
            calendars.add(calendar_id)
    candidates = (
        session.query(CalendarEvent)
        .filter(
            CalendarEvent.calendar_account_id == account_id,
            or_(
                CalendarEvent.external_id.in_([i for i in seen_in if i]),
                CalendarEvent.recurrence_rule.isnot(None),
                and_(
                    CalendarEvent.start_time >= since + STALE_EVENT_MARGIN,
                    CalendarEvent.start_time <= until - STALE_EVENT_MARGIN,
                ),
            ),
        )
        .all()
    )
    stale = []
    for event in candidates:
        unread = {c for c in event.calendar_ids if c not in fetched.calendars}
        held_in = sorted(seen_in.get(event.external_id, set()) | (set() if fetched.complete else unread))
        seen = event.external_id in seen_in
        if not held_in and not seen and (fetched.complete or event.calendar_ids):
            stale.append(event)
        elif held_in != event.calendar_ids:
            event.calendar_ids = held_in
    for event in stale:
        clear_item_chunks(event, session)
        session.delete(event)
    if stale:
        logger.info("Deleted %d stale events for calendar account %s", len(stale), account_id)
    return len(stale)


def adopt_orphan(
    session: DBSession, account: CalendarAccount, event_data: EventData
) -> CalendarEvent | None:
    """The owner's copy of this event left behind when its account was removed
    (ON DELETE SET NULL), re-attached to this account so it isn't stored twice.
    Its new updated_at has reconcile_access_control re-resolve it."""
    if account.user_id is None:
        return None
    orphan = session.scalars(
        select(CalendarEvent)
        .where(
            CalendarEvent.calendar_account_id.is_(None),
            CalendarEvent.external_id == event_data.get("external_id"),
            CalendarEvent.creator_id == account.user_id,
        )
        .limit(1)
    ).first()
    if orphan is None:
        return None
    orphan.calendar_account_id = account.id
    orphan.calendar_ids = sorted(event_data.get("calendar_ids", []))
    orphan.sha256 = _create_event_hash(account.id, event_data)
    orphan.updated_at = datetime.now(timezone.utc)
    return orphan


@app.task(name=SYNC_CALENDAR_EVENT)
@tracked_task
def sync_calendar_event(
    account_id: int, event_data_raw: dict[str, Any]
) -> dict[str, Any]:
    """Sync a single calendar event."""
    event_data = _deserialize_event_data(event_data_raw)
    logger.info("Syncing a calendar event")

    with make_session() as session:
        account = session.get(CalendarAccount, account_id)
        if not account:
            return {"status": "error", "error": "Account not found"}

        external_id = event_data.get("external_id")
        existing = None
        if external_id:
            existing = (
                session.query(CalendarEvent)
                .filter(
                    CalendarEvent.calendar_account_id == account_id,
                    CalendarEvent.external_id == external_id,
                )
                .first()
            ) or adopt_orphan(session, account, event_data)

        if existing:
            # The account's stale check alone records a stored event's
            # calendars: a write here could undo one it just made
            old_text = existing.embedding_text
            _update_existing_event(existing, event_data)
            reconcile_people(session, existing, event_data.get("attendees", []))
            # An embed that failed is retried by the retry sweep, not here
            if existing.embedding_text == old_text:
                session.commit()
                return create_task_result(existing, "updated")
            clear_item_chunks(existing, session)
            return process_content_item(existing, session)

        calendar_event = _create_calendar_event(account, event_data)

        # Link attendees to people
        link_people(session, calendar_event, event_data.get("attendees", []))

        return process_content_item(calendar_event, session)


def copy_detail(event: EventData, own_calendars: frozenset[str]) -> tuple[bool, bool, int, int]:
    """How much of the meeting this copy shows: the owner's own copy, then one
    with a title, attendees and description over a free/busy or private stub."""
    return (
        (event.get("calendar_id") or "").lower() in own_calendars,
        event["title"] != UNTITLED_EVENT,
        len(event.get("attendees", [])),
        len(event.get("description", "")),
    )


def one_per_event(events: list[EventData], own_calendars: frozenset[str] = frozenset()) -> list[EventData]:
    """One copy of each event, listing every calendar it was read from.

    A meeting has the same id in each attendee's calendar. The most detailed
    copy is kept (see copy_detail), the first of equally detailed ones.
    own_calendars are the lowercased ids of the owner's own calendars."""
    by_id: dict[str | None, list[EventData]] = {}
    for event in events:
        by_id.setdefault(event.get("external_id"), []).append(event)
    unnamed = by_id.pop(None, [])
    return [
        cast(EventData, {
            **max(copies, key=lambda e: copy_detail(e, own_calendars)),
            "calendar_ids": sorted({c for e in copies if (c := e.get("calendar_id"))}),
        })
        for copies in by_id.values()
    ] + unnamed


def sync_window(now: datetime, days_back: int, days_ahead: int) -> tuple[datetime, datetime]:
    """The span a sync reads. Raises ValueError for a stored day count out of range."""
    for days in (days_back, days_ahead):
        if not 0 <= days <= MAX_SYNC_WINDOW_DAYS:
            raise ValueError(f"Sync window must be 0 to {MAX_SYNC_WINDOW_DAYS} days, not {days}")
    return now - timedelta(days=days_back), now + timedelta(days=days_ahead)


@app.task(name=SYNC_CALENDAR_ACCOUNT)
@tracked_task
def sync_calendar_account(account_id: int, force_full: bool = False) -> dict[str, Any]:
    """Sync all events from a calendar account.

    No transaction is held across the CalDAV or Google fetch, which can
    outlast Postgres' idle-in-transaction timeout.
    """
    logger.info(f"Syncing calendar account {account_id}")

    with make_session() as session:
        account = session.get(CalendarAccount, account_id)
        if not account or not cast(bool, account.active):
            return {"status": "error", "error": "Account not found or inactive"}

        now = datetime.now(timezone.utc)
        account_name = cast(str, account.name)
        calendar_type = cast(str, account.calendar_type)
        calendar_ids = cast(list[str], account.calendar_ids) or []

        try:
            since, until = sync_window(
                now, cast(int, account.days_back), cast(int, account.sync_future_days)
            )
            own_calendars: frozenset[str] = frozenset()
            if calendar_type == "caldav":
                caldav_url = cast(str, account.caldav_url)
                caldav_username = cast(str, account.caldav_username)
                caldav_password = cast(str, account.caldav_password)

                if not all([caldav_url, caldav_username, caldav_password]):
                    account.record_sync("CalDAV credentials incomplete")
                    session.commit()
                    return {"status": "error", "error": "CalDAV credentials incomplete"}

                zone = account.user.timezone if account.user else "UTC"
                with released(session):
                    fetched = fetch_caldav_events(
                        caldav_url,
                        caldav_username,
                        caldav_password,
                        calendar_ids,
                        since,
                        until,
                        zone=zone,
                    )
            elif calendar_type == "google":
                fetched = _fetch_google_calendar_events(
                    account, calendar_ids, since, until, session
                )
                # The primary calendar's id is the Google account's address
                own_calendars = frozenset({"primary", cast(GoogleAccount, account.google_account).email.lower()})
            else:
                account.record_sync(f"Unknown calendar type: {calendar_type}")
                session.commit()
                return {
                    "status": "error",
                    "error": f"Unknown calendar type: {calendar_type}",
                }

            # Queue sync tasks for each event
            task_ids = []
            for event_data in one_per_event(fetched.events, own_calendars):
                try:
                    serialized = _serialize_event_data(event_data)
                    task = sync_calendar_event.delay(account_id, serialized)
                    task_ids.append(task.id)
                except Exception:
                    logger.exception("Unable to queue a calendar event for account %s", account_id)
                    raise

            deleted = delete_stale_events(session, account_id, fetched, since, until)

            account.last_sync_at = now
            account.record_sync(None)
            session.commit()

        except Exception as e:
            # A connection Postgres dropped mid-sync leaves the transaction
            # failed, and no write goes through until it is rolled back
            session.rollback()
            account = session.get(CalendarAccount, account_id)
            if account:
                account.record_sync(e)
                session.commit()
            raise

        return {
            "status": "completed",
            "sync_type": "full" if force_full else "incremental",
            "account_id": account_id,
            "account_name": account_name,
            "calendar_type": calendar_type,
            "events_synced": len(task_ids),
            "events_deleted": deleted,
            "task_ids": task_ids,
        }
