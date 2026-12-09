"""Tests for MCP OAuth provider."""

import time

import pytest
from datetime import datetime, timedelta, timezone
from typing import cast
from urllib.parse import parse_qs, urlparse
from unittest.mock import MagicMock, patch

from mcp.server.auth.provider import (
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull
from sqlalchemy.pool import QueuePool
from pydantic import AnyUrl
from starlette.requests import Request

from memory.api import auth
from memory.api.MCP import oauth_provider as op
from memory.api.users import revoke_user_credentials
from memory.common.access_control import credential_scopes
from memory.api.MCP.oauth_provider import (
    SimpleOAuthProvider,
    resolve_session_scopes,
    make_token,
    make_token_from_data,
    now_naive_utc,
)
from memory.common import settings as common_settings
from memory.common.settings import build_redirect_allowlist
from memory.common.db.connection import get_engine, get_session_factory, make_session
from memory.common.db.models.users import (
    APIKey,
    APIKeyType,
    OAuthClientInformation,
    OAuthState,
    OAuthRefreshToken,
    OAuthToken,
    User,
    UserSession,
    hash_token,
)
from tests.conftest import on_event_loop


def create_test_user(db_session, email="test@example.com", name="Test User", scopes=None):
    """Create a test user with a password hash to satisfy the auth constraint."""
    user = User(
        email=email,
        name=name,
        scopes=scopes or ["read"],
        password_hash="test_hash",
    )
    db_session.add(user)
    db_session.commit()
    return user


def create_oauth_client(db_session, client_id="test-client"):
    """Create a test OAuth client."""
    client = OAuthClientInformation(
        client_id=client_id,
        client_secret="test-secret",
        client_id_issued_at=datetime.now().timestamp(),
        redirect_uris=["http://localhost/callback"],
        token_endpoint_auth_method="client_secret_post",
        grant_types=["authorization_code"],
        response_types=["code"],
        scope="read write",
        client_name="Test Client",
    )
    db_session.add(client)
    db_session.commit()
    return client


# --- ending an OAuth access session ---


def issue_token(db_session, user):
    return make_token_from_data(db_session, None, user.id, "test-client", ["read"])


def refresh_row(db_session, token):
    db_session.expire_all()
    return db_session.query(OAuthRefreshToken).filter(
        OAuthRefreshToken.token_hash == hash_token(token.refresh_token)
    ).one()


def test_logout_ends_access_session_and_revokes_its_refresh_token(db_session):
    user = create_test_user(db_session)
    create_oauth_client(db_session)
    token = issue_token(db_session, user)
    headers = [(b"authorization", f"Bearer {token.access_token}".encode())]

    auth.logout(Request({"type": "http", "headers": headers}), db_session)

    assert db_session.get(UserSession, hash_token(token.access_token)) is None
    assert refresh_row(db_session, token).revoked is True


@pytest.mark.parametrize("keep_current", [True, False])
def test_revoke_user_credentials_ends_oauth_sessions(db_session, keep_current):
    user = create_test_user(db_session)
    create_oauth_client(db_session)
    other, current = issue_token(db_session, user), issue_token(db_session, user)

    revoke_user_credentials(
        db_session, user.id, keep_session_token=current.access_token if keep_current else None
    )
    db_session.commit()

    remaining = {s.id for s in db_session.query(UserSession).filter(UserSession.user_id == user.id)}
    assert remaining == ({hash_token(current.access_token)} if keep_current else set())
    assert refresh_row(db_session, other).revoked is True
    assert refresh_row(db_session, current).revoked is True


# --- make_token tests ---


def test_make_token_from_oauth_state_sets_oauth_state_id(db_session):
    """Test that make_token sets oauth_state_id when given an OAuthState."""
    user = create_test_user(db_session)
    create_oauth_client(db_session)

    oauth_state = OAuthState(
        state="test-state",
        client_id="test-client",
        redirect_uri="http://localhost/callback",
        redirect_uri_provided_explicitly=True,
        code_challenge="test-challenge",
        scopes=["read"],
        user_id=user.id,
        expires_at=datetime.now() + timedelta(hours=1),
    )
    db_session.add(oauth_state)
    db_session.commit()

    token = make_token(db_session, oauth_state, ["read"])

    session = db_session.query(UserSession).filter(
        UserSession.id == hash_token(token.access_token)
    ).first()
    assert session is not None
    assert session.oauth_state_id == oauth_state.id
    assert session.user_id == user.id
    assert token.refresh_token is not None
    refresh = db_session.query(OAuthRefreshToken).filter(
        OAuthRefreshToken.token_hash == hash_token(token.refresh_token)
    ).one()
    assert refresh.access_token_session_id == session.id


def test_make_token_from_refresh_token_does_not_set_oauth_state_id(db_session):
    """Test that make_token sets oauth_state_id to None when given a refresh token."""
    user = create_test_user(db_session)
    create_oauth_client(db_session)

    refresh_token = OAuthRefreshToken(
        token="rt_test_token",
        client_id="test-client",
        user_id=user.id,
        scopes=["read"],
        expires_at=datetime.now() + timedelta(days=30),
    )
    db_session.add(refresh_token)
    db_session.commit()

    token = make_token(db_session, refresh_token, ["read"])

    session = db_session.query(UserSession).filter(
        UserSession.id == hash_token(token.access_token)
    ).first()
    assert session is not None
    assert session.oauth_state_id is None
    assert session.user_id == user.id


# --- complete_authorization ---


def pending_state(db_session, expires_in: timedelta, redirect_uri="https://client.example/cb?tenant=a"):
    create_oauth_client(db_session)
    oauth_state = OAuthState(
        state="pending-state",
        client_state="clients-own-state",
        client_id="test-client",
        redirect_uri=redirect_uri,
        redirect_uri_provided_explicitly=True,
        code_challenge="challenge",
        scopes=["read"],
        expires_at=now_naive_utc() + expires_in,
    )
    db_session.add(oauth_state)
    db_session.commit()
    return oauth_state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params, expires_in, error",
    [
        ({}, timedelta(minutes=5), "Missing state parameter"),
        ({"state": "someone-elses-state"}, timedelta(minutes=5), "Invalid state parameter"),
        ({"state": "pending-state"}, timedelta(minutes=-1), "State has expired"),
    ],
)
async def test_complete_authorization_refuses_bad_states_without_issuing_a_code(
    db_session, params, expires_in, error
):
    user = create_test_user(db_session)
    oauth_state = pending_state(db_session, expires_in)

    with pytest.raises(ValueError, match=error):
        await SimpleOAuthProvider().complete_authorization(params, user.id)

    db_session.refresh(oauth_state)
    assert (oauth_state.code, oauth_state.user_id) == (None, None)


@pytest.mark.asyncio
async def test_complete_authorization_marks_an_expired_state_stale(db_session):
    user = create_test_user(db_session)
    oauth_state = pending_state(db_session, timedelta(minutes=-1))

    with pytest.raises(ValueError):
        await SimpleOAuthProvider().complete_authorization({"state": "pending-state"}, user.id)

    db_session.refresh(oauth_state)
    assert oauth_state.stale is True


@pytest.mark.asyncio
async def test_complete_authorization_binds_the_code_to_the_logged_in_user(db_session):
    create_test_user(db_session, email="other@example.com")
    user = create_test_user(db_session)
    oauth_state = pending_state(db_session, timedelta(minutes=5))

    redirect = await SimpleOAuthProvider().complete_authorization(
        {"state": "pending-state"}, user.id
    )

    db_session.refresh(oauth_state)
    parsed = urlparse(redirect)
    assert (oauth_state.user_id, oauth_state.stale) == (user.id, False)
    assert (oauth_state.code or "").startswith("code_")
    assert parsed._replace(query="").geturl() == "https://client.example/cb"
    assert parse_qs(parsed.query) == {
        "tenant": ["a"], "code": [oauth_state.code], "state": ["clients-own-state"]
    }


def full_client(client_id: str, redirect_uri: str) -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id=client_id, redirect_uris=cast(list, [redirect_uri]), scope="read write"
    )


