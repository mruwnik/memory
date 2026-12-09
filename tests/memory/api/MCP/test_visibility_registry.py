"""Visibility checks against the real mounted MCP server and its registry."""

from collections import defaultdict
from contextlib import suppress
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp.exceptions import ToolError

from memory.api.MCP.base import mcp
from memory.api.MCP.visibility import get_call_checker, get_required_scopes, get_visibility_checker
from memory.api.MCP.visibility_middleware import VisibilityMiddleware
from memory.common.db.models import DiscordBot, EmailAccount, SlackApp, SlackUserCredentials, SlackWorkspace
from memory.common.scopes import EXTERNAL_WRITE_SCOPES


@pytest.mark.asyncio
async def test_every_mounted_tool_has_its_own_checker():
    mounted_tools = await mcp.get_tools()
    checkers = {name: get_visibility_checker(name) for name in mounted_tools}

    assert [name for name, c in checkers.items() if c is None] == []

    by_checker = defaultdict(list)
    for name, checker in checkers.items():
        by_checker[id(checker)].append(name)
    assert [names for names in by_checker.values() if len(names) > 1] == []


@pytest.mark.asyncio
async def test_every_mounted_tool_forbids_task_execution():
    # Task-augmented calls run outside VisibilityMiddleware.on_call_tool.
    # A tool only accepts them when it advertises `execution.taskSupport`.
    mounted_tools = await mcp.get_tools()

    assert [n for n, t in mounted_tools.items() if t.to_mcp_tool().execution] == []


# Forecast lookups only read, but send caller-chosen text to outside services.
# agent_wait and agent_list_runs mark the runs they hand over seen.
READ_ONLY_TOOLS = {
    "agent_work_queues",
    *("agent_catalog", "agent_fetch", "agent_key_list", "agent_list_all"),
    *("agent_server_list", "agent_system_list"),
    "beeper_list_chats",
    *("books_fetch", "books_list_books"),
    *("claude_session_fetch", "claude_session_search"),
    *("core_count_items", "core_fetch", "core_fetch_file", "core_list_items"),
    *("core_search", "core_search_observations"),
    *("deadlines_fetch", "deadlines_list_upcoming"),
    *("discord_channel_history", "discord_list_channels", "discord_thread"),
    "github_pr_diff",
    "journal_list_all",
    *("meta_get_current_time", "meta_get_metadata_schemas", "meta_get_search_defaults"),
    *("meta_get_tags", "meta_get_user"),
    "notes_note_files",
    *("organizer_fetch", "organizer_list_tasks", "organizer_upcoming"),
    *("people_fetch", "people_list_all", "people_tidbit_list"),
    *("polling_fetch", "polling_list_polls"),
    *("projects_fetch", "projects_list_all"),
    *("subscription_fetch", "subscription_list_all", "subscription_test"),
    *("slack_get_channel_history", "slack_list_channels", "slack_thread"),
    *("teams_fetch", "teams_list_all", "teams_project_list_access"),
}


@pytest.mark.asyncio
async def test_exactly_the_tools_that_only_read_are_marked_read_only():
    mounted_tools = await mcp.get_tools()

    marked = {
        name
        for name, t in mounted_tools.items()
        if t.annotations and t.annotations.readOnlyHint
    }
    assert marked == READ_ONLY_TOOLS


# Read-only tools that reach past memory: GitHub's API, Slack's live history.
READS_OUTSIDE = {"github_pr_diff", "slack_get_channel_history"}


@pytest.mark.asyncio
async def test_every_tool_says_what_it_may_change():
    mounted_tools = await mcp.get_tools()
    annotations = {name: t.annotations for name, t in mounted_tools.items()}

    assert [n for n, a in annotations.items() if a is None or a.readOnlyHint is None] == []
    assert [
        n
        for n, a in annotations.items()
        if a is not None and not a.readOnlyHint and (a.destructiveHint is None or a.idempotentHint is None)
    ] == []
    assert [n for n, a in annotations.items() if a is not None and a.openWorldHint is None] == []


