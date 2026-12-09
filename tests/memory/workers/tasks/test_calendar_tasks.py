"""Tests for calendar syncing tasks."""

import pytest
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, call, patch

import httpx
import icalendar
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from caldav.lib import error as caldav_error

from memory.common.db.models import CalendarEvent, HumanUser, Person
from memory.common.db.models.sources import CalendarAccount, GoogleAccount
from memory.common.calendar import CheckTimedOut
from memory.workers.tasks import calendar
from memory.workers.tasks.calendar import (
    FetchedEvents,
    _create_event_hash,
    _parse_google_event,
    _create_calendar_event,
    _serialize_event_data,
    EventData,
)


@pytest.fixture
def mock_event_data() -> dict:
    """Mock event data for testing."""
    return {
        "title": "Team Meeting",
        "start_time": datetime(2024, 1, 15, 10, 0, 0, tzinfo=timezone.utc),
        "end_time": datetime(2024, 1, 15, 11, 0, 0, tzinfo=timezone.utc),
        "all_day": False,
        "description": "Weekly sync meeting with the team",
        "location": "Conference Room A",
        "external_id": "event-123",
        "calendar_name": "Work",
        "recurrence_rule": None,
        "attendees": ["alice@example.com", "bob@example.com"],
        "meeting_link": "https://meet.example.com/abc123",
    }


@pytest.fixture
def mock_all_day_event() -> dict:
    """Mock all-day event data."""
    return {
        "title": "Company Holiday",
        "start_time": datetime(2024, 12, 25, 0, 0, 0, tzinfo=timezone.utc),
        "end_time": datetime(2024, 12, 26, 0, 0, 0, tzinfo=timezone.utc),
        "all_day": True,
        "description": "Christmas Day",
        "location": None,
        "external_id": "holiday-123",
        "calendar_name": "Holidays",
        "recurrence_rule": None,
        "attendees": [],
    }


@pytest.fixture
def mock_recurring_event() -> dict:
    """Mock recurring event data."""
    return {
        "title": "Daily Standup",
        "start_time": datetime(2024, 1, 15, 9, 0, 0, tzinfo=timezone.utc),
        "end_time": datetime(2024, 1, 15, 9, 15, 0, tzinfo=timezone.utc),
        "all_day": False,
        "description": "Quick daily sync",
        "location": None,
        "external_id": "standup-123",
        "calendar_name": "Work",
        "recurrence_rule": "FREQ=DAILY;BYDAY=MO,TU,WE,TH,FR",
        "attendees": ["team@example.com"],
    }


@pytest.fixture
def caldav_account(db_session) -> CalendarAccount:
    """Create a CalDAV calendar account for testing."""
    account = CalendarAccount(
        name="Test CalDAV",
        calendar_type="caldav",
        caldav_url="https://caldav.example.com",
        caldav_username="testuser",
        caldav_password="testpass",
        calendar_ids=[],
        tags=["calendar", "test"],
        check_interval=15,
        days_back=30,
        sync_future_days=90,
        active=True,
    )
    db_session.add(account)
    db_session.commit()
    return account


@pytest.fixture
def google_account(db_session) -> GoogleAccount:
    """Create a Google account for testing."""
    # GoogleAccount.user_id is NOT NULL (FK -> users.id), so create the
    # owning user first.
    user = HumanUser(
        name="Calendar Test User",
        email="calendar-test@example.com",
        password_hash="bcrypt_hash_placeholder",
    )
    db_session.add(user)
    db_session.commit()

    account = GoogleAccount(
        user_id=user.id,
        name="Test Google",
        email="test@gmail.com",
        access_token="test_access_token",
        refresh_token="test_refresh_token",
        token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        scopes=["calendar"],
        active=True,
    )
    db_session.add(account)
    db_session.commit()
    return account


@pytest.fixture
def google_calendar_account(db_session, google_account) -> CalendarAccount:
    """Create a Google Calendar account for testing."""
    account = CalendarAccount(
        name="Test Google Calendar",
        calendar_type="google",
        google_account_id=google_account.id,
        calendar_ids=[],
        tags=["calendar", "google"],
        check_interval=15,
        days_back=30,
        sync_future_days=90,
        active=True,
    )
    db_session.add(account)
    db_session.commit()
    return account


@pytest.fixture
def inactive_account(db_session) -> CalendarAccount:
    """Create an inactive calendar account."""
    account = CalendarAccount(
        name="Inactive CalDAV",
        calendar_type="caldav",
        caldav_url="https://caldav.example.com",
        caldav_username="testuser",
        caldav_password="testpass",
        active=False,
    )
    db_session.add(account)
    db_session.commit()
    return account


# =============================================================================
# Tests for helper functions
# =============================================================================


def test_create_event_hash_basic(mock_event_data):
    """Test event hash creation."""
    hash1 = _create_event_hash(1, mock_event_data)
    hash2 = _create_event_hash(1, mock_event_data)
    assert hash1 == hash2
    assert len(hash1) == 32  # SHA256 = 32 bytes


def test_create_event_hash_different_events():
    """Test that different events have different hashes."""
    event1 = EventData(
        title="Event 1",
        start_time=datetime(2024, 1, 15, 10, 0, 0, tzinfo=timezone.utc),
        description="",
    )
    event2 = EventData(
        title="Event 2",
        start_time=datetime(2024, 1, 15, 10, 0, 0, tzinfo=timezone.utc),
        description="",
    )

    hash1 = _create_event_hash(1, event1)
    hash2 = _create_event_hash(1, event2)
    assert hash1 != hash2


def test_create_event_hash_differs_per_account(mock_event_data):
    assert _create_event_hash(1, mock_event_data) != _create_event_hash(
        2, mock_event_data
    )


@pytest.mark.stores_items("calendar_event")
def test_every_invitee_account_stores_a_shared_event(db_session, mock_event_data):
    accounts = [
        CalendarAccount(
            name=name,
            calendar_type="caldav",
            caldav_url="https://caldav.example.com",
            caldav_username=name,
            caldav_password="x",
            calendar_ids=[],
            tags=[],
            active=True,
        )
        for name in ("alice", "bob")
    ]
    db_session.add_all(accounts)
    db_session.commit()
    serialized = _serialize_event_data(mock_event_data)

    with patch("memory.common.content_processing.push_chunks_to_qdrant"):
        outcomes = [
            calendar.sync_calendar_event(account.id, serialized)
            for account in accounts
        ]

    db_session.expire_all()
    owners = {
        e.calendar_account_id
        for e in db_session.query(CalendarEvent).filter_by(
            external_id=mock_event_data["external_id"]
        )
    }
    assert owners == {account.id for account in accounts}
    assert [o["status"] for o in outcomes] == ["processed", "processed"]


def test_serialize_event_data(mock_event_data):
    """Test event data serialization for Celery."""
    serialized = _serialize_event_data(mock_event_data)

    # Datetimes should be converted to ISO strings
    assert isinstance(serialized["start_time"], str)
    assert isinstance(serialized["end_time"], str)
    assert serialized["title"] == "Team Meeting"


def test_serialize_event_data_none_end_time():
    """Test serialization with None end_time."""
    event = EventData(
        title="Open Event",
        start_time=datetime(2024, 1, 15, 10, 0, 0, tzinfo=timezone.utc),
        end_time=None,
    )
    serialized = _serialize_event_data(event)
    assert serialized["end_time"] is None


def test_parse_google_event_regular():
    """Test parsing a regular Google Calendar event."""
    google_event = {
        "id": "google-event-123",
        "summary": "Team Sync",
        "description": "Weekly team meeting",
        "location": "Zoom",
        "start": {"dateTime": "2024-01-15T14:00:00Z"},
        "end": {"dateTime": "2024-01-15T15:00:00Z"},
        "attendees": [
            {"email": "alice@example.com"},
            {"email": "bob@example.com"},
        ],
        "hangoutLink": "https://meet.google.com/abc-123",
    }

    result = _parse_google_event(google_event, "Work Calendar")

    assert result["title"] == "Team Sync"
    assert result.get("external_id") == "google-event-123"
    assert result.get("calendar_name") == "Work Calendar"
    assert result.get("all_day") is False
    assert result.get("location") == "Zoom"
    assert result.get("meeting_link") == "https://meet.google.com/abc-123"
    attendees = result.get("attendees", [])
    assert "alice@example.com" in attendees
    assert "bob@example.com" in attendees


