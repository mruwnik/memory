"""An OAuth client's tokens carry at most the scopes granted to the client, end to end over HTTP."""

import json
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl
from starlette.requests import Request

from memory.api.auth import (
    authenticate_into_state,
    get_current_user,
    lookup_principal,
    require_rest_access,
    system_scopes,
    token_api_key,
)
from memory.api.MCP.oauth_provider import SimpleOAuthProvider, make_token_from_data, now_naive_utc
from memory.common import settings
from memory.common.access_control import has_admin_scope
from memory.common.db.models import (
    AgentDefinition,
    AgentRun,
    BlogPost,
    ExternalMCPServer,
    HumanUser,
    InstanceSetting,
    OAuthClientInformation,
    OAuthRefreshToken,
    OAuthState,
    ServerStatus,
    Subscription,
)
from tests.conftest import unique_sha256
from tests.memory.api.MCP.test_mcp_gate import call, result, rpc


def make_user(db, scopes: list[str]) -> HumanUser:
    user = HumanUser(name="Client Owner", email="owner@example.com", password_hash="x", scopes=scopes)
    db.add(user)
    db.commit()
    return user


def make_client(db, granted: list[str]) -> OAuthClientInformation:
    client = OAuthClientInformation(
        client_id="connector",
        client_id_issued_at=datetime.now().timestamp(),
        redirect_uris=["http://localhost/callback"],
        token_endpoint_auth_method="none",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        scope="read write",
        client_name="Connector",
        granted_scopes=granted,
    )
    db.add(client)
    db.commit()
    return client


def code_issued(db, user: HumanUser) -> str:
    state = OAuthState(
        state="client-scope-state",
        client_id="connector",
        redirect_uri="http://localhost/callback",
        redirect_uri_provided_explicitly=True,
        scopes=["read", "write"],
        expires_at=now_naive_utc() + timedelta(minutes=5),
        user_id=user.id,
    )
    db.add(state)
    db.commit()
    return make_token_from_data(db, state.id, user.id, "connector", ["read", "write"]).access_token


def refresh_issued(db, user: HumanUser) -> str:
    # A refreshed session has no OAuthState: only its refresh token names the client.
    return make_token_from_data(db, None, user.id, "connector", ["read", "write"]).access_token


@pytest.fixture
def mcp_client(app_client):
    client, _ = app_client
    return client


@pytest.mark.parametrize("issue", [code_issued, refresh_issued])
@pytest.mark.parametrize(
    "user_scopes, granted, may_write",
    [
        (["*"], ["read"], False),
        (["*"], ["read", "write"], True),
        (["*"], ["*"], True),
        # The client never gets more than its user.
        (["read"], ["*"], True),
    ],
)
def test_a_client_token_writes_only_if_the_client_was_granted_write(
    db_session, mcp_client, issue, user_scopes, granted, may_write
):
    user = make_user(db_session, user_scopes)
    make_client(db_session, granted)
    token = issue(db_session, user)

    tools = {tool["name"] for tool in result(rpc(mcp_client, token, "tools/list"))["tools"]}
    text, is_error = call(mcp_client, token, "journal_add", {"target_id": 1, "content": "x"})

    assert ("journal_add" in tools) == may_write
    assert (text == "Access denied: journal_add") == (not may_write)


@pytest.mark.parametrize("issue", [code_issued, refresh_issued])
def test_a_client_granted_nothing_does_not_pass_the_gate(db_session, mcp_client, issue):
    user = make_user(db_session, ["*"])
    make_client(db_session, [])
    token = issue(db_session, user)

    assert rpc(mcp_client, token, "tools/list").status_code == 403


@pytest.mark.parametrize("issue", [code_issued, refresh_issued])
def test_a_client_capped_to_read_is_not_admin(db_session, mcp_client, issue):
    user = make_user(db_session, ["*"])
    make_client(db_session, ["read"])
    token = issue(db_session, user)

    tools = {tool["name"] for tool in result(rpc(mcp_client, token, "tools/list"))["tools"]}

    assert "people_upsert" not in tools
    assert "core_search" in tools


@pytest.mark.parametrize(
    "granted, reported",
    [(["read"], "read"), (["*"], "read write"), (["write", "github"], "write")],
)
def test_issued_tokens_report_scopes_capped_by_the_client(db_session, granted, reported):
    user = make_user(db_session, ["*"])
    make_client(db_session, granted)

    token = make_token_from_data(db_session, None, user.id, "connector", ["read", "write"])

    assert token.scope == reported


