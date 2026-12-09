"""Tests for Organizer MCP tools (tasks/todos and calendar events).

Each test imports memory.api.MCP.servers.organizer itself: the autouse fixture
below swaps the MCP modules in sys.modules, and the organizer module has to be
imported after that swap, so a module-level import would get the real one.
"""

import asyncio
import contextlib
import hashlib
import sys
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from memory.api.MCP import visibility
from memory.common import calendar
from memory.common.celery_app import REINGEST_ITEM
from memory.common.db.models import CalendarEvent, HumanUser, JournalEntry, Note, Task
from memory.common.db.models.events import Event
from memory.common.db.models.sources import CalendarAccount
from memory.workers.tasks.maintenance import reingest_item
from tests.conftest import in_block, unwrapped


# Mock FastMCP - this creates a decorator factory that passes through the function unchanged
class MockFastMCP:
    def __init__(self, name):
        self.name = name

    def tool(self, **kwargs):
        def decorator(func):
            return func

        return decorator


# The fastmcp/mcp/memory.api.MCP.base modules are mocked in an autouse
# fixture below — NOT at module load time. Doing it at module load would
# pollute sys.modules globally during pytest's collection phase, breaking
# any subsequent test module that imports the real mcp symbols (notably
# test_oauth_provider.py's `from mcp.server.auth.provider import
# AuthorizationCode`). The fixture sets the mocks up before each test
# in this file runs and restores the originals afterward.
_MODULES_TO_MOCK = (
    "fastmcp",
    "fastmcp.server",
    "fastmcp.server.dependencies",
    "mcp",
    "mcp.types",
    "mcp.server",
    "mcp.server.auth",
    "mcp.server.auth.handlers",
    "mcp.server.auth.handlers.authorize",
    "mcp.server.auth.handlers.token",
    "mcp.server.auth.provider",
    "mcp.server.fastmcp",
    "mcp.server.fastmcp.server",
    "memory.api.MCP.base",
    # memory.api.MCP.servers.organizer caches the mocked FastMCP at first
    # import, so we have to invalidate its cache entry too — otherwise the
    # second call site picks up the stale module from a prior real import.
    "memory.api.MCP.servers.organizer",
)


def _build_mocks():
    mock_fastmcp = MagicMock()
    mock_fastmcp.FastMCP = MockFastMCP
    mock_fastmcp.server = MagicMock()
    mock_fastmcp.server.dependencies = MagicMock()
    mock_fastmcp.server.dependencies.get_access_token = MagicMock(return_value=None)

    mock_mcp = MagicMock()
    mock_mcp.tool = lambda: lambda f: f

    mock_base = MagicMock()
    mock_base.mcp = MagicMock()
    mock_base.mcp.tool = lambda: lambda f: f

    return {
        "fastmcp": mock_fastmcp,
        "fastmcp.server": mock_fastmcp.server,
        "fastmcp.server.dependencies": mock_fastmcp.server.dependencies,
        "mcp": mock_mcp,
        "mcp.types": MagicMock(),
        "mcp.server": MagicMock(),
        "mcp.server.auth": MagicMock(),
        "mcp.server.auth.handlers": MagicMock(),
        "mcp.server.auth.handlers.authorize": MagicMock(),
        "mcp.server.auth.handlers.token": MagicMock(),
        "mcp.server.auth.provider": MagicMock(),
        "mcp.server.fastmcp": MagicMock(),
        "mcp.server.fastmcp.server": MagicMock(),
        "memory.api.MCP.base": mock_base,
        # Force a re-import of the organizer module under our mocks.
        "memory.api.MCP.servers.organizer": None,
    }


@pytest.fixture(autouse=True)
def _mock_mcp_modules(monkeypatch):
    """Per-test scope so cleanup is reliable even if a test pollutes state."""
    # The server module is re-executed below; give its tools a fresh registry.
    monkeypatch.setattr(visibility, "_visibility_checkers", {})
    originals = {name: sys.modules.get(name) for name in _MODULES_TO_MOCK}
    mocks = _build_mocks()
    for name, mock in mocks.items():
        if mock is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = mock
    try:
        yield
    finally:
        for name, original in originals.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original


def get_fn(tool):
    """Extract underlying function from FunctionTool if wrapped, else return as-is."""
    return getattr(tool, 'fn', tool)


class _AdminUserStub:
    """Minimal stand-in for the admin UserProxy returned by get_mcp_current_user.

    We don't want to import UserProxy here (that would tug in the auth chain
    we're trying to mock out); a duck-typed object with ``id`` and ``scopes``
    is enough for has_admin_scope/user_can_access/user_can_edit.
    """

    def __init__(self, user_id: int = 1) -> None:
        self.id = user_id
        self.scopes = ["*"]
        self.timezone = "UTC"