def test_parse_google_event_all_day():
    """Test parsing an all-day Google Calendar event."""
    google_event = {
        "id": "holiday-event",
        "summary": "Company Holiday",
        "start": {"date": "2024-12-25"},
        "end": {"date": "2024-12-26"},
    }

    result = _parse_google_event(google_event, "Holidays")

    assert result["title"] == "Company Holiday"
    assert result.get("all_day") is True
    assert result["start_time"].date().isoformat() == "2024-12-25"


def test_parse_google_event_with_conference_data():
    """Test parsing Google event with conference data instead of hangoutLink."""
    google_event = {
        "id": "meet-event",
        "summary": "Video Call",
        "start": {"dateTime": "2024-01-15T14:00:00Z"},
        "end": {"dateTime": "2024-01-15T15:00:00Z"},
        "conferenceData": {
            "entryPoints": [
                {"entryPointType": "phone", "uri": "tel:+1234567890"},
                {"entryPointType": "video", "uri": "https://zoom.us/j/123456"},
            ]
        },
    }

    result = _parse_google_event(google_event, "Work")

    assert result.get("meeting_link") == "https://zoom.us/j/123456"


def test_parse_google_event_no_description():
    """Test parsing event without description."""
    google_event = {
        "id": "simple-event",
        "summary": "Quick Meeting",
        "start": {"dateTime": "2024-01-15T14:00:00Z"},
        "end": {"dateTime": "2024-01-15T15:00:00Z"},
    }

    result = _parse_google_event(google_event, "Work")

    assert result.get("description") == ""
    assert result.get("attendees") == []
    assert result.get("meeting_link") is None


def test_parse_google_event_with_recurrence():
    """Test parsing event with recurrence rule."""
    google_event = {
        "id": "recurring-event",
        "summary": "Daily Standup",
        "start": {"dateTime": "2024-01-15T09:00:00Z"},
        "end": {"dateTime": "2024-01-15T09:15:00Z"},
        "recurrence": ["RRULE:FREQ=DAILY;BYDAY=MO,TU,WE,TH,FR"],
    }

    result = _parse_google_event(google_event, "Work")

    assert result.get("recurrence_rule") == "FREQ=DAILY;BYDAY=MO,TU,WE,TH,FR"


@pytest.mark.parametrize(
    "recurrence, expected",
    [
        ([], None),
        (["RRULE:FREQ=WEEKLY"], "FREQ=WEEKLY"),
        (["EXDATE;VALUE=DATE:20240122", "RRULE:FREQ=WEEKLY"], "FREQ=WEEKLY"),
        (["RDATE;VALUE=DATE:20240122"], None),
        (["rrule:FREQ=DAILY", "RRULE:FREQ=WEEKLY"], "FREQ=DAILY"),
    ],
)
def test_parse_google_event_picks_the_rrule_line(recurrence, expected):
    google_event = {
        "id": "recurring-event",
        "summary": "Standup",
        "start": {"dateTime": "2024-01-15T09:00:00Z"},
        "recurrence": recurrence,
    }

    assert _parse_google_event(google_event, "Work").get("recurrence_rule") == expected


# =============================================================================
# Tests for _create_calendar_event
# =============================================================================


def test_create_calendar_event(caldav_account, mock_event_data):
    """Test creating a CalendarEvent from event data."""
    event = _create_calendar_event(caldav_account, mock_event_data)

    assert event.event_title == "Team Meeting"
    assert event.start_time == mock_event_data["start_time"]
    assert event.end_time == mock_event_data["end_time"]
    assert event.all_day is False
    assert event.location == "Conference Room A"
    assert event.external_id == "event-123"
    assert event.calendar_account_id == caldav_account.id
    assert event.modality == "calendar"
    assert "calendar" in event.tags
    assert "test" in event.tags  # From account tags


def test_create_calendar_event_with_metadata(caldav_account, mock_event_data):
    """Test that attendees and meeting link are stored in metadata."""
    event = _create_calendar_event(caldav_account, mock_event_data)

    assert event.event_metadata is not None
    assert event.event_metadata["attendees"] == ["alice@example.com", "bob@example.com"]
    assert event.event_metadata["meeting_link"] == "https://meet.example.com/abc123"


def test_create_calendar_event_no_attendees(caldav_account, mock_all_day_event):
    """Test creating event without attendees."""
    event = _create_calendar_event(caldav_account, mock_all_day_event)

    # Should not have attendees in metadata
    assert "attendees" not in event.event_metadata or event.event_metadata.get("attendees") == []


# =============================================================================
# Tests for sync_calendar_event
# =============================================================================


def test_sync_calendar_event_new(mock_event_data, caldav_account, db_session, qdrant):
    """Test syncing a new calendar event."""
    serialized = _serialize_event_data(mock_event_data)

    result = calendar.sync_calendar_event(caldav_account.id, serialized)

    assert result["status"] == "processed"

    # Verify event was created
    event = (
        db_session.query(CalendarEvent)
        .filter_by(external_id="event-123")
        .first()
    )
    assert event is not None
    assert event.event_title == "Team Meeting"
    assert event.calendar_account_id == caldav_account.id


RECURRENCE_EXPANDABLE_CASES = [
    (None, None),
    ("FREQ=WEEKLY;BYDAY=MO", True),
    ("RRULE:FREQ=DAILY;COUNT=3", True),
    # No date satisfies these, or the series ends before it starts
    ("FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30", False),
    ("FREQ=DAILY;UNTIL=20200101T000000Z", False),
    # Malformed or unbounded
    ("FREQ=BOGUS", False),
    ("FREQ=DAILY;INTERVAL=0", False),
    ("FREQ=YEARLY;BYEASTER=0", False),
]


def store_without_embedding(item, session):
    session.add(item)
    session.commit()
    return {"status": "processed"}


@pytest.fixture
def no_embedding():
    """Stores synced events without embedding them, so no Qdrant is needed."""
    with patch.object(calendar, "process_content_item", side_effect=store_without_embedding):
        yield


@pytest.mark.parametrize("rule, expandable", RECURRENCE_EXPANDABLE_CASES)
def test_sync_calendar_event_records_whether_rule_expands(
    mock_event_data, caldav_account, db_session, no_embedding, rule, expandable
):
    mock_event_data["recurrence_rule"] = rule

    calendar.sync_calendar_event(caldav_account.id, _serialize_event_data(mock_event_data))

    event = db_session.query(CalendarEvent).filter_by(external_id="event-123").one()
    assert event.recurrence_expandable is expandable


@pytest.mark.parametrize(
    "stored_rule, stored_expandable, new_rule, expandable",
    [
        # A row synced before the check existed is checked on its next sync
        ("FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30", None, "FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30", False),
        ("FREQ=WEEKLY;BYDAY=MO", None, "FREQ=WEEKLY;BYDAY=MO", True),
        # A changed rule is checked again
        ("FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30", False, "FREQ=WEEKLY;BYDAY=MO", True),
        ("FREQ=WEEKLY;BYDAY=MO", True, "FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30", False),
        ("FREQ=WEEKLY;BYDAY=MO", True, None, None),
    ],
)
def test_sync_calendar_event_rechecks_rule_on_update(
    mock_event_data, caldav_account, db_session, no_embedding,
    stored_rule, stored_expandable, new_rule, expandable,
):
    mock_event_data["recurrence_rule"] = stored_rule
    calendar.sync_calendar_event(caldav_account.id, _serialize_event_data(mock_event_data))
    db_session.query(CalendarEvent).filter_by(external_id="event-123").update(
        {"recurrence_expandable": stored_expandable}
    )
    db_session.commit()

    mock_event_data["recurrence_rule"] = new_rule
    calendar.sync_calendar_event(caldav_account.id, _serialize_event_data(mock_event_data))

    event = db_session.query(CalendarEvent).filter_by(external_id="event-123").one()
    db_session.refresh(event)
    assert event.recurrence_expandable is expandable


