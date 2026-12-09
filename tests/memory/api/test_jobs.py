"""Tests for jobs API endpoints."""

from datetime import timezone as _tz
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from memory.api.jobs import parse_iso_datetime_query
from memory.common.db.models import HumanUser, JobStatus, JobType, PendingJob, User


# Note: app_client, client, and user fixtures are defined in conftest.py


@pytest.fixture
def non_admin_client(client, user):
    """Test client that authenticates as a non-admin user (scopes=['read']).

    Uses the existing `client` fixture (which sets up db_session), and
    temporarily swaps get_current_user to return a non-admin mock.
    """
    from memory.api.auth import get_current_user
    from memory.api.app import app

    prev_auth = app.dependency_overrides.get(get_current_user)

    mock_user = MagicMock()
    mock_user.id = user.id
    mock_user.email = user.email
    mock_user.scopes = ["read"]

    app.dependency_overrides[get_current_user] = lambda: mock_user
    yield client
    # Restore — prev_auth is always set because app_client sets it at session scope
    if prev_auth is not None:
        app.dependency_overrides[get_current_user] = prev_auth
    else:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def job_for_user(db_session, user):
    """Create a job owned by the test user."""
    job = PendingJob(
        job_type=JobType.MEETING.value,
        external_id="user-job-ext-123",
        params={"title": "Test Meeting"},
        status=JobStatus.PENDING.value,
        user_id=user.id,
    )
    db_session.add(job)
    db_session.commit()
    return job


@pytest.fixture
def other_user(db_session):
    """Create a different user for testing cross-user access."""
    existing = db_session.query(User).filter(User.id == 99999).first()
    if existing:
        return existing
    other = HumanUser(
        id=99999,
        name="Other User",
        email="other@example.com",
        password_hash="bcrypt_hash_placeholder",
    )
    db_session.add(other)
    db_session.commit()
    return other


@pytest.fixture
def job_for_other_user(db_session, other_user):
    """Create a job owned by a different user."""
    job = PendingJob(
        job_type=JobType.MEETING.value,
        external_id="other-user-job",
        params={"title": "Other User Meeting"},
        status=JobStatus.PENDING.value,
        user_id=other_user.id,
    )
    db_session.add(job)
    db_session.commit()
    return job


@pytest.fixture
def failed_job(db_session, user):
    """Create a failed job for retry testing."""
    job = PendingJob(
        job_type=JobType.MEETING.value,
        external_id="failed-job-ext",
        params={"title": "Failed Meeting"},
        status=JobStatus.FAILED.value,
        error_message="Processing failed",
        user_id=user.id,
    )
    db_session.add(job)
    db_session.commit()
    return job


def test_get_job_by_id(client: TestClient, job_for_user):
    """Test getting a job by ID."""
    response = client.get(f"/api/jobs/{job_for_user.id}")

    assert response.status_code == 200
    data = response.json()
    assert data["id"] == job_for_user.id
    assert data["job_type"] == "meeting"
    assert data["status"] == "pending"
    assert data["external_id"] == "user-job-ext-123"


def test_get_job_not_found(client: TestClient):
    """Test getting a non-existent job."""
    response = client.get("/api/jobs/99999")

    assert response.status_code == 404
    assert response.json()["detail"] == "Job not found"


def test_get_job_other_user_returns_404(non_admin_client: TestClient, job_for_other_user):
    """Test that non-admin users cannot see other users' jobs."""
    response = non_admin_client.get(f"/api/jobs/{job_for_other_user.id}")

    # Should return 404 (not 403) to avoid leaking job existence
    assert response.status_code == 404
    assert response.json()["detail"] == "Job not found"


def test_get_job_by_external_id(client: TestClient, job_for_user):
    """Test getting a job by external ID."""
    response = client.get(f"/api/jobs/external/{job_for_user.external_id}")

    assert response.status_code == 200
    data = response.json()
    assert data["id"] == job_for_user.id
    assert data["external_id"] == job_for_user.external_id