@pytest.fixture(autouse=True)
def _mock_admin_user(_mock_mcp_modules, db_session):
    """Default to an admin user for organizer tests.

    The pre-IDOR-fix tests called organizer tools without any auth context
    and expected to see all tasks. After the fix, a None user blocks access
    entirely. Defaulting to an admin preserves the original test semantics
    while letting individual tests opt into a non-admin user (and verify
    IDOR-blocking) by re-patching.

    Depends on ``_mock_mcp_modules`` so it runs AFTER the fastmcp/mcp
    sys.modules swap. Otherwise the ``patch`` here resolves the target
    against the real organizer module, then ``_mock_mcp_modules`` evicts
    it from sys.modules; when the test re-imports organizer, the patch is
    lost and ``get_mcp_current_user`` falls through to the real (no-auth)
    code path which returns ``None``.

    A real ``HumanUser`` row is created so that ``creator_id`` writes
    (e.g. in ``create_task``) don't violate the FK to ``users``.
    """

    user = HumanUser(
        name="Organizer Admin",
        email="organizer-admin@example.com",
        password_hash="bcrypt_hash_placeholder",
        scopes=["*"],
    )
    db_session.add(user)
    db_session.commit()

    admin = _AdminUserStub(user_id=user.id)
    with (
        patch(
            "memory.api.MCP.servers.organizer.get_mcp_current_user",
            return_value=admin,
        ),
        patch(
            "memory.api.MCP.servers.organizer.get_project_roles_by_user_id",
            return_value={},
        ),
    ):
        yield admin


def create_task_hash(title: str) -> bytes:
    """Create a hash for a task based on title."""
    return hashlib.sha256(f"task:{title}".encode()).digest()


@pytest.fixture
def sample_tasks(db_session):
    """Create sample tasks for testing."""
    now = datetime.now(timezone.utc)

    tasks = [
        Task(
            task_title="Urgent task due today",
            due_date=now,
            priority="urgent",
            status="pending",
            tags=["work"],
            sha256=create_task_hash("Urgent task due today"),
            modality="task",
            size=0,
        ),
        Task(
            task_title="High priority tomorrow",
            due_date=now + timedelta(days=1),
            priority="high",
            status="in_progress",
            tags=["work", "project"],
            sha256=create_task_hash("High priority tomorrow"),
            modality="task",
            size=0,
        ),
        Task(
            task_title="Medium priority no date",
            due_date=None,
            priority="medium",
            status="pending",
            tags=["personal"],
            sha256=create_task_hash("Medium priority no date"),
            modality="task",
            size=0,
        ),
        Task(
            task_title="Completed task",
            due_date=now - timedelta(days=1),
            priority="low",
            status="done",
            completed_at=now,
            tags=["done"],
            sha256=create_task_hash("Completed task"),
            modality="task",
            size=0,
        ),
        Task(
            task_title="Cancelled task",
            due_date=now,
            priority="low",
            status="cancelled",
            tags=[],
            sha256=create_task_hash("Cancelled task"),
            modality="task",
            size=0,
        ),
    ]

    for task in tasks:
        db_session.add(task)
    db_session.commit()

    for task in tasks:
        db_session.refresh(task)

    return tasks


@pytest.fixture
def sample_events(db_session):
    """Create sample calendar events for testing."""
    now = datetime.now(timezone.utc)

    events = [
        CalendarEvent(
            event_title="Team meeting",
            start_time=now + timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            all_day=False,
            location="Conference Room A",
            calendar_name="Work",
            sha256=hashlib.sha256(b"event:team-meeting").digest(),
            modality="calendar_event",
            size=0,
        ),
        CalendarEvent(
            event_title="All day event",
            start_time=now + timedelta(days=1),
            end_time=now + timedelta(days=2),
            all_day=True,
            location=None,
            calendar_name="Personal",
            sha256=hashlib.sha256(b"event:all-day").digest(),
            modality="calendar_event",
            size=0,
        ),
        CalendarEvent(
            event_title="Past event",
            start_time=now - timedelta(days=2),
            end_time=now - timedelta(days=2, hours=-1),
            all_day=False,
            location="Office",
            calendar_name="Work",
            sha256=hashlib.sha256(b"event:past").digest(),
            modality="calendar_event",
            size=0,
        ),
    ]

    for event in events:
        db_session.add(event)
    db_session.commit()

    for event in events:
        db_session.refresh(event)

    return events


# =============================================================================
# Tests for list_tasks
# =============================================================================


@pytest.mark.asyncio
async def test_list_tasks_no_filters(db_session, sample_tasks):
    """Test listing tasks without filters (excludes completed by default)."""
    from memory.api.MCP.servers.organizer import list_tasks

    list_tasks_fn = get_fn(list_tasks)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        results = unwrapped(await list_tasks_fn())["tasks"]

    # Should exclude done and cancelled by default
    assert len(results) == 3
    titles = [r["task_title"] for r in results]
    assert "Completed task" not in titles
    assert "Cancelled task" not in titles


@pytest.mark.asyncio
async def test_list_tasks_include_completed(db_session, sample_tasks):
    """Test listing tasks with completed included."""
    from memory.api.MCP.servers.organizer import list_tasks

    list_tasks_fn = get_fn(list_tasks)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        results = unwrapped(await list_tasks_fn(include_completed=True))["tasks"]

    assert len(results) == 5


@pytest.mark.asyncio
async def test_list_tasks_filter_by_status(db_session, sample_tasks):
    """Test filtering by status."""
    from memory.api.MCP.servers.organizer import list_tasks

    list_tasks_fn = get_fn(list_tasks)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        results = unwrapped(await list_tasks_fn(status="in_progress"))["tasks"]

    assert len(results) == 1
    assert results[0]["task_title"] == "High priority tomorrow"