def test_sync_calendar_event_account_not_found(mock_event_data, db_session):
    """Test syncing with non-existent account."""
    serialized = _serialize_event_data(mock_event_data)

    result = calendar.sync_calendar_event(99999, serialized)

    assert result["status"] == "error"
    assert "Account not found" in result["error"]


def test_sync_calendar_event_update_existing(
    mock_event_data, caldav_account, db_session, qdrant
):
    """Test updating an existing calendar event."""
    # First sync
    serialized = _serialize_event_data(mock_event_data)
    calendar.sync_calendar_event(caldav_account.id, serialized)

    # Update the event
    mock_event_data["title"] = "Updated Team Meeting"
    mock_event_data["location"] = "Conference Room B"
    serialized = _serialize_event_data(mock_event_data)

    result = calendar.sync_calendar_event(caldav_account.id, serialized)

    assert result["status"] == "processed"

    # Verify event was updated
    db_session.expire_all()
    event = (
        db_session.query(CalendarEvent)
        .filter_by(external_id="event-123")
        .first()
    )
    assert event.event_title == "Updated Team Meeting"
    assert event.location == "Conference Room B"


@pytest.mark.parametrize(
    "prior_status, changes, reembedded",
    [
        ("STORED", {}, False),
        ("STORED", {"start_time": datetime(2024, 1, 16, 10, tzinfo=timezone.utc)}, False),
        ("STORED", {"title": "Renamed Meeting"}, True),
        ("STORED", {"description": "New agenda"}, True),
        ("STORED", {"attendees": ["alice@example.com", "carol@example.com"]}, True),
        ("STORED", {"meeting_link": "https://meet.example.com/new"}, True),
        # The retry sweep, not a re-sync, retries an embed that failed
        ("SKIPPED", {}, False),
        ("FAILED", {}, False),
        ("QUEUED", {}, False),
    ],
)
def test_sync_calendar_event_reembeds_stale_events(
    mock_event_data, caldav_account, db_session, qdrant, prior_status, changes, reembedded
):
    calendar.sync_calendar_event(caldav_account.id, _serialize_event_data(mock_event_data))
    event = db_session.query(CalendarEvent).filter_by(external_id="event-123").one()
    old_chunk_ids = {c.id for c in event.chunks}
    event.embed_status = prior_status
    db_session.commit()

    calendar.sync_calendar_event(
        caldav_account.id, _serialize_event_data(cast(EventData, {**mock_event_data, **changes}))
    )

    db_session.expire_all()
    event = db_session.query(CalendarEvent).filter_by(external_id="event-123").one()
    assert ({c.id for c in event.chunks} != old_chunk_ids) == reembedded
    assert event.embed_status == ("STORED" if reembedded else prior_status)
    synced = {**mock_event_data, **changes}
    assert event.event_metadata == {
        "attendees": synced["attendees"],
        "meeting_link": synced["meeting_link"],
    }


def test_sync_calendar_event_drops_attendees_and_link_removed_upstream(
    mock_event_data, caldav_account, db_session, qdrant
):
    calendar.sync_calendar_event(caldav_account.id, _serialize_event_data(mock_event_data))
    removed = cast(EventData, {**mock_event_data, "attendees": [], "meeting_link": None})

    calendar.sync_calendar_event(caldav_account.id, _serialize_event_data(removed))

    db_session.expire_all()
    event = db_session.query(CalendarEvent).filter_by(external_id="event-123").one()
    assert event.event_metadata == {}


def test_sync_calendar_event_long_unchanged_event_is_not_resummarized(
    mock_event_data, caldav_account, db_session, qdrant
):
    long_event = cast(EventData, {**mock_event_data, "description": "Dial-in details. " * 200})
    summaries = iter(range(100))
    with patch(
        "memory.common.summarizer.summarize",
        side_effect=lambda *a, **k: (f"summary {next(summaries)}", []),
    ) as summarize:
        calendar.sync_calendar_event(caldav_account.id, _serialize_event_data(long_event))
        event = db_session.query(CalendarEvent).filter_by(external_id="event-123").one()
        old_chunk_ids = {c.id for c in event.chunks}
        summarize.reset_mock()

        calendar.sync_calendar_event(caldav_account.id, _serialize_event_data(long_event))

    db_session.expire_all()
    event = db_session.query(CalendarEvent).filter_by(external_id="event-123").one()
    assert {c.id for c in event.chunks} == old_chunk_ids
    summarize.assert_not_called()


def test_sync_calendar_event_without_external_id(caldav_account, db_session, qdrant):
    """Test syncing event without external_id creates new each time."""
    event_data = EventData(
        title="Ad-hoc Meeting",
        start_time=datetime(2024, 1, 15, 10, 0, 0, tzinfo=timezone.utc),
        end_time=datetime(2024, 1, 15, 11, 0, 0, tzinfo=timezone.utc),
        all_day=False,
        description="",
        location=None,
        external_id=None,  # No external ID
        calendar_name="Work",
    )
    serialized = _serialize_event_data(event_data)

    result = calendar.sync_calendar_event(caldav_account.id, serialized)
    assert result["status"] == "processed"


# =============================================================================
# Tests for sync_calendar_account
# =============================================================================


def test_sync_calendar_account_not_found(db_session):
    """Test sync with non-existent account."""
    result = calendar.sync_calendar_account(99999)

    assert result["status"] == "error"
    assert "Account not found or inactive" in result["error"]


def test_sync_calendar_account_inactive(inactive_account, db_session):
    """Test sync with inactive account."""
    result = calendar.sync_calendar_account(inactive_account.id)

    assert result["status"] == "error"
    assert "Account not found or inactive" in result["error"]


def test_sync_calendar_account_incomplete_caldav_credentials(db_session):
    """Test sync fails gracefully with incomplete CalDAV credentials."""
    account = CalendarAccount(
        name="Incomplete CalDAV",
        calendar_type="caldav",
        caldav_url="https://caldav.example.com",
        caldav_username=None,  # Missing username
        caldav_password=None,  # Missing password
        active=True,
    )
    db_session.add(account)
    db_session.commit()

    result = calendar.sync_calendar_account(account.id)

    assert result["status"] == "error"
    assert "incomplete" in result["error"].lower()
    db_session.refresh(account)
    assert account.sync_error == "CalDAV credentials incomplete"


@patch("memory.workers.tasks.calendar.fetch_caldav_events")
@patch("memory.workers.tasks.calendar.sync_calendar_event")
def test_sync_calendar_account_caldav_success(
    mock_sync_event, mock_fetch, caldav_account, db_session
):
    """Test successful CalDAV sync."""
    mock_fetch.return_value = FetchedEvents([
        {
            "title": "Test Event",
            "start_time": datetime(2024, 1, 15, 10, 0, 0, tzinfo=timezone.utc),
            "end_time": datetime(2024, 1, 15, 11, 0, 0, tzinfo=timezone.utc),
            "all_day": False,
            "description": "",
            "location": None,
            "external_id": "caldav-1",
            "calendar_name": "Default",
            "recurrence_rule": None,
            "attendees": [],
        },
    ], True)
    mock_sync_event.delay.return_value = Mock(id="task-123")

    result = calendar.sync_calendar_account(caldav_account.id)

    assert result["status"] == "completed"
    assert result["events_synced"] == 1
    assert result["calendar_type"] == "caldav"
    mock_sync_event.delay.assert_called_once()


