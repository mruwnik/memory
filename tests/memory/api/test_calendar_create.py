"""Tests for creating events in a user's own calendars."""

import ipaddress
import threading
from collections.abc import Iterator
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import icalendar
import pytest
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from memory.api import calendar_create
from memory.api.calendar_create import NewEvent, create_event
from memory.api.MCP.servers import organizer
from memory.common.celery_app import SYNC_CALENDAR_EVENT
from memory.common.db.models import CalendarEvent
from memory.common.db.models.sources import CalendarAccount, GoogleAccount
from memory.common.safe_http import NetworkPolicy
from memory.workers.tasks import calendar as calendar_tasks
from memory.common.calendar_parse import parse_google_event, serialize_event_data
from memory.workers.tasks.calendar import caldav_object_events
from tests.conftest import mcp_auth_context

WRITE_SCOPE = "https://www.googleapis.com/auth/calendar.events"
READ_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
START = datetime(2027, 3, 1, 15, 0, tzinfo=timezone.utc)
MEETING = NewEvent(title="Planning", start=START, end=START + timedelta(hours=1), attendees=["ann@example.com"])


def google_account(db_session, user, scopes, **kwargs):
    google = GoogleAccount(
        user_id=user.id, name="G", email=f"{user.id}@gmail.com", access_token="t", refresh_token="r",
        token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1), scopes=scopes, active=True,
    )
    db_session.add(google)
    db_session.flush()
    account = CalendarAccount(
        user_id=user.id, name="Work", calendar_type="google", google_account_id=google.id, active=True, **kwargs
    )
    db_session.add(account)
    db_session.commit()
    return account


def caldav_account(db_session, user, name="Home", **kwargs):
    account = CalendarAccount(
        user_id=user.id, name=name, calendar_type="caldav", caldav_url="https://dav.example.com",
        caldav_username="u", caldav_password="p", **{"active": True, **kwargs},
    )
    db_session.add(account)
    db_session.commit()
    return account


def google_service(calendars, created=None):
    service = MagicMock()
    service.calendarList.return_value.list.return_value.execute.return_value = {"items": calendars}
    service.events.return_value.insert.return_value.execute.side_effect = (
        lambda: created or {"id": "g-1", **service.events.return_value.insert.call_args.kwargs["body"]}
    )
    return service


def caldav_principal(*calendars):
    return SimpleNamespace(calendars=lambda: list(calendars))


def caldav_calendar(cal_id, name):
    calendar = MagicMock()
    calendar.id, calendar.name = cal_id, name
    return calendar


@pytest.fixture
def sent():
    with patch.object(calendar_create.celery_app, "send_task") as send_task:
        yield send_task


@pytest.fixture
def no_refresh():
    with patch.object(calendar_create, "refresh_credentials", return_value="creds"):
        yield


def test_google_event_is_created_without_invitations_and_stored_as_sync_would(
    db_session, regular_user, sent, no_refresh
):
    account = google_account(db_session, regular_user, [READ_SCOPE, WRITE_SCOPE])
    service = google_service([{"id": "primary@x", "summary": "Main", "accessRole": "owner"}])

    with patch.object(calendar_create, "build", return_value=service):
        result = create_event(regular_user.id, MEETING, account=None, calendar=None)

    insert = service.events.return_value.insert.call_args.kwargs
    assert insert["calendarId"] == "primary@x"
    assert insert["sendUpdates"] == "none"
    created = service.events.return_value.insert.return_value.execute()
    expected = {**parse_google_event(created, "Main", "primary@x"), "calendar_ids": ["primary@x"]}
    task, = sent.call_args_list
    assert task.args == (SYNC_CALENDAR_EVENT,)
    assert task.kwargs["args"][0] == account.id
    assert task.kwargs["args"][1] == serialize_event_data(expected)
    assert result == {"id": "g-1", "account": "Work", "calendar": "Main"}


@pytest.mark.parametrize("scopes", [[READ_SCOPE], [READ_SCOPE, "https://www.googleapis.com/auth/calendar.events.readonly"]])
def test_google_without_write_access_asks_to_reconnect(db_session, regular_user, sent, no_refresh, scopes):
    google_account(db_session, regular_user, scopes)

    with pytest.raises(ValueError, match="Reconnect"):
        create_event(regular_user.id, MEETING, account=None, calendar=None)
    sent.assert_not_called()