def test_get_job_by_external_id_ignores_another_users_newer_job(
    client: TestClient, db_session, job_for_user, other_user
):
    db_session.add(
        PendingJob(
            job_type=JobType.MEETING.value,
            external_id=job_for_user.external_id,
            params={},
            user_id=other_user.id,
        )
    )
    db_session.commit()

    response = client.get(f"/api/jobs/external/{job_for_user.external_id}")

    assert (response.status_code, response.json()["id"]) == (200, job_for_user.id)


def test_get_job_by_external_id_with_type_filter(client: TestClient, db_session, user):
    """Test getting a job by external ID with job type filter."""
    # Create jobs with same external_id but different types
    job1 = PendingJob(
        job_type=JobType.MEETING.value,
        external_id="shared-ext-id",
        params={},
        status=JobStatus.PENDING.value,
        user_id=user.id,
    )
    job2 = PendingJob(
        job_type=JobType.REPROCESS.value,
        external_id="shared-ext-id",
        params={},
        status=JobStatus.COMPLETE.value,
        user_id=user.id,
    )
    db_session.add_all([job1, job2])
    db_session.commit()

    # Filter by job_type=meeting
    response = client.get("/api/jobs/external/shared-ext-id?job_type=meeting")

    assert response.status_code == 200
    data = response.json()
    assert data["job_type"] == "meeting"


def test_get_job_by_external_id_not_found(client: TestClient):
    """Test getting a job by non-existent external ID."""
    response = client.get("/api/jobs/external/nonexistent-ext-id")

    assert response.status_code == 404
    assert response.json()["detail"] == "Job not found"


def test_get_job_by_external_id_other_user(non_admin_client: TestClient, job_for_other_user):
    """Test that external_id lookup respects user ownership."""
    response = non_admin_client.get(f"/api/jobs/external/{job_for_other_user.external_id}")

    assert response.status_code == 404


def test_list_jobs(client: TestClient, db_session, user):
    """Test listing jobs for current user."""
    # Create multiple jobs
    for i in range(3):
        job = PendingJob(
            job_type=JobType.MEETING.value,
            external_id=f"list-test-{i}",
            params={},
            status=JobStatus.PENDING.value,
            user_id=user.id,
        )
        db_session.add(job)
    db_session.commit()

    response = client.get("/api/jobs")

    assert response.status_code == 200
    data = response.json()
    assert len(data) >= 3


def test_list_jobs_filter_by_status(client: TestClient, db_session, user):
    """Test filtering jobs by status."""
    # Create jobs with different statuses
    pending = PendingJob(
        job_type=JobType.MEETING.value,
        params={},
        status=JobStatus.PENDING.value,
        user_id=user.id,
    )
    complete = PendingJob(
        job_type=JobType.MEETING.value,
        params={},
        status=JobStatus.COMPLETE.value,
        user_id=user.id,
    )
    db_session.add_all([pending, complete])
    db_session.commit()

    response = client.get("/api/jobs?status=pending")

    assert response.status_code == 200
    data = response.json()
    assert all(job["status"] == "pending" for job in data)


def test_list_jobs_filter_by_type(client: TestClient, db_session, user):
    """Test filtering jobs by job type."""
    meeting = PendingJob(
        job_type=JobType.MEETING.value,
        params={},
        status=JobStatus.PENDING.value,
        user_id=user.id,
    )
    reprocess = PendingJob(
        job_type=JobType.REPROCESS.value,
        params={},
        status=JobStatus.PENDING.value,
        user_id=user.id,
    )
    db_session.add_all([meeting, reprocess])
    db_session.commit()

    response = client.get("/api/jobs?job_type=meeting")

    assert response.status_code == 200
    data = response.json()
    assert all(job["job_type"] == "meeting" for job in data)


def test_job_counts_cover_all_jobs_of_the_user_not_a_page(
    non_admin_client: TestClient, db_session, user, job_for_other_user
):
    statuses = [JobStatus.FAILED] * 2 + [JobStatus.COMPLETE] * 3
    db_session.add_all(
        PendingJob(job_type=JobType.MEETING.value, params={}, status=s.value, user_id=user.id)
        for s in statuses
    )
    db_session.commit()

    response = non_admin_client.get("/api/jobs/counts")

    assert response.status_code == 200
    assert response.json() == {"pending": 0, "processing": 0, "complete": 3, "failed": 2}