@patch("memory.workers.tasks.calendar._fetch_google_calendar_events")
@patch("memory.workers.tasks.calendar.sync_calendar_event")
def test_sync_calendar_account_google_success(
    mock_sync_event, mock_fetch, google_calendar_account, db_session
):
    """Test successful Google Calendar sync."""
    mock_fetch.return_value = FetchedEvents([
        {
            "title": "Google Event",
            "start_time": datetime(2024, 1, 15, 10, 0, 0, tzinfo=timezone.utc),
            "end_time": datetime(2024, 1, 15, 11, 0, 0, tzinfo=timezone.utc),
            "all_day": False,
            "description": "",
            "location": None,
            "external_id": "google-1",
            "calendar_name": "Primary",
            "recurrence_rule": None,
            "attendees": [],
        },
    ], True)
    mock_sync_event.delay.return_value = Mock(id="task-456")

    result = calendar.sync_calendar_account(google_calendar_account.id)

    assert result["status"] == "completed"
    assert result["events_synced"] == 1
    assert result["calendar_type"] == "google"


@pytest.mark.parametrize(
    "error, text",
    [
        (
            caldav_error.AuthorizationError(
                url="http://10.0.0.7:8080/p/", reason="internal admin console"
            ),
            "The CalDAV server refused the username or password",
        ),
        (
            httpx.ConnectError("[Errno 111] Connection refused to 10.0.0.7:5432"),
            "Could not reach the CalDAV server",
        ),
        (
            caldav_error.NotFoundError("http://10.0.0.7:6333/collections 404"),
            "The CalDAV server's response could not be used",
        ),
        (
            ValueError("Document is empty, line 1, column 1 (10.0.0.7)"),
            "The CalDAV server's response could not be used",
        ),
    ],
)
def test_caldav_sync_error_never_echoes_the_server(
    caldav_account, db_session, error, text
):
    with (
        patch("memory.workers.tasks.calendar.DAVClient", side_effect=error),
        pytest.raises(Exception),
    ):
        calendar.sync_calendar_account(caldav_account.id)

    db_session.refresh(caldav_account)
    assert caldav_account.sync_error == text


def test_sync_calendar_account_updates_timestamp(caldav_account, db_session):
    """Test that sync updates last_sync_at timestamp."""
    with patch("memory.workers.tasks.calendar.fetch_caldav_events") as mock_fetch:
        mock_fetch.return_value = FetchedEvents([], True)

        assert caldav_account.last_sync_at is None

        calendar.sync_calendar_account(caldav_account.id)

        db_session.refresh(caldav_account)
        assert caldav_account.last_sync_at is not None


# =============================================================================
# Tests for person association reconciliation on event update (#49)
# =============================================================================


@pytest.fixture
def alice(db_session) -> Person:
    person = Person(
        identifier="alice",
        display_name="Alice",
        contact_info={"email": "alice@example.com"},
    )
    db_session.add(person)
    db_session.commit()
    return person


@pytest.fixture
def bob(db_session) -> Person:
    person = Person(
        identifier="bob",
        display_name="Bob",
        contact_info={"email": "bob@example.com"},
    )
    db_session.add(person)
    db_session.commit()
    return person


@pytest.fixture
def charlie(db_session) -> Person:
    person = Person(
        identifier="charlie",
        display_name="Charlie",
        contact_info={"email": "charlie@example.com"},
    )
    db_session.add(person)
    db_session.commit()
    return person


def test_update_event_adds_new_person_associations(
    mock_event_data, caldav_account, db_session, qdrant, alice, bob, charlie
):
    """Test that updating an event with new attendees adds person associations."""
    # Create event with alice and bob
    mock_event_data["attendees"] = ["alice@example.com", "bob@example.com"]
    serialized = _serialize_event_data(mock_event_data)
    calendar.sync_calendar_event(caldav_account.id, serialized)

    db_session.expire_all()
    event = db_session.query(CalendarEvent).filter_by(external_id="event-123").first()
    assert {p.identifier for p in event.people} == {"alice", "bob"}

    # Update: add charlie
    mock_event_data["attendees"] = [
        "alice@example.com",
        "bob@example.com",
        "charlie@example.com",
    ]
    serialized = _serialize_event_data(mock_event_data)
    result = calendar.sync_calendar_event(caldav_account.id, serialized)

    assert result["status"] == "processed"
    db_session.expire_all()
    event = db_session.query(CalendarEvent).filter_by(external_id="event-123").first()
    assert {p.identifier for p in event.people} == {"alice", "bob", "charlie"}


def test_update_event_removes_old_person_associations(
    mock_event_data, caldav_account, db_session, qdrant, alice, bob
):
    """Test that updating an event with fewer attendees removes person associations."""
    # Create event with alice and bob
    mock_event_data["attendees"] = ["alice@example.com", "bob@example.com"]
    serialized = _serialize_event_data(mock_event_data)
    calendar.sync_calendar_event(caldav_account.id, serialized)

    db_session.expire_all()
    event = db_session.query(CalendarEvent).filter_by(external_id="event-123").first()
    assert {p.identifier for p in event.people} == {"alice", "bob"}

    # Update: remove bob
    mock_event_data["attendees"] = ["alice@example.com"]
    serialized = _serialize_event_data(mock_event_data)
    result = calendar.sync_calendar_event(caldav_account.id, serialized)

    assert result["status"] == "processed"
    db_session.expire_all()
    event = db_session.query(CalendarEvent).filter_by(external_id="event-123").first()
    assert {p.identifier for p in event.people} == {"alice"}


def test_update_event_replaces_all_person_associations(
    mock_event_data, caldav_account, db_session, qdrant, alice, bob, charlie
):
    """Test that updating attendees fully replaces the set."""
    # Create event with alice
    mock_event_data["attendees"] = ["alice@example.com"]
    serialized = _serialize_event_data(mock_event_data)
    calendar.sync_calendar_event(caldav_account.id, serialized)

    db_session.expire_all()
    event = db_session.query(CalendarEvent).filter_by(external_id="event-123").first()
    assert {p.identifier for p in event.people} == {"alice"}

    # Update: completely different attendee list
    mock_event_data["attendees"] = ["bob@example.com", "charlie@example.com"]
    serialized = _serialize_event_data(mock_event_data)
    result = calendar.sync_calendar_event(caldav_account.id, serialized)

    assert result["status"] == "processed"
    db_session.expire_all()
    event = db_session.query(CalendarEvent).filter_by(external_id="event-123").first()
    assert {p.identifier for p in event.people} == {"bob", "charlie"}


def test_update_event_clears_all_person_associations(
    mock_event_data, caldav_account, db_session, qdrant, alice, bob
):
    """Test that updating with no attendees clears all associations."""
    # Create event with attendees
    mock_event_data["attendees"] = ["alice@example.com", "bob@example.com"]
    serialized = _serialize_event_data(mock_event_data)
    calendar.sync_calendar_event(caldav_account.id, serialized)

    db_session.expire_all()
    event = db_session.query(CalendarEvent).filter_by(external_id="event-123").first()
    assert len(event.people) == 2

    # Update: no attendees
    mock_event_data["attendees"] = []
    serialized = _serialize_event_data(mock_event_data)
    result = calendar.sync_calendar_event(caldav_account.id, serialized)

    # The attendee list is part of the embedded text, so dropping it re-embeds
    assert result["status"] == "processed"
    db_session.expire_all()
    event = db_session.query(CalendarEvent).filter_by(external_id="event-123").first()
    assert event.people == []


@pytest.mark.parametrize("failure_stage", ["calendar_list", "events", "queue"])
def test_google_sync_records_failures(failure_stage, google_calendar_account, db_session):
    service = Mock()
    service.calendarList.return_value.list.return_value.execute.return_value = {"items": [{"id": "primary"}]}
    service.calendars.return_value.get.return_value.execute.return_value = {"summary": "Calendar"}
    service.events.return_value.list.return_value.execute.return_value = {"items": [{
        "id": "event-1", "summary": "Event", "start": {"dateTime": "2026-10-26T10:00:00Z"},
        "end": {"dateTime": "2026-10-26T11:00:00Z"},
    }]}
    google_calendar_account.calendar_ids = []
    db_session.commit()
    with (
        patch("memory.workers.tasks.calendar.refresh_credentials"),
        patch("memory.workers.tasks.calendar.build", return_value=service),
        patch("memory.workers.tasks.calendar.sync_calendar_event.delay") as queue,
    ):
        if failure_stage == "calendar_list":
            service.calendarList.return_value.list.return_value.execute.side_effect = RuntimeError("Google access denied")
        elif failure_stage == "events":
            service.events.return_value.list.return_value.execute.side_effect = RuntimeError("Google access denied")
        else:
            queue.side_effect = RuntimeError("Queue unavailable")
        with pytest.raises(RuntimeError):
            calendar.sync_calendar_account(google_calendar_account.id, force_full=True)
    db_session.refresh(google_calendar_account)
    assert google_calendar_account.sync_error
    assert google_calendar_account.sync_failing_since is not None
    assert google_calendar_account.last_sync_at is None


