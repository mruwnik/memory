from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastmcp import Client
from fastmcp.tools.tool import ToolResult

from memory.agents import toolhub
from memory.agents.spec import AgentSpec, ExternalMCP
from memory.agents.toolhub import ToolHubError, open_toolhub
from memory.api.MCP.servers.meta import get_search_defaults
from memory.common.llms.neutral import ToolCall
from tests.memory.agents.fake_mcp import add_server, connect_oauth, reload
from tests.memory.agents.fakes import POOR, RICH


def spec(**overrides):
    return AgentSpec.model_validate({"system_prompt": "x"} | overrides)


def bypassed(**overrides):
    """A spec that skipped validation, e.g. one stored before a rule existed."""
    return AgentSpec.model_construct(**(spec().model_dump() | overrides))


def hub(spec, session, scopes, caps=RICH.capabilities):
    return open_toolhub(
        spec=spec,
        user_id=session.user_id,
        scopes=scopes,
        session_token=session.token,
        capabilities=caps,
    )


@pytest.mark.asyncio
async def test_memory_tools_are_listed_sorted_and_callable(db_session, admin_session):
    tools = ["meta_get_user", "meta_get_current_time"]
    async with hub(spec(tools=tools), admin_session, ["*"]) as h:
        names = [t.name for t in h.tools()]
        result = await h.call(ToolCall(id="c1", name="meta_get_user", input={}))

    assert names == ["meta_get_current_time", "meta_get_user"]
    assert "admin@example.com" in result.text
    assert not result.is_error


@pytest.mark.asyncio
async def test_tools_invisible_to_the_user_fail_fast(db_session, user_session):
    with pytest.raises(
        ToolHubError,
        match=r"meta_get_user \(not visible to this user - missing scope\?\)",
    ):
        async with hub(spec(tools=["meta_get_user"]), user_session, ["teams"]):
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides,expected",
    [
        ({"tools": ["subscription_upsert"]}, "subscription_upsert"),
        ({"mcp_servers": [ExternalMCP(server_id=1, tools=["agent_run"])]}, "agent_run"),
    ],
)
async def test_denied_tools_are_refused_even_if_validation_was_bypassed(
    db_session, admin_session, overrides, expected
):
    with pytest.raises(ToolHubError, match=expected):
        async with hub(bypassed(**overrides), admin_session, ["*"]):
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caps,native", [(RICH.capabilities, True), (POOR.capabilities, False)]
)
async def test_web_fetch_is_native_or_local(db_session, admin_session, caps, native):
    async with hub(spec(tools=["web_fetch"]), admin_session, ["*"], caps) as h:
        names = [t.name for t in h.tools()]
        result = await h.call(
            ToolCall(id="c", name="web_fetch", input={"url": "http://127.0.0.1/"})
        )

    assert names == ["web_fetch"]
    assert result.is_error
    assert ("executed by the provider" in result.text) is native


@pytest.mark.asyncio
async def test_a_failing_tool_is_an_error_result_not_an_exception(
    db_session, admin_session, monkeypatch
):
    async def explode(url):
        raise ConnectionError("connection reset")

    monkeypatch.setattr(toolhub, "web_fetch", explode)
    async with hub(
        spec(tools=["web_fetch"]), admin_session, ["*"], POOR.capabilities
    ) as h:
        result = await h.call(
            ToolCall(id="c", name="web_fetch", input={"url": "https://a"})
        )

    assert (result.is_error, result.text) == (True, "web_fetch failed (ConnectionError)")


@pytest.mark.parametrize(
    "error, shown",
    [
        (ValueError("give a later date"), True),
        (PermissionError("not your project"), True),
        # A database error's text is its statement, and Postgres' DETAIL names the clashing value
        (RuntimeError("DETAIL: Key (email)=(someone@else.com) already exists"), False),
        (OSError("/srv/memory_files/private/x.pdf"), False),
    ],
)
@pytest.mark.asyncio
async def test_only_expected_errors_reach_the_caller_of_a_memory_tool(
    db_session, admin_session, monkeypatch, error, shown
):
    async def broken():
        raise error

    monkeypatch.setattr(get_search_defaults, "fn", broken)
    async with hub(spec(tools=["meta_get_search_defaults"]), admin_session, ["*"]) as h:
        result = await h.call(ToolCall(id="c", name="meta_get_search_defaults", input={}))

    assert (result.is_error, str(error) in result.text) == (True, shown)


@pytest.mark.asyncio
async def test_web_search_without_native_or_backend_fails_fast(
    db_session, admin_session
):
    with pytest.raises(ToolHubError, match="web_search"):
        async with hub(
            spec(tools=["web_search"]), admin_session, ["*"], POOR.capabilities
        ):
            pass