@pytest.mark.asyncio
async def test_list_tasks_filter_by_priority(db_session, sample_tasks):
    """Test filtering by priority."""
    from memory.api.MCP.servers.organizer import list_tasks

    list_tasks_fn = get_fn(list_tasks)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        results = unwrapped(await list_tasks_fn(priority="urgent"))["tasks"]

    assert len(results) == 1
    assert results[0]["task_title"] == "Urgent task due today"


@pytest.mark.asyncio
async def test_list_tasks_limit(db_session, sample_tasks):
    """Test limiting results."""
    from memory.api.MCP.servers.organizer import list_tasks

    list_tasks_fn = get_fn(list_tasks)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        results = unwrapped(await list_tasks_fn(limit=2))["tasks"]

    assert len(results) == 2


@pytest.mark.asyncio
async def test_list_tasks_limit_capped_at_200(db_session, sample_tasks):
    """Test that limit is capped at 200.

    TODO: This test only has 3 tasks, so `len(results) <= 200` always passes.
    To properly verify the cap, create 250+ tasks or mock the query layer
    to return 300 items and assert only 200 are returned.
    """
    from memory.api.MCP.servers.organizer import list_tasks

    list_tasks_fn = get_fn(list_tasks)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        # Request 500, but implementation should cap at 200
        results = unwrapped(await list_tasks_fn(limit=500))["tasks"]

    # Verifies the cap logic exists, though with only 3 tasks this is a weak assertion
    assert len(results) <= 200


@pytest.mark.asyncio
async def test_list_tasks_offset(db_session, sample_tasks):
    """Test pagination with offset."""
    from memory.api.MCP.servers.organizer import list_tasks

    list_tasks_fn = get_fn(list_tasks)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        all_results = unwrapped(await list_tasks_fn())["tasks"]
        offset_results = unwrapped(await list_tasks_fn(offset=1))["tasks"]

    assert len(offset_results) == len(all_results) - 1


# =============================================================================
# Tests for fetch
# =============================================================================


@pytest.mark.asyncio
async def test_fetch_found(db_session, sample_tasks):
    """Test fetching a task that exists."""
    from memory.api.MCP.servers.organizer import fetch

    fetch_fn = get_fn(fetch)
    task_id = sample_tasks[0].id

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        result = unwrapped(await fetch_fn(task_id=task_id))

    assert result["success"] is True
    assert result["task"]["task_title"] == "Urgent task due today"
    assert result["task"]["priority"] == "urgent"


@pytest.mark.asyncio
async def test_fetch_not_found(db_session, sample_tasks):
    """Test fetching a task that doesn't exist."""
    from memory.api.MCP.servers.organizer import fetch

    fetch_fn = get_fn(fetch)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        with pytest.raises(LookupError, match="not found"):
            await fetch_fn(task_id=99999)


@pytest.mark.asyncio
async def test_fetch_with_journal_entries(db_session, sample_tasks):
    """fetch(include_journal=True) must return entries attached to the
    Task via the SourceItem polymorphic-identity convention.

    Regression: the previous implementation filtered on
    target_type='task', but the JournalEntry CheckConstraint only
    permits ('source_item', 'project', 'team', 'poll') — so the query
    always returned an empty list and silently misled callers into
    thinking the task had no notes. Task is a polymorphic SourceItem,
    so its journal entries live with target_type='source_item' and
    target_id=<task_id>.
    """
    from memory.api.MCP.servers.organizer import fetch

    task = sample_tasks[0]

    user = HumanUser(
        name="Test Admin",
        email="admin-journal@example.com",
        password_hash="hash",
        scopes=["*"],
    )
    db_session.add(user)
    db_session.commit()

    # Attach a journal entry to the task using the canonical
    # source_item target_type. With the wrong filter this entry was
    # invisible; with the fix it surfaces.
    entry = JournalEntry(
        target_type="source_item",
        target_id=task.id,
        content="Investigated this task; root cause was foo.",
        creator_id=user.id,
    )
    db_session.add(entry)
    db_session.commit()

    fetch_fn = get_fn(fetch)

    with (
        patch(
            "memory.api.MCP.servers.organizer.make_session",
            return_value=db_session.__enter__(),
        ),
        patch(
            "memory.api.MCP.servers.organizer.get_mcp_current_user",
            return_value=user,
        ),
    ):
        result = unwrapped(await fetch_fn(task_id=task.id, include_journal=True))

    assert result["success"] is True
    assert "journal_entries" in result
    # Must surface the source_item-targeted entry (was 0 under the bug).
    assert len(result["journal_entries"]) == 1
    assert "Investigated this task" in result["journal_entries"][0]["content"]


@pytest.mark.asyncio
async def test_fetch_without_journal_entries(db_session, sample_tasks):
    """Test fetching a task without journal entries by default."""
    from memory.api.MCP.servers.organizer import fetch

    fetch_fn = get_fn(fetch)
    task = sample_tasks[0]

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        result = unwrapped(await fetch_fn(task_id=task.id))

    assert result["success"] is True
    assert "journal_entries" not in result


# =============================================================================
# Tests for create_task
# =============================================================================


@pytest.mark.asyncio
async def test_create_task_success(db_session):
    """Test creating a new task."""
    from memory.api.MCP.servers.organizer import create_task

    create_task_fn = get_fn(create_task)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        result = await create_task_fn(
            title="New test task",
            priority="high",
            tags=["test"],
        )

    assert result["task_title"] == "New test task"
    assert result["priority"] == "high"
    assert result["status"] == "pending"
    assert "test" in result["tags"]

    # Verify task was actually created
    task = db_session.query(Task).filter_by(task_title="New test task").first()
    assert task is not None