@pytest.mark.asyncio
async def test_a_reused_client_state_completes_only_its_own_authorization(db_session):
    user = create_test_user(db_session)
    create_oauth_client(db_session)
    create_oauth_client(db_session, client_id="other-client")
    provider = SimpleOAuthProvider()
    login_urls = [
        await provider.authorize(
            full_client(client_id, redirect),
            AuthorizationParams(
                state="predictable",
                scopes=["read"],
                code_challenge="challenge",
                redirect_uri=AnyUrl(redirect),
                redirect_uri_provided_explicitly=True,
            ),
        )
        for client_id, redirect in [
            ("other-client", "http://localhost/callback"),
            ("test-client", "http://localhost/callback?mine=1"),
        ]
    ]
    login_states = [parse_qs(urlparse(url).query)["state"][0] for url in login_urls]

    redirect = await provider.complete_authorization({"state": login_states[1]}, user.id)

    assert "predictable" not in login_states
    assert parse_qs(urlparse(redirect).query)["mine"] == ["1"]
    assert parse_qs(urlparse(redirect).query)["state"] == ["predictable"]


# --- verify_token tests ---


@pytest.mark.asyncio
async def test_verify_token_expands_wildcard_scopes(db_session):
    """Test that verify_token includes read/write for users with * scope."""
    user = create_test_user(db_session, scopes=["*"])

    session = UserSession(
        user_id=user.id,
        expires_at=datetime.now() + timedelta(hours=1),
    )
    db_session.add(session)
    db_session.commit()
    session_id = session.token

    provider = SimpleOAuthProvider()
    result = await provider.verify_token(session_id)

    assert result is not None
    assert "*" in result.scopes
    assert "read" in result.scopes
    assert "write" in result.scopes


@pytest.mark.asyncio
async def test_verify_token_combines_user_scopes_with_oauth_scopes(db_session):
    """Test that verify_token combines user's MCP scopes with OAuth scopes."""
    user = create_test_user(db_session, scopes=["organizer", "github", "people"])

    session = UserSession(
        user_id=user.id,
        expires_at=datetime.now() + timedelta(hours=1),
    )
    db_session.add(session)
    db_session.commit()
    session_id = session.token

    provider = SimpleOAuthProvider()
    result = await provider.verify_token(session_id)

    assert result is not None
    assert "organizer" in result.scopes
    assert "github" in result.scopes
    assert "people" in result.scopes
    assert "read" in result.scopes
    assert "write" in result.scopes


@pytest.mark.asyncio
async def test_verify_token_uses_user_scopes_not_oauth_state_scopes(db_session):
    """OAuth-authenticated users get their admin-configured system scopes,
    not the narrower scopes the OAuth client requested at registration.

    Regression guard for the bug introduced by PR #76 and reverted later:
    an admin user (``user.scopes == ["*"]``) authenticating via an MCP client
    that only requested ``["read"]`` would briefly lose access to every
    scope-gated tool because verify_token was sourcing scopes from
    ``OAuthState.scopes`` rather than ``User.scopes``. OAuth scopes gate the
    handshake; system scopes (admin-set on the user) gate tool visibility.
    They are distinct concepts and the user has no say in the latter.
    """
    user = create_test_user(db_session, scopes=["*"])
    create_oauth_client(db_session, client_id="some-mcp-client")

    oauth_state = OAuthState(
        state="state-token",
        client_id="some-mcp-client",
        user_id=user.id,
        # MCP client only asked for read at registration time.
        scopes=["read"],
        redirect_uri="http://localhost/callback",
        redirect_uri_provided_explicitly=True,
        code_challenge="abc",
        expires_at=datetime.now() + timedelta(hours=1),
    )
    db_session.add(oauth_state)
    db_session.commit()

    session = UserSession(
        user_id=user.id,
        oauth_state_id=oauth_state.id,
        expires_at=datetime.now() + timedelta(hours=1),
    )
    db_session.add(session)
    db_session.commit()
    session_id = session.token

    provider = SimpleOAuthProvider()
    result = await provider.verify_token(session_id)

    assert result is not None
    # Admin scope must reach the visibility middleware so admin users see
    # every tool, even when the OAuth client only requested read.
    assert "*" in result.scopes
    # And the OAuth-flow scopes are still present so FastMCP's auth gate
    # accepts the token.
    assert "read" in result.scopes
    assert "write" in result.scopes
    # client_id still comes from the OAuth state (audit trail).
    assert result.client_id == "some-mcp-client"


@pytest.mark.asyncio
async def test_verify_token_returns_none_for_expired_session(db_session):
    """Test that verify_token returns None for expired sessions."""
    user = create_test_user(db_session)

    session = UserSession(
        user_id=user.id,
        # Production compares against naive UTC (now_naive_utc); match that
        # so the test isn't dependent on the local timezone.
        expires_at=datetime.utcnow() - timedelta(hours=1),
    )
    db_session.add(session)
    db_session.commit()
    session_id = session.token

    provider = SimpleOAuthProvider()
    result = await provider.verify_token(session_id)

    assert result is None


@pytest.mark.asyncio
async def test_verify_token_returns_none_for_invalid_token(db_session):  # noqa: ARG001
    """Test that verify_token returns None for non-existent tokens."""
    provider = SimpleOAuthProvider()
    result = await provider.verify_token("non-existent-token")

    assert result is None


@pytest.mark.asyncio
async def test_verify_token_uses_frontend_client_id_without_oauth_state(db_session):
    """Test that sessions without oauth_state use 'frontend' as client_id."""
    user = create_test_user(db_session)

    session = UserSession(
        user_id=user.id,
        oauth_state_id=None,
        expires_at=datetime.now() + timedelta(hours=1),
    )
    db_session.add(session)
    db_session.commit()
    session_id = session.token

    provider = SimpleOAuthProvider()
    result = await provider.verify_token(session_id)

    assert result is not None
    assert result.client_id == "frontend"


@pytest.mark.asyncio
async def test_verify_token_defaults_to_read_for_user_without_scopes(db_session):
    """Test that users without configured scopes get default read/write."""
    user = User(
        email="test@example.com",
        name="Test User",
        scopes=None,
        password_hash="test_hash",
    )
    db_session.add(user)
    db_session.commit()

    session = UserSession(
        user_id=user.id,
        expires_at=datetime.now() + timedelta(hours=1),
    )
    db_session.add(session)
    db_session.commit()
    session_id = session.token

    provider = SimpleOAuthProvider()
    result = await provider.verify_token(session_id)

    assert result is not None
    assert "read" in result.scopes
    assert "write" in result.scopes


# --- API key tests ---


@pytest.mark.asyncio
async def test_verify_token_with_api_key_returns_scopes(db_session):
    """Test that verify_token works with API keys and returns proper scopes."""
    user = create_test_user(db_session, scopes=["organizer", "people"])

    api_key = APIKey.create(
        user_id=user.id,
        key_type=APIKeyType.INTERNAL,
        name="Test Key",
    )
    db_session.add(api_key)
    db_session.commit()
    key_value = api_key.key

    provider = SimpleOAuthProvider()
    result = await provider.verify_token(key_value)

    assert result is not None
    assert "organizer" in result.scopes
    assert "people" in result.scopes
    assert result.client_id == "Test User"


@pytest.mark.asyncio
async def test_verify_token_with_api_key_uses_key_scopes_when_set(db_session):
    """Test that verify_token uses API key scopes when explicitly set."""
    user = create_test_user(db_session, scopes=["*"])

    api_key = APIKey.create(
        user_id=user.id,
        key_type=APIKeyType.INTERNAL,
        name="Limited Key",
        scopes=["read", "write", "organizer"],
    )
    db_session.add(api_key)
    db_session.commit()
    key_value = api_key.key

    provider = SimpleOAuthProvider()
    result = await provider.verify_token(key_value)

    assert result is not None
    assert "read" in result.scopes
    assert "write" in result.scopes
    assert "organizer" in result.scopes
    assert "*" not in result.scopes