@pytest.mark.asyncio
async def test_tools_that_reach_outside_memory_say_so():
    mounted_tools = await mcp.get_tools()
    open_reads = {
        name
        for name, t in mounted_tools.items()
        if t.annotations and t.annotations.readOnlyHint and t.annotations.openWorldHint
    }
    open_world = {name for name, t in mounted_tools.items() if t.annotations and t.annotations.openWorldHint}

    assert open_reads == READS_OUTSIDE
    # Runs and subscriptions run any tool, and notify handlers message anyone.
    assert set(EXTERNAL_WRITE_TOOLS) | {"agent_run", "subscription_upsert"} <= open_world


# What a credential needs to list and call each tool: a key narrowed to these
# scopes is the only thing between it and the tool. Any one of a tuple's scopes is enough.
TOOL_SCOPES = {
    "agent_cancel": ("agents",),
    "agent_catalog": ("agents",),
    "agent_delete": ("agents",),
    "agent_fetch": ("agents",),
    "agent_key_delete": ("write",),
    "agent_key_list": ("write",),
    "agent_key_upsert": ("write",),
    "agent_list_all": ("agents",),
    "agent_list_runs": ("agents",),
    "agent_run": ("agents",),
    "agent_server_authorize": ("agents:servers",),
    "agent_server_delete": ("agents:servers",),
    "agent_server_disconnect": ("agents:servers",),
    "agent_server_list": ("agents",),
    "agent_server_refresh_tools": ("agents:servers",),
    "agent_server_upsert": ("agents:servers",),
    "agent_star": ("agents",),
    "agent_system_list": ("agents", "write"),
    "agent_upsert": ("agents",),
    "agent_wait": ("agents",),
    "agent_work_claim": ("agents:work",),
    "agent_work_queues": ("agents:work",),
    "agent_work_submit": ("agents:work",),
    "beeper_list_chats": ("beeper",),
    "books_fetch": ("read",),
    "books_list_books": ("read",),
    "claude_session_fetch": ("read",),
    "claude_session_search": ("read",),
    "core_count_items": ("read",),
    "core_fetch": ("read",),
    "core_fetch_file": ("read",),
    "core_list_items": ("read",),
    "core_observe": ("observe:write",),
    "core_search": ("read",),
    "core_search_observations": ("observe",),
    "deadlines_attach": ("organizer:write",),
    "deadlines_delete": ("organizer:write",),
    "deadlines_detach": ("organizer:write",),
    "deadlines_fetch": ("organizer",),
    "deadlines_list_upcoming": ("organizer",),
    "deadlines_upsert": ("organizer:write",),
    "discord_channel_history": ("discord",),
    "discord_list_channels": ("discord",),
    "discord_send_message": ("discord:write",),
    "discord_thread": ("discord",),
    "email_send": ("email:write",),
    "forecast_clear_cache": ("forecast:write",),
    "forecast_compare_forecasts": ("forecast",),
    "forecast_get_forecasts": ("forecast",),
    "forecast_get_market_depth": ("forecast",),
    "forecast_get_watchlist": ("forecast",),
    "forecast_history": ("forecast",),
    "forecast_resolved": ("forecast",),
    "forecast_unwatch_market": ("forecast:write",),
    "forecast_watch_market": ("forecast:write",),
    "github_pr_diff": ("read",),
    "ingest_add_content": ("ingest",),
    "journal_add": ("write",),
    "journal_list_all": ("read",),
    "meta_get_current_time": ("read",),
    "meta_get_metadata_schemas": ("read",),
    "meta_get_search_defaults": ("read",),
    "meta_get_tags": ("read",),
    "meta_get_user": ("read",),
    "meta_notify_user": ("notify",),
    "notes_note_files": ("notes",),
    "notes_upsert": ("notes:write",),
    "organizer_create_event": ("calendar:write",),
    "organizer_create_task": ("organizer:write",),
    "organizer_fetch": ("organizer",),
    "organizer_list_tasks": ("organizer",),
    "organizer_upcoming": ("organizer",),
    "organizer_update_task": ("organizer:write",),
    "people_delete": ("people:write",),
    "people_fetch": ("people",),
    "people_list_all": ("people",),
    "people_merge": ("*",),
    "people_tidbit_add": ("people:write",),
    "people_tidbit_delete": ("people:write",),
    "people_tidbit_list": ("people",),
    "people_tidbit_update": ("people:write",),
    "people_upsert": ("people:write",),
    "polling_delete_poll": ("polling:write",),
    "polling_fetch": ("polling",),
    "polling_list_polls": ("polling",),
    "polling_upsert_poll": ("polling:write",),
    "projects_delete": ("projects:write",),
    "projects_fetch": ("projects",),
    "projects_list_all": ("projects",),
    "projects_upsert": ("projects:write",),
    "reports_delete": ("reports:write",),
    "reports_upsert": ("reports:write",),
    "slack_add_reaction": ("slack:write",),
    "slack_get_channel_history": ("slack",),
    "slack_list_channels": ("slack",),
    "slack_send": ("slack:write",),
    "slack_thread": ("slack",),
    "subscription_delete": ("agents", "agents:work", "schedule:write"),
    "subscription_fetch": ("agents", "agents:work", "schedule:write", "schedule"),
    "subscription_list_all": ("agents", "agents:work", "schedule:write", "schedule"),
    "subscription_test": ("agents", "agents:work", "schedule:write", "schedule"),
    "subscription_upsert": ("agents", "agents:work", "schedule:write"),
    "teams_fetch": ("teams",),
    "teams_list_all": ("teams",),
    "teams_project_list_access": ("teams",),
    "teams_team_add_member": ("teams:write",),
    "teams_team_remove_member": ("teams:write",),
    "teams_upsert": ("teams:write",),
}


