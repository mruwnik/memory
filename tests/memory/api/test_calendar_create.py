"""Tests for creating events in a user's own calendars."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import icalendar
import pytest
from googleapiclient.errors import HttpError

from memory.api import calendar_create
from memory.api.calendar_create import NewEvent, create_event
from memory.api.MCP.servers import organizer
from memory.common.celery_app import SYNC_CALENDAR_EVENT
from memory.common.db.models.sources import CalendarAccount, GoogleAccount
from memory.workers.tasks.calendar import _parse_google_event, _serialize_event_data, caldav_object_events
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
    expected = {**_parse_google_event(created, "Main", "primary@x"), "calendar_ids": ["primary@x"]}
    task, = sent.call_args_list
    assert task.args == (SYNC_CALENDAR_EVENT,)
    assert task.kwargs["args"][0] == account.id
    assert task.kwargs["args"][1] == _serialize_event_data(expected)
    assert result == {"account": "Work", "calendar": "Main", "event_id": "g-1"}


@pytest.mark.parametrize("scopes", [[READ_SCOPE], [READ_SCOPE, "https://www.googleapis.com/auth/calendar.events.readonly"]])
def test_google_without_write_access_asks_to_reconnect(db_session, regular_user, sent, no_refresh, scopes):
    google_account(db_session, regular_user, scopes)

    with pytest.raises(ValueError, match="Reconnect"):
        create_event(regular_user.id, MEETING, account=None, calendar=None)
    sent.assert_not_called()


def test_google_refusal_at_insert_asks_to_reconnect(db_session, regular_user, sent, no_refresh):
    google_account(db_session, regular_user, [READ_SCOPE, WRITE_SCOPE])
    service = google_service([{"id": "c", "summary": "Main", "accessRole": "owner"}])
    service.events.return_value.insert.return_value.execute.side_effect = HttpError(
        SimpleNamespace(status=403, reason="Forbidden"), b'{"error": {"message": "Insufficient Permission"}}'
    )

    with patch.object(calendar_create, "build", return_value=service), pytest.raises(ValueError, match="Reconnect"):
        create_event(regular_user.id, MEETING, account=None, calendar=None)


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
    assert sent.call_args.kwargs["args"] == [account.id, _serialize_event_data({**synced, "calendar_ids": ["home"]})]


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
        patch.object(organizer, "create_calendar_event", return_value={"event_id": "x"}) as create,
    ):
        await organizer.create_event.fn(title="Trip", start="2027-03-01", end="2027-03-03", all_day=True, calendar="Home")

    create.assert_called_once_with(
        regular_user.id, NewEvent(title="Trip", start=datetime(2027, 3, 1), end=datetime(2027, 3, 3), all_day=True), None, "Home"
    )


@pytest.mark.asyncio
async def test_tool_refuses_a_start_it_cannot_read(db_session, user_session):
    with mcp_auth_context(user_session.token), pytest.raises(ValueError, match="Invalid start"):
        await organizer.create_event.fn(title="x", start="next tuesday")