@pytest.mark.parametrize(
    "query, expected",
    [
        ("job_type=meeting", {"complete": 1, "failed": 0}),
        ("source=automatic", {"complete": 0, "failed": 1}),
    ],
)
def test_job_counts_honour_non_status_filters(
    client: TestClient, db_session, user, query, expected
):
    db_session.add_all(
        [
            PendingJob(job_type="meeting", params={}, status="complete", user_id=user.id),
            PendingJob(job_type="other", params={}, status="failed", user_id=None),
        ]
    )
    db_session.commit()

    response = client.get(f"/api/jobs/counts?{query}")

    assert response.status_code == 200
    assert {k: response.json()[k] for k in expected} == expected


def test_list_jobs_pagination(client: TestClient, db_session, user):
    """Test job listing pagination."""
    # Create 5 jobs
    for i in range(5):
        job = PendingJob(
            job_type=JobType.MEETING.value,
            external_id=f"page-test-{i}",
            params={},
            status=JobStatus.PENDING.value,
            user_id=user.id,
        )
        db_session.add(job)
    db_session.commit()

    # Get first page
    response1 = client.get("/api/jobs?limit=2&offset=0")
    assert response1.status_code == 200
    page1 = response1.json()
    assert len(page1) == 2

    # Get second page
    response2 = client.get("/api/jobs?limit=2&offset=2")
    assert response2.status_code == 200
    page2 = response2.json()
    assert len(page2) == 2

    # Pages should have different jobs
    page1_ids = {job["id"] for job in page1}
    page2_ids = {job["id"] for job in page2}
    assert page1_ids.isdisjoint(page2_ids)


def test_list_jobs_excludes_other_users(non_admin_client: TestClient, job_for_other_user, user):
    """Test that list_jobs only returns current user's jobs."""
    response = non_admin_client.get("/api/jobs")

    assert response.status_code == 200
    data = response.json()
    # Should not contain the other user's job
    job_ids = [job["id"] for job in data]
    assert job_for_other_user.id not in job_ids


def test_retry_job_not_found(client: TestClient):
    """Test retrying a non-existent job."""
    response = client.post("/api/jobs/99999/retry")

    assert response.status_code == 404


def test_retry_job_wrong_status(client: TestClient, job_for_user):
    """Test retrying a job that isn't failed."""
    # job_for_user has status=pending
    response = client.post(f"/api/jobs/{job_for_user.id}/retry")

    assert response.status_code == 400
    assert "Only failed jobs can be retried" in response.json()["detail"]


@pytest.mark.parametrize(
    "action, status",
    [("retry", JobStatus.FAILED), ("reingest", JobStatus.FAILED), ("reingest", JobStatus.COMPLETE)],
)
def test_rerunning_a_job_resets_and_redispatches_the_same_job(
    client: TestClient, db_session, user, action, status
):
    from unittest.mock import patch
    from memory.common.jobs import celery_app

    job = PendingJob(
        job_type=JobType.MEETING.value,
        params={
            "title": "Test Meeting",
            "_task_name": "memory.workers.tasks.meetings.process_meeting",
        },
        status=status.value,
        error_message="Previous failure",
        user_id=user.id,
    )
    db_session.add(job)
    db_session.commit()
    original_id = job.id

    with patch.object(
        celery_app, "send_task", return_value=type("Task", (), {"id": "celery-retry"})()
    ) as send_task:
        response = client.post(f"/api/jobs/{job.id}/{action}")

    assert response.status_code == 200
    data = response.json()
    assert (data["id"], data["status"], data["job_type"], data["error_message"]) == (
        original_id, "pending", "meeting", None
    )
    assert send_task.call_args.args[0] == "memory.workers.tasks.meetings.process_meeting"