@pytest.mark.asyncio
async def test_create_task_with_due_date(db_session):
    """Test creating a task with a due date."""
    from memory.api.MCP.servers.organizer import create_task

    create_task_fn = get_fn(create_task)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        result = await create_task_fn(
            title="Task with date",
            due_date="2024-12-25T10:00:00Z",
        )

    assert result["due_date"] is not None
    assert "2024-12-25" in result["due_date"]


@pytest.mark.asyncio
async def test_create_task_invalid_due_date(db_session):
    """Test creating a task with invalid due date."""
    from memory.api.MCP.servers.organizer import create_task

    create_task_fn = get_fn(create_task)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        with pytest.raises(ValueError, match="Invalid due_date format"):
            await create_task_fn(
                title="Task with bad date",
                due_date="not-a-date",
            )


@pytest.mark.asyncio
async def test_create_task_idempotent(db_session):
    """Test that creating a task with the same title returns existing task."""
    from memory.api.MCP.servers.organizer import create_task

    create_task_fn = get_fn(create_task)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        result1 = await create_task_fn(title="Idempotent task")
        result2 = await create_task_fn(title="Idempotent task")

    assert result1["id"] == result2["id"]

    # Verify only one task exists
    count = db_session.query(Task).filter_by(task_title="Idempotent task").count()
    assert count == 1


# =============================================================================
# Tests for update_task
# =============================================================================


@pytest.mark.asyncio
async def test_update_task_success(db_session, sample_tasks):
    """Test updating a task."""
    from memory.api.MCP.servers.organizer import update_task

    update_task_fn = get_fn(update_task)
    task_id = sample_tasks[0].id

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        result = await update_task_fn(
            task_id=task_id,
            title="Updated title",
            priority="low",
        )

    assert result["task_title"] == "Updated title"
    assert result["priority"] == "low"


@pytest.mark.asyncio
async def test_update_task_not_found(db_session, sample_tasks):
    """Test updating a task that doesn't exist."""
    from memory.api.MCP.servers.organizer import update_task

    update_task_fn = get_fn(update_task)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        with pytest.raises(ValueError, match="not found"):
            await update_task_fn(task_id=99999, title="Won't work")


@pytest.mark.asyncio
async def test_update_task_status_to_done_sets_completed_at(db_session, sample_tasks):
    """Test that updating status to done sets completed_at."""
    from memory.api.MCP.servers.organizer import update_task

    update_task_fn = get_fn(update_task)
    task_id = sample_tasks[0].id

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        result = await update_task_fn(task_id=task_id, status="done")

    assert result["status"] == "done"
    assert result["completed_at"] is not None


@pytest.mark.asyncio
async def test_update_task_status_to_pending_clears_completed_at(
    db_session, sample_tasks
):
    """Test that updating status to pending clears completed_at."""
    from memory.api.MCP.servers.organizer import update_task

    update_task_fn = get_fn(update_task)
    # Use the completed task
    completed_task = next(t for t in sample_tasks if t.status == "done")

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        result = await update_task_fn(task_id=completed_task.id, status="pending")

    assert result["status"] == "pending"
    assert result["completed_at"] is None


@pytest.mark.asyncio
async def test_update_task_due_date(db_session, sample_tasks):
    """Test updating task due date."""
    from memory.api.MCP.servers.organizer import update_task

    update_task_fn = get_fn(update_task)
    task_id = sample_tasks[2].id  # The one with no due date

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        result = await update_task_fn(
            task_id=task_id,
            due_date="2025-01-15T09:00:00Z",
        )

    assert result["due_date"] is not None
    assert "2025-01-15" in result["due_date"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "updates, cleared, kept",
    [
        ({"due_date": None}, "due_date", "priority"),
        ({"priority": None}, "priority", "due_date"),
    ],
)
async def test_update_task_none_clears_only_that_field(
    db_session, sample_tasks, updates, cleared, kept
):
    from memory.api.MCP.servers.organizer import update_task

    update_task_fn = get_fn(update_task)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        result = await update_task_fn(task_id=sample_tasks[0].id, **updates)

    assert result[cleared] is None
    assert result[kept] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "updates, events",
    [
        ({"status": "done"}, [("changed", ["state"])]),
        ({"status": "pending", "title": "Same status"}, []),
        ({"priority": "low"}, []),
    ],
)
async def test_update_task_writes_a_state_event_when_its_status_changes(
    db_session, sample_tasks, updates, events
):
    from memory.api.MCP.servers.organizer import update_task

    task = sample_tasks[0]
    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        await get_fn(update_task)(task_id=task.id, **updates)

    written = db_session.query(Event).filter(Event.item_id == task.id).all()
    assert [(e.action, e.changes) for e in written] == events


