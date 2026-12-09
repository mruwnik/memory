"""Tests for MCP reports server."""
# pyright: reportFunctionMemberAccess=false

from unittest.mock import MagicMock, patch

import pytest
from fastmcp.exceptions import ToolError

from memory.api.MCP.servers.reports import delete, upsert
from memory.common import settings
from memory.common.db.models import Report
from memory.common.scopes import SCOPE_ADMIN
from memory.workers.tasks import reports as report_tasks
from tests.conftest import mcp_auth_context
from tests.memory.workers.tasks.test_reports import mock_make_session  # noqa: F401


def make_mock_user(user_id: int = 1, scopes: list[str] | None = None):
    user = MagicMock()
    user.id = user_id
    user.scopes = scopes or []
    return user


# ====== upsert admin-gating tests ======


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.reports.celery_app")
@patch("memory.api.MCP.servers.reports.make_session")
@patch("memory.api.MCP.servers.reports.get_mcp_current_user")
async def test_upsert_rejects_non_admin_allow_scripts(
    mock_get_user, mock_make_session, mock_celery  # noqa: F811
):
    """Non-admin caller setting allow_scripts=True must be rejected."""
    mock_get_user.return_value = make_mock_user(scopes=["reports:write"])

    with pytest.raises(PermissionError, match="admin"):
        await upsert.fn(title="Pwn", content="<script>alert(1)</script>", allow_scripts=True)
    # Must not have hit the DB or queued any task.
    mock_make_session.assert_not_called()
    mock_celery.send_task.assert_not_called()


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.reports.celery_app")
@patch("memory.api.MCP.servers.reports.make_session")
@patch("memory.api.MCP.servers.reports.get_mcp_current_user")
async def test_upsert_drops_allowed_connect_urls_for_non_admin(
    mock_get_user, mock_make_session, mock_celery  # noqa: F811
):
    """Non-admin caller's allowed_connect_urls must be silently dropped, not forwarded."""
    mock_get_user.return_value = make_mock_user(scopes=["reports:write"])

    # No existing report
    mock_session = MagicMock()
    mock_session.query.return_value.filter.return_value.one_or_none.return_value = None
    mock_make_session.return_value.__enter__.return_value = mock_session

    mock_task = MagicMock()
    mock_task.id = "task-123"
    mock_celery.send_task.return_value = mock_task

    result = await upsert.fn(
        title="Hello",
        content="<p>safe</p>",
        allow_scripts=False,
        allowed_connect_urls=["https://attacker.example"],
    )

    assert result == {"task_id": "task-123", "status": "queued"}
    forwarded = mock_celery.send_task.call_args.kwargs["kwargs"]
    assert forwarded["allow_scripts"] is False
    # Crucial: the non-admin's URL list must be discarded before dispatch.
    assert forwarded["allowed_connect_urls"] == []


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.reports.celery_app")
@patch("memory.api.MCP.servers.reports.make_session")
@patch("memory.api.MCP.servers.reports.get_mcp_current_user")
async def test_upsert_admin_can_set_allow_scripts(
    mock_get_user, mock_make_session, mock_celery  # noqa: F811
):
    """Admin caller may set allow_scripts=True and allowed_connect_urls."""
    mock_get_user.return_value = make_mock_user(scopes=[SCOPE_ADMIN])

    mock_session = MagicMock()
    mock_session.query.return_value.filter.return_value.one_or_none.return_value = None
    mock_make_session.return_value.__enter__.return_value = mock_session

    mock_task = MagicMock()
    mock_task.id = "task-456"
    mock_celery.send_task.return_value = mock_task

    result = await upsert.fn(
        title="Admin report",
        content="<p>ok</p>",
        allow_scripts=True,
        allowed_connect_urls=["https://api.example.com"],
    )

    assert result == {"task_id": "task-456", "status": "queued"}
    forwarded = mock_celery.send_task.call_args.kwargs["kwargs"]
    assert forwarded["allow_scripts"] is True
    assert forwarded["allowed_connect_urls"] == ["https://api.example.com"]


# ====== overwrite and delete need edit rights ======


