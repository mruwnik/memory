# pyright: reportFunctionMemberAccess=false
"""Tests for job tracking utilities."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from celery import states
from celery.app.task import Context
from celery.exceptions import Ignore, Retry

from memory.common.db.models import HumanUser, PendingJob, JobStatus, JobType
from memory.common import celery_app as celery_module
from memory.common.db.models.events import CAUSING_EVENT, CAUSING_RUN
from memory.common import jobs as job_utils


@pytest.fixture
def test_user(db_session):
    """Create a test user for job ownership tests."""
    user = HumanUser.create_with_password(
        email="testuser@example.com",
        password="dummy-test-password",
        name="Test User",
    )
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture
def sample_job(db_session):
    """Create a sample pending job."""
    job = PendingJob(
        job_type=JobType.MEETING.value,
        external_id="test-external-123",
        params={"test_param": "value"},
        status=JobStatus.PENDING.value,
    )
    db_session.add(job)
    db_session.commit()
    return job


def test_create_job(db_session):
    """Test creating a new job."""
    job = job_utils.create_job(
        db_session,
        job_type=JobType.MEETING,
        params={"transcript_size": 1000},
        external_id="ext-123",
        user_id=None,
    )
    db_session.commit()

    assert job.id is not None
    assert job.job_type == "meeting"
    assert job.external_id == "ext-123"
    assert job.params == {"transcript_size": 1000}
    assert job.status == JobStatus.PENDING.value
    assert job.attempts == 0


def test_create_job_with_string_type(db_session):
    """Test creating a job with string job type."""
    job = job_utils.create_job(
        db_session,
        job_type="custom_type",
        params={},
    )
    db_session.commit()

    assert job.job_type == "custom_type"


def test_get_job(db_session, sample_job):
    """Test retrieving a job by ID."""
    retrieved = job_utils.get_job(db_session, sample_job.id)

    assert retrieved is not None
    assert retrieved.id == sample_job.id
    assert retrieved.external_id == sample_job.external_id


def test_get_job_not_found(db_session):
    """Test retrieving a non-existent job."""
    retrieved = job_utils.get_job(db_session, 99999)

    assert retrieved is None


def test_get_job_by_external_id(db_session, sample_job):
    """Test retrieving a job by external ID."""
    retrieved = job_utils.get_job_by_external_id(
        db_session, sample_job.external_id, user_id=None
    )

    assert retrieved is not None
    assert retrieved.id == sample_job.id


def test_get_job_by_external_id_with_type_filter(db_session, sample_job):
    """Test retrieving a job by external ID with job type filter."""
    # Matching job type
    retrieved = job_utils.get_job_by_external_id(
        db_session, sample_job.external_id, job_type=JobType.MEETING.value, user_id=None
    )
    assert retrieved is not None

    # Non-matching job type
    retrieved = job_utils.get_job_by_external_id(
        db_session, sample_job.external_id, job_type=JobType.REPROCESS.value, user_id=None
    )
    assert retrieved is None


def test_get_job_by_external_id_not_found(db_session):
    """Test retrieving a non-existent external ID."""
    retrieved = job_utils.get_job_by_external_id(db_session, "nonexistent", user_id=None)

    assert retrieved is None


@pytest.mark.parametrize("owner, found", [("submitter", True), ("other", False), (None, False)])
def test_get_job_by_external_id_matches_only_the_submitters_jobs(
    db_session, test_user, regular_user, owner, found
):
    users = {"submitter": test_user.id, "other": regular_user.id, None: None}
    job = PendingJob(
        job_type=JobType.MEETING.value, external_id="shared-key", params={}, user_id=users[owner]
    )
    db_session.add(job)
    db_session.commit()

    retrieved = job_utils.get_job_by_external_id(db_session, "shared-key", user_id=test_user.id)

    assert (retrieved is not None) is found


@pytest.mark.parametrize(
    "owner, is_new, result_owner", [("other", True, "submitter"), ("submitter", False, "submitter")]
)
def test_dispatch_job_dedupes_only_on_the_submitters_jobs(
    db_session, test_user, regular_user, owner, is_new, result_owner
):
    users = {"submitter": test_user.id, "other": regular_user.id}
    db_session.add(
        PendingJob(job_type=JobType.MEETING.value, external_id="shared-key", params={}, user_id=users[owner])
    )
    db_session.commit()

    with patch.object(job_utils.celery_app, "send_task", return_value=type("Task", (), {"id": "t"})()):
        result = job_utils.dispatch_job(
            session=db_session,
            job_type=JobType.MEETING,
            task_name="test.task",
            task_kwargs={},
            external_id="shared-key",
            user_id=test_user.id,
        )

    assert (result.is_new, result.job.user_id) == (is_new, users[result_owner])


def test_start_job(db_session, sample_job):
    """Test marking a job as processing."""
    job = job_utils.start_job(db_session, sample_job.id)
    db_session.commit()

    assert job is not None
    assert job.status == JobStatus.PROCESSING.value
    assert job.attempts == 1


def test_start_job_increments_attempts(db_session, sample_job):
    """Test that start_job increments attempts each time."""
    job_utils.start_job(db_session, sample_job.id)
    db_session.commit()

    job_utils.start_job(db_session, sample_job.id)
    db_session.commit()

    db_session.refresh(sample_job)
    assert sample_job.attempts == 2


def test_start_job_not_found(db_session):
    """Test starting a non-existent job."""
    job = job_utils.start_job(db_session, 99999)

    assert job is None


def test_complete_job(db_session, sample_job):
    """Test marking a job as complete."""
    job = job_utils.complete_job(
        db_session,
        sample_job.id,
        result_id=42,
        result_type="Meeting",
    )
    db_session.commit()

    assert job is not None
    assert job.status == JobStatus.COMPLETE.value
    assert job.result_id == 42
    assert job.result_type == "Meeting"
    assert job.completed_at is not None


def test_complete_job_without_result(db_session, sample_job):
    """Test marking a job as complete without result linking."""
    job = job_utils.complete_job(db_session, sample_job.id)
    db_session.commit()

    assert job is not None
    assert job.status == JobStatus.COMPLETE.value
    assert job.result_id is None
    assert job.result_type is None


def test_complete_job_not_found(db_session):
    """Test completing a non-existent job."""
    job = job_utils.complete_job(db_session, 99999)

    assert job is None


def test_fail_job(db_session, sample_job):
    """Test marking a job as failed."""
    error_msg = "Something went wrong"
    job = job_utils.fail_job(db_session, sample_job.id, error_msg)
    db_session.commit()

    assert job is not None
    assert job.status == JobStatus.FAILED.value
    assert job.error_message == error_msg
    assert job.completed_at is not None


def test_fail_job_not_found(db_session):
    """Test failing a non-existent job."""
    job = job_utils.fail_job(db_session, 99999, "error")

    assert job is None


def test_update_job_celery_task_id(db_session, sample_job):
    """Test updating job with Celery task ID."""
    celery_id = "abc-123-def"
    job_utils.update_job_celery_task_id(db_session, sample_job, celery_id)
    db_session.commit()

    db_session.refresh(sample_job)
    assert sample_job.celery_task_id == celery_id


def test_list_jobs_no_filter(db_session):
    """Test listing all jobs."""
    # Create multiple jobs with a unique tag in external_id so we can scope
    # the assertion — under xdist, tracked_task tests on the same worker
    # commit PendingJob rows that survive the per-test SAVEPOINT rollback.
    for i in range(3):
        job = PendingJob(
            job_type=JobType.MEETING.value,
            external_id=f"list-no-filter-ext-{i}",
            params={},
            status=JobStatus.PENDING.value,
        )
        db_session.add(job)
    db_session.commit()

    jobs = job_utils.list_jobs(db_session)
    ours = [j for j in jobs if j.external_id and j.external_id.startswith("list-no-filter-ext-")]

    assert len(ours) == 3


def test_list_jobs_filter_by_status(db_session):
    """Test listing jobs filtered by status."""
    # Create jobs with different statuses
    pending_job = PendingJob(
        job_type=JobType.MEETING.value,
        params={},
        status=JobStatus.PENDING.value,
    )
    complete_job = PendingJob(
        job_type=JobType.MEETING.value,
        params={},
        status=JobStatus.COMPLETE.value,
    )
    db_session.add_all([pending_job, complete_job])
    db_session.commit()

    pending_jobs = job_utils.list_jobs(db_session, status=JobStatus.PENDING)

    assert len(pending_jobs) == 1
    assert pending_jobs[0].status == JobStatus.PENDING.value


def test_list_jobs_filter_by_job_type(db_session):
    """Test listing jobs filtered by job type."""
    meeting_job = PendingJob(
        job_type=JobType.MEETING.value,
        params={},
        status=JobStatus.PENDING.value,
    )
    reprocess_job = PendingJob(
        job_type=JobType.REPROCESS.value,
        params={},
        status=JobStatus.PENDING.value,
    )
    db_session.add_all([meeting_job, reprocess_job])
    db_session.commit()

    meeting_jobs = job_utils.list_jobs(db_session, job_type=JobType.MEETING)

    assert len(meeting_jobs) == 1
    assert meeting_jobs[0].job_type == JobType.MEETING.value


def test_list_jobs_pagination(db_session):
    """Test listing jobs with limit and offset."""
    for i in range(5):
        job = PendingJob(
            job_type=JobType.MEETING.value,
            external_id=f"ext-{i}",
            params={},
            status=JobStatus.PENDING.value,
        )
        db_session.add(job)
    db_session.commit()

    # Get first page
    page1 = job_utils.list_jobs(db_session, limit=2, offset=0)
    assert len(page1) == 2

    # Get second page
    page2 = job_utils.list_jobs(db_session, limit=2, offset=2)
    assert len(page2) == 2

    # Ensure different jobs
    page1_ids = {j.id for j in page1}
    page2_ids = {j.id for j in page2}
    assert page1_ids.isdisjoint(page2_ids)


def test_pending_job_model_mark_methods(db_session):
    """Test the convenience methods on PendingJob model."""
    job = PendingJob(
        job_type=JobType.MEETING.value,
        params={},
        status=JobStatus.PENDING.value,
    )
    db_session.add(job)
    db_session.commit()

    # Test mark_processing
    job.mark_processing()
    db_session.commit()
    assert job.status == JobStatus.PROCESSING.value
    assert job.attempts == 1

    # Test mark_complete
    job.mark_complete(result_id=1, result_type="Test")
    db_session.commit()
    assert job.status == JobStatus.COMPLETE.value
    assert job.result_id == 1
    assert job.completed_at is not None

    # Test mark_failed (create new job)
    job2 = PendingJob(
        job_type=JobType.MEETING.value,
        params={},
        status=JobStatus.PROCESSING.value,
    )
    db_session.add(job2)
    db_session.commit()

    job2.mark_failed("Test error")
    db_session.commit()
    assert job2.status == JobStatus.FAILED.value
    assert job2.error_message == "Test error"
    assert job2.completed_at is not None


# =============================================================================
# dispatch_job tests
# =============================================================================


def test_dispatch_job_creates_job_and_dispatches_task(db_session):
    """Test dispatch_job creates job and dispatches Celery task."""
    with patch.object(
        job_utils.celery_app, "send_task", return_value=type("Task", (), {"id": "celery-123"})()
    ) as mock_send:
        result = job_utils.dispatch_job(
            session=db_session,
            job_type=JobType.MEETING,
            task_name="memory.workers.tasks.meetings.process_meeting",
            task_kwargs={"title": "Test Meeting", "transcript": "Content"},
        )

    assert result.is_new is True
    assert result.job.id is not None
    assert result.job.job_type == JobType.MEETING.value
    assert result.job.celery_task_id == mock_send.call_args.kwargs["task_id"]
    # params includes _task_name for retry support
    assert result.job.params["title"] == "Test Meeting"
    assert result.job.params["transcript"] == "Content"
    assert result.job.params["_task_name"] == "memory.workers.tasks.meetings.process_meeting"

    # Verify task was dispatched with job_id injected
    mock_send.assert_called_once()
    call_kwargs = mock_send.call_args.kwargs["kwargs"]
    assert call_kwargs["job_id"] == result.job.id
    assert call_kwargs["title"] == "Test Meeting"


def test_dispatch_job_excludes_fields_from_params(db_session):
    """Test dispatch_job excludes specified fields from stored params.

    Excludes ``meeting_date`` (an *optional* kwarg on ``process_meeting``)
    because the dispatcher fail-fasts on excluding *required* kwargs to
    keep ``retry_failed_job`` working — see ``dispatch_job`` for the
    rationale. The test verifies the exclusion mechanism itself, which
    is identical regardless of which kwarg is dropped.
    """
    with patch.object(
        job_utils.celery_app, "send_task", return_value=type("Task", (), {"id": "celery-456"})()
    ):
        result = job_utils.dispatch_job(
            session=db_session,
            job_type=JobType.MEETING,
            task_name="memory.workers.tasks.meetings.process_meeting",
            task_kwargs={
                "title": "Meeting",
                "transcript": "Very long content...",
                "meeting_date": "2024-01-15",
            },
            exclude_from_params=["meeting_date"],
        )

    # meeting_date should NOT be in params
    assert "meeting_date" not in result.job.params
    assert result.job.params["title"] == "Meeting"
    assert result.job.params["transcript"] == "Very long content..."
    assert result.job.params["_task_name"] == "memory.workers.tasks.meetings.process_meeting"


def test_dispatch_job_idempotency_returns_existing(db_session):
    """Test dispatch_job returns existing job for same external_id."""
    # Create initial job
    with patch.object(
        job_utils.celery_app, "send_task", return_value=type("Task", (), {"id": "celery-111"})()
    ):
        result1 = job_utils.dispatch_job(
            session=db_session,
            job_type=JobType.MEETING,
            task_name="test.task",
            task_kwargs={"data": "value"},
            external_id="unique-meeting-123",
        )

    # Try to create duplicate with same external_id
    with patch.object(job_utils.celery_app, "send_task") as mock_send:
        result2 = job_utils.dispatch_job(
            session=db_session,
            job_type=JobType.MEETING,
            task_name="test.task",
            task_kwargs={"data": "new-value"},
            external_id="unique-meeting-123",
        )

    assert result2.is_new is False
    assert result2.job.id == result1.job.id
    mock_send.assert_not_called()  # Should not dispatch new task


def test_dispatch_job_allows_resubmit_failed(db_session):
    """Test dispatch_job allows new job when previous job failed."""
    # Create initial job
    with patch.object(
        job_utils.celery_app, "send_task", return_value=type("Task", (), {"id": "celery-first"})()
    ):
        result1 = job_utils.dispatch_job(
            session=db_session,
            job_type=JobType.MEETING,
            task_name="test.task",
            task_kwargs={"data": "value"},
            external_id="retry-meeting-456",
        )

    # Mark first job as failed
    result1.job.mark_failed("First attempt failed")
    db_session.commit()

    # Resubmit - should create new job
    with patch.object(
        job_utils.celery_app, "send_task", return_value=type("Task", (), {"id": "celery-retry"})()
    ) as mock_send:
        result2 = job_utils.dispatch_job(
            session=db_session,
            job_type=JobType.MEETING,
            task_name="test.task",
            task_kwargs={"data": "retry-value"},
            external_id="retry-meeting-456",
            allow_resubmit_failed=True,
        )

    assert result2.is_new is True
    assert result2.job.id != result1.job.id
    mock_send.assert_called_once()


def test_dispatch_job_resubmit_disabled(db_session):
    """Test dispatch_job blocks resubmit when allow_resubmit_failed=False."""
    # Create and fail initial job
    with patch.object(
        job_utils.celery_app, "send_task", return_value=type("Task", (), {"id": "celery-only"})()
    ):
        result1 = job_utils.dispatch_job(
            session=db_session,
            job_type=JobType.MEETING,
            task_name="test.task",
            task_kwargs={"data": "value"},
            external_id="no-retry-789",
        )

    result1.job.mark_failed("Failed")
    db_session.commit()

    # Try to resubmit with resubmit disabled
    with patch.object(job_utils.celery_app, "send_task") as mock_send:
        result2 = job_utils.dispatch_job(
            session=db_session,
            job_type=JobType.MEETING,
            task_name="test.task",
            task_kwargs={"data": "new"},
            external_id="no-retry-789",
            allow_resubmit_failed=False,
        )

    assert result2.is_new is False
    assert result2.job.id == result1.job.id
    mock_send.assert_not_called()


def test_dispatch_job_with_user_id(db_session, test_user):
    """Test dispatch_job stores user_id."""
    with patch.object(
        job_utils.celery_app, "send_task", return_value=type("Task", (), {"id": "celery-user"})()
    ):
        result = job_utils.dispatch_job(
            session=db_session,
            job_type=JobType.REPROCESS,
            task_name="test.task",
            task_kwargs={},
            user_id=test_user.id,
        )

    assert result.job.user_id == test_user.id


def test_get_job_by_external_id_returns_most_recent(db_session):
    """Test that get_job_by_external_id returns most recent job when multiple exist."""
    # Create multiple jobs with same external_id (simulating retry after failure)
    job1 = PendingJob(
        job_type=JobType.MEETING.value,
        external_id="multi-job-ext",
        params={"attempt": 1},
        status=JobStatus.FAILED.value,
    )
    db_session.add(job1)
    db_session.commit()

    job2 = PendingJob(
        job_type=JobType.MEETING.value,
        external_id="multi-job-ext",
        params={"attempt": 2},
        status=JobStatus.PENDING.value,
    )
    db_session.add(job2)
    db_session.commit()

    # Should return the most recent (job2)
    retrieved = job_utils.get_job_by_external_id(db_session, "multi-job-ext", user_id=None)

    assert retrieved is not None
    assert retrieved.id == job2.id
    assert retrieved.params["attempt"] == 2


# =============================================================================
# retry_failed_job tests
# =============================================================================


def test_retry_failed_job_resets_same_job(db_session):
    """Test retry_failed_job resets the same job instead of creating new one."""
    # Create and fail a job with _task_name
    original_job = PendingJob(
        job_type=JobType.MEETING.value,
        external_id="retry-test-ext",
        params={
            "title": "Test Meeting",
            "duration": 30,
            "_task_name": "memory.workers.tasks.meetings.process_meeting",
        },
        status=JobStatus.FAILED.value,
        error_message="Original failure",
        attempts=job_utils.MAX_TASK_STARTS,
    )
    original_job.completed_at = datetime.now(timezone.utc)
    db_session.add(original_job)
    db_session.commit()
    original_id = original_job.id

    with patch.object(
        job_utils.celery_app, "send_task", return_value=type("Task", (), {"id": "celery-retry"})()
    ) as mock_send:
        result = job_utils.retry_failed_job(db_session, original_job)

    # Same job, not a new one
    assert result.is_new is False
    assert result.job.id == original_id

    # Status reset, error cleared
    assert result.job.status == JobStatus.PENDING.value
    assert result.job.error_message is None
    assert result.job.completed_at is None
    assert result.job.attempts == 0

    # Params preserved
    assert result.job.params["title"] == "Test Meeting"
    assert result.job.params["_task_name"] == "memory.workers.tasks.meetings.process_meeting"

    # Verify task was dispatched with correct params
    mock_send.assert_called_once()
    call_kwargs = mock_send.call_args.kwargs["kwargs"]
    assert call_kwargs["job_id"] == original_id  # Same job ID
    assert call_kwargs["title"] == "Test Meeting"
    assert call_kwargs["duration"] == 30
    assert "_task_name" not in call_kwargs  # Internal field excluded from task


def test_retry_failed_job_rejects_non_failed(db_session):
    """Test retry_failed_job raises for non-failed jobs."""
    job = PendingJob(
        job_type=JobType.MEETING.value,
        params={"_task_name": "test.task"},
        status=JobStatus.PENDING.value,
    )
    db_session.add(job)
    db_session.commit()

    with pytest.raises(ValueError, match="Can only retry failed jobs"):
        job_utils.retry_failed_job(db_session, job)


def test_retry_failed_job_rejects_missing_task_name(db_session):
    """Test retry_failed_job raises for jobs without _task_name."""
    job = PendingJob(
        job_type=JobType.MEETING.value,
        params={"title": "Old job without task name"},  # No _task_name
        status=JobStatus.FAILED.value,
    )
    db_session.add(job)
    db_session.commit()

    with pytest.raises(ValueError, match="missing _task_name"):
        job_utils.retry_failed_job(db_session, job)


def test_dispatch_job_stores_task_name(db_session):
    """Test that dispatch_job stores _task_name in params for retry."""
    with patch.object(
        job_utils.celery_app, "send_task", return_value=type("Task", (), {"id": "celery-xyz"})()
    ):
        result = job_utils.dispatch_job(
            session=db_session,
            job_type=JobType.MEETING,
            task_name="memory.workers.tasks.meetings.process_meeting",
            task_kwargs={"title": "Meeting"},
        )

    assert "_task_name" in result.job.params
    assert result.job.params["_task_name"] == "memory.workers.tasks.meetings.process_meeting"


@job_utils.celery_app.task(name="test.tracked_job")
@job_utils.tracked_task
def tracked_job(outcome: str = "done") -> dict:
    raised = {
        "retry": Retry(message="will retry", when=10),
        "ignore": Ignore(),
        "boom": ValueError("boom"),
    }
    if outcome in raised:
        raise raised[outcome]
    return {"outcome": outcome}


@pytest.mark.parametrize("run", ["run-1", None])
def test_a_task_sent_inside_a_run_runs_as_caused_by_it(run):
    headers: dict = {"id": "t", "task": "x"}
    token = CAUSING_RUN.set(run)
    try:
        celery_module.carry_causing_run(headers=headers)
    finally:
        CAUSING_RUN.reset(token)
    task = SimpleNamespace(request=Context(headers))

    celery_module.take_causing_run(task=task)
    during = CAUSING_RUN.get()
    celery_module.drop_causing_run(task=task)

    assert (during, CAUSING_RUN.get()) == (run, None)


@job_utils.tracked_task
def cause_seen() -> int | None:
    return CAUSING_EVENT.get()


@job_utils.celery_app.task(name="test.causing_job")
@job_utils.tracked_task
def causing_job(note: str) -> dict:
    return {"caused_by": CAUSING_EVENT.get(), "nested": cause_seen()}


@job_utils.celery_app.task(name="test.nesting_job")
@job_utils.tracked_task
def nesting_job() -> dict:
    return {"inner": [tracked_job(outcome="a"), tracked_job(outcome="b")]}


def tracked_rows(db_session, task_id: str) -> list[tuple[str, str, str | None, int]]:
    db_session.expire_all()
    rows = (
        db_session.query(PendingJob)
        .filter(PendingJob.celery_task_id == task_id)
        .order_by(PendingJob.id)
    )
    return [(r.job_type, r.status, r.error_message, r.attempts) for r in rows]


@pytest.mark.parametrize(
    "job_kwargs",
    [lambda job: {}, lambda job: {"job_id": job.id}],
    ids=["automatic", "dispatched"],
)
@pytest.mark.parametrize(
    "previous_starts, retries, expected_state, expected",
    [
        (1, 0, states.SUCCESS, (JobStatus.COMPLETE.value, None, 2)),
        (
            job_utils.MAX_TASK_STARTS - 1,
            0,
            states.SUCCESS,
            (JobStatus.COMPLETE.value, None, job_utils.MAX_TASK_STARTS),
        ),
        (
            job_utils.MAX_TASK_STARTS,
            0,
            states.REJECTED,
            (JobStatus.FAILED.value, job_utils.WORKER_LOST_ERROR, job_utils.MAX_TASK_STARTS),
        ),
        # Starts that ended in a Celery retry didn't lose their worker
        (
            job_utils.MAX_TASK_STARTS + 1,
            2,
            states.SUCCESS,
            (JobStatus.COMPLETE.value, None, job_utils.MAX_TASK_STARTS + 2),
        ),
        (
            job_utils.MAX_TASK_STARTS + 2,
            2,
            states.REJECTED,
            (JobStatus.FAILED.value, job_utils.WORKER_LOST_ERROR, job_utils.MAX_TASK_STARTS + 2),
        ),
    ],
)
def test_tracked_task_redelivery_after_worker_loss(
    db_session, job_kwargs, previous_starts, retries, expected_state, expected
):
    # A worker killed mid-task leaves its row processing, and the broker redelivers
    # the same message (same task id, same kwargs).
    job = PendingJob(
        job_type="tracked_job",
        params={},
        status=JobStatus.PROCESSING.value,
        celery_task_id="lost-task",
        attempts=previous_starts,
    )
    db_session.add(job)
    db_session.commit()

    result = tracked_job.apply(kwargs=job_kwargs(job), task_id="lost-task", retries=retries)

    assert result.state == expected_state
    assert tracked_rows(db_session, "lost-task") == [("tracked_job", *expected)]


@pytest.mark.parametrize(
    "outcome, expected_status",
    [
        ("retry", JobStatus.PENDING.value),
        ("ignore", JobStatus.COMPLETE.value),
        ("boom", JobStatus.FAILED.value),
    ],
)
def test_tracked_task_redelivery_after_a_finished_start_runs_again(
    db_session, outcome, expected_status
):
    with patch("memory.common.content_processing.notify_task_failure"):
        for _ in range(job_utils.MAX_TASK_STARTS):
            tracked_job.apply(kwargs={"outcome": outcome}, task_id="flow-task")
            assert tracked_rows(db_session, "flow-task")[0][1] == expected_status

    result = tracked_job.apply(task_id="flow-task")

    assert result.result == {"outcome": "done"}
    assert tracked_rows(db_session, "flow-task") == [
        ("tracked_job", JobStatus.COMPLETE.value, None, job_utils.MAX_TASK_STARTS + 1)
    ]


def test_tracked_task_runs_under_its_cause_but_keeps_it_out_of_params(db_session):
    result = causing_job.apply(kwargs={"note": "x", "caused_by": 42}, task_id="caused-task")

    assert (result.result, CAUSING_EVENT.get()) == ({"caused_by": 42, "nested": 42}, None)
    job = db_session.query(PendingJob).filter(PendingJob.job_type == "causing_job").one()
    assert job.params == {"_task_name": "test.causing_job", "note": "x"}


@job_utils.celery_app.task(name="test.echo_job")
@job_utils.tracked_task
def echo_job(*args, **kwargs) -> dict:
    return {}


RERUN = {"retry": job_utils.retry_failed_job, "reingest": job_utils.reingest_job}


def failed_echo_job(db_session, args: tuple, kwargs: dict) -> PendingJob:
    echo_job.apply(args=args, kwargs=kwargs, task_id="echo-task")
    job = db_session.query(PendingJob).filter(PendingJob.job_type == "echo_job").one()
    job.status = JobStatus.FAILED.value
    db_session.commit()
    return job


@pytest.mark.parametrize("operation", ["retry", "reingest"])
def test_an_automatic_job_is_resent_with_its_exact_arguments(db_session, operation):
    kwargs = {"note": "x", "tags": ["a"], "meta": {"k": 1}, "n": None}
    job = failed_echo_job(db_session, (), kwargs)

    with patch.object(job_utils.celery_app, "send_task") as send_task:
        RERUN[operation](db_session, job)

    assert send_task.call_args.kwargs["kwargs"] == {**kwargs, "job_id": job.id}


@pytest.mark.parametrize("operation", ["retry", "reingest"])
@pytest.mark.parametrize(
    "args, kwargs",
    [
        ((), {"note": "x" * 300}),
        ((), {"tags": ["a" * 300]}),
        ((), {"when": datetime(2026, 1, 1, tzinfo=timezone.utc)}),
        ((5,), {}),
    ],
)
def test_an_automatic_job_recorded_in_part_is_not_resent(db_session, operation, args, kwargs):
    job = failed_echo_job(db_session, args, kwargs)

    with patch.object(job_utils.celery_app, "send_task") as send_task:
        with pytest.raises(ValueError, match="only partly recorded"):
            RERUN[operation](db_session, job)

    send_task.assert_not_called()


def test_tracked_task_called_inside_another_gets_a_row_per_call(db_session):
    nesting_job.apply(task_id="nesting-task")

    rows = db_session.query(PendingJob).order_by(PendingJob.id)
    assert [(r.job_type, r.celery_task_id, r.status, r.attempts) for r in rows] == [
        ("nesting_job", "nesting-task", JobStatus.COMPLETE.value, 1),
        ("tracked_job", None, JobStatus.COMPLETE.value, 1),
        ("tracked_job", None, JobStatus.COMPLETE.value, 1),
    ]


# =============================================================================
# Required-kwarg validation in dispatch_job (audit fix)
# =============================================================================


def test_get_required_task_kwargs_handles_unregistered_task():
    """An unknown task name returns empty set (graceful degrade)."""
    assert job_utils.get_required_task_kwargs("definitely.not.a.task") == set()


def test_get_required_task_kwargs_extracts_required_only():
    """Required kwargs (no default) are returned; optional ones are not."""
    @job_utils.celery_app.task(name="test.required_kwargs_task")
    def _task(transcript: str, title: str | None = None, count: int = 0) -> None:
        ...

    required = job_utils.get_required_task_kwargs("test.required_kwargs_task")
    assert required == {"transcript"}


def test_dispatch_job_rejects_excluding_required_kwarg(db_session):
    """Excluding a kwarg the worker requires must fail at dispatch time.

    Pre-fix bug: meetings excluded ``transcript`` from params, then retry
    crashed with TypeError because retry_failed_job rebuilds task_kwargs
    from params alone. Catching the misuse here surfaces the bug at the
    offending caller, not at retry time with a stranger pressing the button.
    """
    @job_utils.celery_app.task(name="test.required_kwarg_task")
    def _task(transcript: str, title: str | None = None) -> None:
        ...

    with patch.object(
        job_utils.celery_app, "send_task",
    ):
        with pytest.raises(ValueError, match="Cannot exclude required kwargs"):
            job_utils.dispatch_job(
                session=db_session,
                job_type=JobType.MEETING,
                task_name="test.required_kwarg_task",
                task_kwargs={"transcript": "x", "title": "y"},
                exclude_from_params=["transcript"],
            )


def test_dispatch_job_allows_excluding_optional_kwargs(db_session):
    """Optional kwargs can still be excluded — only required ones are gated."""
    @job_utils.celery_app.task(name="test.optional_kwarg_task")
    def _task(transcript: str, title: str | None = None) -> None:
        ...

    with patch.object(
        job_utils.celery_app, "send_task",
        return_value=type("Task", (), {"id": "celery-opt"})(),
    ):
        # title is optional — excluding it must NOT raise.
        result = job_utils.dispatch_job(
            session=db_session,
            job_type=JobType.MEETING,
            task_name="test.optional_kwarg_task",
            task_kwargs={"transcript": "x", "title": "y"},
            exclude_from_params=["title"],
        )

    assert "title" not in result.job.params
    assert result.job.params["transcript"] == "x"


def test_dispatch_job_allows_excluding_job_id_kwarg(db_session):
    """The dispatcher injects ``job_id`` itself, so excluding it is harmless."""
    @job_utils.celery_app.task(name="test.job_id_task")
    def _task(transcript: str, job_id: int) -> None:  # noqa: ARG001
        ...

    with patch.object(
        job_utils.celery_app, "send_task",
        return_value=type("Task", (), {"id": "celery-jid"})(),
    ):
        # job_id is required by signature but injected by the dispatcher,
        # so excluding it must NOT raise.
        result = job_utils.dispatch_job(
            session=db_session,
            job_type=JobType.MEETING,
            task_name="test.job_id_task",
            task_kwargs={"transcript": "x", "job_id": 99},
            exclude_from_params=["job_id"],
        )

    assert result.job.params["transcript"] == "x"


def test_retry_reconstructs_kwargs_when_nothing_excluded(db_session):
    """End-to-end: a job whose params hold every required kwarg can be retried.

    This is the regression the audit task is about — pre-fix, ``transcript``
    was excluded so retry crashed; post-fix it's preserved in params and
    retry sends it to the worker again.
    """
    @job_utils.celery_app.task(name="test.retry_e2e_task")
    def _task(transcript: str, title: str | None = None) -> None:  # noqa: ARG001
        ...

    with patch.object(
        job_utils.celery_app, "send_task",
        return_value=type("Task", (), {"id": "celery-d1"})(),
    ):
        result = job_utils.dispatch_job(
            session=db_session,
            job_type=JobType.MEETING,
            task_name="test.retry_e2e_task",
            task_kwargs={"transcript": "the body", "title": "the title"},
            # No exclude_from_params — transcript stays in params.
        )

    job = result.job
    job.status = JobStatus.FAILED.value
    db_session.commit()

    with patch.object(
        job_utils.celery_app, "send_task",
        return_value=type("Task", (), {"id": "celery-d2"})(),
    ) as mock_send:
        job_utils.retry_failed_job(db_session, job)

    # The retried task gets the full kwargs back, including transcript.
    sent_kwargs = mock_send.call_args.kwargs["kwargs"]
    assert sent_kwargs["transcript"] == "the body"
    assert sent_kwargs["title"] == "the title"
    assert sent_kwargs["job_id"] == job.id


@pytest.mark.transactional_db
@pytest.mark.parametrize("operation", ["dispatch", "retry", "reingest"])
@pytest.mark.parametrize("broker_fails", [False, True])
def test_job_is_committed_before_broker_delivery(db_session, db_engine, operation, broker_fails):
    from sqlalchemy.orm import Session

    task_name = "test.immediate_job"
    job = None
    if operation != "dispatch":
        job = PendingJob(
            job_type="track_git_changes",
            params={"_task_name": task_name},
            status=JobStatus.FAILED.value if operation == "retry" else JobStatus.COMPLETE.value,
            celery_task_id="previous-task",
        )
        db_session.add(job)
        db_session.commit()

    delivered_ids = []

    def deliver(name, *, kwargs, task_id):
        assert name == task_name
        # A separate connection sees only committed state, just like a worker.
        with Session(db_engine) as worker:
            visible = worker.get(PendingJob, kwargs["job_id"])
            assert visible is not None
            assert visible.status == JobStatus.PENDING.value
            assert visible.celery_task_id == task_id
            assert task_id != "previous-task"
            delivered_ids.append(visible.id)
            if broker_fails:
                raise RuntimeError("broker unavailable")
            job_utils.start_job(worker, visible.id)
            job_utils.complete_job(worker, visible.id)
            worker.commit()

    def dispatch():
        if operation == "dispatch":
            return job_utils.dispatch_job(db_session, "track_git_changes", task_name, {})
        assert job is not None
        if operation == "retry":
            return job_utils.retry_failed_job(db_session, job)
        return job_utils.reingest_job(db_session, job)

    with patch.object(job_utils.celery_app, "send_task", side_effect=deliver):
        if broker_fails:
            with pytest.raises(RuntimeError, match="broker unavailable"):
                dispatch()
        else:
            assert dispatch().job.status == JobStatus.COMPLETE.value

    with Session(db_engine) as observer:
        persisted = observer.get(PendingJob, delivered_ids[0])
        expected = JobStatus.FAILED.value if broker_fails else JobStatus.COMPLETE.value
        assert persisted is not None
        assert persisted.status == expected