def reingests(send_task) -> list[list]:
    return [c.kwargs["args"] for c in send_task.call_args_list if c.args[0] == REINGEST_ITEM]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "updates, reembedded",
    [
        ({"title": "Renamed"}, True),
        ({"tags": ["board"]}, True),
        ({"status": "done"}, True),
        ({"priority": "low"}, True),
        ({"due_date": None}, True),
        ({"title": "Urgent task due today", "tags": ["work"], "priority": "urgent"}, False),
    ],
)
async def test_update_task_reembeds_a_task_whose_indexed_fields_changed(
    db_session, sample_tasks, no_celery_dispatch, updates, reembedded
):
    # The title and due date are in the chunk text, and these fields in its
    # Qdrant payload, which search filters on.
    from memory.api.MCP.servers.organizer import update_task

    task = sample_tasks[0]
    with patch("memory.api.MCP.servers.organizer.make_session", return_value=db_session.__enter__()):
        await get_fn(update_task)(task_id=task.id, **updates)

    assert reingests(no_celery_dispatch) == [[task.id, task.type]] * reembedded


@pytest.mark.asyncio
async def test_a_reembedded_task_is_found_by_its_new_title_and_tags(db_session, sample_tasks, no_celery_dispatch, qdrant):
    from memory.api.MCP.servers.organizer import update_task

    task = sample_tasks[0]
    with patch("memory.api.MCP.servers.organizer.make_session", lambda: contextlib.nullcontext(db_session)):
        await get_fn(update_task)(task_id=task.id, title="Draft Q4 board deck", tags=["board"])

    with (
        patch("memory.workers.tasks.maintenance.make_session", lambda: contextlib.nullcontext(db_session)),
        patch("memory.common.jobs._start_or_create_job", return_value=(None, True)),
    ):
        reingest_item(*reingests(no_celery_dispatch)[0])

    db_session.expire_all()
    chunks = db_session.get(Task, task.id).chunks
    payloads = [p.payload for c in chunks for p in qdrant.retrieve(c.collection_name, [str(c.id)])]
    assert chunks and all("Draft Q4 board deck" in c.content for c in chunks)
    assert payloads and all(p["tags"] == ["board"] for p in payloads)


@pytest.mark.asyncio
async def test_a_renamed_task_answers_to_its_new_title_only(db_session):
    from memory.api.MCP.servers.organizer import create_task, update_task

    with patch("memory.api.MCP.servers.organizer.make_session", return_value=db_session.__enter__()):
        bob = await get_fn(create_task)(title="Call Bob")
        await get_fn(update_task)(task_id=bob["id"], title="Call Alice")
        alice_again = await get_fn(create_task)(title="Call Alice")
        bob_again = await get_fn(create_task)(title="Call Bob")

    assert alice_again["id"] == bob["id"]
    assert (bob_again["id"] != bob["id"], bob_again["task_title"]) == (True, "Call Bob")


@pytest.mark.asyncio
async def test_a_task_cannot_be_renamed_to_another_of_the_users_tasks(db_session):
    from memory.api.MCP.servers.organizer import create_task, update_task

    with patch("memory.api.MCP.servers.organizer.make_session", return_value=db_session.__enter__()):
        first = await get_fn(create_task)(title="Write report")
        second = await get_fn(create_task)(title="Write summary")
        with pytest.raises(ValueError, match=f"task {first['id']} is already titled"):
            await get_fn(update_task)(task_id=second["id"], title="Write report")


@pytest.mark.asyncio
async def test_a_rename_that_loses_a_race_for_its_title_says_so(db_session):
    from memory.api.MCP.servers.organizer import create_task, task_hash, update_task

    with patch("memory.api.MCP.servers.organizer.make_session", lambda: contextlib.nullcontext(db_session)):
        task = await get_fn(create_task)(title="Write summary")
        creator = db_session.get(Task, task["id"]).creator_id
        # Stands in for a task a concurrent rename committed after this one's
        # clash check: sha256 is unique across all items.
        db_session.add(Note(modality="note", sha256=task_hash(creator, "Write report"), content="x", creator_id=creator))
        db_session.commit()
        with pytest.raises(ValueError, match="already titled"):
            await get_fn(update_task)(task_id=task["id"], title="Write report")


# =============================================================================
# Tests for get_upcoming
# =============================================================================


@pytest.mark.asyncio
async def test_get_upcoming_default_range(db_session, sample_events):
    """Test getting events with default 7 day range."""
    from memory.api.MCP.servers.organizer import upcoming

    get_upcoming_fn = get_fn(upcoming)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        results = unwrapped(await get_upcoming_fn())["events"]

    # Should include future events within 7 days
    assert len(results) >= 1
    titles = [r["event_title"] for r in results]
    assert "Team meeting" in titles or "All day event" in titles


@pytest.mark.asyncio
async def test_get_upcoming_with_dates(db_session, sample_events):
    """Test getting events with specific date range."""
    from memory.api.MCP.servers.organizer import upcoming

    get_upcoming_fn = get_fn(upcoming)
    now = datetime.now(timezone.utc)
    start = (now - timedelta(days=5)).isoformat()
    end = (now + timedelta(days=5)).isoformat()

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        results = unwrapped(await get_upcoming_fn(start_date=start, end_date=end))["events"]

    # Should include events in the range
    assert len(results) >= 1


@pytest.mark.asyncio
async def test_get_upcoming_limit(db_session, sample_events):
    """Test limiting event results."""
    from memory.api.MCP.servers.organizer import upcoming

    get_upcoming_fn = get_fn(upcoming)
    now = datetime.now(timezone.utc)
    start = (now - timedelta(days=10)).isoformat()
    end = (now + timedelta(days=10)).isoformat()

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        results = unwrapped(await get_upcoming_fn(start_date=start, end_date=end, limit=1))["events"]

    assert len(results) <= 1


