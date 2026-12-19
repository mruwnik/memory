"""Every route's auth gate, read from its dependencies and the middleware whitelist.

The ``client`` fixture is an admin with DISABLE_AUTH on, so behaviour tests
can't see a missing gate; this inventory can. A route not listed in
NOT_INTERACTIVE must require a person at the web UI (get_interactive_user).
"""

import inspect
import re
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from starlette.routing import BaseRoute, Mount

from memory.api import auth
from memory.api.app import app
from memory.api.discord import require_discord_access
from memory.common import settings
from memory.common.db.connection import get_session
from memory.common.db.models import APIKey, HumanUser, UserSession

GATE_NAMES = {
    auth.get_interactive_user: "interactive",
    auth.require_rest_access: "rest",
    require_discord_access: "discord",
}

NOT_INTERACTIVE = {
    "PATCH /discord/channels/{channel_id}": "discord interactive",
    "GET /discord/servers": "discord interactive",
    "PATCH /discord/servers/{server_id}": "discord interactive",
    "GET /api/settings": "interactive scope:*",
    "PATCH /api/settings": "interactive scope:*",
    "POST /api/settings/restart": "interactive scope:*",
    "POST /api/settings/voyage_api_key/check": "interactive scope:*",
    "GET /api/users": "interactive scope:*",
    "POST /api/users": "interactive scope:*",
    "GET /api/users/scopes": "interactive scope:*",
    "DELETE /api/users/{user_id}": "interactive scope:*",
    "POST /api/users/{user_id}/reset-password": "interactive scope:*",
    "DELETE /google-drive/config": "interactive scope:*",
    "POST /google-drive/config": "interactive scope:*",
    "PUT /notes-source/git": "interactive scope:*",
    "PUT /notes-source/git/ssh": "interactive scope:*",
    "POST /notes-source/git/ssh/probe": "interactive scope:*",
    "DELETE /notes-source/git/token": "interactive scope:*",
    "POST /notes-source/sync": "interactive scope:*",
    "GET /.well-known/oauth-authorization-server": "open",
    "OPTIONS /.well-known/oauth-authorization-server": "open",
    "GET /.well-known/oauth-protected-resource": "open",
    "GET /.well-known/oauth-protected-resource/mcp": "open",
    "OPTIONS /.well-known/oauth-protected-resource/mcp": "open",
    "GET /api/polls/respond/{slug}": "open",
    "POST /api/polls/respond/{slug}": "open",
    "GET /api/polls/respond/{slug}/response": "open",
    "GET /api/polls/respond/{slug}/results": "open",
    "PUT /api/polls/respond/{slug}/{response_id}": "open",
    "GET /auth/mcp/callback": "open",
    "GET /auth/password-reset": "open",
    "POST /auth/password-reset/confirm": "open",
    "POST /auth/password-reset/request": "open",
    "GET /authorize": "open",
    "POST /authorize": "open",
    "POST /discord/events/{bot_id}": "open",
    "POST /github/webhook/{account_id}": "open",
    "GET /google-drive/callback": "open",
    "GET /health": "open",
    "POST /ingest/upload": "open",
    "PUT /ingest/upload": "open",
    "DELETE /mcp": "open",
    "GET /mcp": "open",
    "POST /mcp": "open",
    "GET /oauth/login": "open",
    "POST /oauth/login": "open",
    "OPTIONS /register": "open",
    "POST /register": "open",
    "POST /setup/account": "open",
    "GET /setup/status": "open",
    "POST /slack/events/{slack_app_id}": "open",
    "OPTIONS /token": "open",
    "POST /token": "open",
    "POST /transcripts/ingest/{account_id}": "open",
    "GET /api/jobs": "rest",
    "GET /api/jobs/counts": "rest",
    "GET /api/jobs/external/{external_id}": "rest",
    "GET /api/jobs/types": "rest",
    "GET /api/jobs/users/with-jobs": "rest",
    "GET /api/jobs/{job_id}": "rest",
    "POST /api/jobs/{job_id}/reingest": "rest",
    "POST /api/jobs/{job_id}/retry": "rest",
    "GET /api/usage": "rest",
    "GET /api/usage/api-keys": "rest",
    "GET /api/usage/metrics": "rest",
    "GET /api/usage/platform": "rest",
    "GET /api/usage/raw": "rest",
    "GET /api/usage/sessions": "rest",
    "GET /api/usage/tools": "rest",
    "GET /article-feeds": "rest",
    "POST /article-feeds": "rest",
    "DELETE /article-feeds/{feed_id}": "rest",
    "PATCH /article-feeds/{feed_id}": "rest",
    "POST /article-feeds/{feed_id}/sync": "rest",
    "POST /books/upload": "rest",
    "GET /files/{path:path}": "rest",
    "PUT /forums/settings": "rest scope:*",
    "GET /forums/summary": "rest",
    "POST /forums/sync": "rest scope:*",
    "GET /ingestion-overview": "rest",
    "POST /meetings": "rest",
    "GET /photos": "rest",
    "POST /photos/upload": "rest",
    "DELETE /photos/{photo_id}": "rest",
    "POST /reports/upload": "rest",
    "GET /reports/{path:path}": "rest",
    "POST /sessions/ingest/batch": "rest",
    "GET /source-tabs": "rest",
    "POST /telemetry/ingest": "rest",
    "POST /telemetry/v1/logs": "rest",
    "POST /telemetry/v1/metrics": "rest",
    "POST /telemetry/v1/traces": "rest",
    "GET /webhook-events": "rest",
    "GET /webhook-events/{source}/{account_id}": "rest",
    "GET /api/celery/beat-schedule": "scope:*",
    "GET /api/celery/task-activity": "scope:*",
    "GET /api/metrics/mcp": "scope:*",
    "GET /api/metrics/summary": "scope:*",
    "GET /api/metrics/system": "scope:*",
    "GET /api/metrics/tasks": "scope:*",
    "GET /audit": "scope:*",
    "POST /auth/logout": "signed-in",
    "GET /auth/me": "signed-in",
    "GET /docs": "signed-in",
    "GET /docs/oauth2-redirect": "signed-in",
    "GET /notes-source": "signed-in",
    "GET /openapi.json": "signed-in",
    "GET /redoc": "signed-in",
    "GET /transcript-accounts/providers": "signed-in",
}