@pytest.mark.parametrize("status, message, expected", [
    (403, "Insufficient Permission", "Reconnect"),
    (403, "Rate Limit Exceeded", r"refused the event \(HTTP 403\)"),
    (500, "Backend Error at 10.0.0.7", r"refused the event \(HTTP 500\)$"),
])
def test_google_refusal_at_insert(db_session, regular_user, sent, no_refresh, status, message, expected):
    google_account(db_session, regular_user, [READ_SCOPE, WRITE_SCOPE])
    service = google_service([{"id": "c", "summary": "Main", "accessRole": "owner"}])
    service.events.return_value.insert.return_value.execute.side_effect = HttpError(
        SimpleNamespace(status=status, reason="x"), f'{{"error": {{"message": "{message}"}}}}'.encode()
    )

    with patch.object(calendar_create, "build", return_value=service), pytest.raises(ValueError, match=expected):
        create_event(regular_user.id, MEETING, account=None, calendar=None)
    sent.assert_not_called()


def test_google_account_without_write_is_named_beside_a_caldav_one(db_session, regular_user, sent, no_refresh):
    google_account(db_session, regular_user, [READ_SCOPE])
    caldav_account(db_session, regular_user)

    with (
        patch.object(calendar_create, "caldav_principal", return_value=caldav_principal(caldav_calendar("home", "Home"))),
        pytest.raises(ValueError, match="Reconnect"),
    ):
        create_event(regular_user.id, MEETING, account=None, calendar="Team")


@pytest.mark.parametrize("calendar", [None, "Main"])
def test_unreachable_caldav_account_does_not_block_another(db_session, regular_user, sent, no_refresh, calendar):
    google_account(db_session, regular_user, [READ_SCOPE, WRITE_SCOPE])
    caldav_account(db_session, regular_user)
    service = google_service([{"id": "primary@x", "summary": "Main", "accessRole": "owner"}])

    with (
        patch.object(calendar_create, "build", return_value=service),
        patch.object(calendar_create, "caldav_principal", side_effect=Exception("connect to 10.0.0.7 refused")),
    ):
        result = create_event(regular_user.id, MEETING, account=None, calendar=calendar)
    assert result["calendar"] == "Main"


@pytest.mark.parametrize("calendar", [None, "Home"])
def test_unreachable_caldav_account_is_named_when_nothing_else_matches(db_session, regular_user, sent, calendar):
    caldav_account(db_session, regular_user, name="Fastmail")

    with (
        patch.object(calendar_create, "caldav_principal", side_effect=Exception("connect to 10.0.0.7 refused")),
        pytest.raises(ValueError, match="^Fastmail: ") as refused,
    ):
        create_event(regular_user.id, MEETING, account=None, calendar=calendar)
    assert "10.0.0.7" not in str(refused.value)
    sent.assert_not_called()


def broken_build(*args, **kwargs):
    service = google_service([])
    service.calendarList.return_value.list.return_value.execute.side_effect = HttpError(
        SimpleNamespace(status=500, reason="x"), b'{"error": {"message": "Backend Error at 10.0.0.7"}}'
    )
    return service


GOOGLE_FAILURES = {
    "calendar list": {"refresh_credentials": {"return_value": "creds"}, "build": {"side_effect": broken_build}},
    "token refresh": {"refresh_credentials": {"side_effect": RefreshError("invalid_grant at 10.0.0.7")}},
}


@pytest.mark.parametrize("failure", GOOGLE_FAILURES.values(), ids=GOOGLE_FAILURES.keys())
def test_unreachable_google_account_does_not_block_another(db_session, regular_user, sent, failure):
    google_account(db_session, regular_user, [READ_SCOPE, WRITE_SCOPE])
    caldav_account(db_session, regular_user)
    home = caldav_principal(caldav_calendar("home", "Home"))

    with ExitStack() as stack:
        for name, kwargs in failure.items():
            stack.enter_context(patch.object(calendar_create, name, **kwargs))
        stack.enter_context(patch.object(calendar_create, "caldav_principal", return_value=home))
        result = create_event(regular_user.id, MEETING, account=None, calendar=None)
    assert result["calendar"] == "Home"


@pytest.mark.parametrize("failure", GOOGLE_FAILURES.values(), ids=GOOGLE_FAILURES.keys())
def test_unreachable_google_account_is_named_when_nothing_else_matches(db_session, regular_user, sent, failure):
    google_account(db_session, regular_user, [READ_SCOPE, WRITE_SCOPE])

    with ExitStack() as stack:
        for name, kwargs in failure.items():
            stack.enter_context(patch.object(calendar_create, name, **kwargs))
        refused = stack.enter_context(pytest.raises(ValueError, match="^Work: "))
        create_event(regular_user.id, MEETING, account=None, calendar=None)
    assert "10.0.0.7" not in str(refused.value)
    sent.assert_not_called()