def rest_request(token: str, method: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": method,
            "path": "/api/probe",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
    )


@pytest.mark.parametrize("issue", [code_issued, refresh_issued])
@pytest.mark.parametrize(
    "granted, method, allowed",
    [
        (["read"], "GET", True),
        (["read"], "POST", False),
        (["read", "write"], "POST", True),
        ([], "GET", False),
    ],
)
def test_rest_access_is_capped_by_the_client(db_session, issue, granted, method, allowed):
    user = make_user(db_session, ["*"])
    make_client(db_session, granted)
    request = rest_request(issue(db_session, user), method)
    current = get_current_user(request, db_session)

    outcome = run_or_status(lambda: require_rest_access(request, current, db_session))

    assert outcome == (200 if allowed else 403)
    assert has_admin_scope(current) is False


def run_or_status(fn) -> int:
    try:
        fn()
    except HTTPException as e:
        return e.status_code
    return 200


@pytest.mark.parametrize(
    "redirect_uri, stored, expected",
    [
        ("http://localhost/callback", [], ["read"]),
        ("http://localhost/callback", [["notes", "read"]], ["notes", "read"]),
        # The web UI registers itself and must keep full access.
        (f"{settings.SERVER_URL}/", [["read"]], ["*"]),
    ],
)
@pytest.mark.asyncio
async def test_a_new_client_is_granted_the_default_scopes(db_session, redirect_uri, stored, expected):
    db_session.add_all([InstanceSetting(key="mcp_client_default_scopes", value=v) for v in stored])
    db_session.commit()
    payload = OAuthClientInformationFull(
        client_id="new-client",
        client_id_issued_at=int(datetime.now().timestamp()),
        redirect_uris=[AnyUrl(redirect_uri)],
        scope="read write",
        token_endpoint_auth_method="none",
    )

    with patch.object(settings, "OAUTH_REDIRECT_URI_ALLOWLIST", ["http://localhost", settings.SERVER_URL]):
        await SimpleOAuthProvider().register_client(payload)

    assert db_session.get_one(OAuthClientInformation, "new-client").granted_scopes == expected


@pytest.mark.parametrize("issue", [code_issued, refresh_issued])
def test_a_capped_client_cannot_leave_work_behind(db_session, mcp_client, issue):
    # Subscriptions, timers and runs act later with the owner's scopes, which can't keep the cap.
    user = make_user(db_session, ["*"])
    make_client(db_session, ["agents:work"])
    token = issue(db_session, user)

    text, is_error = call(mcp_client, token, "agent_work_claim", {})

    assert is_error
    assert "access is limited" in text


@pytest.mark.parametrize("granted", [["*"], ["*", "read"]])
def test_a_client_holding_all_its_user_has_acts_as_the_user(db_session, granted):
    user = make_user(db_session, ["teams"])
    make_client(db_session, granted)

    assert token_api_key(code_issued(db_session, user), db_session) is None


@pytest.mark.parametrize("granted, narrowed", [(["*"], False), (["read", "write"], True)])
def test_only_a_capped_client_gets_a_narrowed_view_of_its_user(db_session, granted, narrowed):
    # Endpoints write to the ORM row they get; a wrapper would drop those writes.
    user = make_user(db_session, ["*"])
    make_client(db_session, granted)

    current = get_current_user(rest_request(code_issued(db_session, user), "GET"), db_session)

    assert (current is not user) == narrowed


@pytest.mark.parametrize("issue", [code_issued, refresh_issued])
def test_an_admins_client_granted_everything_keeps_admin_tools(db_session, mcp_client, issue):
    # The OAuth scopes a connector requests (read write) must not stand in for the account's.
    user = make_user(db_session, ["*"])
    make_client(db_session, ["*"])
    token = issue(db_session, user)

    tools = {tool["name"] for tool in result(rpc(mcp_client, token, "tools/list"))["tools"]}

    assert {"people_upsert", "core_search", "journal_add"} <= tools


@pytest.mark.parametrize("issue", [code_issued, refresh_issued])
def test_a_client_session_stays_capped_once_its_refresh_token_is_gone(db_session, issue):
    # A refresh rotates the token away while the session it was issued with may still be in use.
    user = make_user(db_session, ["*"])
    make_client(db_session, ["read"])
    token = issue(db_session, user)
    db_session.query(OAuthRefreshToken).delete()
    db_session.commit()

    principal = lookup_principal(token, db_session)

    assert principal is not None
    assert system_scopes(principal) == ["read"]


