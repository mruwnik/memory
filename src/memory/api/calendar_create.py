"""Creating events in a user's own calendars (Google and CalDAV).

Accounts are read from the database, and Google tokens refreshed, inside one short
session; it is closed before any calendar call. The new event is stored locally by the sync task, from the same
EventData a sync would read for it, so the next sync updates that row rather than
adding a second one.
"""

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, cast

import httplib2
import icalendar
from caldav.davclient import DAVClient
from google_auth_httplib2 import AuthorizedHttp
from google.auth.exceptions import RefreshError
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from memory.common.celery_app import SYNC_CALENDAR_EVENT
from memory.common.celery_app import app as celery_app
from memory.common.db.connection import make_session
from memory.common.dates import as_utc
from memory.common.db.models import User
from memory.common.db.models.sources import CalendarAccount
from memory.parsers.google_drive import refresh_credentials
from memory.common.safe_http import NetworkPolicy
from memory.common.caldav_session import CALDAV_TIMEOUT_SEC, caldav_error_text, pin_session
from memory.common.calendar_parse import EventData, parse_google_event, serialize_event_data, parse_vevent

# calendar.events reads and writes events; calendar is full access. The read-only
# variants (calendar.readonly, calendar.events.readonly) can't create.
GOOGLE_WRITE_SCOPES = frozenset({
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar",
})
GOOGLE_WRITABLE_ROLES = frozenset({"owner", "writer"})
DEFAULT_DURATION = timedelta(hours=1)
# One create (discovery, listing, the PUT) holds an api thread at most this long
CALDAV_CREATE_SECONDS = 60
GOOGLE_TIMEOUT_SECONDS = 60
RECONNECT_GOOGLE = (
    "The Google account {name!r} can't create events. Reconnect it with "
    "Calendar (write) access, then try again."
)


@dataclass(frozen=True)
class NewEvent:
    title: str
    # Naive times are read in the user's timezone. For an all-day event only the
    # date counts, and `end` is its last day.
    start: datetime
    end: datetime | None = None
    all_day: bool = False
    location: str | None = None
    description: str | None = None
    attendees: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Source:
    """What a provider call needs from one account, read before the session closes."""

    account_id: int
    name: str
    calendar_type: str
    # The calendars the account syncs; empty means all of them
    synced: frozenset[str]
    google_credentials: Any = None
    google_can_write: bool = False
    caldav: tuple[str, str, str] | None = None
    # Why the account can't be used, safe to show the caller
    error: str | None = None


@dataclass(frozen=True)
class Target:
    source: Source
    calendar_id: str
    calendar_name: str
    handle: Any = None  # the caldav Calendar


def owned_sources(user_id: int, account: str | None) -> tuple[list[Source], str]:
    """The caller's own active accounts, narrowed to `account` (id or name), and the user's timezone."""
    with make_session() as session:
        user = session.get(User, user_id)
        zone = (user.timezone if user else None) or "UTC"
        accounts = (
            session.query(CalendarAccount)
            .filter(CalendarAccount.user_id == user_id, CalendarAccount.active.is_(True))
            .order_by(CalendarAccount.id)
            .all()
        )
        if not accounts:
            raise ValueError("You have no active calendar account to create events in")
        if account is not None:
            wanted = account.strip().lower()
            named = [a for a in accounts if str(a.id) == wanted or a.name.lower() == wanted]
            if not named:
                raise ValueError(f"No calendar account {account!r}. Yours: {', '.join(a.name for a in accounts)}")
            accounts = named
        return [source(session, a) for a in accounts], zone