def test_caldav_refusal_never_echoes_the_server(db_session, regular_user, sent):
    caldav_account(db_session, regular_user)
    home = caldav_calendar("home", "Home")
    home.add_event.side_effect = Exception("PUT to http://10.0.0.7:5432/ refused")

    with (
        patch.object(calendar_create, "caldav_principal", return_value=caldav_principal(home)),
        pytest.raises(ValueError) as refused,
    ):
        create_event(regular_user.id, MEETING, account=None, calendar=None)
    assert "10.0.0.7" not in str(refused.value)
    sent.assert_not_called()


def test_caldav_event_invites_nobody_and_is_stored_as_sync_would(db_session, regular_user, sent):
    account = caldav_account(db_session, regular_user)
    home = caldav_calendar("home", "Home calendar")

    with patch.object(calendar_create, "caldav_principal", return_value=caldav_principal(home)):
        create_event(regular_user.id, MEETING, account=None, calendar=None)

    ical_text = home.add_event.call_args.args[0]
    assert home.add_event.call_args.kwargs == {"no_overwrite": True}
    vevent, = icalendar.Calendar.from_ical(ical_text).walk("VEVENT")
    assert vevent["attendee"].params["SCHEDULE-AGENT"] == "CLIENT"
    stored = SimpleNamespace(icalendar_instance=icalendar.Calendar.from_ical(ical_text))
    synced, = caldav_object_events(stored, "Home calendar", "home", START - timedelta(days=1), START + timedelta(days=1))
    assert sent.call_args.kwargs["args"] == [account.id, serialize_event_data({**synced, "calendar_ids": ["home"]})]


def test_all_day_event_ends_after_its_last_day(db_session, regular_user, sent):
    caldav_account(db_session, regular_user)
    home = caldav_calendar("home", "Home")
    trip = NewEvent(title="Trip", start=datetime(2027, 3, 1), end=datetime(2027, 3, 3), all_day=True)

    with patch.object(calendar_create, "caldav_principal", return_value=caldav_principal(home)):
        create_event(regular_user.id, trip, account=None, calendar=None)

    vevent, = icalendar.Calendar.from_ical(home.add_event.call_args.args[0]).walk("VEVENT")
    assert (vevent.decoded("dtstart").isoformat(), vevent.decoded("dtend").isoformat()) == ("2027-03-01", "2027-03-04")


def test_several_calendars_and_none_named_lists_the_choices(db_session, regular_user, sent):
    caldav_account(db_session, regular_user)
    principal = caldav_principal(caldav_calendar("home", "Home"), caldav_calendar("work", "Work"))

    with (
        patch.object(calendar_create, "caldav_principal", return_value=principal),
        pytest.raises(ValueError, match=r"Home.*Work"),
    ):
        create_event(regular_user.id, MEETING, account=None, calendar=None)
    sent.assert_not_called()


@pytest.mark.parametrize("calendar", ["work", "Work"])
def test_named_calendar_is_used(db_session, regular_user, sent, calendar):
    caldav_account(db_session, regular_user)
    home, work = caldav_calendar("home", "Home"), caldav_calendar("work", "Work")

    with patch.object(calendar_create, "caldav_principal", return_value=caldav_principal(home, work)):
        create_event(regular_user.id, MEETING, account=None, calendar=calendar)

    home.add_event.assert_not_called()
    work.add_event.assert_called_once()


def test_only_calendars_the_account_syncs_are_offered(db_session, regular_user, sent):
    caldav_account(db_session, regular_user, calendar_ids=["work"])
    home, work = caldav_calendar("home", "Home"), caldav_calendar("work", "Work")

    with patch.object(calendar_create, "caldav_principal", return_value=caldav_principal(home, work)):
        create_event(regular_user.id, MEETING, account=None, calendar=None)

    work.add_event.assert_called_once()


def test_read_only_google_calendars_are_not_offered(db_session, regular_user, sent, no_refresh):
    google_account(db_session, regular_user, [READ_SCOPE, WRITE_SCOPE])
    service = google_service([
        {"id": "holidays", "summary": "Holidays", "accessRole": "reader"},
        {"id": "mine", "summary": "Mine", "accessRole": "writer"},
    ])

    with patch.object(calendar_create, "build", return_value=service):
        create_event(regular_user.id, MEETING, account=None, calendar=None)

    assert service.events.return_value.insert.call_args.kwargs["calendarId"] == "mine"