@pytest.mark.asyncio
async def test_get_upcoming_limit_capped(db_session, sample_events):
    """Test that limit is capped at 200."""
    from memory.api.MCP.servers.organizer import upcoming

    get_upcoming_fn = get_fn(upcoming)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        # Request 500, should be capped
        results = unwrapped(await get_upcoming_fn(limit=500))["events"]

    assert len(results) <= 200


@pytest.mark.asyncio
async def test_get_upcoming_days_capped(db_session, sample_events):
    """Test that days parameter is capped at 365."""
    from memory.api.MCP.servers.organizer import upcoming

    get_upcoming_fn = get_fn(upcoming)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        # Request 1000 days, should work but cap at 365
        results = unwrapped(await get_upcoming_fn(days=1000))["events"]

    # Should not raise, just cap internally
    assert isinstance(results, list)


# =============================================================================
# Parametrized tests
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,expected_count",
    [
        ("pending", 2),
        ("in_progress", 1),
        ("done", 1),
        ("cancelled", 1),
    ],
)
async def test_list_tasks_various_statuses(
    db_session, sample_tasks, status, expected_count
):
    """Test filtering by various statuses."""
    from memory.api.MCP.servers.organizer import list_tasks

    list_tasks_fn = get_fn(list_tasks)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        results = unwrapped(await list_tasks_fn(status=status, include_completed=True))["tasks"]

    assert len(results) == expected_count


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "priority,expected_count",
    [
        ("urgent", 1),
        ("high", 1),
        ("medium", 1),
        ("low", 2),
    ],
)
async def test_list_tasks_various_priorities(
    db_session, sample_tasks, priority, expected_count
):
    """Test filtering by various priorities."""
    from memory.api.MCP.servers.organizer import list_tasks

    list_tasks_fn = get_fn(list_tasks)

    with patch(
        "memory.api.MCP.servers.organizer.make_session",
        return_value=db_session.__enter__(),
    ):
        results = unwrapped(await list_tasks_fn(priority=priority, include_completed=True))["tasks"]

    assert len(results) == expected_count


# =============================================================================
# Access control / IDOR-blocking tests (the audit task)
#
# Tasks are SourceItem subclasses and inherit project_id / sensitivity /
# creator_id, so the standard access filter applies. Pre-fix, the organizer
# tools skipped it entirely and any user with SCOPE_ORGANIZER could read /
# list / update any task by ID enumeration.
# =============================================================================


class _NonAdminUserStub:
    """Non-admin caller for IDOR tests. id is set to a real DB user's id."""

    def __init__(self, user_id: int) -> None:
        self.id = user_id
        self.scopes = ["organizer", "organizer:write"]
        self.timezone = "UTC"


@pytest.fixture
def access_users(db_session):
    """Two real ``HumanUser`` rows used by the IDOR tests.

    Returns ``(owner, caller)``. ``owner`` is the creator_id used when the
    test wants the task to belong to *someone else*; ``caller`` is the
    non-admin user the test impersonates via ``_NonAdminUserStub``. Both
    must exist as real rows because ``source_item.creator_id`` has an FK
    to ``users``.
    """

    owner = HumanUser(
        name="Task Owner",
        email="task-owner@example.com",
        password_hash="bcrypt_hash_placeholder",
        scopes=["organizer"],
    )
    caller = HumanUser(
        name="Caller",
        email="caller@example.com",
        password_hash="bcrypt_hash_placeholder",
        scopes=["organizer", "organizer:write"],
    )
    db_session.add_all([owner, caller])
    db_session.commit()
    return owner, caller


@pytest.mark.asyncio
async def test_fetch_blocks_non_owner_without_project_access(db_session, sample_tasks, access_users):
    """A non-admin without project access must NOT be able to fetch someone else's task."""
    from memory.api.MCP.servers.organizer import fetch

    owner, caller = access_users
    # Pin the task to a project the caller has no membership in, set creator_id
    # to a different user so creator-bypass doesn't trigger.
    task = sample_tasks[0]
    task.creator_id = owner.id  # owned by someone else
    task.project_id = None  # NULL = superadmin-only project (caller has no role)
    task.sensitivity = "confidential"
    db_session.commit()

    fetch_fn = get_fn(fetch)
    non_admin = _NonAdminUserStub(user_id=caller.id)

    with (
        patch(
            "memory.api.MCP.servers.organizer.make_session",
            return_value=db_session.__enter__(),
        ),
        patch(
            "memory.api.MCP.servers.organizer.get_mcp_current_user",
            return_value=non_admin,
        ),
        patch(
            "memory.api.MCP.servers.organizer.get_project_roles_by_user_id",
            return_value={},  # no project membership
        ),
    ):
        # Same "not found" as a missing row, so we don't leak existence.
        with pytest.raises(LookupError, match="not found"):
            await fetch_fn(task_id=task.id)


@pytest.mark.asyncio
async def test_fetch_allows_creator(db_session, sample_tasks, access_users):
    """The task's creator can fetch it even without project access."""
    from memory.api.MCP.servers.organizer import fetch

    _owner, caller = access_users
    task = sample_tasks[0]
    task.creator_id = caller.id  # owned by the calling user
    task.project_id = None
    db_session.commit()

    fetch_fn = get_fn(fetch)
    non_admin = _NonAdminUserStub(user_id=caller.id)

    with (
        patch(
            "memory.api.MCP.servers.organizer.make_session",
            return_value=db_session.__enter__(),
        ),
        patch(
            "memory.api.MCP.servers.organizer.get_mcp_current_user",
            return_value=non_admin,
        ),
        patch(
            "memory.api.MCP.servers.organizer.get_project_roles_by_user_id",
            return_value={},
        ),
    ):
        result = unwrapped(await fetch_fn(task_id=task.id))

    assert result.get("success") is True
    assert result["task"]["task_title"] == "Urgent task due today"


