"""Tests for polling API endpoints (public endpoints only).

Authenticated poll management is done via MCP tools and tested separately.
"""

import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from memory.api import polls
from memory.api.auth import create_user_session
from memory.common.db.models import AvailabilityPoll, HumanUser, PollResponse, PollAvailability, PollStatus


# Note: app_client, client, and user fixtures are defined in conftest.py


@pytest.fixture
def sample_poll(db_session, user):
    """Create a sample poll for testing."""
    poll = AvailabilityPoll(
        title="Test Poll",
        user_id=user.id,
        datetime_start=datetime(2026, 2, 1, 9, 0, tzinfo=timezone.utc),
        datetime_end=datetime(2026, 2, 5, 17, 0, tzinfo=timezone.utc),
        slot_duration_minutes=30,
        status=PollStatus.OPEN.value,
    )
    db_session.add(poll)
    db_session.commit()
    db_session.refresh(poll)
    return poll


# Public endpoint tests


def test_get_poll_for_response(client: TestClient, sample_poll):
    """Test getting poll details for responding (public, no auth)."""
    response = client.get(f"/api/polls/respond/{sample_poll.slug}")
    assert response.status_code == 200
    data = response.json()
    assert data["title"] == "Test Poll"
    assert data["slug"] == sample_poll.slug
    assert data["status"] == "open"
    assert "datetime_start" in data
    assert "datetime_end" in data


def test_get_poll_for_response_not_found(client: TestClient):
    """Test getting non-existent poll returns 404."""
    response = client.get("/api/polls/respond/nonexistent")
    assert response.status_code == 404