@pytest.mark.parametrize(
    "user_scopes, key_scopes, expected",
    [
        # No key: a login session, which always reads and writes.
        (["organizer"], "session", ["organizer", "read", "write"]),
        (["*"], "session", ["*", "read", "write"]),
        # A key without its own scopes follows its user's session scopes.
        (["organizer", "github"], None, ["github", "organizer", "read", "write"]),
        ([], None, ["read", "write"]),
        (None, None, ["read", "write"]),
        (["*"], None, ["*", "read", "write"]),
        # An explicit empty list is read-only, never the user's scopes.
        (["*"], [], ["read"]),
        # A key's own scopes, capped by its user's.
        (["*"], ["read", "organizer"], ["organizer", "read"]),
        (["organizer"], ["read", "github", "organizer"], ["organizer", "read"]),
        (["organizer"], ["*"], ["organizer", "read", "write"]),
        ([], ["write"], ["write"]),
        (["github"], ["*", "github"], ["github", "read", "write"]),
        # Nothing in common grants nothing, not even read.
        (["organizer"], ["github"], []),
    ],
)
def test_credential_scopes(user_scopes, key_scopes, expected):
    user = User(scopes=user_scopes)
    key = None if key_scopes == "session" else APIKey(scopes=key_scopes)
    assert sorted(credential_scopes(user, key)) == expected


@pytest.mark.asyncio
async def test_verify_token_empty_api_key_scopes_does_not_inherit_user_admin(db_session):
    """End-to-end regression: empty-list key on an admin user must not grant ``*``."""
    user = create_test_user(db_session, scopes=["*"])

    api_key = APIKey.create(
        user_id=user.id,
        key_type=APIKeyType.INTERNAL,
        name="Empty-scope key",
        scopes=[],
    )
    db_session.add(api_key)
    db_session.commit()
    key_value = api_key.key

    provider = SimpleOAuthProvider()
    result = await provider.verify_token(key_value)

    assert result is not None
    # The empty-list key must NOT silently re-grant the user's admin scope.
    assert "*" not in result.scopes
    # It collapses to the safe default — read only.
    assert result.scopes == ["read", "mcp"]


@pytest.mark.asyncio
async def test_load_access_token_empty_api_key_scopes_does_not_inherit_user_admin(
    db_session,
):
    """Same regression but via load_access_token (the second call site)."""
    user = create_test_user(db_session, scopes=["*"])

    api_key = APIKey.create(
        user_id=user.id,
        key_type=APIKeyType.INTERNAL,
        name="Empty-scope key 2",
        scopes=[],
    )
    db_session.add(api_key)
    db_session.commit()
    key_value = api_key.key

    provider = SimpleOAuthProvider()
    result = await provider.load_access_token(key_value)

    assert result is not None
    assert "*" not in result.scopes
    assert result.scopes == ["read"]


# --- lookup_principal: anti-drift extraction (audit 2bb3e9c6) ---
#
# verify_token and load_access_token used to maintain two parallel
# implementations of the same lookup logic. PR #76 already proved that
# duplication drifts in security-impacting ways. The extraction collapses
# both methods onto a single shared lookup helper; these tests pin the
# invariants the extraction exists to enforce.


@pytest.mark.asyncio
async def test_verify_and_load_share_lookup_principal(monkeypatch):
    """Both methods must route token lookup through ``lookup_principal``.

    Hermetic anti-drift pin: when ``lookup_principal`` returns None, both
    methods must return None too — neither may have a side path that
    bypasses the shared helper. Patching the helper to always return None
    and asserting both methods comply is the structural test that the
    extraction in audit-2bb3e9c6 is honored.

    The lookup runs off the event loop: every MCP request makes it, and a pool
    checkout there blocks the loop while the pool is exhausted.
    """
    calls: list[tuple[str, bool]] = []

    def fake_lookup(token, session):
        calls.append((token, on_event_loop()))
        return None

    monkeypatch.setattr(op, "lookup_principal", fake_lookup)
    provider = SimpleOAuthProvider()
    assert await provider.verify_token("token-A") is None
    assert await provider.load_access_token("token-B") is None
    assert calls == [("token-A", False), ("token-B", False)]


@pytest.mark.asyncio
async def test_verify_and_load_agree_on_expired_session(db_session):
    """A session whose expires_at is in the past is rejected by both
    methods. Previously each method had its own copy of the
    ``user_session.expires_at < now`` check — this test pins that the
    extraction kept them in lockstep."""
    user = create_test_user(db_session)
    expired = UserSession(
        user_id=user.id,
        # Naive UTC, in the past. ``datetime.now()`` (naive *local*) would be
        # misread as UTC by ``is_expired`` and isn't reliably past on hosts
        # ahead of UTC, so build the instant in UTC explicitly.
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1),
    )
    db_session.add(expired)
    db_session.commit()
    token = str(expired.id)

    provider = SimpleOAuthProvider()
    assert await provider.verify_token(token) is None
    assert await provider.load_access_token(token) is None


@pytest.mark.asyncio
async def test_verify_token_handles_tz_aware_expires_at(db_session):
    """Audit 7affa983 — naive vs aware datetime mismatch could crash both
    methods under non-UTC pool configs. The shared lookup uses
    ``is_expired``, which converts naive→aware safely. A future-aware
    ``expires_at`` must compare correctly (i.e. the session must NOT be
    expired)."""
    user = create_test_user(db_session)
    aware_future = datetime.now(timezone.utc) + timedelta(hours=1)
    user_session = UserSession(
        user_id=user.id,
        expires_at=aware_future,  # tz-aware
    )
    db_session.add(user_session)
    db_session.commit()
    token = str(user_session.token)

    provider = SimpleOAuthProvider()
    # Must not raise TypeError on aware-vs-naive comparison.
    result = await provider.verify_token(token)
    assert result is not None


# --- Symmetric fail-closed for orphan APIKey rows (audit follow-up d8a9a590) ---
#
# The session-path branch of ``lookup_principal`` already returns None when
# ``user_session.user is None``. Today's FK constraints make api_key.user
# orphans unreachable, but a future cascade race or a detached-row bug
# shouldn't have license to escalate from "no user" into a 500. The two
# tests below pin the symmetric fail-closed: an APIKey whose ``.user`` is
# None must produce ``lookup_principal -> None`` AND must NOT have its
# ``handle_api_key_use`` side effect run (which would bump last_used_at for a
# key the caller can't actually use).


def _orphan_api_key_stub():
    """Stand in for an APIKey whose row is FK-detached from its user.

    Real schema FK constraints rule out producing this with a row write,
    so we shape the surface lookup_principal touches: ``is_valid()`` ->
    True, ``user`` -> None, no other attributes accessed.
    """
    record = MagicMock(spec=APIKey)
    record.is_valid.return_value = True
    record.user = None
    return record


def test_lookup_principal_returns_none_for_orphan_api_key(monkeypatch):
    """An APIKey with no attached User must NOT mint a TokenLookup.

    Symmetric with the existing ``user_session.user is None`` guard above
    it — the principal model relies on ``TokenLookup.user`` being a real
    User (callers do ``principal.user.id`` / ``principal.user.scopes``).
    A future cascade-delete race must fail closed at the lookup, not 500
    in the caller.
    """
    monkeypatch.setattr(
        auth, "lookup_api_key", lambda token, session: _orphan_api_key_stub()
    )
    fake_session = MagicMock()
    fake_session.get.return_value = None  # no UserSession match → API key path

    assert auth.lookup_principal("orphan-token", fake_session) is None


def test_orphan_api_key_does_not_run_handle_api_key_use(monkeypatch):
    """Discriminator: the ``user is None`` guard MUST come BEFORE
    ``handle_api_key_use`` so a detached row doesn't get its
    ``last_used_at`` bumped on behalf
    of a caller who can't actually be authenticated. If a future
    refactor reorders the guards, this test pins the regression.
    """
    orphan = _orphan_api_key_stub()
    monkeypatch.setattr(auth, "lookup_api_key", lambda token, session: orphan)

    handle_calls = []

    def fake_handle(record, session):
        handle_calls.append(record)

    monkeypatch.setattr(auth, "handle_api_key_use", fake_handle)
    fake_session = MagicMock()
    fake_session.get.return_value = None

    assert auth.lookup_principal("orphan-token", fake_session) is None
    assert handle_calls == []


# --- API key tests ---


@pytest.mark.asyncio
async def test_verify_token_api_key_is_reusable_and_records_use(db_session):
    user = create_test_user(db_session)

    api_key = APIKey.create(user_id=user.id, name="Key", scopes=["read", "write"])
    db_session.add(api_key)
    db_session.commit()
    key_value = api_key.key
    key_id = api_key.id

    provider = SimpleOAuthProvider()
    assert await provider.verify_token(key_value) is not None
    assert await provider.verify_token(key_value) is not None

    db_session.expire_all()
    stored = db_session.get(APIKey, key_id)
    assert stored is not None
    assert stored.revoked is False
    assert stored.last_used_at is not None