@pytest.mark.asyncio
async def test_every_mounted_tool_requires_exactly_its_pinned_scopes():
    mounted_tools = await mcp.get_tools()

    assert {name: get_required_scopes(name) for name in mounted_tools} == {
        name: (scopes,) for name, scopes in TOOL_SCOPES.items()
    }


# Tools that change something outside memory, each with the one scope that allows it.
EXTERNAL_WRITE_TOOLS = {
    # Agent runs call the tools of the servers these register, which may change anything.
    **dict.fromkeys(
        ("agent_server_authorize", "agent_server_delete", "agent_server_disconnect"), "agents:servers"
    ),
    **dict.fromkeys(("agent_server_refresh_tools", "agent_server_upsert"), "agents:servers"),
    "discord_send_message": "discord:write",
    "email_send": "email:write",
    "meta_notify_user": "notify",
    "organizer_create_event": "calendar:write",
    "slack_add_reaction": "slack:write",
    "slack_send": "slack:write",
}


def test_external_writes_each_need_a_scope_that_allows_nothing_else():
    on_external_scopes = {
        name: scopes for name, scopes in TOOL_SCOPES.items() if EXTERNAL_WRITE_SCOPES & set(scopes)
    }

    assert on_external_scopes == {name: (scope,) for name, scope in EXTERNAL_WRITE_TOOLS.items()}


def test_every_external_write_scope_is_classified():
    # github:write is checked inside projects_upsert, for the arguments that reach GitHub.
    assert set(EXTERNAL_WRITE_TOOLS.values()) | {"github:write"} == EXTERNAL_WRITE_SCOPES


# Scopes that only grant reading memory itself.
READ_SCOPES = {
    "read", "observe", "notes", "reports", "github", "email", "discord", "slack",
    "beeper", "forecast", "organizer", "people", "polling", "schedule", "teams", "projects",
}
# Forecast lookups only read, but send caller-chosen text to outside services.
WRITE_TOOLS_ON_READ_SCOPES = {
    *("forecast_compare_forecasts", "forecast_get_forecasts", "forecast_get_market_depth"),
    *("forecast_get_watchlist", "forecast_history", "forecast_resolved"),
}


def is_write_scope(scope: str) -> bool:
    return scope == "write" or scope.endswith(":write") or scope in EXTERNAL_WRITE_SCOPES


def test_no_tool_needing_a_write_scope_is_marked_read_only():
    # Provider keys are secrets, so even listing them takes write.
    on_write_scopes = {
        name for name, scopes in TOOL_SCOPES.items() if all(is_write_scope(s) for s in scopes)
    }

    assert on_write_scopes & READ_ONLY_TOOLS == {"agent_key_list"}


