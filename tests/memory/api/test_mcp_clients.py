"""Listing, narrowing and deleting the OAuth clients that act for users."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from memory.api import auth, mcp_clients
from memory.common import settings
from memory.common.db.models import (
    AuditEvent,
    HumanUser,
    OAuthClientInformation,
    OAuthRefreshToken,
    OAuthState,
    UserSession,
)
from memory.api.MCP.oauth_provider import make_token_from_data
from tests.data.oauth import THIRD_PARTY, authorization, oauth_token, register_client, web_ui_redirect


@pytest.fixture
def api(db_session, monkeypatch):
    monkeypatch.setattr(settings, "DISABLE_AUTH", False)
    app = FastAPI()
    app.add_middleware(auth.AuthenticationMiddleware)
    app.include_router(mcp_clients.router)
    return TestClient(app)


def make_user(db, email: str, scopes: list[str]) -> HumanUser:
    user = HumanUser(name=email.split("@")[0], email=email, password_hash="x", scopes=scopes)
    db.add(user)
    db.commit()
    return user


def headers(db, user: HumanUser) -> dict:
    return {"Authorization": f"Bearer {oauth_token(db, user, web_ui_redirect(), refreshed=False)}"}


def connector(db, user: HumanUser, granted: list[str] | None = None) -> str:
    """A third-party client ``user`` has signed in through, and its access token."""
    client_id = register_client(db, THIRD_PARTY, name="Connector")
    db.get_one(OAuthClientInformation, client_id).granted_scopes = granted or ["*"]
    state = authorization(db, client_id, THIRD_PARTY, user.id)
    make_token_from_data(db, state.id, user.id, client_id, ["read"])
    return client_id


@pytest.fixture
def admin(db_session):
    return make_user(db_session, "admin@example.com", ["*"])


@pytest.fixture
def alice(db_session):
    return make_user(db_session, "alice@example.com", ["notes", "people"])


@pytest.fixture
def bob(db_session):
    return make_user(db_session, "bob@example.com", ["notes"])


def listed(api, db, user) -> dict[str, dict]:
    response = api.get("/api/mcp-clients", headers=headers(db, user))
    assert response.status_code == 200
    return {c["client_id"]: c for c in response.json() if not c["web_ui"]}


def test_users_list_their_own_clients_and_admins_list_all(api, db_session, admin, alice, bob):
    alices = connector(db_session, alice)
    bobs = connector(db_session, bob)

    assert set(listed(api, db_session, alice)) == {alices}
    assert set(listed(api, db_session, admin)) == {alices, bobs}


def test_a_listed_client_shows_its_users_and_grant_but_no_secret(api, db_session, alice):
    client_id = connector(db_session, alice, ["read"])

    client = listed(api, db_session, alice)[client_id]

    assert client["name"] == "Connector"
    assert client["redirect_uris"] == [THIRD_PARTY]
    assert client["granted_scopes"] == ["read"]
    assert [u["email"] for u in client["users"]] == ["alice@example.com"]
    assert client["last_token_at"] is not None
    assert "client_secret" not in client


@pytest.mark.parametrize(
    "scopes, status, granted",
    [
        (["read", "notes"], 200, ["notes", "read"]),
        ([], 200, []),
        # alice doesn't hold github.
        (["read", "github"], 403, ["*"]),
        (["*"], 403, ["*"]),
        (["no-such-scope"], 400, ["*"]),
    ],
)
def test_a_user_grants_their_client_only_scopes_they_hold(
    api, db_session, alice, scopes, status, granted
):
    client_id = connector(db_session, alice)

    response = api.patch(
        f"/api/mcp-clients/{client_id}", json={"scopes": scopes}, headers=headers(db_session, alice)
    )

    assert response.status_code == status
    db_session.expire_all()
    assert db_session.get_one(OAuthClientInformation, client_id).granted_scopes == granted


@pytest.mark.parametrize("method", ["patch", "delete"])
def test_a_user_cannot_change_someone_elses_client(api, db_session, alice, bob, method):
    client_id = connector(db_session, bob)

    response = api.request(
        method.upper(),
        f"/api/mcp-clients/{client_id}",
        json={"scopes": ["read"]},
        headers=headers(db_session, alice),
    )

    assert response.status_code == 404


def test_only_an_admin_sees_who_else_uses_a_shared_client(api, db_session, admin, alice, bob):
    client_id = connector(db_session, alice)
    authorization(db_session, client_id, THIRD_PARTY, bob.id)

    emails = {
        user.email: [u["email"] for u in listed(api, db_session, user)[client_id]["users"]]
        for user in (alice, bob, admin)
    }

    assert emails == {
        "alice@example.com": ["alice@example.com"],
        "bob@example.com": ["bob@example.com"],
        "admin@example.com": ["alice@example.com", "bob@example.com"],
    }


@pytest.mark.parametrize("method", ["patch", "delete"])
def test_only_an_admin_changes_a_client_shared_by_several_users(api, db_session, admin, alice, bob, method):
    client_id = connector(db_session, alice)
    authorization(db_session, client_id, THIRD_PARTY, bob.id)

    statuses = [
        api.request(
            method.upper(),
            f"/api/mcp-clients/{client_id}",
            json={"scopes": ["read"]},
            headers=headers(db_session, user),
        ).status_code
        for user in (alice, admin)
    ]

    assert statuses == [403, 200]


def test_the_web_ui_client_is_never_narrowed(api, db_session, admin):
    web = register_client(db_session, web_ui_redirect())
    authorization(db_session, web, web_ui_redirect(), admin.id)

    response = api.patch(f"/api/mcp-clients/{web}", json={"scopes": ["read"]}, headers=headers(db_session, admin))

    assert response.status_code == 400
    db_session.expire_all()
    assert db_session.get_one(OAuthClientInformation, web).granted_scopes == ["*"]


def web_ui_client_token(db, user: HumanUser) -> tuple[str, str]:
    """A client shaped like the web UI's that ``user`` signed in through, and its access token."""
    client_id = register_client(db, web_ui_redirect())
    state = authorization(db, client_id, web_ui_redirect(), user.id)
    return client_id, make_token_from_data(db, state.id, user.id, client_id, ["read"]).access_token