# --- resolve_session_scopes tests ---


def testresolve_session_scopes_uses_oauth_state_when_present(db_session):
    """When the session has an OAuthState, return its client_id and scopes."""
    user = create_test_user(db_session, scopes=["organizer", "github"])

    oauth_state = OAuthState(
        client_id="my-mcp-client",
        user_id=user.id,
        scopes=["read"],
        redirect_uri="http://localhost/callback",
        code_challenge="abc",
        code_challenge_method="S256",
        state="state-token",
    )
    db_session.add(oauth_state)
    db_session.commit()

    session = UserSession(
        user_id=user.id,
        oauth_state_id=oauth_state.id,
        expires_at=datetime.now() + timedelta(hours=1),
    )
    db_session.add(session)
    db_session.commit()

    client_id, scopes = resolve_session_scopes(session)

    assert client_id == "my-mcp-client"
    assert scopes == ["read"]
    # OAuth-issued tokens must NOT silently get the user's full scopes.
    assert "organizer" not in scopes
    assert "github" not in scopes


def testresolve_session_scopes_falls_back_to_user_scopes_for_frontend(db_session):
    """Sessions without OAuthState fall back to client_id='frontend' + user scopes."""
    user = create_test_user(db_session, scopes=["organizer", "github"])

    session = UserSession(
        user_id=user.id,
        oauth_state_id=None,
        expires_at=datetime.now() + timedelta(hours=1),
    )
    db_session.add(session)
    db_session.commit()

    client_id, scopes = resolve_session_scopes(session)

    assert client_id == "frontend"
    assert sorted(scopes) == ["github", "organizer"]


@pytest.mark.asyncio
async def test_load_access_token_does_not_grant_user_scopes_to_oauth_session(db_session):
    """Regression: load_access_token must NOT widen OAuth-issued tokens to user scopes.

    A future change that creates UserSession rows with oauth_state_id=None and
    expects them to be downscoped would break here — the right answer is an
    explicit per-session scope column, not implicit user-scope grant.
    """
    user = create_test_user(db_session, scopes=["organizer", "people"])
    create_oauth_client(db_session, client_id="downscoped-client")
    oauth_state = OAuthState(
        client_id="downscoped-client",
        user_id=user.id,
        scopes=["read"],
        redirect_uri="http://localhost/callback",
        redirect_uri_provided_explicitly=False,
        code_challenge="abc",
        state="state-token-2",
        expires_at=datetime.utcnow() + timedelta(hours=1),
    )
    db_session.add(oauth_state)
    db_session.commit()

    session = UserSession(
        user_id=user.id,
        oauth_state_id=oauth_state.id,
        expires_at=datetime.now() + timedelta(hours=1),
    )
    db_session.add(session)
    db_session.commit()
    session_id = session.token

    provider = SimpleOAuthProvider()
    result = await provider.load_access_token(session_id)

    assert result is not None
    assert result.client_id == "downscoped-client"
    assert result.scopes == ["read"]
    assert "organizer" not in result.scopes
    assert "people" not in result.scopes


# --- Connection pool / leak regression tests (issue #72) ---


@pytest.mark.asyncio
async def test_verify_token_does_not_leak_connections_under_load(db_session):
    """Repeated verify_token() must not leak connections from the pool.

    Regression for issue #72: chris-api saw 15 connections stuck
    `idle in transaction` with `SELECT users` as the last query, traced to
    handle_api_key_use committing inside `make_session` while user attrs
    were read after the commit. With expire_on_commit=True (the old
    default), that read auto-began a new transaction that could leak.
    """
    user = create_test_user(db_session, scopes=["read", "write"])

    api_key = APIKey.create(
        user_id=user.id,
        key_type=APIKeyType.INTERNAL,
        name="Load Key",
    )
    db_session.add(api_key)
    db_session.commit()
    key_value = api_key.key

    provider = SimpleOAuthProvider()
    engine = get_engine()
    pool = cast(QueuePool, engine.pool)
    baseline_checked_out = pool.checkedout()

    # Hammer the auth path harder than the pool size (5 + 10 overflow = 15).
    # If any iteration leaks a connection, we'd be stuck at >15 checkouts.
    for _ in range(50):
        result = await provider.verify_token(key_value)
        assert result is not None

    assert pool.checkedout() == baseline_checked_out, (
        f"verify_token leaked connections: "
        f"checked out went from {baseline_checked_out} to {pool.checkedout()}"
    )


@pytest.mark.asyncio
async def test_verify_token_session_path_does_not_leak(db_session):
    """Session-token path must not leak connections either.

    Same regression as above, but for the OAuth session token flow rather
    than the API key flow.
    """
    user = create_test_user(db_session, scopes=["read"])
    session = UserSession(
        user_id=user.id,
        expires_at=datetime.now() + timedelta(hours=1),
    )
    db_session.add(session)
    db_session.commit()
    session_id = session.token

    provider = SimpleOAuthProvider()
    engine = get_engine()
    pool = cast(QueuePool, engine.pool)
    baseline_checked_out = pool.checkedout()

    for _ in range(50):
        result = await provider.verify_token(session_id)
        assert result is not None

    assert pool.checkedout() == baseline_checked_out


def test_session_factory_uses_expire_on_commit_false():
    """Sessions must NOT expire attributes on commit().

    With expire_on_commit=True (SQLAlchemy default) any attribute read
    after a mid-block commit triggers a fresh SELECT that auto-begins a
    new transaction, which can leak as `idle in transaction` if the
    surrounding code returns/raises before the session's own
    commit/close. See issue #72.
    """
    factory = get_session_factory()
    # sessionmaker stashes constructor kwargs on .kw
    assert factory.kw.get("expire_on_commit") is False


# ====== register_client squatting protection (no DB) ======


@pytest.mark.asyncio
async def test_register_client_rejects_duplicate_client_id():
    """RFC 7591 / RFC 7592: an unauthenticated DCR call must not be able to
    overwrite an existing client's secret, scope, or redirect_uris by
    submitting a colliding client_id. Reject with ValueError instead.
    """
    provider = SimpleOAuthProvider()

    payload = OAuthClientInformationFull(
        client_id="public-client-id",
        client_secret="attacker_secret",
        redirect_uris=cast(list, ["http://localhost/cb"]),
        scope="read write admin",
    )

    fake_existing = MagicMock()  # any non-None marks "already exists"
    fake_session = MagicMock()
    fake_session.__enter__.return_value = fake_session
    fake_session.__exit__.return_value = False
    fake_session.get.return_value = fake_existing

    with patch("memory.api.MCP.oauth_provider.make_session", return_value=fake_session):
        with pytest.raises(ValueError, match="already registered"):
            await provider.register_client(payload)

    # And critically: no commit happened — the existing row is untouched.
    fake_session.commit.assert_not_called()
    fake_session.add.assert_not_called()


@pytest.mark.asyncio
async def test_register_client_inserts_when_client_id_is_new():
    """Happy path: a fresh client_id passes through to a normal insert."""
    provider = SimpleOAuthProvider()

    payload = OAuthClientInformationFull(
        client_id="brand-new-client",
        client_secret="legit_secret",
        redirect_uris=cast(list, ["http://localhost/cb"]),
        scope="read",
    )

    fake_session = MagicMock()
    fake_session.__enter__.return_value = fake_session
    fake_session.__exit__.return_value = False
    fake_session.get.return_value = None  # no existing row

    with patch("memory.api.MCP.oauth_provider.make_session", return_value=fake_session):
        await provider.register_client(payload)

    fake_session.add.assert_called_once()
    fake_session.commit.assert_called_once()


# ====== register_client redirect_uri allowlist (no DB) ======


def _fake_session_no_existing_client():
    """Build a make_session() mock that pretends no row exists for any client_id."""
    fake_session = MagicMock()
    fake_session.__enter__.return_value = fake_session
    fake_session.__exit__.return_value = False
    fake_session.get.return_value = None
    return fake_session


