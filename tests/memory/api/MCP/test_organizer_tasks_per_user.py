"""create_task deduplication across users, through real MCP auth.

test_organizer.py replaces the MCP modules, so it can't drive real sessions.
"""

import hashlib
from datetime import datetime, timedelta

import pytest

from memory.api.MCP.servers.organizer import create_task
from memory.common.db.models import HumanUser, Task, UserSession
from tests.conftest import mcp_auth_context


@pytest.fixture
def sessions(db_session):
    """Login sessions of two organizer users: (owner, caller)."""
    users = [
        HumanUser(name=name, email=f"{name}@example.com", password_hash="x", scopes=["organizer", "organizer:write"])
        for name in ("owner", "caller")
    ]
    db_session.add_all(users)
    db_session.flush()
    rows = [
        UserSession(token=f"{u.name}-token", user_id=u.id, expires_at=datetime.now() + timedelta(days=1))
        for u in users
    ]
    db_session.add_all(rows)
    db_session.commit()
    return rows


async def create_as(session: UserSession, title: str) -> int:
    with mcp_auth_context(session.token):
        return (await create_task.fn(title=title))["id"]


@pytest.mark.asyncio
async def test_same_titled_tasks_of_different_users_stay_separate(db_session, sessions):
    owner, caller = sessions

    first = await create_as(owner, "Shared title")
    other = await create_as(caller, "Shared title")
    again = await create_as(owner, "Shared title")

    assert again == first
    assert other != first
    assert {t.creator_id for t in db_session.query(Task).filter_by(task_title="Shared title")} == {
        owner.user_id,
        caller.user_id,
    }


@pytest.mark.asyncio
async def test_create_task_never_returns_a_task_hashed_before_titles_were_per_user(db_session, sessions):
    """A task stored under the old title-only hash can't match another user's title."""
    owner, caller = sessions
    old = Task(
        task_title=f"{caller.user_id}:foo",
        status="pending",
        creator_id=owner.user_id,
        sha256=hashlib.sha256(f"task:{caller.user_id}:foo".encode()).digest(),
    )
    db_session.add(old)
    db_session.commit()

    task_id = await create_as(caller, "foo")

    assert task_id != old.id
    assert db_session.get(Task, task_id).creator_id == caller.user_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, reused, returned_status, count",
    [
        ("pending", True, "pending", 1),
        ("in_progress", True, "in_progress", 1),
        ("done", False, "pending", 2),
        ("cancelled", False, "pending", 2),
    ],
)
async def test_create_task_reuses_only_an_open_task_of_that_title(
    db_session, sessions, status, reused, returned_status, count
):
    owner, _ = sessions
    first = await create_as(owner, "Pay rent")
    db_session.get(Task, first).status = status
    db_session.commit()

    with mcp_auth_context(owner.token):
        result = await create_task.fn(title="Pay rent", due_date="2027-01-01")

    db_session.expire_all()
    assert (result["id"] == first, result["status"]) == (reused, returned_status)
    assert db_session.get(Task, first).status == status
    assert db_session.query(Task).filter_by(task_title="Pay rent").count() == count