# Anyone can register a client shaped like the web UI's, so an admin may remove one,
# but not the one they are signed in through.
@pytest.mark.parametrize(
    "caller, through_it, status",
    [("admin", False, 200), ("admin", True, 400), ("alice", False, 403)],
)
def test_only_an_admin_deletes_a_web_ui_client_and_never_their_own(
    api, db_session, admin, alice, caller, through_it, status
):
    user = {"admin": admin, "alice": alice}[caller]
    client_id, own_token = web_ui_client_token(db_session, user)
    token = {True: own_token, False: oauth_token(db_session, user, web_ui_redirect(), refreshed=False)}[through_it]

    response = api.delete(f"/api/mcp-clients/{client_id}", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == status


def test_the_list_marks_the_client_the_caller_is_signed_in_through(api, db_session, admin):
    own, token = web_ui_client_token(db_session, admin)
    other = connector(db_session, admin)

    response = api.get("/api/mcp-clients", headers={"Authorization": f"Bearer {token}"})

    assert {c["client_id"]: c["current"] for c in response.json()} == {own: True, other: False}


def test_deleting_a_client_revokes_its_tokens(api, db_session, alice):
    client_id = connector(db_session, alice)
    refreshed = make_token_from_data(db_session, None, alice.id, client_id, ["read"])
    sessions = db_session.query(UserSession).count()

    response = api.delete(f"/api/mcp-clients/{client_id}", headers=headers(db_session, alice))

    assert response.status_code == 200
    db_session.expire_all()
    assert db_session.get(OAuthClientInformation, client_id) is None
    assert db_session.query(OAuthState).filter(OAuthState.client_id == client_id).count() == 0
    assert db_session.query(OAuthRefreshToken).filter(OAuthRefreshToken.client_id == client_id).count() == 0
    # The client's two sessions went; the caller's web UI session made for the request stayed.
    assert db_session.query(UserSession).count() == sessions - 2 + 1
    assert auth.lookup_principal(refreshed.access_token, db_session) is None


# The audit row commits in its own session, which the shared test connection would roll back.
@pytest.mark.transactional_db
def test_changing_and_deleting_a_client_are_audited(api, db_session, alice):
    client_id = connector(db_session, alice, ["read"])

    api.patch(f"/api/mcp-clients/{client_id}", json={"scopes": ["notes", "read"]}, headers=headers(db_session, alice))
    api.delete(f"/api/mcp-clients/{client_id}", headers=headers(db_session, alice))

    events = db_session.query(AuditEvent).order_by(AuditEvent.id).all()
    assert [(e.action, e.actor_id, e.target, e.attributes) for e in events] == [
        ("mcp_client.update", alice.id, client_id, {"old": ["read"], "new": ["notes", "read"]}),
        ("mcp_client.delete", alice.id, client_id, {"name": "Connector", "granted_scopes": ["notes", "read"]}),
    ]


@pytest.mark.parametrize(
    "make_token",
    [
        lambda db, u: oauth_token(db, u, THIRD_PARTY, refreshed=False),
        lambda db, u: oauth_token(db, u, THIRD_PARTY, refreshed=True),
    ],
)
def test_a_client_cannot_manage_clients(api, db_session, alice, make_token):
    token = make_token(db_session, alice)

    response = api.get("/api/mcp-clients", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 403


@pytest.mark.parametrize(
    "scopes, included, excluded",
    [
        (["notes"], {"read", "write", "notes"}, {"*", "people", "github"}),
        (["*"], {"*", "read", "people", "github"}, set()),
    ],
)
def test_the_scope_editor_offers_only_scopes_the_user_holds(api, db_session, scopes, included, excluded):
    user = make_user(db_session, "carol@example.com", scopes)

    offered = {s["value"] for s in api.get("/api/mcp-clients/scopes", headers=headers(db_session, user)).json()}

    assert included <= offered
    assert not excluded & offered