def empty_google_service(on_list=lambda: None) -> Mock:
    def listing():
        on_list()
        return {"items": []}

    service = Mock()
    service.calendarList.return_value.list.return_value.execute.side_effect = listing
    return service


def caldav_fetch(on_fetch=lambda: None):
    def fetch(*args, **kwargs):
        on_fetch()
        return FetchedEvents([], True)

    return fetch


@pytest.mark.parametrize("account_fixture", ["caldav_account", "google_calendar_account"])
def test_calendar_sync_holds_no_transaction_while_fetching(request, db_session, account_fixture):
    # Postgres kills a connection idle in a transaction for a minute, and a
    # CalDAV or Google fetch of several large calendars can take that long.
    account = request.getfixturevalue(account_fixture)
    db_session.expire_all()
    in_transaction = []

    def record():
        in_transaction.append(db_session.in_transaction())

    with (
        patch("memory.workers.tasks.calendar.make_session", lambda: nullcontext(db_session)),
        patch("memory.workers.tasks.calendar.fetch_caldav_events", caldav_fetch(record)),
        patch("memory.workers.tasks.calendar.refresh_credentials"),
        patch("memory.workers.tasks.calendar.build", return_value=empty_google_service(record)),
    ):
        calendar.sync_calendar_account(account.id)

    assert in_transaction == [False]


def test_calendar_sync_records_an_error_that_broke_its_transaction(caldav_account, db_session):
    def broken_connection(session, *args):
        # As when Postgres has killed the connection mid-sync
        session.execute(text("SELECT 1/0"))

    with (
        patch("memory.workers.tasks.calendar.make_session", lambda: nullcontext(db_session)),
        patch("memory.workers.tasks.calendar.fetch_caldav_events", return_value=FetchedEvents([], True)),
        patch("memory.workers.tasks.calendar.delete_stale_events", broken_connection),
        pytest.raises(DBAPIError),
    ):
        calendar.sync_calendar_account(caldav_account.id)

    db_session.expire_all()
    assert db_session.get(CalendarAccount, caldav_account.id).sync_error


@pytest.mark.parametrize("field, value", [("days_back", 3_000_000), ("sync_future_days", -5)])
def test_calendar_sync_records_a_stored_window_out_of_range(
    caldav_account, db_session, field, value
):
    setattr(caldav_account, field, value)
    db_session.commit()

    with (
        patch("memory.workers.tasks.calendar.fetch_caldav_events") as fetch,
        pytest.raises(ValueError),
    ):
        calendar.sync_calendar_account(caldav_account.id)

    db_session.refresh(caldav_account)
    assert (fetch.called, caldav_account.sync_error is not None) == (False, True)


def test_fetch_google_events_stops_at_the_event_cap_and_is_incomplete(
    google_calendar_account, db_session, monkeypatch
):
    monkeypatch.setattr(calendar, "MAX_SYNC_EVENTS", 2)
    service = Mock()
    service.calendars.return_value.get.return_value.execute.return_value = {"summary": "Cal"}
    page = {"items": [{
        "id": f"e{i}", "summary": "Event",
        "start": {"dateTime": "2026-10-26T10:00:00Z"}, "end": {"dateTime": "2026-10-26T11:00:00Z"},
    } for i in range(2)], "nextPageToken": "more"}
    service.events.return_value.list.return_value.execute.return_value = page
    now = datetime.now(timezone.utc)

    with (
        patch("memory.workers.tasks.calendar.refresh_credentials"),
        patch("memory.workers.tasks.calendar.build", return_value=service),
    ):
        fetched = calendar._fetch_google_calendar_events(
            google_calendar_account, ["primary"], now, now, db_session
        )

    assert (len(fetched.events), fetched.complete) == (2, False)


# =============================================================================
# Removing events deleted or cancelled upstream
# =============================================================================


def stored_event(account: CalendarAccount, external_id: str | None, start: datetime):
    return CalendarEvent(
        modality="calendar",
        sha256=f"{account.id}:{external_id}:{start}".encode().ljust(32, b"-")[:32],
        event_title="Event",
        start_time=start,
        calendar_account_id=account.id,
        external_id=external_id,
    )


def fetched_event(external_id: str, start: datetime) -> EventData:
    return EventData(
        title="Event", start_time=start, external_id=external_id, attendees=[]
    )


@pytest.fixture
def stored_events(db_session, caldav_account, google_calendar_account):
    """Events in both accounts around a 30-days-back / 90-days-ahead window."""
    now = datetime.now(timezone.utc)
    starts = {
        "seen": now + timedelta(days=1),
        "gone": now + timedelta(days=2),
        "near-future-edge": now + timedelta(days=90, hours=-1),
        "near-past-edge": now - timedelta(days=30, hours=-1),
        "before-window": now - timedelta(days=60),
    }
    for account in (caldav_account, google_calendar_account):
        db_session.add_all(
            [stored_event(account, ext, start) for ext, start in starts.items()]
        )
        db_session.add(stored_event(account, None, now + timedelta(days=3)))
    db_session.commit()
    return fetched_event("seen", starts["seen"])


def remaining_ids(db_session, account: CalendarAccount) -> set[str | None]:
    db_session.expire_all()
    events = db_session.query(CalendarEvent).filter_by(calendar_account_id=account.id)
    return {e.external_id for e in events}


ALL_STORED = {
    "seen", "gone", "near-future-edge", "near-past-edge", "before-window", None
}


@pytest.mark.parametrize(
    "account_fixture, fetcher",
    [
        ("caldav_account", "fetch_caldav_events"),
        ("google_calendar_account", "_fetch_google_calendar_events"),
    ],
)
@pytest.mark.parametrize(
    "complete, expected",
    [(True, ALL_STORED - {"gone", None}), (False, ALL_STORED)],
)
def test_sync_calendar_account_deletes_events_gone_upstream(
    request, db_session, stored_events, account_fixture, fetcher, complete, expected
):
    account = request.getfixturevalue(account_fixture)
    other = {
        "caldav_account": "google_calendar_account",
        "google_calendar_account": "caldav_account",
    }[account_fixture]

    with (
        patch(
            f"memory.workers.tasks.calendar.{fetcher}",
            return_value=FetchedEvents([stored_events], complete),
        ),
        patch("memory.workers.tasks.calendar.sync_calendar_event.delay"),
    ):
        result = calendar.sync_calendar_account(account.id)

    assert result["events_deleted"] == len(ALL_STORED - expected)
    assert remaining_ids(db_session, account) == expected
    assert remaining_ids(db_session, request.getfixturevalue(other)) == ALL_STORED


WINDOW = (datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 12, 31, tzinfo=timezone.utc))
LONDON = """BEGIN:VTIMEZONE\r
TZID:Europe/London\r
BEGIN:STANDARD\r
DTSTART:19701025T020000\r
TZOFFSETFROM:+0100\r
TZOFFSETTO:+0000\r
RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU\r
END:STANDARD\r
BEGIN:DAYLIGHT\r
DTSTART:19700329T010000\r
TZOFFSETFROM:+0000\r
TZOFFSETTO:+0100\r
RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU\r
END:DAYLIGHT\r
END:VTIMEZONE\r
"""
# A moved occurrence listed before its master, as servers may send it
WEEKLY_SERIES = (
    "UID:s1\r\nRECURRENCE-ID;TZID=Europe/London:20260720T090000\r\n"
    "DTSTART;TZID=Europe/London:20260720T150000\r\nSUMMARY:Moved",
    "UID:s1\r\nDTSTART;TZID=Europe/London:20260105T090000\r\n"
    "DTEND;TZID=Europe/London:20260105T100000\r\nRRULE:FREQ=WEEKLY\r\n"
    "EXDATE;TZID=Europe/London:20260713T090000\r\nSUMMARY:Weekly",
)