def test_retry_job_missing_task_name(client: TestClient, db_session, user):
    """Test retry fails for jobs without _task_name (old jobs)."""
    old_job = PendingJob(
        job_type=JobType.MEETING.value,
        params={"title": "Old job"},  # No _task_name
        status=JobStatus.FAILED.value,
        user_id=user.id,
    )
    db_session.add(old_job)
    db_session.commit()

    response = client.post(f"/api/jobs/{old_job.id}/retry")

    assert response.status_code == 400
    assert "missing _task_name" in response.json()["detail"]


def test_retry_job_other_user(non_admin_client: TestClient, db_session, other_user):
    """Test that non-admin users cannot retry other users' jobs."""
    # Create a failed job for another user
    other_job = PendingJob(
        job_type=JobType.MEETING.value,
        params={},
        status=JobStatus.FAILED.value,
        user_id=other_user.id,
    )
    db_session.add(other_job)
    db_session.commit()

    response = non_admin_client.post(f"/api/jobs/{other_job.id}/retry")

    assert response.status_code == 404


def test_route_ordering_external_before_job_id(client: TestClient, job_for_user):
    """Test that /external/{external_id} route works and isn't captured by /{job_id}."""
    # This tests the route ordering fix - "external" should not be parsed as an integer
    response = client.get("/api/jobs/external/user-job-ext-123")

    # Should succeed (not fail with "invalid integer")
    assert response.status_code == 200
    assert response.json()["external_id"] == "user-job-ext-123"


def test_get_job_includes_user_id(client: TestClient, job_for_user):
    """Test that job responses include user_id field."""
    response = client.get(f"/api/jobs/{job_for_user.id}")

    assert response.status_code == 200
    data = response.json()
    assert "user_id" in data
    assert data["user_id"] == job_for_user.user_id


def test_list_jobs_includes_user_id(client: TestClient, job_for_user):
    """Test that listed jobs include user_id field."""
    response = client.get("/api/jobs")

    assert response.status_code == 200
    data = response.json()
    assert len(data) > 0
    assert "user_id" in data[0]


def test_get_job_types_empty(client: TestClient):
    """Test getting job types when no jobs exist."""
    response = client.get("/api/jobs/types")

    assert response.status_code == 200
    data = response.json()
    assert isinstance(data, list)


def test_get_job_types(client: TestClient, db_session, user):
    """Test getting distinct job types."""
    jobs = [
        PendingJob(
            job_type=JobType.MEETING.value, params={},
            status=JobStatus.PENDING.value, user_id=user.id,
        ),
        PendingJob(
            job_type=JobType.REPROCESS.value, params={},
            status=JobStatus.PENDING.value, user_id=user.id,
        ),
        PendingJob(
            job_type=JobType.MEETING.value, params={},
            status=JobStatus.COMPLETE.value, user_id=user.id,
        ),
    ]
    db_session.add_all(jobs)
    db_session.commit()

    response = client.get("/api/jobs/types")

    assert response.status_code == 200
    data = response.json()
    assert "meeting" in data
    assert "reprocess" in data
    # Should be deduplicated (meeting appears twice in DB but once in response)
    assert data.count("meeting") == 1


# ---------- Admin user tests ----------


@pytest.fixture
def admin_user(db_session):
    """Create an admin user with * scope."""
    existing = db_session.query(User).filter(User.id == 2).first()
    if existing:
        existing.scopes = ["*"]
        db_session.commit()
        return existing
    admin = HumanUser(
        id=2,
        name="Admin User",
        email="admin@example.com",
        password_hash="bcrypt_hash_placeholder",
        scopes=["*"],
    )
    db_session.add(admin)
    db_session.commit()
    return admin