def test_submit_response_success(client: TestClient, sample_poll):
    """Test submitting a response without authentication."""
    slot_start = datetime(2026, 2, 2, 10, 0, tzinfo=timezone.utc)
    slot_end = datetime(2026, 2, 2, 10, 30, tzinfo=timezone.utc)

    response = client.post(
        f"/api/polls/respond/{sample_poll.slug}",
        json={
            "respondent_name": "Alice",
            "availabilities": [
                {
                    "slot_start": slot_start.isoformat(),
                    "slot_end": slot_end.isoformat(),
                    "availability_level": 1,
                }
            ],
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "created"
    assert "edit_token" in data
    assert "response_id" in data


@pytest.mark.parametrize("existing, status", [(1, 200), (2, 409)])
def test_a_poll_takes_new_responses_only_up_to_its_cap(
    client: TestClient, sample_poll, db_session, monkeypatch, existing, status
):
    monkeypatch.setattr(polls, "MAX_POLL_RESPONSES", 2)
    db_session.add_all([PollResponse(poll_id=sample_poll.id, respondent_name=f"r{i}") for i in range(existing)])
    db_session.commit()

    response = client.post(
        f"/api/polls/respond/{sample_poll.slug}",
        json={"respondent_name": "late", "availabilities": []},
    )

    assert response.status_code == status


def test_submit_response_if_needed(client: TestClient, sample_poll):
    """Test submitting a response with if_needed level."""
    slot_start = datetime(2026, 2, 2, 11, 0, tzinfo=timezone.utc)
    slot_end = datetime(2026, 2, 2, 11, 30, tzinfo=timezone.utc)

    response = client.post(
        f"/api/polls/respond/{sample_poll.slug}",
        json={
            "respondent_name": "Bob",
            "availabilities": [
                {
                    "slot_start": slot_start.isoformat(),
                    "slot_end": slot_end.isoformat(),
                    "availability_level": 2,  # if_needed
                }
            ],
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "created"


def test_submit_response_slot_outside_range(client: TestClient, sample_poll):
    """Test that slots outside the poll's datetime range are rejected."""
    # Slot outside datetime range
    slot_start = datetime(2026, 2, 10, 10, 0, tzinfo=timezone.utc)
    slot_end = datetime(2026, 2, 10, 10, 30, tzinfo=timezone.utc)

    response = client.post(
        f"/api/polls/respond/{sample_poll.slug}",
        json={
            "respondent_name": "Charlie",
            "availabilities": [
                {
                    "slot_start": slot_start.isoformat(),
                    "slot_end": slot_end.isoformat(),
                    "availability_level": 1,
                }
            ],
        },
    )
    assert response.status_code == 400
    assert "outside poll time range" in response.json()["detail"]


def test_submit_response_invalid_availability_level(client: TestClient, sample_poll):
    """Test that invalid availability levels are rejected."""
    slot_start = datetime(2026, 2, 2, 10, 0, tzinfo=timezone.utc)
    slot_end = datetime(2026, 2, 2, 10, 30, tzinfo=timezone.utc)

    response = client.post(
        f"/api/polls/respond/{sample_poll.slug}",
        json={
            "respondent_name": "David",
            "availabilities": [
                {
                    "slot_start": slot_start.isoformat(),
                    "slot_end": slot_end.isoformat(),
                    "availability_level": 99,  # Invalid
                }
            ],
        },
    )
    assert response.status_code == 400
    assert "availability_level" in response.json()["detail"]


def test_submit_response_to_closed_poll(client: TestClient, db_session, user):
    """Test that responses cannot be submitted to closed polls."""
    poll = AvailabilityPoll(
        title="Closed Poll",
        user_id=user.id,
        datetime_start=datetime(2026, 2, 1, 9, 0, tzinfo=timezone.utc),
        datetime_end=datetime(2026, 2, 5, 17, 0, tzinfo=timezone.utc),
        status=PollStatus.CLOSED.value,
    )
    db_session.add(poll)
    db_session.commit()
    db_session.refresh(poll)

    slot_start = datetime(2026, 2, 2, 10, 0, tzinfo=timezone.utc)
    slot_end = datetime(2026, 2, 2, 10, 30, tzinfo=timezone.utc)

    response = client.post(
        f"/api/polls/respond/{poll.slug}",
        json={
            "respondent_name": "Eve",
            "availabilities": [
                {
                    "slot_start": slot_start.isoformat(),
                    "slot_end": slot_end.isoformat(),
                    "availability_level": 1,
                }
            ],
        },
    )
    assert response.status_code == 400
    assert "closed" in response.json()["detail"].lower()


def test_update_response_with_token(client: TestClient, sample_poll, db_session):
    """Test updating a response using edit token header."""
    # Create response
    response_obj = PollResponse(
        poll_id=sample_poll.id,
        respondent_name="Alice",
    )
    db_session.add(response_obj)
    db_session.commit()
    db_session.refresh(response_obj)

    slot_start = datetime(2026, 2, 2, 10, 0, tzinfo=timezone.utc)
    slot_end = datetime(2026, 2, 2, 10, 30, tzinfo=timezone.utc)

    response = client.put(
        f"/api/polls/respond/{sample_poll.slug}/{response_obj.id}",
        headers={"X-Edit-Token": response_obj.edit_token},
        json={
            "respondent_name": "Alice Updated",
            "availabilities": [
                {
                    "slot_start": slot_start.isoformat(),
                    "slot_end": slot_end.isoformat(),
                    "availability_level": 2,
                }
            ],
        },
    )
    assert response.status_code == 200


@pytest.mark.parametrize("name", ["O'Brien", "Smith & Co", "<" * 255])
def test_a_respondent_name_survives_saving_and_editing_as_typed(client: TestClient, sample_poll, name):
    created = client.post(
        f"/api/polls/respond/{sample_poll.slug}", json={"respondent_name": f" {name} ", "availabilities": []}
    ).json()
    headers = {"X-Edit-Token": created["edit_token"]}
    url = f"/api/polls/respond/{sample_poll.slug}"
    # The edit form saves the name it was given back.
    stored = client.get(f"{url}/response", headers=headers).json()["respondent_name"]
    client.put(f"{url}/{created['response_id']}", headers=headers, json={"respondent_name": stored, "availabilities": []})

    assert client.get(f"{url}/response", headers=headers).json()["respondent_name"] == name


def test_update_response_invalid_token(client: TestClient, sample_poll, db_session):
    """Test that updating with invalid token fails."""
    response_obj = PollResponse(
        poll_id=sample_poll.id,
        respondent_name="Alice",
    )
    db_session.add(response_obj)
    db_session.commit()
    db_session.refresh(response_obj)

    slot_start = datetime(2026, 2, 2, 10, 0, tzinfo=timezone.utc)
    slot_end = datetime(2026, 2, 2, 10, 30, tzinfo=timezone.utc)

    response = client.put(
        f"/api/polls/respond/{sample_poll.slug}/{response_obj.id}",
        headers={"X-Edit-Token": "wrong-token"},
        json={
            "respondent_name": "Alice Updated",
            "availabilities": [
                {
                    "slot_start": slot_start.isoformat(),
                    "slot_end": slot_end.isoformat(),
                    "availability_level": 1,
                }
            ],
        },
    )
    assert response.status_code == 403


def test_get_response_by_token(client: TestClient, sample_poll, db_session):
    """Test fetching a response by edit token for editing."""
    # Create response with availability
    response_obj = PollResponse(
        poll_id=sample_poll.id,
        respondent_name="Alice",
    )
    db_session.add(response_obj)
    db_session.flush()

    slot_start = datetime(2026, 2, 2, 10, 0, tzinfo=timezone.utc)
    slot_end = datetime(2026, 2, 2, 10, 30, tzinfo=timezone.utc)

    avail = PollAvailability(
        response_id=response_obj.id,
        slot_start=slot_start,
        slot_end=slot_end,
        availability_level=1,
    )
    db_session.add(avail)
    db_session.commit()
    db_session.refresh(response_obj)

    response = client.get(
        f"/api/polls/respond/{sample_poll.slug}/response",
        headers={"X-Edit-Token": response_obj.edit_token},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["response_id"] == response_obj.id
    assert data["respondent_name"] == "Alice"
    assert len(data["availabilities"]) == 1


def test_get_response_by_token_not_found(client: TestClient, sample_poll):
    """Test that invalid edit token returns 404."""
    response = client.get(
        f"/api/polls/respond/{sample_poll.slug}/response",
        headers={"X-Edit-Token": "nonexistent-token"},
    )
    assert response.status_code == 404


def test_get_poll_results_public(client: TestClient, sample_poll, db_session):
    """Test getting aggregated results publicly."""
    # Add some responses
    slot_start = datetime(2026, 2, 2, 10, 0, tzinfo=timezone.utc)
    slot_end = datetime(2026, 2, 2, 10, 30, tzinfo=timezone.utc)

    response1 = PollResponse(poll_id=sample_poll.id, respondent_name="Alice")
    response2 = PollResponse(poll_id=sample_poll.id, respondent_name="Bob")
    db_session.add_all([response1, response2])
    db_session.flush()

    avail1 = PollAvailability(
        response_id=response1.id,
        slot_start=slot_start,
        slot_end=slot_end,
        availability_level=1,
    )
    avail2 = PollAvailability(
        response_id=response2.id,
        slot_start=slot_start,
        slot_end=slot_end,
        availability_level=1,
    )
    db_session.add_all([avail1, avail2])
    db_session.commit()

    response = client.get(f"/api/polls/respond/{sample_poll.slug}/results")
    assert response.status_code == 200
    data = response.json()
    assert data["response_count"] == 2
    assert "aggregated" in data
    assert "best_slots" in data
    assert len(data["aggregated"]) >= 1
    
    # Check aggregation correctness
    slot_agg = next(
        (s for s in data["aggregated"] if s["slot_start"] == slot_start.isoformat().replace("+00:00", "Z")),
        None
    )
    assert slot_agg is not None, f"Expected to find slot starting at {slot_start.isoformat()}"
    assert slot_agg["available_count"] == 2


def test_get_poll_results_empty(client: TestClient, sample_poll):
    """Test getting results for poll with no responses."""
    response = client.get(f"/api/polls/respond/{sample_poll.slug}/results")
    assert response.status_code == 200
    data = response.json()
    assert data["response_count"] == 0
    assert data["aggregated"] == []
    assert data["best_slots"] == []


@pytest.mark.parametrize(
    "viewer, is_owner",
    [("owner", True), ("other", False), ("anonymous", False)],
)
def test_get_poll_results_says_whether_viewer_owns_poll(
    client: TestClient, sample_poll, db_session, viewer, is_owner
):
    other = HumanUser(name="Other", email="other@example.com", password_hash="x")
    db_session.add(other)
    db_session.commit()
    tokens = {
        "owner": create_user_session(sample_poll.user_id, db_session),
        "other": create_user_session(other.id, db_session),
        "anonymous": "",
    }

    response = client.get(
        f"/api/polls/respond/{sample_poll.slug}/results",
        headers={"Authorization": f"Bearer {tokens[viewer]}"},
    )

    assert response.json()["is_owner"] is is_owner


# Model tests


def test_poll_slug_is_unique(db_session, user):
    """Test that poll slugs are unique."""
    poll1 = AvailabilityPoll(
        title="Poll 1",
        user_id=user.id,
        datetime_start=datetime(2026, 2, 1, 9, 0, tzinfo=timezone.utc),
        datetime_end=datetime(2026, 2, 5, 17, 0, tzinfo=timezone.utc),
    )
    poll2 = AvailabilityPoll(
        title="Poll 2",
        user_id=user.id,
        datetime_start=datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc),
        datetime_end=datetime(2026, 3, 5, 17, 0, tzinfo=timezone.utc),
    )
    db_session.add_all([poll1, poll2])
    db_session.commit()

    assert poll1.slug != poll2.slug
    assert len(poll1.slug) == 12  # Updated slug length
    assert len(poll2.slug) == 12


def test_poll_is_open_property(db_session, user):
    """Test the is_open property correctly reflects poll state."""
    # Open poll
    open_poll = AvailabilityPoll(
        title="Open",
        user_id=user.id,
        datetime_start=datetime(2026, 2, 1, 9, 0, tzinfo=timezone.utc),
        datetime_end=datetime(2026, 2, 5, 17, 0, tzinfo=timezone.utc),
        status=PollStatus.OPEN.value,
    )
    assert open_poll.is_open is True

    # Closed poll
    closed_poll = AvailabilityPoll(
        title="Closed",
        user_id=user.id,
        datetime_start=datetime(2026, 2, 1, 9, 0, tzinfo=timezone.utc),
        datetime_end=datetime(2026, 2, 5, 17, 0, tzinfo=timezone.utc),
        status=PollStatus.CLOSED.value,
    )
    assert closed_poll.is_open is False

    # Poll with past closes_at
    expired_poll = AvailabilityPoll(
        title="Expired",
        user_id=user.id,
        datetime_start=datetime(2026, 2, 1, 9, 0, tzinfo=timezone.utc),
        datetime_end=datetime(2026, 2, 5, 17, 0, tzinfo=timezone.utc),
        status=PollStatus.OPEN.value,
        closes_at=datetime.now(timezone.utc) - timedelta(days=1),
    )
    assert expired_poll.is_open is False


def test_poll_response_edit_token_is_stored_hashed(db_session, sample_poll):
    response = PollResponse(poll_id=sample_poll.id, respondent_name="Alice")
    plaintext = response.edit_token
    db_session.add(response)
    db_session.commit()

    assert len(plaintext) == 32
    assert response.edit_token_hash == hashlib.sha256(plaintext.encode()).hexdigest()
    db_session.expunge_all()
    with pytest.raises(AttributeError):
        db_session.get(PollResponse, response.id).edit_token


def test_submit_response_tz_naive_datetime(client: TestClient, sample_poll):
    """Tz-naive datetimes from clients (no Z suffix) must not raise TypeError."""
    response = client.post(
        f"/api/polls/respond/{sample_poll.slug}",
        json={
            "respondent_name": "TzNaive",
            "availabilities": [
                {
                    # No timezone suffix — Pydantic produces a tz-naive datetime
                    "slot_start": "2026-02-02T10:00:00",
                    "slot_end": "2026-02-02T10:30:00",
                    "availability_level": 1,
                }
            ],
        },
    )
    # Should succeed (treated as UTC) rather than 500 TypeError
    assert response.status_code == 200


def test_poll_availability_cascade_delete(db_session, sample_poll):
    """Test that deleting a response cascades to availabilities."""
    response = PollResponse(
        poll_id=sample_poll.id,
        respondent_name="Alice",
    )
    db_session.add(response)
    db_session.flush()
    
    avail = PollAvailability(
        response_id=response.id,
        slot_start=datetime(2026, 2, 2, 10, 0, tzinfo=timezone.utc),
        slot_end=datetime(2026, 2, 2, 10, 30, tzinfo=timezone.utc),
        availability_level=1,
    )
    db_session.add(avail)
    db_session.commit()
    
    avail_id = avail.id
    db_session.delete(response)
    db_session.commit()
    
    # Availability should be deleted
    assert db_session.get(PollAvailability, avail_id) is None


@pytest.fixture
def daily_window_poll(db_session, user):
    """Nine to five in New York each day, across the 2026-03-08 DST change."""
    poll = AvailabilityPoll(
        title="Windowed",
        user_id=user.id,
        datetime_start=datetime(2026, 3, 6, 14, 0, tzinfo=timezone.utc),
        datetime_end=datetime(2026, 3, 10, 21, 0, tzinfo=timezone.utc),
        slot_duration_minutes=30,
        window_timezone="America/New_York",
        window_start_hour=9,
        window_end_hour=17,
        status=PollStatus.OPEN.value,
    )
    db_session.add(poll)
    db_session.commit()
    db_session.refresh(poll)
    return poll


@pytest.mark.parametrize(
    "slot_start, status_code",
    [
        (datetime(2026, 3, 7, 14, 0, tzinfo=timezone.utc), 200),  # 09:00 EST
        (datetime(2026, 3, 7, 21, 30, tzinfo=timezone.utc), 200),  # 16:30 EST
        (datetime(2026, 3, 9, 13, 0, tzinfo=timezone.utc), 200),  # 09:00 EDT
        (datetime(2026, 3, 7, 7, 0, tzinfo=timezone.utc), 400),  # 02:00 EST
        (datetime(2026, 3, 7, 22, 0, tzinfo=timezone.utc), 400),  # 17:00 EST
        (datetime(2026, 3, 9, 21, 0, tzinfo=timezone.utc), 400),  # 17:00 EDT
    ],
)
def test_submit_response_respects_daily_window(
    client: TestClient, daily_window_poll, slot_start, status_code
):
    response = client.post(
        f"/api/polls/respond/{daily_window_poll.slug}",
        json={
            "respondent_name": "Dana",
            "availabilities": [
                {
                    "slot_start": slot_start.isoformat(),
                    "slot_end": (slot_start + timedelta(minutes=30)).isoformat(),
                    "availability_level": 1,
                }
            ],
        },
    )
    assert response.status_code == status_code


def test_get_poll_returns_daily_window(client: TestClient, daily_window_poll):
    data = client.get(f"/api/polls/respond/{daily_window_poll.slug}").json()
    assert (data["window_timezone"], data["window_start_hour"], data["window_end_hour"]) == (
        "America/New_York",
        9,
        17,
    )


def test_poll_results_leave_out_slots_outside_daily_window(
    client: TestClient, daily_window_poll, db_session
):
    respondent = PollResponse(poll_id=daily_window_poll.id, respondent_name="Eve")
    db_session.add(respondent)
    db_session.flush()
    inside = datetime(2026, 3, 7, 14, 0, tzinfo=timezone.utc)  # 09:00 EST
    outside = datetime(2026, 3, 7, 7, 0, tzinfo=timezone.utc)  # 02:00 EST
    db_session.add_all(
        PollAvailability(
            response_id=respondent.id,
            slot_start=start,
            slot_end=start + timedelta(minutes=30),
            availability_level=1,
        )
        for start in (inside, outside)
    )
    db_session.commit()

    data = client.get(f"/api/polls/respond/{daily_window_poll.slug}/results").json()
    assert [s["slot_start"] for s in data["aggregated"]] == ["2026-03-07T14:00:00Z"]


def test_poll_results_leave_out_slots_outside_the_poll_range(client: TestClient, sample_poll, db_session):
    respondent = PollResponse(poll_id=sample_poll.id, respondent_name="Finn")
    db_session.add(respondent)
    db_session.flush()
    inside = datetime(2026, 2, 2, 10, 0, tzinfo=timezone.utc)
    after_end = datetime(2026, 2, 6, 10, 0, tzinfo=timezone.utc)
    db_session.add_all(
        PollAvailability(
            response_id=respondent.id,
            slot_start=start,
            slot_end=start + timedelta(minutes=30),
            availability_level=1,
        )
        for start in (inside, after_end)
    )
    db_session.commit()

    data = client.get(f"/api/polls/respond/{sample_poll.slug}/results").json()
    assert [s["slot_start"] for s in data["aggregated"]] == ["2026-02-02T10:00:00Z"]