def caldav_object(ics: str) -> SimpleNamespace:
    """A CalDAV calendar object as caldav returns it, from iCalendar text."""
    return SimpleNamespace(icalendar_instance=icalendar.Calendar.from_ical(ics))


def vcalendar(*vevents: str, timezones: str = "") -> str:
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\n" + timezones + "".join(
        f"BEGIN:VEVENT\r\n{v.strip()}\r\nEND:VEVENT\r\n" for v in vevents
    ) + "END:VCALENDAR\r\n"


@pytest.mark.parametrize(
    "attendee_lines",
    [
        "ATTENDEE:mailto:alice@example.com\r\nATTENDEE:mailto:bob@example.com",
        "ATTENDEE;CN=Alice:MAILTO:alice@example.com\r\nATTENDEE:Mailto:bob@example.com",
    ],
)
def test_parse_caldav_event_strips_the_mailto_scheme_in_any_case(attendee_lines):
    ics = vcalendar(f"UID:u1\r\nDTSTART:20260105T090000Z\r\n{attendee_lines}")

    [event] = calendar.caldav_object_events(caldav_object(ics), "Work", "cal", *WINDOW)

    assert event.get("attendees") == ["alice@example.com", "bob@example.com"]


def test_a_caldav_series_is_stored_as_its_occurrences():
    obj = caldav_object(vcalendar(*WEEKLY_SERIES, timezones=LONDON))
    july = (datetime(2026, 7, 1, tzinfo=timezone.utc), datetime(2026, 8, 1, tzinfo=timezone.utc))

    events = calendar.caldav_object_events(obj, "Work", "cal", *july)

    # 13 July was deleted (EXDATE) and 20 July moved to 15:00; 09:00 London
    # is 08:00 UTC in summer
    assert [(e.get("external_id"), e["start_time"].astimezone(timezone.utc).hour, e["title"]) for e in events] == [
        ("s1_20260706T080000Z", 8, "Weekly"),
        ("s1_20260720T080000Z", 14, "Moved"),
        ("s1_20260727T080000Z", 8, "Weekly"),
    ]
    assert {e.get("recurrence_rule") for e in events} == {None}


def test_a_series_too_costly_to_expand_is_stopped():
    # Walking 2020 to the window second by second would take minutes
    obj = caldav_object(vcalendar("UID:old\r\nDTSTART:20200101T000000Z\r\nRRULE:FREQ=SECONDLY"))

    with pytest.raises(CheckTimedOut):
        calendar.caldav_object_events(obj, "Work", "cal", *WINDOW)


def test_a_series_yields_at_most_its_cap_of_occurrences(monkeypatch):
    monkeypatch.setattr(calendar, "MAX_SERIES_OCCURRENCES", 5)
    obj = caldav_object(vcalendar("UID:hourly\r\nDTSTART:20260701T000000Z\r\nRRULE:FREQ=HOURLY"))

    events = calendar.caldav_object_events(obj, "Work", "cal", *WINDOW)

    assert len(events) == 5


@pytest.mark.parametrize(
    "dtstart, start_utc",
    [
        # Floating: "9:00 wherever I am", so the owner's wall clock (EST in December).
        ("DTSTART:20261210T090000", datetime(2026, 12, 10, 14, tzinfo=timezone.utc)),
        ("DTSTART:20261210T090000Z", datetime(2026, 12, 10, 9, tzinfo=timezone.utc)),
        ("DTSTART;TZID=Europe/London:20261210T090000", datetime(2026, 12, 10, 9, tzinfo=timezone.utc)),
    ],
)
def test_a_floating_caldav_time_is_on_the_owners_wall_clock(dtstart, start_utc):
    obj = caldav_object(vcalendar(f"UID:f1\r\n{dtstart}\r\nDTEND:20261210T100000", timezones=LONDON))

    [event] = calendar.caldav_object_events(obj, "Work", "cal", *WINDOW, zone="America/New_York")

    assert (event["start_time"], event.get("end_time")) == (start_utc, datetime(2026, 12, 10, 15, tzinfo=timezone.utc))


def test_a_floating_caldav_series_keeps_the_owners_wall_clock_across_dst():
    obj = caldav_object(vcalendar("UID:fs\r\nDTSTART:20260301T090000\r\nRRULE:FREQ=WEEKLY;COUNT=3"))

    events = calendar.caldav_object_events(obj, "Work", "cal", *WINDOW, zone="America/New_York")

    # New York moves to daylight time on 8 March 2026.
    assert [e["start_time"].astimezone(timezone.utc).hour for e in events] == [14, 13, 13]


@patch("memory.workers.tasks.calendar.fetch_caldav_events", return_value=FetchedEvents([], True))
def test_a_caldav_account_is_read_on_its_owners_clock(mock_fetch, caldav_account, regular_user, db_session):
    regular_user.timezone = "America/New_York"
    caldav_account.user_id = regular_user.id
    db_session.commit()

    calendar.sync_calendar_account(caldav_account.id)

    assert mock_fetch.call_args.kwargs["zone"] == "America/New_York"


def test_a_single_caldav_event_keeps_its_uid():
    obj = caldav_object(vcalendar("UID:one\r\nDTSTART:20260301T090000Z"))

    [event] = calendar.caldav_object_events(obj, "Work", "cal", *WINDOW)

    assert (event.get("external_id"), event.get("calendar_id")) == ("one", "cal")


def uidless_ids(summary: str, rrule: str = "", dtstamp: str = "20260101T000000Z") -> list[str | None]:
    ics = vcalendar(f"DTSTAMP:{dtstamp}\r\nDTSTART:20260105T090000Z\r\n{rrule}SUMMARY:{summary}")
    return [e.get("external_id") for e in calendar.caldav_object_events(caldav_object(ics), "Work", "cal", *WINDOW)]


# Without an id an event couldn't be judged stale, so its old versions would pile up
@pytest.mark.parametrize(
    "rrule, count", [("", 1), ("RRULE:FREQ=WEEKLY;COUNT=2\r\n", 2)], ids=["single", "series"]
)
def test_caldav_events_without_uids_get_stable_ids_of_their_own(rrule, count):
    first = uidless_ids("Standup", rrule)
    restamped = uidless_ids("Standup", rrule, dtstamp="20261111T111111Z")
    edited = uidless_ids("Retro", rrule)

    assert first == restamped
    assert len(set(first + edited)) == 2 * count
    assert [i for i in first + edited if not str(i).startswith("nouid-")] == []


def run_inline(*args):
    calendar.sync_calendar_event(*args)
    return Mock()


def test_uidless_events_stored_without_an_id_are_replaced_by_their_nouid_versions(
    caldav_account, db_session, qdrant
):
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)
    # As stored before UID-less events got ids or calendars were recorded
    db_session.add_all([
        stored_event(caldav_account, None, start),
        stored_in(caldav_account, None, None, start - timedelta(days=300), "FREQ=WEEKLY;COUNT=2"),
    ])
    db_session.commit()
    dtstart = f"DTSTART:{start:%Y%m%dT%H%M%SZ}\r\n"
    events = [
        event
        for vevent in (f"{dtstart}SUMMARY:Single", f"{dtstart}RRULE:FREQ=WEEKLY;COUNT=2\r\nSUMMARY:Series")
        for event in calendar.caldav_object_events(
            caldav_object(vcalendar(vevent)), "Work", "cal", start - timedelta(days=30), start + timedelta(days=60)
        )
    ]

    with (
        patch("memory.workers.tasks.calendar.fetch_caldav_events", return_value=FetchedEvents(events, True, frozenset({"cal"}))),
        patch("memory.workers.tasks.calendar.sync_calendar_event.delay", side_effect=run_inline),
    ):
        calendar.sync_calendar_account(caldav_account.id)

    assert remaining_ids(db_session, caldav_account) == {e.get("external_id") for e in events}
    assert len({e.get("external_id") for e in events}) == 3