@pytest.mark.parametrize(
    "redirect_uri",
    [
        # RFC 8252 §7.3 native-app loopback: OS-assigned ephemeral port.
        # Claude Code, Claude Desktop, mcp-inspector all do this — the
        # port changes every connection, so it can't be in any static
        # allowlist.
        "http://localhost:57573/callback",
        "http://127.0.0.1:49152/callback",
        "http://[::1]:65000/callback",
        # Bare host (no port) must also still work.
        "http://localhost/callback",
        "http://127.0.0.1/cb",
    ],
)
@pytest.mark.asyncio
async def test_register_client_accepts_loopback_with_any_port(redirect_uri):
    """Loopback hosts get port-agnostic matching against the allowlist.

    The default allowlist is ``http://localhost,http://127.0.0.1`` (no ports).
    Native-app OAuth clients per RFC 8252 §7.3 must spawn an ephemeral
    listener and use it as the redirect URI; the port is unknowable at
    allowlist-config time. Treat loopback as port-agnostic to support them.
    """
    provider = SimpleOAuthProvider()
    payload = OAuthClientInformationFull(
        client_id="loopback-client",
        client_secret="s",
        redirect_uris=cast(list, [redirect_uri]),
        scope="read",
    )

    with patch.object(
        common_settings,
        "OAUTH_REDIRECT_URI_ALLOWLIST",
        ["http://localhost", "http://127.0.0.1", "http://[::1]"],
    ), patch(
        "memory.api.MCP.oauth_provider.make_session",
        return_value=_fake_session_no_existing_client(),
    ):
        # Must NOT raise — loopback ephemeral ports are part of the
        # native-app OAuth contract.
        await provider.register_client(payload)


@pytest.mark.parametrize(
    "redirect_uri",
    [
        # The original attack the strict-tuple allowlist was designed to
        # defeat: a hostname that *looks* like localhost but isn't.
        "http://localhost.evil.com/cb",
        "http://127.0.0.1.evil.com/cb",
        # Non-loopback must still require exact port: an attacker who
        # registered app.example.com:443 must not be able to redirect to
        # an attacker-controlled port on the same host.
        "http://app.example.com:8080/cb",
        # Non-loopback HTTP scheme on an unrelated host.
        "https://evil.com/cb",
    ],
)
@pytest.mark.asyncio
async def test_register_client_rejects_non_loopback_or_lookalikes(redirect_uri):
    """The loopback exception must NOT loosen non-loopback enforcement.

    Allowlist contains: ``http://localhost``, ``http://127.0.0.1``,
    ``http://app.example.com:443``. Any URI whose origin doesn't exactly
    match (post-loopback-relaxation) must still be rejected.
    """
    provider = SimpleOAuthProvider()
    payload = OAuthClientInformationFull(
        client_id="bad-client",
        client_secret="s",
        redirect_uris=cast(list, [redirect_uri]),
        scope="read",
    )

    with patch.object(
        common_settings,
        "OAUTH_REDIRECT_URI_ALLOWLIST",
        ["http://localhost", "http://127.0.0.1", "http://app.example.com:443"],
    ), patch(
        "memory.api.MCP.oauth_provider.make_session",
        return_value=_fake_session_no_existing_client(),
    ):
        with pytest.raises(RegistrationError) as exc_info:
            await provider.register_client(payload)

    # RFC 7591 §3.2.2: invalid_redirect_uri is the right error code, and
    # the SDK's RegistrationError gets translated to a 400 with the
    # standard OAuth error-response body. Raising plain ValueError became
    # an unhandled 500.
    assert exc_info.value.error == "invalid_redirect_uri"


@pytest.mark.asyncio
async def test_register_client_web_origin_config_still_allows_loopback():
    """A non-loopback operator config must not lock out native-app clients.

    Regression: ``OAUTH_REDIRECT_URI_ALLOWLIST`` used to *replace* the
    loopback defaults, so setting a single web origin (the natural way to let
    the web app register) silently dropped localhost and rejected every
    RFC 8252 native-app client on its ephemeral port. The allowlist is now
    additive — build it from the operator value and a loopback redirect must
    still register.
    """
    provider = SimpleOAuthProvider()
    payload = OAuthClientInformationFull(
        client_id="native-app-client",
        client_secret="s",
        redirect_uris=cast(list, ["http://localhost:54321/callback"]),
        scope="read",
    )

    with patch.object(
        common_settings,
        "OAUTH_REDIRECT_URI_ALLOWLIST",
        build_redirect_allowlist("https://app.example.com"),
    ), patch(
        "memory.api.MCP.oauth_provider.make_session",
        return_value=_fake_session_no_existing_client(),
    ):
        # Must NOT raise — loopback survives the operator's web-origin config.
        await provider.register_client(payload)


# ====== Authorization-code expiry — hermetic (no DB) ======


@pytest.mark.asyncio
async def test_load_authorization_code_expired_returns_none_hermetic():
    """Expiry-on-load enforcement, exercised without a real Postgres."""
    provider = SimpleOAuthProvider()
    client = OAuthClientInformationFull(
        client_id="c",
        client_secret="s",
        redirect_uris=cast(list, ["http://localhost/cb"]),
    )

    expired_row = MagicMock()
    expired_row.client_id = "c"
    expired_row.expires_at = now_naive_utc() - timedelta(minutes=5)
    expired_row.serialize.return_value = {}

    fake_session = MagicMock()
    fake_session.__enter__.return_value = fake_session
    fake_session.__exit__.return_value = False
    fake_session.query.return_value.filter.return_value.first.return_value = expired_row

    with patch("memory.api.MCP.oauth_provider.make_session", return_value=fake_session):
        assert await provider.load_authorization_code(client, "code_xyz") is None


@pytest.mark.asyncio
async def test_exchange_authorization_code_rejects_expired_hermetic():
    """Expiry-on-exchange enforcement, exercised without a real Postgres."""
    provider = SimpleOAuthProvider()
    client = OAuthClientInformationFull(
        client_id="c",
        client_secret="s",
        redirect_uris=cast(list, ["http://localhost/cb"]),
    )
    expired_code = AuthorizationCode(
        code="code_xyz",
        client_id="c",
        redirect_uri=AnyUrl("http://localhost/cb"),
        redirect_uri_provided_explicitly=True,
        scopes=["read"],
        code_challenge="ch_test",
        expires_at=(now_naive_utc() - timedelta(minutes=5)).timestamp(),
    )

    expired_row = MagicMock()
    expired_row.id = 1
    expired_row.client_id = "c"
    expired_row.user_id = 42
    expired_row.user = MagicMock()
    expired_row.expires_at = now_naive_utc() - timedelta(minutes=5)

    fake_session = MagicMock()
    fake_session.__enter__.return_value = fake_session
    fake_session.__exit__.return_value = False
    fake_session.query.return_value.filter.return_value.first.return_value = expired_row

    with patch("memory.api.MCP.oauth_provider.make_session", return_value=fake_session):
        with pytest.raises(TokenError) as exc_info:
            await provider.exchange_authorization_code(client, expired_code)
    assert exc_info.value.error == "invalid_grant"


@pytest.mark.asyncio
async def test_exchange_authorization_code_race_loser_rejected_hermetic():
    """Atomic UPDATE … RETURNING — race-loser sees no row and is rejected."""
    provider = SimpleOAuthProvider()
    client = OAuthClientInformationFull(
        client_id="c",
        client_secret="s",
        redirect_uris=cast(list, ["http://localhost/cb"]),
    )
    valid_code = AuthorizationCode(
        code="code_race",
        client_id="c",
        redirect_uri=AnyUrl("http://localhost/cb"),
        redirect_uri_provided_explicitly=True,
        scopes=["read"],
        code_challenge="ch_test",
        expires_at=(now_naive_utc() + timedelta(minutes=5)).timestamp(),
    )

    valid_row = MagicMock()
    valid_row.id = 1
    valid_row.client_id = "c"
    valid_row.user_id = 42
    valid_row.user = MagicMock()
    valid_row.expires_at = now_naive_utc() + timedelta(minutes=5)

    fake_session = MagicMock()
    fake_session.__enter__.return_value = fake_session
    fake_session.__exit__.return_value = False
    fake_session.query.return_value.filter.return_value.first.return_value = valid_row

    # The atomic UPDATE … RETURNING returns no rows because another
    # concurrent exchange already cleared the code.
    update_result = MagicMock()
    update_result.scalar_one_or_none.return_value = None
    fake_session.execute.return_value = update_result

    with patch("memory.api.MCP.oauth_provider.make_session", return_value=fake_session):
        with pytest.raises(TokenError) as exc_info:
            await provider.exchange_authorization_code(client, valid_code)
    assert exc_info.value.error == "invalid_grant"