def stored_report(db_session, creator, filename: str) -> Report:
    report = Report(
        modality="doc",
        mime_type="text/html",
        sha256=filename.encode().ljust(32, b"\0"),
        filename=f"reports/{filename}",
        report_title="Original",
        report_format="html",
        creator_id=creator.id,
        sensitivity="public",
    )
    db_session.add(report)
    db_session.commit()
    return report


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.reports.celery_app")
async def test_upsert_refuses_to_overwrite_a_readable_report_of_someone_else(
    mock_celery, db_session, admin_user, user_session
):
    report = stored_report(db_session, admin_user, "shared.html")

    with mcp_auth_context(user_session.token), pytest.raises(PermissionError, match="creator"):
        await upsert.fn(title="Defaced", content="<p>x</p>", filename="shared")

    mock_celery.send_task.assert_not_called()
    db_session.refresh(report)
    assert report.report_title == "Original"


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.reports.celery_app")
async def test_upsert_refuses_more_markup_than_the_worker_parses(
    mock_celery, db_session, regular_user, user_session
):
    report = stored_report(db_session, regular_user, "mine.html")

    with (
        mcp_auth_context(user_session.token),
        patch.object(settings, "MAX_REPORT_MARKUP_CHARS", 30),
        pytest.raises(ValueError, match="too large"),
    ):
        await upsert.fn(title="Huge", content="<p>" + "x" * 40 + "</p>", filename="mine", tags=["new"])

    mock_celery.send_task.assert_not_called()
    db_session.refresh(report)
    assert report.report_title == "Original"
    assert report.tags != ["new"]


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.reports.celery_app")
async def test_upsert_overwrites_own_report(
    mock_celery, db_session, regular_user, user_session
):
    report = stored_report(db_session, regular_user, "mine.html")

    with mcp_auth_context(user_session.token):
        result = await upsert.fn(title="Updated", content="<p>x</p>", filename="mine")

    assert result["status"] == "queued"
    forwarded = mock_celery.send_task.call_args.kwargs["kwargs"]
    assert forwarded["existing_report_id"] == report.id


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.reports.celery_app")
async def test_republishing_a_report_keeps_what_the_call_leaves_out(
    mock_celery, mock_make_session, admin_session  # noqa: F811
):
    async def publish(**fields):
        with mcp_auth_context(admin_session.token):
            assert (await upsert.fn(filename="dash", **fields))["status"] == "queued"
        report_tasks.sync_report(**mock_celery.send_task.call_args.kwargs["kwargs"])
        mock_make_session.commit()

    await publish(
        title="Dashboard", content="<p>v1</p>", tags=["ops"],
        allow_scripts=True, allowed_connect_urls=["https://api.example.com"],
    )
    await publish(title="Dashboard", content="<p>v2</p>")

    report = mock_make_session.query(Report).filter_by(filename="reports/dash.html").one()
    assert (report.tags, report.allow_scripts, report.allowed_connect_urls) == (
        ["ops"], True, ["https://api.example.com"]
    )


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.reports.celery_app")
async def test_a_non_admin_republish_turns_off_scripts_an_admin_enabled(
    mock_celery, mock_make_session, admin_session, user_session  # noqa: F811
):
    async def publish(session, **fields):
        with mcp_auth_context(session.token):
            assert (await upsert.fn(title="Mine", filename="mine", **fields))["status"] == "queued"
        report_tasks.sync_report(**mock_celery.send_task.call_args.kwargs["kwargs"])
        mock_make_session.commit()

    await publish(user_session, content="<p>mine</p>")
    await publish(
        admin_session, content="<p>curated</p>",
        allow_scripts=True, allowed_connect_urls=["https://api.example.com"],
    )
    await publish(user_session, content="<script>evil()</script>")

    report = mock_make_session.query(Report).filter_by(filename="reports/mine.html").one()
    assert (report.allow_scripts, report.allowed_connect_urls) == (False, [])


@pytest.mark.asyncio
async def test_delete_refuses_a_readable_report_of_someone_else(
    db_session, admin_user, user_session
):
    report = stored_report(db_session, admin_user, "keep.html")

    with mcp_auth_context(user_session.token), pytest.raises(PermissionError, match="creator"):
        await delete.fn(report_id=report.id)

    assert db_session.get(Report, report.id) is not None


@pytest.mark.asyncio
async def test_delete_removes_own_report(db_session, regular_user, user_session):
    report_id = stored_report(db_session, regular_user, "gone.html").id

    with mcp_auth_context(user_session.token):
        result = await delete.fn(report_id=report_id)

    assert result == {"status": "deleted", "report_id": report_id}
    db_session.expire_all()
    assert db_session.get(Report, report_id) is None


@pytest.mark.asyncio
async def test_delete_keeps_the_report_when_the_vector_store_refuses(
    db_session, regular_user, user_session
):
    report_id = stored_report(db_session, regular_user, "stays.html").id

    with (
        mcp_auth_context(user_session.token),
        patch(
            "memory.api.MCP.servers.reports.clear_item_chunks",
            side_effect=IOError("refused"),
        ),
        pytest.raises(ToolError, match="vector store unavailable"),
    ):
        await delete.fn(report_id=report_id)

    db_session.expire_all()
    assert db_session.get(Report, report_id) is not None