@pytest.mark.parametrize("issue", [code_issued, refresh_issued])
def test_the_middleware_takes_the_client_from_the_session_it_authenticated(db_session, issue):
    user = make_user(db_session, ["*"])
    make_client(db_session, ["read"])
    request = rest_request(issue(db_session, user), "GET")
    db_session.query(OAuthRefreshToken).delete()
    db_session.commit()

    assert authenticate_into_state(request)
    assert request.state.authenticated_client_id == "connector"


def make_run(db, user, scopes: list[str], definition: AgentDefinition | None = None) -> AgentRun:
    run = AgentRun(
        user_id=user.id,
        definition_id=definition and definition.id,
        spec={"system_prompt": "x"},
        input="q",
        max_cost_usd=Decimal("1"),
        trigger_kind="manual",
        scopes=scopes,
        # Ended, so cancelling has nothing to stop.
        status="done",
    )
    db.add(run)
    db.commit()
    return run


# A run started by the user's own login, a queue delivery (which records no scopes),
# and one started by a credential holding only what the client holds.
RUN_SCOPES = {"wide": ["*", "read", "write"], "queued": [], "narrow": ["agents", "read"]}


@pytest.mark.parametrize("issue", [code_issued, refresh_issued])
@pytest.mark.parametrize(
    "granted, shown",
    [(["read", "agents"], {"narrow"}), (["*"], {"wide", "queued", "narrow"})],
)
def test_a_capped_client_sees_what_only_runs_within_its_scopes_read(db_session, mcp_client, issue, granted, shown):
    user = make_user(db_session, ["*"])
    make_client(db_session, granted)
    runs = {make_run(db_session, user, scopes).id: name for name, scopes in RUN_SCOPES.items()}
    token = issue(db_session, user)

    text, _ = call(mcp_client, token, "agent_list_runs", {})

    listed = json.loads(text)["runs"]
    assert {runs[r["id"]] for r in listed if "withheld" not in r} == shown
    assert {runs[r["id"]] for r in listed} == set(RUN_SCOPES)


@pytest.mark.parametrize("issue", [code_issued, refresh_issued])
@pytest.mark.parametrize("tool, extra", [("agent_wait", {}), ("agent_star", {"starred": True})])
@pytest.mark.parametrize("name, readable", [("wide", False), ("queued", False), ("narrow", True)])
def test_a_capped_client_reads_only_runs_within_its_scopes(
    db_session, mcp_client, issue, tool, extra, name, readable
):
    user = make_user(db_session, ["*"])
    make_client(db_session, ["read", "agents"])
    run = make_run(db_session, user, RUN_SCOPES[name])
    token = issue(db_session, user)

    text, _ = call(mcp_client, token, tool, {"run_id": run.id} | extra)

    assert ('"withheld"' not in text) == readable


@pytest.mark.parametrize("issue", [code_issued, refresh_issued])
def test_a_capped_client_does_not_see_what_an_agents_wider_last_run_read(db_session, mcp_client, issue):
    user = make_user(db_session, ["*"])
    make_client(db_session, ["read", "agents"])
    definition = make_definition(db_session, user)
    make_run(db_session, user, RUN_SCOPES["wide"], definition)
    token = issue(db_session, user)

    text, _ = call(mcp_client, token, "agent_list_all", {})

    assert [d["last_run"]["input"] for d in json.loads(text)["definitions"]] == [None]


def make_definition(db, user) -> AgentDefinition:
    definition = AgentDefinition(user_id=user.id, name="standing", description="", spec={"system_prompt": "x"})
    db.add(definition)
    db.commit()
    return definition


def make_server(db, user) -> ExternalMCPServer:
    server = ExternalMCPServer(
        user_id=user.id, name="ext", url="https://mcp.example.com/mcp", transport="http",
        auth_type="none", status=ServerStatus.PENDING_AUTH.value,
    )
    db.add(server)
    db.commit()
    return server