@pytest.fixture
def admin_client(app_client, db_session, admin_user):
    """Get a test client authenticated as admin user."""
    from unittest.mock import MagicMock, patch
    from memory.api import auth
    from memory.api.auth import get_current_user
    from memory.common.db.connection import get_session

    test_client, app = app_client

    # Save existing auth override to restore after
    prev_auth = app.dependency_overrides.get(get_current_user)

    mock_admin = MagicMock()
    mock_admin.id = admin_user.id
    mock_admin.email = admin_user.email
    mock_admin.scopes = ["*"]

    def get_test_session():
        try:
            yield db_session
        finally:
            pass

    # Patch auth to return admin user
    with patch.object(auth, "get_session_user", return_value=mock_admin):
        app.dependency_overrides[get_session] = get_test_session
        # An earlier test's override may still name a non-admin.
        app.dependency_overrides[get_current_user] = lambda: mock_admin
        yield test_client
        app.dependency_overrides.pop(get_session, None)
    # Restore the session-scoped auth override
    if prev_auth is not None:
        app.dependency_overrides[get_current_user] = prev_auth
    else:
        app.dependency_overrides.pop(get_current_user, None)


def test_admin_can_see_other_user_job(admin_client: TestClient, job_for_other_user):
    """Test that admin can view another user's job."""
    response = admin_client.get(f"/api/jobs/{job_for_other_user.id}")

    assert response.status_code == 200
    data = response.json()
    assert data["id"] == job_for_other_user.id


def test_admin_list_all_users_jobs(admin_client: TestClient, db_session, user, other_user):
    """Test that admin with no user_id filter sees all jobs."""
    # Create jobs for both users
    job1 = PendingJob(
        job_type=JobType.MEETING.value,
        params={},
        status=JobStatus.PENDING.value,
        user_id=user.id,
        external_id="admin-test-user1",
    )
    job2 = PendingJob(
        job_type=JobType.MEETING.value,
        params={},
        status=JobStatus.PENDING.value,
        user_id=other_user.id,
        external_id="admin-test-other",
    )
    db_session.add_all([job1, job2])
    db_session.commit()

    response = admin_client.get("/api/jobs")

    assert response.status_code == 200
    data = response.json()
    job_ids = [j["id"] for j in data]
    # Admin should see both jobs
    assert job1.id in job_ids
    assert job2.id in job_ids


def test_admin_filter_by_user_id(admin_client: TestClient, db_session, user, other_user):
    """Test that admin can filter jobs by user_id."""
    # Create jobs for both users
    job1 = PendingJob(
        job_type=JobType.MEETING.value,
        params={},
        status=JobStatus.PENDING.value,
        user_id=user.id,
        external_id="filter-test-user1",
    )
    job2 = PendingJob(
        job_type=JobType.MEETING.value,
        params={},
        status=JobStatus.PENDING.value,
        user_id=other_user.id,
        external_id="filter-test-other",
    )
    db_session.add_all([job1, job2])
    db_session.commit()

    # Filter by specific user
    response = admin_client.get(f"/api/jobs?user_id={other_user.id}")

    assert response.status_code == 200
    data = response.json()
    # Should only see other_user's jobs when filtering
    job_ids = [j["id"] for j in data]
    assert job2.id in job_ids
    # job1 should not appear (belongs to user, not other_user)
    filtered_job = [j for j in data if j["external_id"] == "filter-test-user1"]
    assert len(filtered_job) == 0


def test_admin_filter_nonexistent_user(admin_client: TestClient):
    """Test that admin filtering by non-existent user returns 404."""
    response = admin_client.get("/api/jobs?user_id=999999")

    assert response.status_code == 404
    assert response.json()["detail"] == "User not found"


def test_non_admin_cannot_filter_by_user_id(non_admin_client: TestClient, job_for_other_user):
    """Test that non-admin users cannot use user_id filter to see other users' jobs."""
    # Regular client (non-admin) trying to filter by other user's ID
    response = non_admin_client.get(f"/api/jobs?user_id={job_for_other_user.user_id}")

    assert response.status_code == 200
    data = response.json()
    # Should not see other user's job even with user_id filter
    job_ids = [j["id"] for j in data]
    assert job_for_other_user.id not in job_ids


# ---------- /api/jobs/types cross-tenant isolation ----------