def test_other_users_and_inactive_accounts_are_never_used(db_session, regular_user, admin_user, sent):
    caldav_account(db_session, admin_user)
    caldav_account(db_session, regular_user, name="Off", active=False)

    with pytest.raises(ValueError, match="no active calendar account"):
        create_event(regular_user.id, MEETING, account=None, calendar=None)
    sent.assert_not_called()


def test_named_account_is_used(db_session, regular_user, sent):
    caldav_account(db_session, regular_user, name="Home")
    caldav_account(db_session, regular_user, name="Club")
    club = caldav_calendar("b", "Default")

    with patch.object(calendar_create, "caldav_principal", side_effect=[caldav_principal(club)]):
        create_event(regular_user.id, MEETING, account="club", calendar=None)

    club.add_event.assert_called_once()


@pytest.mark.asyncio
async def test_tool_passes_the_callers_event_through(db_session, regular_user, user_session):
    with (
        mcp_auth_context(user_session.token),
        patch.object(organizer, "create_calendar_event", return_value={"id": "x", "account": "A", "calendar": "C"}) as create,
    ):
        await organizer.create_event.fn(title="Trip", start="2027-03-01", end="2027-03-03", all_day=True, calendar="Home")

    create.assert_called_once_with(
        regular_user.id, NewEvent(title="Trip", start=datetime(2027, 3, 1), end=datetime(2027, 3, 3), all_day=True), None, "Home"
    )


@pytest.mark.asyncio
async def test_tool_refuses_a_start_it_cannot_read(db_session, user_session):
    with mcp_auth_context(user_session.token), pytest.raises(ValueError, match="Invalid start"):
        await organizer.create_event.fn(title="x", start="next tuesday")


class LoopbackAllowed(NetworkPolicy):
    def blocked(self, address, stack):
        return address != ipaddress.ip_address("127.0.0.1") and super().blocked(address, stack)


def dav_response(href: str, prop: str) -> str:
    return (
        f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{prop}</d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
    )


DAV_ANSWERS = {
    "/": dav_response("/", "<d:current-user-principal><d:href>/p/</d:href></d:current-user-principal>"),
    "/p/": dav_response("/p/", "<c:calendar-home-set><d:href>/cal/</d:href></c:calendar-home-set>"),
    "/cal/": dav_response("/cal/", "<d:resourcetype><d:collection/></d:resourcetype>") + dav_response(
        "/cal/home/", "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype><d:displayname>Home</d:displayname>"
    ),
}


@pytest.fixture
def dav_server() -> Iterator[tuple[str, list[tuple[str, str, bytes]]]]:
    """A CalDAV server with one calendar, Home, recording each PUT."""
    puts: list[tuple[str, str, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def handle_any(self):
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            status, out = 404, b""
            if self.command == "PUT":
                puts.append((self.path, self.headers.get("if-none-match"), body))
                status = 201
            elif self.command == "PROPFIND" and self.path in DAV_ANSWERS:
                status = 207
                out = (
                    '<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
                    f"{DAV_ANSWERS[self.path]}</d:multistatus>"
                ).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        do_PROPFIND = do_REPORT = do_PUT = do_GET = handle_any

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}/", puts
    httpd.shutdown()
    httpd.server_close()


def test_caldav_create_over_the_wire_then_sync_keeps_one_row(db_session, regular_user, sent, dav_server):
    url, puts = dav_server
    account = caldav_account(db_session, regular_user)
    principal = partial(calendar_create.caldav_principal, policy=LoopbackAllowed())

    with patch.object(calendar_create, "caldav_principal", side_effect=lambda *creds: principal(url, *creds[1:])):
        create_event(regular_user.id, MEETING, account=None, calendar=None)

    (path, if_none_match, body), = puts
    assert path.startswith("/cal/home/") and if_none_match == "*"
    created = sent.call_args.kwargs["args"][1]
    stored = SimpleNamespace(icalendar_instance=icalendar.Calendar.from_ical(body))
    synced, = caldav_object_events(stored, "Home", "home", START - timedelta(days=1), START + timedelta(days=1))
    with patch.object(calendar_tasks, "process_content_item", side_effect=lambda item, session: session.add(item) or session.commit()):
        calendar_tasks.sync_calendar_event(account.id, created)
        calendar_tasks.sync_calendar_event(account.id, serialize_event_data({**synced, "calendar_ids": ["home"]}))

    assert db_session.query(CalendarEvent).filter_by(calendar_account_id=account.id).count() == 1