# Subscriptions, crons, timers and other agents' runs use existing definitions and their servers
# later, with scopes that can't carry the client's cap.
@pytest.mark.parametrize("issue", [code_issued, refresh_issued])
@pytest.mark.parametrize(
    "tool, arguments",
    [
        ("agent_upsert", lambda d, s: {"name": "standing", "definition_id": d, "spec": {"system_prompt": "changed"}}),
        ("agent_delete", lambda d, s: {"definition_id": d}),
        ("agent_server_upsert", lambda d, s: {"name": "ext", "url": "https://other.example.com/mcp", "server_id": s}),
        ("agent_server_authorize", lambda d, s: {"server_id": s}),
        ("agent_server_disconnect", lambda d, s: {"server_id": s}),
        ("agent_server_delete", lambda d, s: {"server_id": s}),
    ],
)
def test_a_capped_client_cannot_change_existing_agents_or_servers(db_session, mcp_client, issue, tool, arguments):
    user = make_user(db_session, ["*"])
    make_client(db_session, ["read", "agents", "agents:servers"])
    definition = make_definition(db_session, user)
    server = make_server(db_session, user)
    token = issue(db_session, user)

    text, is_error = call(mcp_client, token, tool, arguments(definition.id, server.id))

    assert is_error
    assert "access is limited" in text


# The server tools dial out, so only the agent tools stand in for what an unlimited client may change.
@pytest.mark.parametrize("issue", [code_issued, refresh_issued])
@pytest.mark.parametrize(
    "granted, tool, arguments",
    [
        (["read", "agents"], "agent_upsert", lambda d: {"name": "new", "spec": {"system_prompt": "x"}}),
        (["*"], "agent_upsert", lambda d: {"name": "standing", "definition_id": d, "spec": {"system_prompt": "y"}}),
        (["*"], "agent_delete", lambda d: {"definition_id": d}),
    ],
)
def test_new_agents_and_unlimited_clients_are_not_refused(db_session, mcp_client, issue, granted, tool, arguments):
    user = make_user(db_session, ["*"])
    make_client(db_session, granted)
    definition = make_definition(db_session, user)
    token = issue(db_session, user)

    text, _ = call(mcp_client, token, tool, arguments(definition.id))

    assert "access is limited" not in text


def queue_subscription(db, user) -> Subscription:
    subscription = Subscription(
        user_id=user.id,
        name="q",
        kind="ingest",
        handler={"queue": "q"},
        config={"filter": {"tags_any": ["ai"]}},
    )
    db.add(subscription)
    db.commit()
    return subscription


def blog_post(db, creator: HumanUser | None) -> BlogPost:
    item = BlogPost(
        sha256=unique_sha256("p"), modality="blog", content="x", tags=["ai"], creator_id=creator and creator.id
    )
    db.add(item)
    db.commit()
    return item


@pytest.mark.parametrize("issue", [code_issued, refresh_issued])
@pytest.mark.parametrize(
    "tool, arguments, refused",
    [
        ("subscription_list_all", lambda sub, item: {}, False),
        ("subscription_upsert", lambda sub, item: {"subscription_id": sub, "enabled": False}, False),
        ("subscription_test", lambda sub, item: {"subscription_id": sub, "item_id": item}, False),
        ("subscription_delete", lambda sub, item: {"subscription_id": sub}, False),
        # Changing what it does leaves work behind, which still needs a client that isn't limited.
        ("subscription_upsert", lambda sub, item: {"subscription_id": sub, "max_per_hour": 5}, True),
    ],
)
def test_a_capped_client_can_still_see_and_stop_its_subscriptions(
    db_session, mcp_client, issue, tool, arguments, refused
):
    user = make_user(db_session, ["*"])
    make_client(db_session, ["read", "agents", "schedule", "schedule:write"])
    subscription = queue_subscription(db_session, user)
    item = blog_post(db_session, user)
    token = issue(db_session, user)

    text, is_error = call(mcp_client, token, tool, arguments(subscription.id, item.id))

    assert is_error == refused
    assert ("access is limited" in text) == refused


@pytest.mark.parametrize("issue", [code_issued, refresh_issued])
@pytest.mark.parametrize("granted, readable", [(["read", "agents"], False), (["*"], True)])
def test_a_capped_client_dry_runs_only_items_it_can_read(db_session, mcp_client, issue, granted, readable):
    user = make_user(db_session, ["*"])
    make_client(db_session, granted)
    subscription = queue_subscription(db_session, user)
    # Filed in no project: only a superadmin reads it.
    item = blog_post(db_session, None)
    token = issue(db_session, user)

    text, is_error = call(
        mcp_client, token, "subscription_test", {"subscription_id": subscription.id, "item_id": item.id}
    )

    assert (f"unknown item {item.id}" in text) == (not readable)