def source(session: Any, account: CalendarAccount) -> Source:
    synced = frozenset(account.calendar_ids or [])
    if account.calendar_type == "caldav":
        return Source(
            account.id, account.name, "caldav", synced,
            caldav=(cast(str, account.caldav_url), cast(str, account.caldav_username), cast(str, account.caldav_password)),
        )
    google = account.google_account
    can_write = bool(google and GOOGLE_WRITE_SCOPES & set(google.scopes or []))
    if not (google and can_write):
        return Source(account.id, account.name, "google", synced)
    try:
        credentials = refresh_credentials(google, session)
    except Exception as e:
        return Source(account.id, account.name, "google", synced, google_can_write=True, error=google_error_text(e))
    return Source(account.id, account.name, "google", synced, credentials, can_write)


def google_error_text(error: Exception) -> str:
    """A description of a Google failure that never repeats Google's own text."""
    if isinstance(error, RefreshError):
        return "Google refused the account's sign-in; reconnect it"
    if isinstance(error, HttpError):
        return f"Google Calendar unreachable (HTTP {error.resp.status})"
    return "Google Calendar unreachable"


def caldav_principal(url: str, username: str, password: str, policy: NetworkPolicy | None = None) -> Any:
    client = DAVClient(
        url=url, username=username, password=password, timeout=int(CALDAV_TIMEOUT_SEC),
        # Discovery would make requests outside the pinned session.
        enable_rfc6764=False,
    )
    return pin_session(client, policy, deadline=time.monotonic() + CALDAV_CREATE_SECONDS).principal()


def google_targets(source: Source, service: Any) -> list[Target]:
    targets: list[Target] = []
    page_token = None
    while True:
        page = service.calendarList().list(pageToken=page_token).execute()
        targets += [
            Target(source, cal["id"], cal.get("summary", cal["id"]))
            for cal in page.get("items", [])
            if cal.get("accessRole") in GOOGLE_WRITABLE_ROLES and (not source.synced or cal["id"] in source.synced)
        ]
        page_token = page.get("nextPageToken")
        if not page_token:
            return targets


def caldav_targets(source: Source, principal: Any) -> list[Target]:
    return [
        Target(source, str(cal.id), cal.name or "Unknown", cal)
        for cal in principal.calendars()
        if not source.synced or str(cal.id) in source.synced
    ]


def choose_from(targets: list[Target], calendar: str | None) -> list[Target]:
    if calendar is None:
        return targets
    wanted = calendar.strip().lower()
    return [t for t in targets if wanted in (t.calendar_id.lower(), t.calendar_name.lower())]


def choose(targets: list[Target], calendar: str | None) -> Target:
    targets = choose_from(targets, calendar)
    if len(targets) == 1:
        return targets[0]
    choices = "; ".join(f"{t.calendar_name} (account {t.source.name}, id {t.calendar_id})" for t in targets)
    if not targets:
        raise ValueError(f"No writable calendar {calendar!r}" if calendar else "No writable calendar found")
    raise ValueError(f"Name the calendar to use. Choices: {choices}")


def event_span(event: NewEvent, zone: str) -> tuple[Any, Any]:
    """Start and exclusive end: dates for an all-day event, aware datetimes otherwise."""
    if event.all_day:
        first = event.start.date()
        last = event.end.date() if event.end else first
        if last < first:
            raise ValueError("An all-day event can't end before it starts")
        return first, last + timedelta(days=1)
    start = as_utc(event.start, zone)
    end = as_utc(event.end, zone) if event.end else start + DEFAULT_DURATION
    if end <= start:
        raise ValueError("An event must end after it starts")
    return start, end


def insert_google(target: Target, service: Any, event: NewEvent, zone: str) -> EventData:
    start, end = event_span(event, zone)
    when = (lambda d: {"date": d.isoformat()}) if event.all_day else (lambda d: {"dateTime": d.isoformat()})
    body = {
        "summary": event.title,
        "start": when(start),
        "end": when(end),
        **({"location": event.location} if event.location else {}),
        **({"description": event.description} if event.description else {}),
        **({"attendees": [{"email": a} for a in event.attendees]} if event.attendees else {}),
    }
    try:
        # sendUpdates="none": attendees are listed, not emailed
        created = service.events().insert(calendarId=target.calendar_id, body=body, sendUpdates="none").execute()
    except HttpError as e:
        # Google also answers 403 for rate limits and quota, which a reconnect won't fix
        if e.resp.status == 403 and b"insufficient" in (e.content or b"").lower():
            raise ValueError(RECONNECT_GOOGLE.format(name=target.source.name)) from e
        raise ValueError(f"Google Calendar refused the event (HTTP {e.resp.status})") from e
    return parse_google_event(created, target.calendar_name, target.calendar_id)


