"""Tests for meetings API endpoints."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from memory.common import jobs
from memory.common.db.models import HumanUser, JobType, PendingJob


def test_create_meeting_queues_job(client: TestClient, user):
    """Test creating a meeting queues a processing job."""
    with patch("memory.api.meetings.dispatch_job") as mock_dispatch:
        mock_job = type("MockJob", (), {
            "id": 100,
            "status": "pending",
        })()
        mock_dispatch.return_value = type("DispatchResult", (), {
            "job": mock_job,
            "is_new": True,
            "message": "Job queued. Track status via GET /api/jobs/100",
        })()

        response = client.post(
            "/meetings",
            json={
                "transcript": "Speaker 1: Hello\nSpeaker 2: Hi there",
                "title": "Test Meeting",
                "meeting_date": "2024-01-15T10:00:00",
                "duration_minutes": 30,
                "attendees": ["Alice", "Bob"],
                "source_tool": "zoom",
                "external_id": "meeting-ext-123",
                "tags": ["project-x"],
            },
        )

    assert response.status_code == 200
    data = response.json()
    assert data["job_id"] == 100
    assert data["status"] == "queued"
    assert data["external_id"] == "meeting-ext-123"
    assert "Job queued" in data["message"]

    # Verify dispatch_job was called correctly
    mock_dispatch.assert_called_once()
    call_kwargs = mock_dispatch.call_args.kwargs
    assert call_kwargs["job_type"] == JobType.MEETING
    assert call_kwargs["external_id"] == "meeting-ext-123"
    # ``transcript`` is REQUIRED by process_meeting, so it must NOT be
    # excluded from params — otherwise retry_failed_job would crash with
    # TypeError. The size cap on the request bounds storage cost.
    assert "exclude_from_params" not in call_kwargs or "transcript" not in (
        call_kwargs.get("exclude_from_params") or []
    )
    assert call_kwargs["task_kwargs"]["title"] == "Test Meeting"
    assert call_kwargs["task_kwargs"]["transcript"] == "Speaker 1: Hello\nSpeaker 2: Hi there"


@pytest.fixture
def squatter(db_session):
    """Another user who already submitted meeting "shared-1"."""
    other = HumanUser(name="Squatter", email="squatter@example.com", password_hash="x")
    db_session.add(other)
    db_session.flush()
    job = PendingJob(job_type=JobType.MEETING.value, external_id="shared-1", params={}, user_id=other.id)
    db_session.add(job)
    db_session.commit()
    return job


@pytest.mark.parametrize("external_id", ["shared-1", "push:5:rec-42", "01HXYZFIREFLIES"])
def test_create_meeting_ids_are_namespaced_to_the_submitter(
    client: TestClient, user, squatter, external_id
):
    with patch.object(jobs.celery_app, "send_task", return_value=type("Task", (), {"id": "t"})()) as send:
        response = client.post("/meetings", json={"transcript": "Hi", "external_id": external_id})

    assert (response.status_code, response.json()["status"]) == (200, "queued")
    assert response.json()["job_id"] != squatter.id
    assert send.call_args.kwargs["kwargs"]["external_id"] == f"api:{user.id}:{external_id}"


def test_create_meeting_resubmission_returns_the_submitters_job(client: TestClient, user, squatter):
    with patch.object(jobs.celery_app, "send_task", return_value=type("Task", (), {"id": "t"})()) as send:
        first = client.post("/meetings", json={"transcript": "Hi", "external_id": "shared-1"}).json()
        again = client.post("/meetings", json={"transcript": "Hi", "external_id": "shared-1"}).json()

    assert (again["job_id"], again["status"], send.call_count) == (first["job_id"], "pending", 1)


def test_create_meeting_minimal_request(client: TestClient, user):
    """Test creating a meeting with only required fields."""
    with patch("memory.api.meetings.dispatch_job") as mock_dispatch:
        mock_job = type("MockJob", (), {"id": 101, "status": "pending"})()
        mock_dispatch.return_value = type("DispatchResult", (), {
            "job": mock_job,
            "is_new": True,
            "message": "Job queued",
        })()

        response = client.post(
            "/meetings",
            json={"transcript": "Meeting content here"},
        )

    assert response.status_code == 200
    assert response.json()["job_id"] == 101


def test_create_meeting_idempotent_returns_existing(client: TestClient, user):
    """Test that duplicate external_id returns existing job."""
    with patch("memory.api.meetings.dispatch_job") as mock_dispatch:
        mock_job = type("MockJob", (), {
            "id": 50,
            "status": "processing",
        })()
        mock_dispatch.return_value = type("DispatchResult", (), {
            "job": mock_job,
            "is_new": False,
            "message": "Job already exists with status: processing",
        })()

        response = client.post(
            "/meetings",
            json={
                "transcript": "Some content",
                "external_id": "already-exists-123",
            },
        )

    assert response.status_code == 200
    data = response.json()
    assert data["job_id"] == 50
    assert data["status"] == "processing"  # Not "queued"


def test_create_meeting_transcript_too_large(client: TestClient, user):
    """Test that oversized transcripts are rejected."""
    # MAX_TRANSCRIPT_SIZE is 500_000 (500KB)
    large_transcript = "x" * 600_000

    response = client.post(
        "/meetings",
        json={"transcript": large_transcript},
    )

    assert response.status_code == 400
    assert "exceeds maximum size" in response.json()["detail"]


def test_create_meeting_does_not_exclude_transcript_from_params(client: TestClient, user):
    """Transcript MUST be persisted in job params so retries work.

    ``retry_failed_job`` rebuilds ``task_kwargs`` from ``PendingJob.params``
    alone, and ``process_meeting.transcript`` has no default — dropping it
    from params would make retries crash with TypeError. The 500 KB
    transcript size cap on the route bounds storage cost. See
    ``api/meetings.py``.
    """
    with patch("memory.api.meetings.dispatch_job") as mock_dispatch:
        mock_job = type("MockJob", (), {"id": 102, "status": "pending"})()
        mock_dispatch.return_value = type("DispatchResult", (), {
            "job": mock_job,
            "is_new": True,
            "message": "Job queued",
        })()

        response = client.post(
            "/meetings",
            json={
                "transcript": "This is a very long transcript...",
                "title": "Big Meeting",
            },
        )

    assert response.status_code == 200

    call_kwargs = mock_dispatch.call_args.kwargs
    # transcript must be in task_kwargs so the worker receives it.
    assert call_kwargs["task_kwargs"]["transcript"] == "This is a very long transcript..."
    # And it must NOT be excluded — params are needed for retry.
    excluded = call_kwargs.get("exclude_from_params") or []
    assert "transcript" not in excluded


def test_create_meeting_records_uploader(client: TestClient, user):
    with patch("memory.api.meetings.dispatch_job") as mock_dispatch:
        mock_job = type("MockJob", (), {"id": 103, "status": "pending"})()
        mock_dispatch.return_value = type("DispatchResult", (), {
            "job": mock_job,
            "is_new": True,
            "message": "Job queued",
        })()

        client.post("/meetings", json={"transcript": "content"})

    call_kwargs = mock_dispatch.call_args.kwargs
    assert call_kwargs["user_id"] == user.id
    assert call_kwargs["task_kwargs"]["creator_id"] == user.id


@pytest.mark.parametrize(
    "meeting_date, queued",
    [
        # No offset: the user's wall clock (Berlin is +02:00 in June).
        ("2024-06-15T14:30:00", "2024-06-15T12:30:00+00:00"),
        ("2024-06-15T14:30:00Z", "2024-06-15T14:30:00+00:00"),
        ("2024-06-15T14:30:00+05:00", "2024-06-15T09:30:00+00:00"),
    ],
)
def test_create_meeting_datetime_serialization(client: TestClient, user, db_session, meeting_date, queued):
    user.timezone = "Europe/Berlin"
    db_session.commit()
    with patch("memory.api.meetings.dispatch_job") as mock_dispatch:
        mock_job = type("MockJob", (), {"id": 104, "status": "pending"})()
        mock_dispatch.return_value = type("DispatchResult", (), {
            "job": mock_job,
            "is_new": True,
            "message": "Job queued",
        })()

        response = client.post(
            "/meetings",
            json={
                "transcript": "content",
                "meeting_date": meeting_date,
            },
        )

    assert response.status_code == 200
    assert mock_dispatch.call_args.kwargs["task_kwargs"]["meeting_date"] == queued