def test_get_job_types_non_admin_excludes_other_users(
    non_admin_client: TestClient, db_session, user, other_user
):
    """Non-admins should only see job types from their own jobs.

    Without the user_id filter, this endpoint leaked the set of job
    types active across the whole system, which can reveal which
    integrations other users have configured (custom job types).
    """
    db_session.add_all([
        PendingJob(
            job_type=JobType.MEETING.value, params={},
            status=JobStatus.PENDING.value, user_id=user.id,
        ),
        PendingJob(
            job_type=JobType.REPROCESS.value, params={},
            status=JobStatus.PENDING.value, user_id=other_user.id,
        ),
    ])
    db_session.commit()

    response = non_admin_client.get("/api/jobs/types")

    assert response.status_code == 200
    types = response.json()
    assert "meeting" in types
    assert "reprocess" not in types


def test_get_job_types_admin_sees_all(
    admin_client: TestClient, db_session, user, other_user
):
    """Admin sees every job type across users."""
    db_session.add_all([
        PendingJob(
            job_type=JobType.MEETING.value, params={},
            status=JobStatus.PENDING.value, user_id=user.id,
        ),
        PendingJob(
            job_type=JobType.REPROCESS.value, params={},
            status=JobStatus.PENDING.value, user_id=other_user.id,
        ),
    ])
    db_session.commit()

    response = admin_client.get("/api/jobs/types")

    assert response.status_code == 200
    types = response.json()
    assert {"meeting", "reprocess"} <= set(types)


# ---------- /api/jobs created_after/created_before garbage handling ----------


@pytest.mark.parametrize("param", ["created_after", "created_before"])
def test_list_jobs_garbage_datetime_returns_400(client: TestClient, param):
    """A non-ISO datetime should be a clean 400, not a 500.

    `datetime.fromisoformat("yesterday")` raises ValueError; before this
    fix the exception escaped the handler and the request 500'd.
    """
    response = client.get(f"/api/jobs?{param}=not-a-date")

    assert response.status_code == 400
    assert param in response.json()["detail"]


def test_list_jobs_valid_datetime_still_works(client: TestClient, job_for_user):
    """The happy path with an ISO datetime should still return jobs."""
    # An obviously-old timestamp so the test job qualifies.
    response = client.get("/api/jobs?created_after=2000-01-01T00:00:00Z")

    assert response.status_code == 200
    ids = {j["id"] for j in response.json()}
    assert job_for_user.id in ids


# ---------- parse_iso_datetime_query unit-level coverage ----------
#
# The endpoint-level tests above already pin the API contract (400 on
# garbage, Z-suffix happy path). These exercise the helper directly so a
# regression in just the helper (without breaking the endpoint) still
# trips a test.

def test_parse_iso_datetime_query_passthrough_none():
    assert parse_iso_datetime_query("x", None) is None


@pytest.mark.parametrize(
    "raw, expected_offset",
    [
        ("2025-01-02T03:04:05Z", _tz.utc),  # Z-suffix
        ("2025-01-02T03:04:05+00:00", _tz.utc),  # explicit +00:00
        ("2025-01-02T03:04:05", _tz.utc),  # naive → coerced to UTC
    ],
)
def test_parse_iso_datetime_query_returns_utc_aware(raw, expected_offset):
    parsed = parse_iso_datetime_query("x", raw)
    assert parsed is not None
    assert parsed.utcoffset() == expected_offset.utcoffset(parsed)


def test_parse_iso_datetime_query_preserves_explicit_offset():
    """A non-UTC offset must survive intact — the helper only fills in
    the tz when the input is naive, never relabels."""
    parsed = parse_iso_datetime_query("x", "2025-01-02T03:04:05+05:00")
    assert parsed is not None
    offset = parsed.utcoffset()
    assert offset is not None
    # +05:00 is 18000s, must NOT be relabeled to UTC.
    assert offset.total_seconds() == 5 * 3600


def test_parse_iso_datetime_query_garbage_raises_400():
    """Non-ISO input surfaces as HTTPException(400), with the param name
    in the detail so the client can identify which arg was bad."""
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        parse_iso_datetime_query("created_after", "yesterday")
    assert exc.value.status_code == 400
    assert "created_after" in exc.value.detail