# ====== Authorization-code expiry + single-use enforcement ======


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "presented_code, presenting_client_id, expires_in",
    [
        # Unknown code, e.g. the client re-registered between /authorize and /token
        ("code_unknown", "test-client", timedelta(minutes=5)),
        # RFC 6749 §4.1.3: code issued to a different client
        ("code_xyz", "other-client", timedelta(minutes=5)),
        # RFC 6749 §4.1.2: expired code
        ("code_xyz", "test-client", -timedelta(minutes=5)),
    ],
)
async def test_load_authorization_code_returns_none_for_unusable_code(
    db_session, presented_code, presenting_client_id, expires_in
):
    """The SDK's TokenHandler turns None into a 400 invalid_grant; raising is a 500."""
    user = create_test_user(db_session)
    create_oauth_client(db_session)
    db_session.add(
        OAuthState(
            state="load-state",
            client_id="test-client",
            redirect_uri="http://localhost/callback",
            redirect_uri_provided_explicitly=True,
            code_challenge="",
            scopes=["read"],
            expires_at=now_naive_utc() + expires_in,
            code="code_xyz",
            user_id=user.id,
        )
    )
    db_session.commit()

    client = OAuthClientInformationFull(
        client_id=presenting_client_id,
        client_secret="test-secret",
        redirect_uris=cast(list, ["http://localhost/callback"]),
    )

    assert await SimpleOAuthProvider().load_authorization_code(client, presented_code) is None


@pytest.mark.asyncio
async def test_exchange_authorization_code_rejects_expired_code(db_session):
    """Exchange path also enforces RFC 6749 §4.1.2."""
    user = create_test_user(db_session)
    create_oauth_client(db_session)

    expired = OAuthState(
        state="expired-state-2",
        client_id="test-client",
        redirect_uri="http://localhost/callback",
        redirect_uri_provided_explicitly=True,
        code_challenge="",
        scopes=["read"],
        expires_at=now_naive_utc() - timedelta(minutes=5),
        code="code_expired_abc",
        user_id=user.id,
    )
    db_session.add(expired)
    db_session.commit()

    provider = SimpleOAuthProvider()
    client = OAuthClientInformationFull(
        client_id="test-client",
        client_secret="test-secret",
        redirect_uris=cast(list, ["http://localhost/callback"]),
    )
    auth_code = AuthorizationCode(
        code="code_expired_abc",
        client_id="test-client",
        redirect_uri=AnyUrl("http://localhost/callback"),
        redirect_uri_provided_explicitly=True,
        scopes=["read"],
        code_challenge="ch_test",
        expires_at=(now_naive_utc() - timedelta(minutes=5)).timestamp(),
    )

    with pytest.raises(TokenError) as exc_info:
        await provider.exchange_authorization_code(client, auth_code)
    assert exc_info.value.error == "invalid_grant"


@pytest.mark.asyncio
async def test_exchange_authorization_code_atomic_single_use(db_session):
    """Two concurrent exchanges of the same code: only one wins (CWE-367)."""
    user = create_test_user(db_session)
    create_oauth_client(db_session)

    state = OAuthState(
        state="single-use",
        client_id="test-client",
        redirect_uri="http://localhost/callback",
        redirect_uri_provided_explicitly=True,
        code_challenge="",
        scopes=["read"],
        expires_at=now_naive_utc() + timedelta(minutes=5),
        code="code_single_use_42",
        user_id=user.id,
    )
    db_session.add(state)
    db_session.commit()

    provider = SimpleOAuthProvider()
    client = OAuthClientInformationFull(
        client_id="test-client",
        client_secret="test-secret",
        redirect_uris=cast(list, ["http://localhost/callback"]),
    )
    auth_code = AuthorizationCode(
        code="code_single_use_42",
        client_id="test-client",
        redirect_uri=AnyUrl("http://localhost/callback"),
        redirect_uri_provided_explicitly=True,
        scopes=["read"],
        code_challenge="ch_test",
        expires_at=(now_naive_utc() + timedelta(minutes=5)).timestamp(),
    )

    # First exchange wins
    await provider.exchange_authorization_code(client, auth_code)

    # Second exchange (same code) must now fail — either as already-used
    # (atomic UPDATE saw NULL) or as invalid (the code field was cleared by
    # the first exchange). Either way: not a successful token.
    with pytest.raises(TokenError) as exc_info:
        await provider.exchange_authorization_code(client, auth_code)
    assert exc_info.value.error == "invalid_grant"


# ====== PKCE enforcement (RFC 7636) ======


@pytest.mark.asyncio
async def test_authorize_rejects_empty_code_challenge():
    """RFC 7636 / OAuth 2.1: authorize() must require non-empty PKCE challenge."""
    provider = SimpleOAuthProvider()
    client = OAuthClientInformationFull(
        client_id="test-client",
        client_secret="test-secret",
        redirect_uris=cast(list, ["http://localhost/callback"]),
    )

    # Empty code_challenge — must be rejected so a public client can't
    # silently strip PKCE binding.
    params_empty = AuthorizationParams(
        state="state-xyz",
        scopes=["read"],
        code_challenge="",
        redirect_uri=AnyUrl("http://localhost/callback"),
        redirect_uri_provided_explicitly=True,
    )
    with pytest.raises(ValueError, match="PKCE"):
        await provider.authorize(client, params_empty)

    # Whitespace-only — same fail-closed behaviour.
    params_ws = AuthorizationParams(
        state="state-xyz",
        scopes=["read"],
        code_challenge="   ",
        redirect_uri=AnyUrl("http://localhost/callback"),
        redirect_uri_provided_explicitly=True,
    )
    with pytest.raises(ValueError, match="PKCE"):
        await provider.authorize(client, params_ws)


@pytest.mark.asyncio
async def test_exchange_authorization_code_rejects_empty_code_challenge(db_session):
    """Defense-in-depth: an AuthorizationCode without a code_challenge must not exchange.

    Belt-and-suspenders: upstream TokenHandler should already verify
    SHA256(code_verifier) == code_challenge before this point, but if the
    challenge is empty no verifier could have produced it (SHA256 base64url
    output is never empty), so any code arriving with empty challenge is
    suspect — fail closed regardless of upstream.
    """
    user = create_test_user(db_session)
    create_oauth_client(db_session)

    state = OAuthState(
        state="empty-challenge-state",
        client_id="test-client",
        redirect_uri="http://localhost/callback",
        redirect_uri_provided_explicitly=True,
        code_challenge="",  # legacy / unsafe row
        scopes=["read"],
        expires_at=now_naive_utc() + timedelta(minutes=5),
        code="code_no_pkce",
        user_id=user.id,
    )
    db_session.add(state)
    db_session.commit()

    provider = SimpleOAuthProvider()
    client = OAuthClientInformationFull(
        client_id="test-client",
        client_secret="test-secret",
        redirect_uris=cast(list, ["http://localhost/callback"]),
    )
    auth_code = AuthorizationCode(
        code="code_no_pkce",
        client_id="test-client",
        redirect_uri=AnyUrl("http://localhost/callback"),
        redirect_uri_provided_explicitly=True,
        scopes=["read"],
        code_challenge="",  # the gap
        expires_at=(now_naive_utc() + timedelta(minutes=5)).timestamp(),
    )

    with pytest.raises(TokenError) as exc_info:
        await provider.exchange_authorization_code(client, auth_code)
    assert exc_info.value.error == "invalid_grant"