def calendar_ids_by_event(db_session, account: CalendarAccount) -> dict[str | None, list[str]]:
    db_session.expire_all()
    events = db_session.query(CalendarEvent).filter_by(calendar_account_id=account.id)
    return {e.external_id: e.calendar_ids for e in events}


def test_the_same_event_in_two_calendars_is_stored_once(
    mock_event_data, caldav_account, db_session, qdrant
):
    copies = [
        cast(EventData, {**mock_event_data, "calendar_id": calendar_id, "calendar_name": calendar_id})
        for calendar_id in ("primary", "colleague")
    ]
    fetched = FetchedEvents(copies, True, frozenset({"primary", "colleague"}))

    with (
        patch("memory.workers.tasks.calendar.fetch_caldav_events", return_value=fetched),
        patch("memory.workers.tasks.calendar.sync_calendar_event.delay", side_effect=run_inline) as delay,
    ):
        calendar.sync_calendar_account(caldav_account.id)

    assert delay.call_count == 1
    assert calendar_ids_by_event(db_session, caldav_account) == {"event-123": ["colleague", "primary"]}
    assert db_session.query(CalendarEvent).filter_by(external_id="event-123").one().calendar_name == "primary"


def google_copy(calendar_id: str, detail: dict) -> EventData:
    start = datetime.now(timezone.utc) + timedelta(days=2)
    event = {
        "id": "meeting",
        "start": {"dateTime": start.isoformat()},
        "end": {"dateTime": (start + timedelta(hours=1)).isoformat()},
        **detail,
    }
    return _parse_google_event(event, calendar_id, calendar_id)


# What a free/busy-only or private copy of a meeting carries
STUB: dict = {"visibility": "private"}
FULL = {
    "summary": "Planning",
    "description": "Q3 roadmap",
    "attendees": [{"email": "me@example.com"}, {"email": "colleague@example.com"}],
}
SPARSE = {"summary": "Planning"}


@pytest.mark.parametrize(
    "copies, own, stored_from",
    [
        ([("colleague", STUB), ("other", FULL)], frozenset(), "other"),
        ([("colleague", FULL), ("me@example.com", SPARSE)], frozenset({"me@example.com"}), "me@example.com"),
        ([("colleague", FULL), ("other", FULL)], frozenset(), "colleague"),
    ],
    ids=["stub-first", "own-calendar-wins", "tie-keeps-first"],
)
def test_one_per_event_keeps_the_most_detailed_copy(copies, own, stored_from):
    events = [google_copy(calendar_id, detail) for calendar_id, detail in copies]

    (kept,) = calendar.one_per_event(events, own)

    assert kept.get("calendar_id") == stored_from


def test_a_google_sync_stores_the_owners_own_copy(
    google_calendar_account, google_account, db_session, qdrant
):
    owner_calendar = google_account.email.upper()
    fetched = FetchedEvents(
        [google_copy("colleague", FULL), google_copy(owner_calendar, SPARSE)],
        True,
        frozenset({"colleague", owner_calendar}),
    )

    with (
        patch("memory.workers.tasks.calendar._fetch_google_calendar_events", return_value=fetched),
        patch("memory.workers.tasks.calendar.sync_calendar_event.delay", side_effect=run_inline),
    ):
        calendar.sync_calendar_account(google_calendar_account.id)

    db_session.expire_all()
    assert db_session.query(CalendarEvent).filter_by(external_id="meeting").one().calendar_name == owner_calendar


def owned_caldav_account(db_session, user) -> CalendarAccount:
    account = CalendarAccount(
        name="Work", calendar_type="caldav", caldav_url="https://caldav.example.com",
        caldav_username="u", caldav_password="p", user_id=user.id,
    )
    db_session.add(account)
    db_session.commit()
    return account


def test_a_removed_and_readded_account_takes_its_events_back(mock_event_data, db_session, qdrant):
    user = HumanUser(name="Owner", email="owner@example.com", password_hash="x")
    db_session.add(user)
    db_session.commit()
    removed = owned_caldav_account(db_session, user)
    event = cast(EventData, {**mock_event_data, "calendar_ids": ["primary"]})
    calendar.sync_calendar_event(removed.id, _serialize_event_data(event))
    db_session.delete(removed)
    db_session.commit()

    readded = owned_caldav_account(db_session, user)
    event = cast(EventData, {**mock_event_data, "calendar_ids": ["colleague"]})
    calendar.sync_calendar_event(readded.id, _serialize_event_data(event))

    db_session.expire_all()
    rows = db_session.query(CalendarEvent).filter_by(external_id="event-123").all()
    assert [(r.calendar_account_id, r.calendar_ids, r.sha256) for r in rows] == [
        (readded.id, ["colleague"], _create_event_hash(readded.id, event))
    ]


def test_an_event_stored_before_calendars_were_recorded_is_adopted(
    mock_event_data, caldav_account, db_session, qdrant
):
    # Dated 2024, outside the sync window
    calendar.sync_calendar_event(caldav_account.id, _serialize_event_data(mock_event_data))
    copies = [cast(EventData, {**mock_event_data, "calendar_id": c}) for c in ("primary", "colleague")]
    fetched = FetchedEvents(copies, True, frozenset({"primary", "colleague"}))

    with (
        patch("memory.workers.tasks.calendar.fetch_caldav_events", return_value=fetched),
        patch("memory.workers.tasks.calendar.sync_calendar_event.delay", side_effect=run_inline),
    ):
        calendar.sync_calendar_account(caldav_account.id)

    assert calendar_ids_by_event(db_session, caldav_account) == {"event-123": ["colleague", "primary"]}


def test_the_event_task_leaves_a_stored_events_calendars_to_the_stale_check(
    mock_event_data, caldav_account, db_session, qdrant
):
    # The account's stale check may already have recorded where it is now
    stored = cast(EventData, {**mock_event_data, "calendar_ids": ["a"]})
    calendar.sync_calendar_event(caldav_account.id, _serialize_event_data(stored))
    moved = cast(EventData, {**mock_event_data, "calendar_ids": ["c"]})

    calendar.sync_calendar_event(caldav_account.id, _serialize_event_data(moved))

    assert calendar_ids_by_event(db_session, caldav_account) == {"event-123": ["a"]}


def stored_in(account, calendar_ids, external_id, start, rule=None):
    event = stored_event(account, external_id, start)
    event.calendar_ids = calendar_ids
    event.recurrence_rule = rule
    event.sha256 = f"{calendar_ids}:{external_id}".encode().ljust(32, b"-")[:32]
    return event


def test_stale_events_are_judged_only_in_calendars_that_were_read(caldav_account, db_session):
    soon = datetime.now(timezone.utc) + timedelta(days=2)
    long_ago = datetime.now(timezone.utc) - timedelta(days=300)
    db_session.add_all([
        stored_in(caldav_account, ["a"], "kept", soon),
        stored_in(caldav_account, ["a"], "gone", soon),
        # A series stored whole before occurrences were: gone though it began long ago
        stored_in(caldav_account, ["a"], "old-series", long_ago, "FREQ=WEEKLY"),
        # b wasn't read this time: nothing in it is judged
        stored_in(caldav_account, ["b"], "unread", soon),
        # Stored before calendars were recorded: judged only when all were read
        stored_in(caldav_account, [], "legacy", soon),
    ])
    db_session.commit()
    fetched = FetchedEvents(
        [EventData(title="E", start_time=soon, external_id="kept", calendar_id="a")],
        complete=False,
        calendars=frozenset({"a"}),
    )

    with (
        patch("memory.workers.tasks.calendar.fetch_caldav_events", return_value=fetched),
        patch("memory.workers.tasks.calendar.sync_calendar_event.delay"),
    ):
        calendar.sync_calendar_account(caldav_account.id)

    assert remaining_ids(db_session, caldav_account) == {"kept", "unread", "legacy"}