def test_only_read_only_tools_accept_a_read_scope():
    on_read_scopes = {name for name, scopes in TOOL_SCOPES.items() if READ_SCOPES & set(scopes)}

    assert on_read_scopes - READ_ONLY_TOOLS == WRITE_TOOLS_ON_READ_SCOPES


@pytest.fixture
def connected_caller(db_session, regular_user, user_session, monkeypatch):
    """The production VisibilityMiddleware, as seen by regular_user holding the scopes
    given, with a Slack workspace, a Discord bot and a send-enabled email account, so
    nothing but scopes stands between them and a write tool."""
    app = SlackApp(client_id="c", name="app")
    db_session.add_all([app, SlackWorkspace(id="T1", name="w")])
    db_session.flush()
    db_session.add_all(
        [
            SlackUserCredentials(slack_app_id=app.id, workspace_id="T1", user_id=regular_user.id, slack_user_id="U1"),
            DiscordBot(id=1, application_id=1, name="bot", created_by_user_id=regular_user.id),
            EmailAccount(
                user_id=regular_user.id,
                name="Work",
                email_address="me@work.com",
                account_type="imap",
                imap_server="imap.work.com",
                smtp_server="smtp.work.com",
                smtp_port=587,
                username="me@work.com",
                password="pw",
                send_enabled=True,
            ),
        ]
    )
    db_session.commit()
    middleware = next(m for m in mcp.middleware if isinstance(m, VisibilityMiddleware))

    def with_scopes(scopes):
        user_info = {"authenticated": True, "token": user_session.token, "scopes": scopes}
        monkeypatch.setattr(middleware, "get_user_info", lambda: user_info)
        return middleware

    return with_scopes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, write_scope",
    [(name, scopes[0]) for name, scopes in TOOL_SCOPES.items() if scopes[0].endswith(":write")],
)
@pytest.mark.parametrize(
    "held, calls",
    [(lambda write_scope: write_scope, 1), (lambda write_scope: write_scope.removesuffix(":write"), 0)],
    ids=["write scope", "read scope"],
)
async def test_write_tools_are_callable_with_their_write_scope_only(connected_caller, tool, write_scope, held, calls):
    middleware = connected_caller([held(write_scope)])
    context = MagicMock()
    context.message.name = tool
    call_next = AsyncMock()

    with suppress(ToolError):
        await middleware.on_call_tool(context, call_next)

    assert call_next.await_count == calls


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, scope", [("slack_thread", "slack"), ("discord_thread", "discord")])
@pytest.mark.parametrize("get_checker", [get_visibility_checker, get_call_checker])
async def test_thread_tools_need_only_their_scope(tool, scope, get_checker):
    # Stored messages are access-filtered, so readers without a connected
    # workspace or bot of their own (team access) can use them.
    assert await get_checker(tool)({"scopes": [scope]}, None) is True


@pytest.fixture
def no_people_scope_middleware(monkeypatch):
    """The production VisibilityMiddleware, as seen by a user without `people`."""
    middleware = next(m for m in mcp.middleware if isinstance(m, VisibilityMiddleware))
    user_info = {"authenticated": True, "scopes": ["teams", "read", "write"]}
    monkeypatch.setattr(middleware, "get_user_info", lambda: user_info)
    return middleware


@pytest.mark.asyncio
async def test_people_fetch_hidden_without_people_scope(no_people_scope_middleware):
    mounted_tools = await mcp.get_tools()
    middleware = no_people_scope_middleware
    call_next = AsyncMock(return_value=list(mounted_tools.values()))

    with patch("memory.api.MCP.visibility_middleware.make_session"):
        visible = {t.key for t in await middleware.on_list_tools(MagicMock(), call_next)}

    assert "people_fetch" not in visible
    assert "teams_fetch" in visible


@pytest.mark.asyncio
async def test_people_fetch_not_callable_without_people_scope(no_people_scope_middleware):
    middleware = no_people_scope_middleware
    context = MagicMock()
    context.message.name = "people_fetch"
    call_next = AsyncMock()

    with patch("memory.api.MCP.visibility_middleware.make_session"):
        with pytest.raises(ToolError, match="Access denied: people_fetch"):
            await middleware.on_call_tool(context, call_next)

    call_next.assert_not_awaited()