@pytest.mark.asyncio
async def test_exchange_authorization_code_clears_code_challenge_on_consume(db_session):
    """Single-use defence: after exchange, code_challenge must be cleared too.

    If a future bug let a stale OAuthState row's code_challenge be used as a
    PKCE oracle for a forged code, we'd be exposed. Clearing it on consume
    eliminates that surface.
    """
    user = create_test_user(db_session)
    create_oauth_client(db_session)

    state = OAuthState(
        state="clear-challenge",
        client_id="test-client",
        redirect_uri="http://localhost/callback",
        redirect_uri_provided_explicitly=True,
        code_challenge="ch_test_value",
        scopes=["read"],
        expires_at=now_naive_utc() + timedelta(minutes=5),
        code="code_clears_challenge",
        user_id=user.id,
    )
    db_session.add(state)
    db_session.commit()
    state_id = state.id

    provider = SimpleOAuthProvider()
    client = OAuthClientInformationFull(
        client_id="test-client",
        client_secret="test-secret",
        redirect_uris=cast(list, ["http://localhost/callback"]),
    )
    auth_code = AuthorizationCode(
        code="code_clears_challenge",
        client_id="test-client",
        redirect_uri=AnyUrl("http://localhost/callback"),
        redirect_uri_provided_explicitly=True,
        scopes=["read"],
        code_challenge="ch_test_value",
        expires_at=(now_naive_utc() + timedelta(minutes=5)).timestamp(),
    )

    await provider.exchange_authorization_code(client, auth_code)

    # Re-load the row and confirm both the code AND the code_challenge are gone.
    db_session.expire_all()
    row = db_session.get(OAuthState, state_id)
    assert row is not None
    assert row.code is None, "code must be cleared on consume"
    assert row.code_challenge is None, (
        "code_challenge must be cleared on consume to avoid replay-into-stale-row"
    )


# ====== Refresh-token rotation (RFC 6819 §5.2.2.3) ======


@pytest.mark.asyncio
async def test_exchange_refresh_token_rotates_and_revokes_old(db_session):
    """Successful rotation: old refresh token + paired session die, new pair issued."""
    user = create_test_user(db_session)
    create_oauth_client(db_session)

    # The "old" access-token session that's paired with the refresh token —
    # rotation must delete it.
    old_session = UserSession(
        user_id=user.id,
        oauth_state_id=None,
        expires_at=now_naive_utc() + timedelta(hours=1),
    )
    db_session.add(old_session)
    db_session.commit()
    old_session_id = str(old_session.id)

    rt = OAuthRefreshToken(
        token="rt_old_token_42",
        client_id="test-client",
        user_id=user.id,
        scopes=["read"],
        expires_at=now_naive_utc() + timedelta(days=30),
        access_token_session_id=old_session_id,
    )
    db_session.add(rt)
    db_session.commit()
    rt_id = rt.id

    provider = SimpleOAuthProvider()
    client = OAuthClientInformationFull(
        client_id="test-client",
        client_secret="test-secret",
        redirect_uris=cast(list, ["http://localhost/callback"]),
    )
    refresh_token = RefreshToken(
        token="rt_old_token_42",
        client_id="test-client",
        scopes=["read"],
        expires_at=int((now_naive_utc() + timedelta(days=30)).timestamp()),
    )

    new_token = await provider.exchange_refresh_token(client, refresh_token, ["read"])

    # New access + refresh tokens are issued
    assert new_token.access_token != old_session_id
    assert new_token.refresh_token is not None
    assert new_token.refresh_token != "rt_old_token_42"

    # Old refresh token is revoked
    db_session.expire_all()
    old_rt = db_session.get(OAuthRefreshToken, rt_id)
    assert old_rt is not None
    assert old_rt.revoked is True

    # Old paired session is deleted
    assert db_session.get(UserSession, old_session_id) is None

    # New session exists
    new_session = db_session.query(UserSession).filter(
        UserSession.id == hash_token(new_token.access_token)
    ).first()
    assert new_session is not None
    assert new_session.user_id == user.id


@pytest.mark.asyncio
async def test_exchange_refresh_token_replay_revokes_family(db_session):
    """Re-using a revoked refresh token revokes ALL refresh tokens for that (user, client)."""
    user = create_test_user(db_session)
    create_oauth_client(db_session)

    # Two sibling refresh tokens for the same user+client. One is already
    # revoked (from a prior legitimate rotation), the other still live.
    # If the attacker presents the revoked one, the live sibling must be
    # revoked too — RFC 6819 family revocation.
    paired_session_revoked = UserSession(
        user_id=user.id,
        oauth_state_id=None,
        expires_at=now_naive_utc() + timedelta(hours=1),
    )
    paired_session_live = UserSession(
        user_id=user.id,
        oauth_state_id=None,
        expires_at=now_naive_utc() + timedelta(hours=1),
    )
    db_session.add(paired_session_revoked)
    db_session.add(paired_session_live)
    db_session.commit()
    revoked_sid = str(paired_session_revoked.id)
    live_sid = str(paired_session_live.id)

    revoked_rt = OAuthRefreshToken(
        token="rt_replay_revoked",
        client_id="test-client",
        user_id=user.id,
        scopes=["read"],
        expires_at=now_naive_utc() + timedelta(days=30),
        revoked=True,
        access_token_session_id=revoked_sid,
    )
    live_rt = OAuthRefreshToken(
        token="rt_replay_live_sibling",
        client_id="test-client",
        user_id=user.id,
        scopes=["read"],
        expires_at=now_naive_utc() + timedelta(days=30),
        revoked=False,
        access_token_session_id=live_sid,
    )
    db_session.add(revoked_rt)
    db_session.add(live_rt)
    db_session.commit()
    live_rt_id = live_rt.id

    provider = SimpleOAuthProvider()
    client = OAuthClientInformationFull(
        client_id="test-client",
        client_secret="test-secret",
        redirect_uris=cast(list, ["http://localhost/callback"]),
    )
    refresh_token = RefreshToken(
        token="rt_replay_revoked",
        client_id="test-client",
        scopes=["read"],
        expires_at=int((now_naive_utc() + timedelta(days=30)).timestamp()),
    )

    with pytest.raises(TokenError) as exc_info:
        await provider.exchange_refresh_token(client, refresh_token, ["read"])
    assert exc_info.value.error == "invalid_grant"

    # Live sibling is now revoked too
    db_session.expire_all()
    live_rt_after = db_session.get(OAuthRefreshToken, live_rt_id)
    assert live_rt_after is not None
    assert live_rt_after.revoked is True, (
        "Sibling refresh token must be revoked on replay (RFC 6819 family revocation)"
    )

    # Live sibling's paired session is also deleted
    assert db_session.get(UserSession, live_sid) is None


@pytest.mark.asyncio
async def test_exchange_refresh_token_rejects_unknown_token(db_session):
    """A genuinely-bad token still returns "Invalid refresh token" without family revocation."""
    user = create_test_user(db_session)
    create_oauth_client(db_session)

    # An unrelated live refresh token that must NOT get caught up in any
    # family revocation when an unknown token is presented.
    bystander = OAuthRefreshToken(
        token="rt_bystander",
        client_id="test-client",
        user_id=user.id,
        scopes=["read"],
        expires_at=now_naive_utc() + timedelta(days=30),
    )
    db_session.add(bystander)
    db_session.commit()
    bystander_id = bystander.id

    provider = SimpleOAuthProvider()
    client = OAuthClientInformationFull(
        client_id="test-client",
        client_secret="test-secret",
        redirect_uris=cast(list, ["http://localhost/callback"]),
    )
    refresh_token = RefreshToken(
        token="rt_definitely_not_in_db",
        client_id="test-client",
        scopes=["read"],
        expires_at=int((now_naive_utc() + timedelta(days=30)).timestamp()),
    )

    with pytest.raises(TokenError) as exc_info:
        await provider.exchange_refresh_token(client, refresh_token, ["read"])
    assert exc_info.value.error == "invalid_grant"

    # Bystander is unaffected — we only revoke families on actual replays.
    db_session.expire_all()
    bystander_after = db_session.get(OAuthRefreshToken, bystander_id)
    assert bystander_after is not None
    assert bystander_after.revoked is False


@pytest.mark.asyncio
async def test_exchange_refresh_token_rejects_scope_escalation(db_session):
    """Requesting scopes that exceed the original grant must fail."""
    user = create_test_user(db_session)
    create_oauth_client(db_session)

    rt = OAuthRefreshToken(
        token="rt_scoped_read_only",
        client_id="test-client",
        user_id=user.id,
        scopes=["read"],  # original grant
        expires_at=now_naive_utc() + timedelta(days=30),
    )
    db_session.add(rt)
    db_session.commit()
    rt_id = rt.id

    provider = SimpleOAuthProvider()
    client = OAuthClientInformationFull(
        client_id="test-client",
        client_secret="test-secret",
        redirect_uris=cast(list, ["http://localhost/callback"]),
    )
    refresh_token = RefreshToken(
        token="rt_scoped_read_only",
        client_id="test-client",
        scopes=["read"],
        expires_at=int((now_naive_utc() + timedelta(days=30)).timestamp()),
    )

    # Asking for write when only read was granted must fail and NOT
    # revoke the token (this is a misbehaving client, not a replay).
    with pytest.raises(TokenError) as exc_info:
        await provider.exchange_refresh_token(client, refresh_token, ["read", "write"])
    assert exc_info.value.error == "invalid_scope"

    db_session.expire_all()
    rt_after = db_session.get(OAuthRefreshToken, rt_id)
    assert rt_after is not None
    assert rt_after.revoked is False, (
        "Scope-escalation attempt must NOT revoke the token — leave it alone"
    )