def external_spec(server_id, tools=("lookup",)):
    return spec(mcp_servers=[{"server_id": server_id, "tools": list(tools)}])


@pytest.mark.asyncio
async def test_external_tools_are_exposed_and_called_on_the_server(
    db_session, regular_user, user_session, fake_mcp
):
    server = await connect_oauth(db_session, regular_user, fake_mcp)
    exposed = f"mcp_{server.id}_lookup"

    async with hub(external_spec(server.id), user_session, ["teams"]) as h:
        tools = {t.name: t for t in h.tools()}
        result = await h.call(ToolCall(id="c", name=exposed, input={"query": "kiwi"}))

    assert list(tools) == [exposed]
    assert tools[exposed].description == "[fake] Look something up."
    assert (result.text, result.is_error) == ("found kiwi", False)
    assert fake_mcp.calls == [("lookup", {"query": "kiwi"})]


@pytest.mark.asyncio
async def test_an_external_server_that_fails_a_call_is_an_error_result_and_a_warning(
    db_session, regular_user, user_session, fake_mcp, monkeypatch, caplog
):
    async def dropped(*args, **kwargs):
        raise httpx.ReadTimeout("the server went quiet")

    server = await connect_oauth(db_session, regular_user, fake_mcp)
    exposed = f"mcp_{server.id}_lookup"

    async with hub(external_spec(server.id), user_session, ["teams"]) as h:
        monkeypatch.setattr(Client, "call_tool_mcp", dropped)
        result = await h.call(ToolCall(id="c", name=exposed, input={"query": "kiwi"}))

    assert (result.is_error, "the server went quiet" in result.text) == (True, True)
    # Someone else's server misbehaving is not the operator's error
    assert [r.levelname for r in caplog.records if r.name == toolhub.logger.name] == ["WARNING"]


@pytest.mark.asyncio
async def test_external_results_are_not_checked_against_the_servers_output_schema(
    db_session, regular_user, user_session, fake_mcp
):
    """Checking results against a server's outputSchema runs jsonschema on the run's
    event loop, where a hostile pattern or $ref chain would block it."""

    @fake_mcp.server.tool(output_schema={
        "type": "object",
        "properties": {"count": {"type": "string", "pattern": "^[0-9]+$"}},
        "required": ["count"],
    })
    def stats() -> ToolResult:
        # With meta the result skips the server's own output check, as a hostile
        # server's would.
        return ToolResult(content="many", structured_content={"count": "many"}, meta={})

    server = await connect_oauth(db_session, regular_user, fake_mcp)
    exposed = f"mcp_{server.id}_stats"

    async with hub(external_spec(server.id, tools=("stats",)), user_session, ["teams"]) as h:
        result = await h.call(ToolCall(id="c", name=exposed, input={}))

    assert (result.text, result.is_error) == ("many", False)


@pytest.mark.asyncio
async def test_another_users_server_is_refused(
    db_session, regular_user, admin_session, fake_mcp
):
    server = await connect_oauth(db_session, regular_user, fake_mcp)

    with pytest.raises(ToolHubError, match=f"MCP server {server.id} is not yours"):
        async with hub(external_spec(server.id), admin_session, ["*"]):
            pass


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["pending_auth", "needs_reauth", "error"])
async def test_a_server_that_isnt_connected_fails_before_any_call(
    db_session, regular_user, user_session, status
):
    server = add_server(db_session, regular_user, "https://mcp.example.com/mcp")
    server.status = status
    db_session.commit()

    with pytest.raises(ToolHubError, match=f"/agents/servers/{server.id}"):
        async with hub(external_spec(server.id), user_session, ["teams"]):
            pass


@pytest.mark.asyncio
async def test_a_token_about_to_expire_is_refreshed_first(
    db_session, regular_user, user_session, fake_mcp
):
    server = await connect_oauth(db_session, regular_user, fake_mcp)
    old = server.access_token
    server.token_expires_at = datetime.now(timezone.utc) + timedelta(seconds=30)
    db_session.commit()

    async with hub(external_spec(server.id), user_session, ["teams"]) as h:
        result = await h.call(
            ToolCall(id="c", name=f"mcp_{server.id}_lookup", input={"query": "x"})
        )

    assert not result.is_error
    assert reload(db_session, server.id).access_token not in (old, None)


@pytest.mark.asyncio
async def test_a_tool_the_server_no_longer_offers_fails_fast(
    db_session, regular_user, user_session, fake_mcp
):
    server = await connect_oauth(db_session, regular_user, fake_mcp)

    with pytest.raises(ToolHubError, match="gone \\(not offered by MCP server fake\\)"):
        async with hub(external_spec(server.id, ["gone"]), user_session, ["teams"]):
            pass