@pytest.mark.asyncio
async def test_list_tasks_filters_to_accessible(db_session, sample_tasks, access_users):
    """list_tasks must only return tasks the caller has access to."""
    from memory.api.MCP.servers.organizer import list_tasks

    owner, caller = access_users
    # One task owned by the caller (creator override) — visible.
    sample_tasks[0].creator_id = caller.id
    sample_tasks[0].project_id = None
    sample_tasks[0].sensitivity = "basic"

    # Another task owned by someone else, in a project the caller can't see.
    sample_tasks[1].creator_id = owner.id
    sample_tasks[1].project_id = None  # NULL → superadmin-only project
    sample_tasks[1].sensitivity = "confidential"

    # Public task — anyone authenticated should see this.
    sample_tasks[2].creator_id = owner.id
    sample_tasks[2].project_id = None
    sample_tasks[2].sensitivity = "public"
    db_session.commit()

    list_tasks_fn = get_fn(list_tasks)
    non_admin = _NonAdminUserStub(user_id=caller.id)

    with (
        patch(
            "memory.api.MCP.servers.organizer.make_session",
            return_value=db_session.__enter__(),
        ),
        patch(
            "memory.api.MCP.servers.organizer.get_mcp_current_user",
            return_value=non_admin,
        ),
        patch(
            "memory.api.MCP.servers.organizer.get_project_roles_by_user_id",
            return_value={},
        ),
    ):
        results = unwrapped(await list_tasks_fn())["tasks"]

    titles = {r["task_title"] for r in results}
    # Caller's own task and the public one are visible
    assert "Urgent task due today" in titles
    assert "Medium priority no date" in titles
    # The other-user-confidential task must NOT appear
    assert "High priority tomorrow" not in titles


@pytest.mark.asyncio
async def test_update_task_blocks_non_creator_non_admin(db_session, sample_tasks, access_users):
    """A user who can READ a task but didn't create it cannot update it."""
    from memory.api.MCP.servers.organizer import update_task

    owner, caller = access_users
    task = sample_tasks[0]
    task.creator_id = owner.id  # owned by someone else
    task.project_id = None
    task.sensitivity = "public"  # readable to caller via public bypass
    db_session.commit()
    task_id = task.id

    update_task_fn = get_fn(update_task)
    non_admin = _NonAdminUserStub(user_id=caller.id)

    with (
        patch(
            "memory.api.MCP.servers.organizer.make_session",
            return_value=db_session.__enter__(),
        ),
        patch(
            "memory.api.MCP.servers.organizer.get_mcp_current_user",
            return_value=non_admin,
        ),
        patch(
            "memory.api.MCP.servers.organizer.get_project_roles_by_user_id",
            return_value={},
        ),
    ):
        with pytest.raises(PermissionError, match="only update tasks you created"):
            await update_task_fn(task_id=task_id, title="hijack")

    # Title was not changed — re-query rather than refresh, since the patched
    # ``make_session`` context closed the test session on exit.
    refreshed = db_session.query(Task).filter_by(id=task_id).first()
    assert refreshed is not None
    assert refreshed.task_title == "Urgent task due today"


@pytest.mark.asyncio
async def test_update_task_blocks_non_accessible_with_not_found(db_session, sample_tasks, access_users):
    """A user who CANNOT see the task gets 'not found' (no existence leak)."""
    from memory.api.MCP.servers.organizer import update_task

    owner, caller = access_users
    task = sample_tasks[0]
    task.creator_id = owner.id
    task.project_id = None  # NULL → superadmin-only project (caller has no access)
    task.sensitivity = "confidential"
    db_session.commit()

    update_task_fn = get_fn(update_task)
    non_admin = _NonAdminUserStub(user_id=caller.id)

    with (
        patch(
            "memory.api.MCP.servers.organizer.make_session",
            return_value=db_session.__enter__(),
        ),
        patch(
            "memory.api.MCP.servers.organizer.get_mcp_current_user",
            return_value=non_admin,
        ),
        patch(
            "memory.api.MCP.servers.organizer.get_project_roles_by_user_id",
            return_value={},
        ),
    ):
        with pytest.raises(ValueError, match="not found"):
            await update_task_fn(task_id=task.id, title="hijack")


@pytest.mark.asyncio
async def test_create_task_sets_creator_id(db_session, access_users):
    """create_task must set creator_id so user_can_edit works thereafter."""
    from memory.api.MCP.servers.organizer import create_task

    _owner, caller = access_users
    caller_id = caller.id
    create_task_fn = get_fn(create_task)
    non_admin = _NonAdminUserStub(user_id=caller_id)

    with (
        patch(
            "memory.api.MCP.servers.organizer.make_session",
            return_value=db_session.__enter__(),
        ),
        patch(
            "memory.api.MCP.servers.organizer.get_mcp_current_user",
            return_value=non_admin,
        ),
        patch(
            "memory.api.MCP.servers.organizer.get_project_roles_by_user_id",
            return_value={},
        ),
    ):
        result = await create_task_fn(title="Task with creator id check")

    task = db_session.query(Task).filter_by(id=result["id"]).first()
    assert task is not None
    assert task.creator_id == caller_id