@pytest.mark.transactional_db
def test_attribute_read_after_commit_does_not_autobegin(db_session):
    """Reading an attribute after commit() must not auto-begin a transaction.

    This is the specific shape of the leak in issue #72. With the old
    expire_on_commit=True default the read below would issue a SELECT
    and leave the session `in transaction`; that transaction would then
    be committed by make_session's exit but only after returning the
    object — which is enough time to leak under load/cancellation.
    """
    user = create_test_user(db_session)
    user_id = user.id

    with make_session() as session:
        loaded = session.get(User, user_id)
        assert loaded is not None
        # Mid-block commit (mirrors handle_api_key_use)
        loaded.name = "Updated Name"
        session.commit()
        # Post-commit attribute read — the hot spot. With expire_on_commit
        # =True this issued a SELECT users; with False it must not.
        _ = loaded.name
        _ = loaded.email
        # Session should be idle (no transaction) after the reads
        assert not session.in_transaction(), (
            "session auto-began a transaction on attribute read after commit "
            "— expire_on_commit is not False"
        )


@pytest.fixture
def host_ahead_of_utc(monkeypatch):
    """A host clock east of UTC, where a naive-UTC time read as local lands in the past."""
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def oauth_state_with_code(db_session, user, lifetime=timedelta(minutes=10)):
    create_oauth_client(db_session)
    state = OAuthState(
        state="tz-state",
        client_id="test-client",
        redirect_uri="http://localhost/callback",
        redirect_uri_provided_explicitly=True,
        code_challenge="challenge",
        scopes=["read"],
        expires_at=now_naive_utc() + lifetime,
        code="code_tz",
        user_id=user.id,
    )
    db_session.add(state)
    db_session.commit()
    return state


def test_codes_and_tokens_expire_at_their_utc_instant_on_any_host(db_session, host_ahead_of_utc):
    user = create_test_user(db_session)
    state = oauth_state_with_code(db_session, user)
    expected = time.time() + 600

    assert [
        state.serialize(code=True)["expires_at"],
        OAuthToken.serialize(state)["expires_at"],
    ] == [pytest.approx(expected, abs=5)] * 2


@pytest.mark.asyncio
async def test_refresh_token_expiry_is_its_utc_instant_on_any_host(db_session, host_ahead_of_utc):
    user = create_test_user(db_session)
    create_oauth_client(db_session)
    row = OAuthRefreshToken(
        client_id="test-client", user_id=user.id, scopes=["read"],
        expires_at=now_naive_utc() + timedelta(days=1),
    )
    db_session.add(row)
    db_session.commit()
    client = OAuthClientInformationFull(
        client_id="test-client", client_secret="test-secret",
        redirect_uris=cast(list, ["http://localhost/callback"]),
    )

    loaded = await SimpleOAuthProvider().load_refresh_token(client, row.token)

    assert loaded is not None
    assert loaded.expires_at == pytest.approx(time.time() + 86400, abs=5)


@pytest.mark.parametrize(
    "redirect_uri",
    ["https://evil.example/cb", "http://user@localhost/callback"],
)
@pytest.mark.asyncio
async def test_exchange_refresh_token_refuses_client_with_a_now_refused_redirect(
    db_session, redirect_uri
):

    user = create_test_user(db_session)
    create_oauth_client(db_session)
    rt = OAuthRefreshToken(
        token="rt_stale_client",
        client_id="test-client",
        user_id=user.id,
        scopes=["read"],
        expires_at=now_naive_utc() + timedelta(days=30),
    )
    db_session.add(rt)
    db_session.commit()
    client = OAuthClientInformationFull(
        client_id="test-client",
        client_secret="test-secret",
        redirect_uris=cast(list, ["http://localhost/callback", redirect_uri]),
    )
    refresh_token = RefreshToken(
        token="rt_stale_client",
        client_id="test-client",
        scopes=["read"],
        expires_at=int((now_naive_utc() + timedelta(days=30)).timestamp()),
    )

    with patch.object(common_settings, "OAUTH_REDIRECT_URI_ALLOWLIST", ["http://localhost"]):
        with pytest.raises(TokenError) as exc_info:
            await SimpleOAuthProvider().exchange_refresh_token(client, refresh_token, ["read"])

    assert exc_info.value.error == "invalid_grant"
    db_session.expire_all()
    assert db_session.get(OAuthRefreshToken, rt.id).revoked is True


@pytest.mark.asyncio
async def test_exchange_authorization_code_refuses_client_with_a_now_refused_redirect(db_session):
    user = create_test_user(db_session)
    create_oauth_client(db_session)
    db_session.add(OAuthState(
        state="stale-client",
        client_id="test-client",
        redirect_uri="http://localhost/callback",
        redirect_uri_provided_explicitly=True,
        code_challenge="ch_test",
        scopes=["read"],
        expires_at=now_naive_utc() + timedelta(minutes=5),
        code="code_stale_client",
        user_id=user.id,
    ))
    db_session.commit()
    client = OAuthClientInformationFull(
        client_id="test-client",
        client_secret="test-secret",
        redirect_uris=cast(list, ["http://localhost/callback", "https://evil.example/cb"]),
    )
    auth_code = AuthorizationCode(
        code="code_stale_client",
        client_id="test-client",
        redirect_uri=AnyUrl("http://localhost/callback"),
        redirect_uri_provided_explicitly=True,
        scopes=["read"],
        code_challenge="ch_test",
        expires_at=(now_naive_utc() + timedelta(minutes=5)).timestamp(),
    )

    with patch.object(common_settings, "OAUTH_REDIRECT_URI_ALLOWLIST", ["http://localhost"]):
        with pytest.raises(TokenError) as exc_info:
            await SimpleOAuthProvider().exchange_authorization_code(client, auth_code)

    assert exc_info.value.error == "invalid_grant"


def code_exchange_token(db_session, user) -> str:
    """An access token as a code exchange issues it: tied to its OAuthState."""
    state = OAuthState(
        state="state-code",
        client_id="test-client",
        redirect_uri="http://localhost/callback",
        redirect_uri_provided_explicitly=True,
        code_challenge="ch_test",
        scopes=["read"],
        expires_at=now_naive_utc() + timedelta(minutes=5),
        user_id=user.id,
    )
    db_session.add(state)
    db_session.commit()
    return make_token_from_data(db_session, state.id, user.id, "test-client", ["read"]).access_token


def refresh_exchange_token(db_session, user) -> str:
    """An access token as a refresh exchange issues it: with no OAuthState."""
    return make_token_from_data(db_session, None, user.id, "test-client", ["read"]).access_token


@pytest.mark.parametrize("issue_token", [code_exchange_token, refresh_exchange_token])
@pytest.mark.parametrize(
    "redirect_uris, refused",
    [
        (["http://localhost/callback"], False),
        (["http://localhost:8000/"], False),
        (["http://localhost/callback", "https://evil.example/cb"], True),
        (["http://user@localhost/callback"], True),
    ],
)
@pytest.mark.asyncio
async def test_access_tokens_of_a_client_with_a_refused_redirect_stop_working(
    db_session, issue_token, redirect_uris, refused
):
    user = create_test_user(db_session)
    create_oauth_client(db_session).redirect_uris = redirect_uris
    db_session.commit()
    token = issue_token(db_session, user)
    request = Request({"type": "http", "headers": [(b"authorization", f"Bearer {token}".encode())]})

    allowlist = build_redirect_allowlist("", "http://localhost:8000")
    with patch.object(common_settings, "OAUTH_REDIRECT_URI_ALLOWLIST", allowlist):
        results = [
            await SimpleOAuthProvider().verify_token(token),
            await SimpleOAuthProvider().load_access_token(token),
            auth.get_user_session(request, db_session),
        ]

    assert [r is None for r in results] == [refused] * 3