@pytest.mark.parametrize("complete, expected", [(True, {"kept"}), (False, {"kept", "deselected"})])
def test_a_complete_fetch_removes_events_of_calendars_no_longer_synced(
    caldav_account, db_session, complete, expected
):
    soon = datetime.now(timezone.utc) + timedelta(days=2)
    # Deselected by the user or deleted upstream: no fetch reads it again
    db_session.add_all([
        stored_in(caldav_account, ["a"], "kept", soon),
        stored_in(caldav_account, ["b"], "deselected", soon),
    ])
    db_session.commit()
    fetched = FetchedEvents(
        [EventData(title="E", start_time=soon, external_id="kept", calendar_id="a")],
        complete=complete,
        calendars=frozenset({"a"}),
    )

    with (
        patch("memory.workers.tasks.calendar.fetch_caldav_events", return_value=fetched),
        patch("memory.workers.tasks.calendar.sync_calendar_event.delay"),
    ):
        calendar.sync_calendar_account(caldav_account.id)

    assert remaining_ids(db_session, caldav_account) == expected


# A meeting in calendars a and b stays while any calendar that may hold it still could
@pytest.mark.parametrize(
    "returned_by, read, complete, expected",
    [
        (["b"], {"a", "b"}, True, {"meeting": ["b"]}),
        ([], {"a"}, False, {"meeting": ["b"]}),
        (["a"], {"a"}, True, {"meeting": ["a"]}),
        (["a", "c"], {"a", "b", "c"}, True, {"meeting": ["a", "c"]}),
        ([], {"a", "b"}, True, {}),
        ([], {"a", "b"}, False, {}),
    ],
    ids=["gone-from-a", "b-unread", "b-deselected", "moved-into-c", "gone-from-both", "gone-from-both-partial"],
)
def test_an_event_in_several_calendars_stays_until_gone_from_all(
    caldav_account, db_session, qdrant, returned_by, read, complete, expected
):
    soon = datetime.now(timezone.utc) + timedelta(days=2)
    db_session.add(stored_in(caldav_account, ["a", "b"], "meeting", soon))
    db_session.commit()
    fetched = FetchedEvents(
        [EventData(title="E", start_time=soon, external_id="meeting", calendar_id=c) for c in returned_by],
        complete=complete,
        calendars=frozenset(read),
    )

    with (
        patch("memory.workers.tasks.calendar.fetch_caldav_events", return_value=fetched),
        patch("memory.workers.tasks.calendar.sync_calendar_event.delay") as delay,
    ):
        calendar.sync_calendar_account(caldav_account.id)
    after_stale_check = calendar_ids_by_event(db_session, caldav_account)
    # The event tasks run once the account sync has committed
    for queued in delay.call_args_list:
        calendar.sync_calendar_event(*queued.args)

    assert (after_stale_check, calendar_ids_by_event(db_session, caldav_account)) == (expected, expected)


def caldav_calendar(cal_id: str, vevents=None, error: Exception | None = None):
    cal = Mock()
    cal.id = cal_id
    cal.name = cal_id
    cal.search.return_value = vevents or []
    cal.search.side_effect = error
    return cal


@pytest.mark.parametrize(
    "calendars, calendar_ids, parse_error, complete",
    [
        ([caldav_calendar("a"), caldav_calendar("b")], [], None, True),
        ([caldav_calendar("a")], ["a"], None, True),
        ([], [], None, False),
        ([caldav_calendar("a")], ["missing"], None, False),
        # A configured calendar deleted upstream
        ([caldav_calendar("a")], ["a", "deleted"], None, True),
        ([caldav_calendar("a"), caldav_calendar("b", error=OSError())], [], None, False),
        ([caldav_calendar("a", vevents=[Mock()])], [], ValueError(), False),
        # A series too costly to expand
        ([caldav_calendar("a", vevents=[Mock()])], [], CheckTimedOut(), False),
        # More calendars than a sync reads
        ([caldav_calendar(c) for c in "abc"], [], None, False),
    ],
)
def test_fetch_caldav_events_reports_completeness(
    calendars, calendar_ids, parse_error, complete, monkeypatch
):
    monkeypatch.setattr(calendar, "CALDAV_MAX_CALENDARS", 2)
    client = Mock()
    client.principal.return_value.calendars.return_value = calendars
    now = datetime.now(timezone.utc)

    with (
        patch("memory.workers.tasks.calendar.DAVClient", return_value=client),
        patch(
            "memory.workers.tasks.calendar.caldav_object_events",
            side_effect=parse_error,
        ),
    ):
        fetched = calendar.fetch_caldav_events(
            "https://caldav.example.com", "u", "p", calendar_ids, now, now
        )

    assert fetched.complete is complete


def test_fetch_google_events_without_calendars_is_incomplete(
    google_calendar_account, db_session
):
    service = Mock()
    service.calendarList.return_value.list.return_value.execute.return_value = {
        "items": []
    }
    now = datetime.now(timezone.utc)

    with (
        patch("memory.workers.tasks.calendar.refresh_credentials"),
        patch("memory.workers.tasks.calendar.build", return_value=service),
    ):
        fetched = calendar._fetch_google_calendar_events(
            google_calendar_account, [], now, now, db_session
        )

    assert fetched == FetchedEvents([], False)


def google_events_request(calendarId: str, **kwargs) -> Mock:
    request = Mock()
    request.execute.return_value = {"items": [{
        "id": f"event-{calendarId}", "summary": "Event",
        "start": {"dateTime": "2026-10-26T10:00:00Z"},
        "end": {"dateTime": "2026-10-26T11:00:00Z"},
    }]}
    return request


def test_fetch_google_events_reads_every_page_of_the_calendar_list(
    google_calendar_account, db_session
):
    service = Mock()
    calendar_list = service.calendarList.return_value.list
    calendar_list.return_value.execute.side_effect = [
        {"items": [{"id": "cal-1"}], "nextPageToken": "page-2"},
        {"items": [{"id": "cal-2"}]},
    ]
    service.calendars.return_value.get.return_value.execute.return_value = {"summary": "Calendar"}
    service.events.return_value.list.side_effect = google_events_request
    now = datetime.now(timezone.utc)

    with (
        patch("memory.workers.tasks.calendar.refresh_credentials"),
        patch("memory.workers.tasks.calendar.build", return_value=service),
    ):
        fetched = calendar._fetch_google_calendar_events(
            google_calendar_account, [], now, now, db_session
        )

    assert [e.get("external_id") for e in fetched.events] == ["event-cal-1", "event-cal-2"]
    assert fetched.complete is True
    assert calendar_list.call_args_list == [call(pageToken=None), call(pageToken="page-2")]


@pytest.mark.parametrize("rule, has_cost", [("FREQ=WEEKLY;BYDAY=MO", True), (None, False)])
def test_sync_calendar_event_records_the_rules_cost(
    mock_event_data, caldav_account, db_session, no_embedding, rule, has_cost
):
    mock_event_data["recurrence_rule"] = rule

    calendar.sync_calendar_event(caldav_account.id, _serialize_event_data(mock_event_data))

    event = db_session.query(CalendarEvent).filter_by(external_id="event-123").one()
    assert (event.recurrence_cost_ms is not None) is has_cost


def test_sync_calendar_event_measures_a_rule_checked_without_its_cost(
    mock_event_data, caldav_account, db_session, no_embedding
):
    mock_event_data["recurrence_rule"] = "FREQ=WEEKLY;BYDAY=MO"
    calendar.sync_calendar_event(caldav_account.id, _serialize_event_data(mock_event_data))
    db_session.query(CalendarEvent).filter_by(external_id="event-123").update(
        {"recurrence_expandable": True, "recurrence_cost_ms": None}
    )
    db_session.commit()

    calendar.sync_calendar_event(caldav_account.id, _serialize_event_data(mock_event_data))

    event = db_session.query(CalendarEvent).filter_by(external_id="event-123").one()
    db_session.refresh(event)
    assert event.recurrence_cost_ms is not None
