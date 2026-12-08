"""Tests for authentication helpers and OAuth callback."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import bcrypt
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from starlette.requests import Request

from memory.api import auth
from memory.api.auth import apply_set_fields, is_whitelisted_path
from memory.common import settings
from memory.common.db.models import APIKey, HumanUser, Person, User, UserSession
from memory.common.db.models.users import hash_password, verify_password
from memory.common.modules import MODULES
from memory.common.scopes import SCOPE_AGENTS
from tests.conftest import tracking_sessions

# --- AuthenticationMiddleware whitelist matching ----------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/health",
        "/health/metrics",
        "/authorize",
        "/authorize/code",
        "/token",
        "/token/refresh",
        # OAuth Dynamic Client Registration (RFC 7591) endpoint exposed by
        # the MCP SDK. Clients haven't been issued credentials at /register
        # time, so they CANNOT authenticate.
        "/register",
        "/mcp",
        "/mcp/tools",
        "/oauth/login",
        "/oauth/callback/google",
        "/.well-known/openid-configuration",
        "/google-drive/callback",
        "/api/polls/respond",
        "/api/polls/respond/abc-123",
        # Generic content upload: authorized by the signed ingest token in
        # the query string, not a session cookie. Must bypass the middleware
        # or the minted upload_url is unusable from a non-browser client.
        "/ingest/upload",
        # Slack push-events webhook authenticates via x-slack-signature
        # (HMAC over body), not session cookies. Without this carve-out
        # the AuthenticationMiddleware 401s every Slack POST before the
        # in-endpoint HMAC check fires.
        "/slack/events/5",
        "/slack/events/123?wizard_nonce=abc",
        # Discord Webhook Events are Ed25519-signed per bot.
        "/discord/events/5",
        # Transcript push ingest authenticates per source by HMAC/bearer
        # secret inside the endpoint.
        "/transcripts/ingest/7",
        # GitHub webhooks are HMAC-signed per account.
        "/github/webhook/3",
        # /register is the RFC 7591 endpoint exposed at root by the MCP
        # SDK. DCR clients have no credentials at registration time by
        # definition, so the middleware bypass is mandatory.
        "/register",
        "/register/finish",
        "/auth/password-reset",
        "/auth/password-reset/request",
        "/auth/password-reset/confirm",
    ],
)
def test_is_whitelisted_path_lets_real_routes_through(path):
    assert is_whitelisted_path(path) is True


@pytest.mark.parametrize(
    "path",
    [
        # Latent prefix-overrun footguns: any one of these added as a real
        # route would bypass auth in the old `startswith` impl.
        "/healthcheck",
        "/health-secret",
        "/healthxxx",
        # /register IS whitelisted (covered above) — but prefix-overrun
        # siblings must still be blocked.
        "/registerme",
        "/registers",
        # Token revocation (RFC 7009) isn't mounted: the provider leaves the
        # SDK's revocation route disabled.
        "/revoke",
        "/revoked",
        "/revokeall",
        "/authorize-anything",
        "/tokens",
        "/tokenrevoke",
        "/mcphidden",
        "/mcp-admin",
        "/ui",
        "/ui/index.html",
        # Real-but-not-whitelisted endpoints
        "/api/users",
        "/auth/me",
        "/auth/password-resets",
        "/teams/1",
        "/calendar-accounts",
        "/github/accounts/3/webhook-secret",
        "/google-drive/config",  # admin-gated; must NOT be whitelisted
        "/api/polls",  # the public list endpoint is /api/polls/respond, /api/polls itself is auth'd
        # Regression: ``/admin/statics/*`` was previously whitelisted for a
        # SQLAdmin app that never shipped, pre-granting unauthenticated
        # access to anything mounted under that prefix. Pin that nothing
        # under /admin/* is whitelisted by default.
        "/admin/statics/css/main.css",
        "/admin/statics/js/app.js",
        "/admin",
        "/admin/users",
        # Defense pin against the natural-but-wrong operator workaround
        # for the events-webhook 401 (broaden ``/slack/events/`` to
        # ``/slack/`` and accidentally expose every authenticated Slack
        # admin route). These sibling routes MUST stay auth'd.
        "/slack/workspaces",
        "/discord/bots",
        "/discord/events",
        "/slack/workspaces/abc",
        "/slack/apps",
        "/slack/apps/123",
        "/slack/channels/456",
        "/slack/eventslog",  # prefix-overrun against /slack/events
        # Prefix-overrun guards against the /ingest/upload carve-out: only
        # the exact upload path is token-authed; siblings stay session-gated.
        "/ingest",
        "/ingest/uploads",  # overrun against /ingest/upload
        "/ingest/upload-config",
        "/ingestxxx",
        "/transcripts/ingest",
        "/transcripts",
        "/transcript-accounts/7/webhook-secret",
        "",
    ],
)
def test_is_whitelisted_path_blocks_prefix_overrun(path):
    assert is_whitelisted_path(path) is False


# --- AuthenticationMiddleware end-to-end ------------------------------------
#
# is_whitelisted_path() is just a helper. The bug we're guarding against is
# the middleware's dispatch() returning 401 before the handler runs, so we
# drive the real app + middleware here and assert the request reaches a
# downstream handler instead of being short-circuited.


@pytest.mark.parametrize(
    "method,path",
    [
        # OAuth Dynamic Client Registration (RFC 7591). Brand-new MCP
        # clients have no credentials yet — middleware MUST let this
        # through or enrollment is impossible.
        ("POST", "/register"),
        # Discovery + flow endpoints, also pre-auth by spec.
        ("GET", "/.well-known/oauth-authorization-server"),
        ("GET", "/.well-known/oauth-protected-resource"),
        ("GET", "/authorize"),
        ("POST", "/token"),
        # The ingest upload endpoint authenticates via its signed ?token=,
        # not a session — the middleware must pass both the documented PUT
        # and the also-accepted POST through to the in-endpoint token check.
        # A bad token reaches the handler and gets a 403 (not a 401 from the
        # middleware); the point of this case is purely "not 401".
        ("PUT", "/ingest/upload?token=v1.bad.sig"),
        ("POST", "/ingest/upload?token=v1.bad.sig"),
    ],
)
def test_oauth_public_endpoints_bypass_auth_middleware(
    client, monkeypatch, method, path
):
    """The middleware must not return 401 for unauthenticated OAuth-public paths.

    We don't care what the OAuth handler returns — only that the middleware
    passed the request along. The handler may itself 401 (RFC 6749 allows it
    for invalid_client), so the middleware's 401 is identified by its body.
    """
    monkeypatch.setattr(settings, "DISABLE_AUTH", False)
    response = client.request(method, path)
    assert response.text != auth.AUTH_REQUIRED_BODY, (
        f"{method} {path} returned 401 from AuthenticationMiddleware; "
        f"OAuth-public endpoints must be in WHITELIST. Body: {response.text!r}"
    )


def test_get_bearer_token_parses_header():
    request = SimpleNamespace(headers={"Authorization": "Bearer token123"})

    assert auth.get_bearer_token(cast(Any, request)) == "token123"


def test_get_bearer_token_handles_missing_header():
    request = SimpleNamespace(headers={})

    assert auth.get_bearer_token(cast(Any, request)) is None


def test_get_token_prefers_header_over_cookie():
    request = SimpleNamespace(
        headers={"Authorization": "Bearer header-token"},
        cookies={"session": "cookie-token"},
    )

    assert auth.get_token(cast(Any, request)) == "header-token"


def test_get_token_falls_back_to_cookie():
    request = SimpleNamespace(
        headers={},
        cookies={settings.SESSION_COOKIE_NAME: "cookie-token"},
    )

    assert auth.get_token(cast(Any, request)) == "cookie-token"


@patch("memory.api.auth.get_user_session")
def test_logout_removes_session(mock_get_user_session):
    db = MagicMock()
    session = MagicMock()
    mock_get_user_session.return_value = session
    request = SimpleNamespace()

    result = auth.logout(cast(Any, request), db)

    assert result == {"message": "Logged out successfully"}
    db.delete.assert_called_once_with(session)
    db.commit.assert_called_once()


@patch("memory.api.auth.get_user_session", return_value=None)
def test_logout_handles_missing_session(_mock_get_user_session):
    db = MagicMock()
    request = SimpleNamespace()

    result = auth.logout(cast(Any, request), db)

    assert result == {"message": "Logged out successfully"}
    db.delete.assert_not_called()
    db.commit.assert_not_called()
    # No session → no refresh-token revocation either.
    db.execute.assert_not_called()


def _mock_oauth_make_session():
    """Build a make_session double that yields a fresh mock session per call.

    The OAuth callback now uses three short DB scopes (locate-and-detach,
    persist-tokens, persist-tools) rather than one big session held across
    the awaits. The factory tracks every session it creates so the test
    can assert per-session commit/expunge behaviour.
    """
    sessions: list[MagicMock] = []

    def _make_session_factory(*_a, **_k):
        sess = MagicMock()
        sessions.append(sess)

        @contextmanager
        def _ctx():
            yield sess

        return _ctx()

    return _make_session_factory, sessions


@patch("memory.api.auth.lookup_api_key")
def test_authenticate_by_api_key_returns_user_and_key_record(mock_lookup):
    """Test authenticate_by_api_key returns both user and key record."""
    db = MagicMock()

    api_key_record = MagicMock()
    api_key_record.key = "key_test123"
    api_key_record.key_type = "internal"
    api_key_record.is_valid.return_value = True

    user = MagicMock()
    api_key_record.user = user

    mock_lookup.return_value = api_key_record

    result_user, result_key = auth.authenticate_by_api_key("key_test123", db)

    assert result_user is user
    assert result_key is api_key_record
    mock_lookup.assert_called_once_with("key_test123", db)


@patch("memory.api.auth.lookup_api_key")
def test_authenticate_by_api_key_respects_allowed_key_types(mock_lookup):
    """Test authenticate_by_api_key rejects keys of wrong type."""
    db = MagicMock()

    api_key_record = MagicMock()
    api_key_record.key = "discord_key123"
    api_key_record.key_type = "discord"
    api_key_record.is_valid.return_value = True

    user = MagicMock()
    api_key_record.user = user

    mock_lookup.return_value = api_key_record

    # Should reject when only "internal" is allowed
    result_user, result_key = auth.authenticate_by_api_key(
        "discord_key123", db, allowed_key_types=["internal"]
    )

    assert result_user is None
    assert result_key is None
    mock_lookup.assert_called_once_with("discord_key123", db)


@patch("memory.api.auth.lookup_api_key")
def test_authenticate_by_api_key_accepts_matching_key_type(mock_lookup):
    """Test authenticate_by_api_key accepts keys of correct type."""
    db = MagicMock()

    api_key_record = MagicMock()
    api_key_record.key = "discord_key123"
    api_key_record.key_type = "discord"
    api_key_record.is_valid.return_value = True

    user = MagicMock()
    api_key_record.user = user

    mock_lookup.return_value = api_key_record

    # Should accept when "discord" is in allowed types
    result_user, result_key = auth.authenticate_by_api_key(
        "discord_key123", db, allowed_key_types=["internal", "discord"]
    )

    assert result_user is user
    assert result_key is api_key_record
    mock_lookup.assert_called_once_with("discord_key123", db)


def test_handle_api_key_use_updates_last_used():
    """Test handle_api_key_use updates last_used_at timestamp."""
    db = MagicMock()
    key_record = MagicMock()
    key_record.last_used_at = None

    auth.handle_api_key_use(key_record, db)

    assert key_record.last_used_at is not None
    db.commit.assert_called_once()
    db.delete.assert_not_called()


@patch("memory.api.auth.lookup_api_key")
def test_get_session_user_uses_api_key_auth_for_api_key_tokens(mock_lookup):
    """Test that get_session_user authenticates API keys via the api_keys table."""
    # Use a token with a valid API key prefix
    request = SimpleNamespace(
        headers={"Authorization": "Bearer internal_test123"},
        cookies={},
    )
    db = MagicMock()

    # Mock API key record
    api_key_record = MagicMock()
    api_key_record.key = "internal_test123"
    api_key_record.is_valid.return_value = True
    api_key_record.key_type = "internal"

    user = MagicMock()
    api_key_record.user = user

    mock_lookup.return_value = api_key_record

    result = auth.get_session_user(cast(Any, request), db)

    assert result is user
    mock_lookup.assert_called_once_with("internal_test123", db)


@patch("memory.api.auth.get_user_session")
def test_get_session_user_falls_back_to_session_for_non_bot_tokens(mock_get_user_session):
    request = SimpleNamespace(
        headers={"Authorization": "Bearer session-uuid"},
        cookies={},
    )
    db = MagicMock()
    session = MagicMock()
    session.user = MagicMock()
    mock_get_user_session.return_value = session

    result = auth.get_session_user(cast(Any, request), db)

    assert result is session.user
    mock_get_user_session.assert_called_once_with(request, db)


def test_get_user_account_returns_account_when_user_owns_it():
    db = MagicMock()
    user = MagicMock()
    user.id = 42
    account = MagicMock()
    account.user_id = 42
    db.get.return_value = account

    result = auth.get_user_account(db, MagicMock, 1, user)

    assert result is account
    db.get.assert_called_once()


def test_get_user_account_raises_404_when_account_not_found():
    db = MagicMock()
    user = MagicMock()
    user.id = 42
    db.get.return_value = None

    with pytest.raises(HTTPException) as exc_info:
        auth.get_user_account(db, MagicMock, 999, user)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Account not found"


def test_get_user_account_raises_404_when_user_does_not_own_account():
    db = MagicMock()
    user = MagicMock()
    user.id = 42
    account = MagicMock()
    account.user_id = 99  # Different user
    db.get.return_value = account

    with pytest.raises(HTTPException) as exc_info:
        auth.get_user_account(db, MagicMock, 1, user)

    # Returns same error to avoid leaking info about account existence
    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Account not found"


def test_get_current_user_uses_request_state_authenticated_user_id():
    """Test that get_current_user uses pre-authenticated user from request.state.

    Endpoints must use this rather than re-authenticating.
    """

    db = MagicMock()
    user = MagicMock(spec=User)
    user.id = 42

    # Simulate middleware having already authenticated
    request = SimpleNamespace(
        headers={},
        cookies={},
        state=SimpleNamespace(authenticated_user_id=42),
    )

    db.get.return_value = user

    result = auth.get_current_user(cast(Any, request), db)

    assert result is user
    db.get.assert_called_once_with(User, 42)


def test_get_current_user_falls_back_to_session_auth_without_request_state():
    """Test that get_current_user falls back to normal auth when request.state is empty.

    When request.state doesn't have authenticated_user_id, the code skips the
    middleware-auth path and goes directly to get_session_user(). This happens
    for whitelisted paths or when middleware didn't run.
    """

    db = MagicMock()
    user = MagicMock(spec=User)

    # No authenticated_user_id in request state - simulates whitelisted path
    # where middleware didn't run and set authenticated_user_id
    request = SimpleNamespace(
        headers={"Authorization": "Bearer session-uuid"},
        cookies={},
        state=SimpleNamespace(),  # Empty state, no authenticated_user_id
    )

    # Mock get_session_user to return our user (this is the fallback path)
    with (
        patch("memory.api.auth.authenticate_request", return_value=(user, None)) as mock_get_session,
        patch("memory.api.auth.request_client", return_value=None),
    ):
        result = auth.get_current_user(cast(Any, request), db)

    assert result is user
    # Verify db.get was never called (no authenticated_user_id to look up)
    db.get.assert_not_called()
    # Verify fallback auth was used
    mock_get_session.assert_called_once_with(request, db)


# ====== is_expired (tz-aware UTC handling) ======


def test_is_expired_naive_assumed_utc_in_past():
    # Strip tzinfo to mimic how Postgres returns naive UTC datetimes.
    past_naive = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(tzinfo=None)
    assert auth.is_expired(past_naive) is True


def test_is_expired_naive_assumed_utc_in_future():
    future_naive = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(tzinfo=None)
    assert auth.is_expired(future_naive) is False


def test_is_expired_aware_utc_in_past():
    past_utc = datetime.now(timezone.utc) - timedelta(hours=1)
    assert auth.is_expired(past_utc) is True


def test_is_expired_aware_utc_in_future():
    future_utc = datetime.now(timezone.utc) + timedelta(hours=1)
    assert auth.is_expired(future_utc) is False


def test_is_expired_aware_non_utc_converts_correctly():
    """A datetime tagged with a non-UTC zone must be converted, not relabeled.

    Repro for the get_user_from_token bug: a token expiring at
    2025-01-01T01:00:00+02:00 represents 2024-12-31T23:00:00 UTC. The old
    `.replace(tzinfo=UTC)` form would treat it as 2025-01-01T01:00:00 UTC,
    granting two extra hours of validity.
    """
    plus_two = timezone(timedelta(hours=2))
    # 1 hour from "now" UTC, expressed in +02:00. astimezone-correct path
    # treats this as ~1h in the future; relabel-incorrect path would treat
    # it as ~3h in the future (still future) — we use a tighter check.
    far_future_in_plus2 = (datetime.now(timezone.utc) + timedelta(hours=1)).astimezone(plus_two)
    assert auth.is_expired(far_future_in_plus2) is False

    # Now a value that's in the past in UTC but would *look* future if you
    # only relabeled. 1 hour ago UTC, expressed in -05:00:
    minus_five = timezone(timedelta(hours=-5))
    one_hour_ago_in_minus5 = (datetime.now(timezone.utc) - timedelta(hours=1)).astimezone(minus_five)
    # If we only relabeled the tzinfo (the bug), we'd take the wall-clock
    # time of the -05:00 representation and compare it to UTC `now` — that
    # comparison is wrong. The fixed code converts and gets True (expired).
    assert auth.is_expired(one_hour_ago_in_minus5) is True


def test_is_expired_none_treated_as_expired():
    """Defense-in-depth: a NULL expires_at is expired (fail-closed)."""
    assert auth.is_expired(None) is True


# ====== create_user TOCTOU on duplicate email ======


def test_create_user_early_check_returns_400_when_user_exists():
    """Existing user → 400 without ever calling commit()."""
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = MagicMock()  # existing

    with pytest.raises(HTTPException) as exc:
        auth.create_user("a@b", "pw", "Name", db)

    assert exc.value.status_code == 400
    db.commit.assert_not_called()


def test_create_user_commit_integrityerror_returns_400():
    """Race: existence check passes, but a parallel commit landed first
    and the unique index rejects ours. Must not surface as 500."""
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = None  # no existing
    db.commit.side_effect = IntegrityError("INSERT", {}, Exception("simulated"))

    with patch.object(auth.HumanUser, "create_with_password", return_value=MagicMock()):
        with pytest.raises(HTTPException) as exc:
            auth.create_user("a@b", "pw", "Name", db)

    assert exc.value.status_code == 400
    db.rollback.assert_called_once()


def test_create_user_happy_path_commits_and_refreshes():
    """No race, no existing user → user is added, committed, and refreshed."""
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = None
    fake_user = MagicMock()
    with patch.object(auth.HumanUser, "create_with_password", return_value=fake_user):
        result = auth.create_user("a@b", "pw", "Name", db)

    assert result is fake_user
    db.add.assert_called_once_with(fake_user)
    db.commit.assert_called_once()
    db.refresh.assert_called_once_with(fake_user)
    db.rollback.assert_not_called()


# --- dummy_password_hash (timing-attack mitigation) -------------------------


def test_dummy_password_hash_is_valid_bcrypt_format():
    """The dummy hash must be a real, well-formed bcrypt hash.

    The previous implementation used a 46-char hard-coded string that bcrypt
    rejected as malformed, returning False in microseconds and defeating the
    whole purpose of the dummy check (timing-based user enumeration).
    A valid bcrypt hash is exactly 60 chars: ``$2b$<rounds>$<22-char salt><31-char hash>``.
    """

    digest = auth.dummy_password_hash()

    assert len(digest) == 60
    # The autouse `_fast_bcrypt` fixture rewrites gensalt to rounds=4 to keep
    # the test suite under a minute, so the cost-factor field varies between
    # environments. Production gensalt(rounds=12) is what
    # ``dummy_password_hash`` actually requests; this assertion just pins the
    # rest of the bcrypt envelope.
    assert digest.startswith("$2b$")
    # bcrypt.checkpw must NOT raise on this hash — that's the whole point.
    # And the hash should not match an arbitrary password (no fluke truthy return).
    assert bcrypt.checkpw(b"a-password-that-isnt-the-original", digest.encode()) is False


def test_dummy_password_hash_is_cached():
    """Subsequent calls return the same value (avoids re-paying ~250ms bcrypt cost)."""
    assert auth.dummy_password_hash() is auth.dummy_password_hash()


def test_dummy_password_hash_actually_verifies():
    """verify_password against the dummy must run a full bcrypt check (returns False, no exception)."""

    # Any password, any number of times — must consistently return False
    # without raising. If the underlying hash were malformed, verify_password
    # would still return False but via a fast exception path.
    assert verify_password("any-password", auth.dummy_password_hash()) is False
    assert verify_password("", auth.dummy_password_hash()) is False


@pytest.mark.parametrize(
    "email, has_password",
    [("missing@example.com", True), ("u@example.com", False), ("u@example.com", True)],
    ids=["no account", "passwordless account", "wrong password"],
)
def test_failed_logins_all_pay_one_bcrypt_check(db_session, monkeypatch, email, has_password):
    """Latency must not tell a missing or passwordless account from a wrong password."""

    password_hash = [None, hash_password("right-password")][has_password]
    db_session.add(HumanUser(name="u", email="u@example.com", password_hash=password_hash))
    db_session.commit()
    checks = []
    real_verify = auth.verify_password
    monkeypatch.setattr(auth, "verify_password", lambda pw, h: checks.append(h) or real_verify(pw, h))

    assert auth.authenticate_user(email, "wrong-password", db_session) is None
    assert len(checks) == 1


# --- require_scope honours the credential, not just the user ----------------


def scope_gated_client(with_middleware: bool) -> TestClient:
    app = FastAPI()

    @app.get("/gated")
    def gated(user: User = auth.require_scope(SCOPE_AGENTS)):
        return {"id": user.id}

    if with_middleware:
        app.add_middleware(auth.AuthenticationMiddleware)
    return TestClient(app)


def test_api_key_lookup_matches_the_key_not_its_stored_hash(db_session, regular_user):
    key = APIKey.create(user_id=regular_user.id)
    db_session.add(key)
    db_session.commit()

    found = auth.lookup_api_key(key.key, db_session)
    assert found is not None and found.id == key.id
    assert auth.lookup_api_key(key.key_hash, db_session) is None


def make_token(db_session, user_scopes, key_scopes, credential) -> str:
    user = HumanUser(
        name="Scoped", email="scoped@example.com",
        password_hash="x", scopes=user_scopes,
    )
    db_session.add(user)
    db_session.flush()
    if credential == "session":
        row = UserSession(user_id=user.id, expires_at=datetime.now() + timedelta(days=1))
        db_session.add(row)
        db_session.commit()
        return row.token
    key = APIKey.create(user_id=user.id, scopes=key_scopes)
    key.revoked = credential.startswith("revoked_")
    db_session.add(key)
    db_session.commit()
    if credential.endswith("key"):
        return key.key
    # A session minted for unattended work acts through the key.
    row = UserSession(
        user_id=user.id, api_key_id=key.id, expires_at=datetime.now() + timedelta(days=1)
    )
    db_session.add(row)
    db_session.commit()
    return row.token


SCOPE_CASES = [
    ([SCOPE_AGENTS], None, "session", 200),
    (["*"], None, "session", 200),
    (["read", "write"], None, "session", 403),
    ([SCOPE_AGENTS], None, "key", 200),
    ([SCOPE_AGENTS], [SCOPE_AGENTS], "key", 200),
    # A narrow key must not borrow its owner's wider grant.
    (["*"], ["read"], "key", 403),
    ([SCOPE_AGENTS], ["read"], "key", 403),
    ([SCOPE_AGENTS], None, "revoked_key", 401),
    # A key must never exceed its owner.
    (["read"], [SCOPE_AGENTS], "key", 403),
    (["read"], ["*"], "key", 403),
    (["*"], ["read"], "key_session", 403),
    (["*"], [SCOPE_AGENTS], "key_session", 200),
    ([SCOPE_AGENTS], None, "revoked_key_session", 401),
]


@pytest.mark.parametrize("with_middleware", [True, False])
@pytest.mark.parametrize("user_scopes, key_scopes, credential, expected", SCOPE_CASES)
def test_require_scope_uses_the_credentials_scopes(
    db_session, monkeypatch, with_middleware, user_scopes, key_scopes, credential, expected
):
    monkeypatch.setattr(settings, "DISABLE_AUTH", False)
    token = make_token(db_session, user_scopes, key_scopes, credential)

    response = scope_gated_client(with_middleware).get(
        "/gated", headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == expected


def add_person(db_session, user_id=None) -> Person:
    person = Person(identifier="me_person", display_name="Test Person", user_id=user_id)
    db_session.add(person)
    db_session.commit()
    return person


def test_me_names_your_own_person(client, user, db_session):
    person = add_person(db_session, user.id)

    assert client.get("/auth/me").json()["person"] == {"id": person.id, "display_name": "Test Person"}


def test_me_without_a_linked_person_names_none(client, user, db_session):
    add_person(db_session)

    assert client.get("/auth/me").json()["person"] is None


def test_me_lists_the_enabled_modules(client):
    response = client.get("/auth/me")

    assert response.status_code == 200
    assert response.json()["modules"] == sorted(MODULES)


@pytest.mark.parametrize(
    "credential,has_key",
    [("session", False), ("key", True), ("key_session", True), ("revoked_key", False)],
)
def test_token_api_key_is_the_key_a_token_acts_through(db_session, credential, has_key):
    token = make_token(db_session, ["*"], ["read"], credential)

    key = auth.token_api_key(token, db_session)

    assert (key is not None) is has_key


@pytest.mark.parametrize(
    "credential,key_scopes,expected",
    [
        ("session", None, ["*"]),
        ("key", ["read", "notes"], ["notes", "read"]),
        ("key", None, ["*", "read", "write"]),
    ],
)
def test_me_shows_the_credentials_scopes(db_session, monkeypatch, credential, key_scopes, expected):
    monkeypatch.setattr(settings, "DISABLE_AUTH", False)
    token = make_token(db_session, ["*"], key_scopes, credential)
    app = FastAPI()
    app.include_router(auth.router)
    app.add_middleware(auth.AuthenticationMiddleware)

    response = TestClient(app).get("/auth/me", headers={"Authorization": f"Bearer {token}"})

    assert sorted(response.json()["scopes"]) == expected


def test_me_queries_off_the_event_loop_one_session_at_a_time(db_session, monkeypatch, set_modules):
    # With the pool exhausted, a checkout on the event loop blocks it, so no finished
    # request can hand its connection back.
    monkeypatch.setattr(settings, "DISABLE_AUTH", False)
    monkeypatch.setattr(settings, "VOYAGE_API_KEY", "")  # admins then read the stored settings
    set_modules([])  # as the api, which booted them
    token = make_token(db_session, ["*"], None, "session")
    app = FastAPI()
    app.include_router(auth.router)
    app.add_middleware(auth.AuthenticationMiddleware)

    with tracking_sessions() as sessions:
        response = TestClient(app).get("/auth/me", headers={"Authorization": f"Bearer {token}"})

    assert response.json()["setup_warnings"] == ["voyage_api_key"]
    assert set(sessions.begins) == {(False, 1)}


def csrf_probe_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(auth.AuthenticationMiddleware)

    @app.api_route("/api/thing", methods=["GET", "POST"])
    def thing():
        return {"ok": True}

    return app


@pytest.mark.parametrize(
    "method, carrier, headers, status",
    [
        ("POST", "cookie", lambda: {"Sec-Fetch-Site": "same-origin"}, 200),
        ("POST", "cookie", lambda: {"Sec-Fetch-Site": "none"}, 200),
        ("POST", "cookie", lambda: {"Origin": settings.SERVER_URL.rstrip("/")}, 200),
        ("POST", "cookie", lambda: {}, 200),
        ("POST", "cookie", lambda: {"Sec-Fetch-Site": "same-site"}, 403),
        ("POST", "cookie", lambda: {"Sec-Fetch-Site": "cross-site"}, 403),
        ("POST", "cookie", lambda: {"Origin": "https://sibling.example.org"}, 403),
        ("POST", "cookie", lambda: {"Origin": "null"}, 403),
        ("GET", "cookie", lambda: {"Sec-Fetch-Site": "same-site"}, 200),
        ("POST", "bearer", lambda: {"Sec-Fetch-Site": "cross-site", "Origin": "https://sibling.example.org"}, 200),
    ],
    ids=[
        "same-origin", "typed-url", "own-origin", "no-browser-headers", "sibling-site", "cross-site",
        "foreign-origin", "opaque-origin", "cookie-get", "bearer-cross-site",
    ],
)
def test_cookie_authenticated_writes_must_come_from_the_ui_origin(
    db_session, monkeypatch, method, carrier, headers, status
):
    # Cookies ride along on requests a sibling site's page makes, so a cookie alone can't vouch for a write.
    monkeypatch.setattr(settings, "DISABLE_AUTH", False)
    token = make_token(db_session, ["*"], None, "session")
    cookies, auth_headers = {
        "cookie": ({settings.SESSION_COOKIE_NAME: token}, {}),
        "bearer": ({}, {"Authorization": f"Bearer {token}"}),
    }[carrier]
    client = TestClient(csrf_probe_app(), cookies=cookies)

    response = client.request(method, "/api/thing", headers=auth_headers | headers())

    assert response.status_code == status


@pytest.mark.parametrize(
    "cookies, refused",
    [([], False), ([f"{settings.SESSION_COOKIE_NAME}=tok"], True), (["access_token=tok"], True)],
)
def test_cross_origin_write_is_about_cookie_credentials(cookies, refused):
    headers = [(b"sec-fetch-site", b"cross-site")] + [(b"cookie", c.encode()) for c in cookies]
    request = Request({"type": "http", "method": "POST", "path": "/api/thing", "headers": headers})

    assert auth.cross_origin_cookie_write(request) is refused


class TagsUpdate(BaseModel):
    name: str | None = None
    tags: list[str] | None = None


@pytest.mark.parametrize(
    "body, expected",
    [
        ({}, {"name": "old", "tags": ["a"]}),
        ({"tags": []}, {"name": "old", "tags": []}),
        # Null on a PATCH means unchanged, never a NULL write.
        ({"name": None, "tags": None}, {"name": "old", "tags": ["a"]}),
        ({"name": "new"}, {"name": "new", "tags": ["a"]}),
    ],
)
def test_apply_set_fields_copies_only_given_values(body, expected):
    target = SimpleNamespace(name="old", tags=["a"])
    apply_set_fields(target, TagsUpdate(**body), ("name", "tags"))
    assert vars(target) == expected