def gated_routes(
    routes: list[BaseRoute], prefix: str = ""
) -> Iterator[tuple[str, BaseRoute, list]]:
    """(path, route, dependency callables) for every route, through included routers and mounts."""
    for context in iter_route_contexts(routes):
        route, path = context.original_route, prefix + (context.path or "")
        if isinstance(route, Mount):
            yield from gated_routes(route.routes, path)
            continue
        # Dependencies given to include_router live only on the effective route.
        dependant = getattr(context._effective_route, "dependant", None)
        yield path, route, list(dependency_calls(dependant)) if dependant else []


def dependency_calls(dependant) -> Iterator:
    for dependency in dependant.dependencies:
        yield dependency.call
        yield from dependency_calls(dependency)


def gate_name(call) -> str | None:
    if call in GATE_NAMES:
        return GATE_NAMES[call]
    if getattr(call, "__qualname__", "") == "require_scope.<locals>.checker":
        return f"scope:{inspect.getclosurevars(call).nonlocals['scope']}"
    return None


def gate(path: str, calls: list) -> str:
    """The gates a request passes, or "signed-in" when only the middleware
    or get_current_user checks it, or "open" when nothing does."""
    names = sorted({name for call in calls if (name := gate_name(call))})
    if names:
        return " ".join(names)
    return (
        "signed-in"
        if auth.get_current_user in calls or not auth.is_whitelisted_path(path)
        else "open"
    )


def route_gates(routes: list[BaseRoute]) -> dict[str, str]:
    return {
        f"{method} {path}": gate(path, calls)
        for path, route, calls in gated_routes(routes)
        for method in sorted((getattr(route, "methods", None) or {"*"}) - {"HEAD"})
    }


def test_gates_are_read_from_every_level_dependencies_are_declared_at():
    router = APIRouter(prefix="/r", dependencies=[Depends(auth.get_interactive_user)])

    @router.get("/router-level")
    def router_level(): ...

    included = APIRouter()

    @included.post("/scoped", dependencies=[auth.require_scope("admin:users")])
    def scoped(): ...

    @included.get("/nested")
    def nested(user=Depends(require_discord_access)): ...

    @included.get("/plain")
    def plain(user=Depends(auth.get_current_user)): ...

    test_app = FastAPI()
    test_app.include_router(router)
    test_app.include_router(
        included, prefix="/i", dependencies=[Depends(auth.require_rest_access)]
    )
    test_app.mount("/m", FastAPI())

    @test_app.get("/health")
    def health(): ...

    @test_app.get("/bare")
    def bare(): ...

    assert {
        k: v
        for k, v in route_gates(test_app.routes).items()
        if not k.endswith(("/docs", "json", "redirect", "/redoc"))
    } == {
        "GET /r/router-level": "interactive",
        "POST /i/scoped": "rest scope:admin:users",
        "GET /i/nested": "discord interactive rest",
        "GET /i/plain": "rest",
        "GET /health": "open",
        "GET /bare": "signed-in",
    }


def test_every_route_declares_its_gate():
    gates = route_gates(app.routes)

    assert {
        route: g for route, g in gates.items() if g != "interactive"
    } == NOT_INTERACTIVE


INTERACTIVE = sorted(
    route for route, g in route_gates(app.routes).items() if "interactive" in g.split()
)


@pytest.fixture
def real_auth(db_session, monkeypatch):
    """The real app with the middleware and every gate on, reading db_session."""
    monkeypatch.setattr(settings, "DISABLE_AUTH", False)
    monkeypatch.setattr(app, "dependency_overrides", {get_session: lambda: db_session})
    return TestClient(app, raise_server_exceptions=False)


def admin_headers(db, web_ui_session: bool) -> dict[str, str]:
    user = HumanUser(
        name="Gate test", email="gates@example.test", password_hash="fake", scopes=["*"]
    )
    db.add(user)
    db.flush()
    if web_ui_session:
        # A first-run setup login: a web-UI session without an OAuth client.
        session = UserSession(
            user_id=user.id,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            from_setup=True,
        )
        db.add(session)
        db.commit()
        return {"Authorization": f"Bearer {session.token}"}
    key = APIKey.create(user_id=user.id, scopes=["*"])
    db.add(key)
    db.commit()
    return {"Authorization": f"Bearer {key.key}"}


def request(client: TestClient, route: str, headers: dict[str, str]):
    method, path = route.split(" ", 1)
    return client.request(method, re.sub(r"\{[^}]+\}", "1", path), headers=headers)


@pytest.mark.parametrize("route", INTERACTIVE)
def test_an_admin_api_key_cannot_use_interactive_routes(real_auth, db_session, route):
    response = request(
        real_auth, route, admin_headers(db_session, web_ui_session=False)
    )

    assert (response.status_code, response.json()) == (
        403,
        {"detail": "Sign in to the web UI to do this"},
    )


def test_a_web_ui_session_passes_the_interactive_gate(real_auth, db_session):
    response = request(
        real_auth,
        "GET /api/users/scopes",
        admin_headers(db_session, web_ui_session=True),
    )

    assert response.status_code == 200