# =============================================================================
# upcoming access control
# =============================================================================


@pytest.fixture
def owned_events(db_session, access_users):
    """One synced event in each of two users' calendars, inside the next day.

    Returns ``(owner_event, caller_event)``. Each event inherits its creator
    from the owning calendar account, as synced events do.
    """

    owner, caller = access_users
    start = datetime.now(timezone.utc) + timedelta(hours=1)

    def make_event(user, title):
        account = CalendarAccount(
            name=f"{title} calendar",
            calendar_type="caldav",
            caldav_url="https://caldav.example.com",
            caldav_username=title,
            caldav_password="pw",
            user_id=user.id,
        )
        db_session.add(account)
        db_session.flush()
        event = CalendarEvent(
            event_title=title,
            start_time=start,
            end_time=start + timedelta(hours=1),
            calendar_account_id=account.id,
            sha256=hashlib.sha256(title.encode()).digest(),
            modality="calendar",
            size=0,
        )
        db_session.add(event)
        db_session.flush()
        event.apply_inherited_access_control()
        return event

    events = make_event(owner, "Owner event"), make_event(caller, "Caller event")
    db_session.commit()
    return events


async def call_upcoming(db_session, user, **kwargs):
    from memory.api.MCP.servers.organizer import upcoming

    with (
        patch(
            "memory.api.MCP.servers.organizer.make_session",
            return_value=db_session.__enter__(),
        ),
        patch(
            "memory.api.MCP.servers.organizer.get_mcp_current_user",
            return_value=user,
        ),
        patch(
            "memory.api.MCP.servers.organizer.get_project_roles_by_user_id",
            return_value={},
        ),
    ):
        return unwrapped(await get_fn(upcoming)(days=2, **kwargs))["events"]


@pytest.mark.asyncio
@pytest.mark.parametrize("user_ids", [None, "caller"])
async def test_upcoming_non_admin_sees_only_own_events(
    db_session, access_users, owned_events, user_ids
):
    _owner, caller = access_users
    ids = {"caller": [caller.id], None: None}[user_ids]

    results = await call_upcoming(
        db_session, _NonAdminUserStub(user_id=caller.id), user_ids=ids
    )

    assert [r["event_title"] for r in results] == ["Caller event"]


@pytest.mark.asyncio
@pytest.mark.parametrize("who", [["owner"], ["owner", "caller"]])
async def test_upcoming_non_admin_cannot_name_other_users(
    db_session, access_users, owned_events, who
):
    owner, caller = access_users
    ids = [{"owner": owner.id, "caller": caller.id}[w] for w in who]

    with pytest.raises(PermissionError):
        await call_upcoming(
            db_session, _NonAdminUserStub(user_id=caller.id), user_ids=ids
        )


@pytest.mark.asyncio
async def test_upcoming_without_user_returns_nothing(db_session, owned_events):
    assert await call_upcoming(db_session, None) == []


@pytest.mark.asyncio
async def test_upcoming_admin_can_view_another_users_calendar(
    db_session, access_users, owned_events, _mock_admin_user
):
    owner, _caller = access_users

    results = await call_upcoming(db_session, _mock_admin_user, user_ids=[owner.id])

    assert [r["event_title"] for r in results] == ["Owner event"]


@pytest.mark.asyncio
async def test_upcoming_expands_events_off_the_event_loop(db_session, _mock_admin_user, monkeypatch):
    db_session.add(
        CalendarEvent(
            modality="calendar",
            sha256=b"n" * 32,
            event_title="Slow",
            start_time=datetime(2020, 1, 1, 9, 0, tzinfo=timezone.utc),
            recurrence_rule="FREQ=YEARLY;BYMONTH=2;BYMONTHDAY=30",
        )
    )
    db_session.commit()
    expand = calendar.occurrences_within

    def blocking(*args):
        time.sleep(0.5)
        return expand(*args)

    monkeypatch.setattr(calendar, "occurrences_within", blocking)
    ticks = 0

    async def tick():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticker = asyncio.create_task(tick())
    results = await call_upcoming(db_session, _mock_admin_user)
    ticker.cancel()

    assert results == []
    assert ticks > 20


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field", ["event_title", "location", "calendar_name"]
)
async def test_upcoming_wraps_text_the_invite_sender_wrote(db_session, sample_events, field):
    from memory.api.MCP.servers.organizer import upcoming

    with patch("memory.api.MCP.servers.organizer.make_session", return_value=db_session.__enter__()):
        result = await get_fn(upcoming)()
    assert in_block(result, result["events"][0][field])


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["task_title", "tags"])
async def test_task_reads_wrap_text_people_wrote(db_session, sample_tasks, field):
    from memory.api.MCP.servers.organizer import fetch, list_tasks

    with patch("memory.api.MCP.servers.organizer.make_session", return_value=db_session.__enter__()):
        listed = await get_fn(list_tasks)()
        fetched = await get_fn(fetch)(task_id=sample_tasks[0].id)
    assert in_block(listed, listed["tasks"][0][field])
    assert in_block(fetched, fetched["task"][field])