def insert_caldav(target: Target, event: NewEvent, zone: str) -> EventData:
    start, end = event_span(event, zone)
    vevent = icalendar.Event()
    vevent.add("uid", f"{uuid.uuid4()}@memory")
    vevent.add("dtstamp", datetime.now(timezone.utc))
    vevent.add("summary", event.title)
    vevent.add("dtstart", start)
    vevent.add("dtend", end)
    if event.location:
        vevent.add("location", event.location)
    if event.description:
        vevent.add("description", event.description)
    for address in event.attendees:
        # SCHEDULE-AGENT=CLIENT asks the server not to send an invitation (RFC 6638); some servers ignore it
        vevent.add("attendee", f"mailto:{address}", parameters={"SCHEDULE-AGENT": "CLIENT"})
    ical = icalendar.Calendar()
    ical.add("prodid", "-//memory//calendar create//EN")
    ical.add("version", "2.0")
    ical.add_component(vevent)
    try:
        target.handle.add_event(ical.to_ical().decode(), no_overwrite=True)
    except Exception as e:
        # Never the server's own text: it may name internal hosts
        raise ValueError(caldav_error_text(e)) from e
    return parse_vevent(vevent, target.calendar_id, target.calendar_name, str(vevent["uid"]), zone)


def create_event(user_id: int, event: NewEvent, account: str | None, calendar: str | None) -> dict[str, Any]:
    """Create `event` in one of the user's own calendars and queue its local copy.

    With several writable calendars and none named, raises ValueError listing them.
    Makes network calls: run it off the event loop.
    """
    sources, zone = owned_sources(user_id, account)
    targets: list[Target] = []
    services: dict[int, Any] = {}
    # One unreachable server must not block creating in the user's other calendars
    unreachable: list[str] = []
    for src in sources:
        if src.calendar_type == "caldav" and src.caldav:
            try:
                targets += caldav_targets(src, caldav_principal(*src.caldav))
            except Exception as e:
                unreachable.append(f"{src.name}: {caldav_error_text(e)}")
        elif src.error:
            unreachable.append(f"{src.name}: {src.error}")
        elif src.calendar_type == "google" and src.google_can_write:
            try:
                service = build(
                    "calendar", "v3", cache_discovery=False,
                    http=AuthorizedHttp(src.google_credentials, http=httplib2.Http(timeout=GOOGLE_TIMEOUT_SECONDS)),
                )
                targets += google_targets(src, service)
            except Exception as e:
                unreachable.append(f"{src.name}: {google_error_text(e)}")
                continue
            services[src.account_id] = service
    # A calendar that might be on a Google account without write access
    unwritable = [s for s in sources if s.calendar_type == "google" and not s.google_can_write]
    if not choose_from(targets, calendar) and (unreachable or unwritable):
        reasons = unreachable + [RECONNECT_GOOGLE.format(name=s.name) for s in unwritable[:1]]
        raise ValueError("; ".join(reasons))
    target = choose(targets, calendar)

    if target.source.calendar_type == "google":
        stored = insert_google(target, services[target.source.account_id], event, zone)
    else:
        stored = insert_caldav(target, event, zone)
    stored = cast(EventData, {**stored, "calendar_ids": [target.calendar_id]})
    celery_app.send_task(SYNC_CALENDAR_EVENT, args=[target.source.account_id, serialize_event_data(stored)])
    return {"id": stored.get("external_id"), "account": target.source.name, "calendar": target.calendar_name}
