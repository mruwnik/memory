import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import cache
from typing import Any, Iterable, Iterator, TypeVar, cast
from urllib.parse import urlsplit

import bcrypt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import BaseModel
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware

from memory.common import instance_settings, settings
from memory.common.instance_settings import VOYAGE_API_KEY
from memory.common.module_settings import enabled_modules
from memory.common.db.connection import DBSession, get_session, make_session
from memory.common.db.models import (
    APIKey,
    HumanUser,
    OAuthClientInformation,
    OAuthRefreshToken,
    OAuthState,
    User,
    UserSession,
)
from memory.common.access_control import (
    credential_scopes,
    get_user_project_roles,
    has_admin_scope,
    user_can_create_in_project,
)
from memory.common.db.models.base import Base
from memory.common.db.models.source_item import chain_placement
from memory.common.db.models.users import hash_token, verify_password
from memory.common.scopes import SCOPE_ADMIN, has_scope

T = TypeVar("T", bound=Base)

logger = logging.getLogger(__name__)

# Flag to log DISABLE_AUTH warning only once (not per-request)
_auth_disabled_warning_logged = False

# Create router
router = APIRouter(prefix="/auth", tags=["auth"])

AUTH_REQUIRED_BODY = "Authentication required"

# Endpoints that don't require authentication (prefix matching).
# `/register` is the OAuth Dynamic Client Registration (RFC 7591) endpoint
# exposed by the MCP SDK at root. DCR clients have no credentials at
# registration time by definition, so the middleware cannot demand them;
# otherwise new MCP clients can't enroll and POST /register returns 401
# before the OAuth provider's handler runs.
WHITELIST = {
    "/health",
    "/authorize",
    "/token",
    "/register",
    "/mcp",
    "/oauth/",
    "/.well-known/",
    # Google and external MCP server OAuth callbacks authenticate the session
    # themselves so a logged-out user gets a page to act on, not a bare 401.
    "/google-drive/callback",
    "/auth/mcp/callback",
    "/api/polls/respond",  # Public poll response endpoints
    # Generic content upload. The endpoint authenticates the request itself
    # by verifying the signed ingest token in the ``?token=`` query string
    # (ingest_tokens.verify_token: HMAC over a domain-tagged payload + exp +
    # payload-schema check). The signed payload carries the user_id that
    # scopes the write, so the token IS the authorization for this one
    # upload — the add_content MCP tool mints it and hands the upload_url to
    # a non-browser client that has no session cookie. Without this carve-out
    # the middleware 401s the PUT before the in-endpoint token check fires,
    # so the documented "PUT the bytes" step is impossible.
    "/ingest/upload",
    # Slack push-events webhook. Slack POSTs ``event_callback`` payloads
    # here and authenticates via x-slack-signature (HMAC-SHA256 over the
    # body using the per-app signing secret) — it cannot present a
    # session cookie or Bearer token. The endpoint enforces its own
    # crypto auth (slack.py:slack_events). Without this carve-out the
    # AuthenticationMiddleware 401s every Slack POST before the HMAC
    # check fires, leaving the Slack integration silently broken.
    # Trailing slash means the prefix match covers both
    # ``/slack/events/{slack_app_id}`` and any future query-string
    # variants the Slack API surface introduces. Sibling Slack admin
    # endpoints (``/slack/workspaces/...``, ``/slack/apps/...``, etc.)
    # are deliberately NOT under this prefix, so this does not weaken
    # auth on the operator-facing Slack APIs.
    "/slack/events/",
    # Discord Webhook Events, signed with the bot's Ed25519 key and checked
    # inside discord.discord_events.
    "/discord/events/",
    # Transcript push ingest. Senders authenticate per account with the
    # webhook secret (HMAC of the body or a bearer token), checked inside
    # transcript_ingest.ingest_transcript; they have no session.
    "/transcripts/ingest/",
    # GitHub webhooks, signed per account with its webhook secret and checked
    # inside github_webhooks.handle_delivery.
    "/github/webhook/",
    # Forgotten-password request and confirm: the caller is by definition
    # logged out; confirm is authorized by the signed reset token.
    "/auth/password-reset",
    # First-run setup: status is what a logged-out browser checks before
    # login, and claiming is authorized by the setup token from the log.
    "/setup",
}


def is_whitelisted_path(path: str) -> bool:
    """Decide whether ``path`` should bypass the AuthenticationMiddleware.

    Trailing-slash whitelist entries (``/oauth/``, ``/.well-known/``)
    match anything below them. Bare entries (``/health``, ``/mcp``,
    ``/setup``, …) match the exact path or a child segment delimited by
    ``/`` — they deliberately do NOT match ``/healthcheck`` or
    ``/mcphidden``. The previous ``str.startswith`` everywhere version
    was a latent auth-bypass any time someone added a sibling route
    sharing a prefix with one of the bare entries.
    """
    if path == "/":
        return True
    for entry in WHITELIST:
        if entry.endswith("/"):
            if path.startswith(entry):
                return True
        elif path == entry or path.startswith(entry + "/"):
            return True
    return False

# Prefixes that identify a token as an API key (vs a session token)
API_KEY_PREFIXES = (
    "user_",  # Legacy prefix for migrated user keys
    "internal_",
    "discord_",
    "google_",
    "github_",
    "mcp_",
)


def get_bearer_token(request: Request) -> str | None:
    """Get bearer token from request"""
    bearer_token = request.headers.get("Authorization", "").split(" ")
    if len(bearer_token) != 2:
        return None
    return bearer_token[1]


def get_token(request: Request) -> str | None:
    """Get token from request.

    Checks in order: Authorization Bearer header, session cookie, access_token cookie.
    The access_token cookie fallback supports iframe embeds (e.g. report viewer)
    which can't set Authorization headers.
    """
    return (
        get_bearer_token(request)
        or request.cookies.get(settings.SESSION_COOKIE_NAME)
        or request.cookies.get("access_token")
    )


def create_user_session(
    user_id: int,
    db: DBSession,
    valid_for: int = settings.SESSION_VALID_FOR,
    from_setup: bool = False,
) -> str:
    """Create a new session for a user; `from_setup` marks first-run setup's login."""
    expires_at = datetime.now(timezone.utc) + timedelta(days=valid_for)

    session = UserSession(user_id=user_id, expires_at=expires_at, from_setup=from_setup)
    db.add(session)
    db.commit()

    return session.token


def is_expired(expires_at: datetime | None) -> bool:
    """Return True if ``expires_at`` is in the past (UTC-correct).

    PostgreSQL stores session expiry as naive UTC; some drivers / pool
    configs return tz-aware datetimes. ``.replace(tzinfo=UTC)`` only
    works for the naive case — for an already-aware datetime in a
    non-UTC zone it relabels rather than converting and silently shifts
    the wall clock. This helper handles both:

    - naive → assume UTC (matches how the column is written)
    - aware → astimezone(UTC) so the comparison is wall-clock-correct

    A NULL expires_at is treated as expired (fail-closed).
    """
    if expires_at is None:
        return True
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    else:
        expires_at = expires_at.astimezone(timezone.utc)
    return expires_at < datetime.now(timezone.utc)


def get_user_session(request: Request, db: DBSession) -> UserSession | None:
    """Get session ID from request"""
    token = get_token(request)
    return live_session(db, token) if token else None


def live_session(db: DBSession, token: str) -> UserSession | None:
    """The session a token names, if it and the credential behind it still hold."""
    found = live_session_and_client(db, token)
    return found and found[0]


def live_session_and_client(
    db: DBSession, token: str
) -> tuple[UserSession, OAuthClientInformation | None] | None:
    """``live_session``, with the OAuth client the session was issued to."""
    session = db.get(
        UserSession,
        hash_token(token),
        options=[joinedload(UserSession.oauth_state).joinedload(OAuthState.client)],
    )
    if session is None or is_expired(session.expires_at) or session.user is None:
        return None
    if session.api_key_id is not None and not session_key_is_valid(session):
        return None
    # A client the current redirect rules refuse loses its existing tokens too, not just new grants.
    client = session_oauth_client(db, session)
    if client is not None and client_redirects_refused(client):
        return None
    return session, client


def session_key_is_valid(session: UserSession) -> bool:
    """A session acting through an API key dies with that key."""
    key = session.api_key
    return key is not None and key.is_valid() and key.user_id == session.user_id


def lookup_api_key(api_key: str, db: DBSession) -> APIKey | None:
    """The APIKey row for a plaintext key, found by its indexed hash."""
    return db.query(APIKey).filter(APIKey.key_hash == hash_token(api_key)).first()


def authenticate_by_api_key(
    api_key: str, db: DBSession, allowed_key_types: list[str] | None = None
) -> tuple[User | None, APIKey | None]:
    """Authenticate any user by API key.

    Uses constant-time comparison to prevent timing attacks.

    Args:
        api_key: The API key to authenticate.
        db: Database session.
        allowed_key_types: Optional list of allowed key types. If None, all types allowed.

    Returns:
        Tuple of (user, api_key_record).
    """
    matched_key = lookup_api_key(api_key, db)
    if matched_key is None or not matched_key.is_valid():
        return None, None

    # Check key type restriction if specified
    if allowed_key_types and matched_key.key_type not in allowed_key_types:
        return None, None

    # Eagerly load user before handle_api_key_use, which commits. This
    # prevents DetachedInstanceError on lazy load.
    user = matched_key.user
    handle_api_key_use(matched_key, db)
    return user, matched_key


def handle_api_key_use(key_record: APIKey, db: DBSession) -> None:
    """Update last_used_at. Commits the session."""
    key_record.last_used_at = datetime.now(timezone.utc)
    db.commit()


@dataclass
class TokenLookup:
    """Result of looking up a bearer token.

    ``user_session`` is set when a session token matched and
    ``api_key_record`` is the API key the credential acts through: the key
    itself, or the key a session minted for unattended work is bound to. Both ``verify_token`` and
    ``load_access_token`` route on this distinction to project the right
    scope dimension; the lookup, expiry/validity check, and last-used bump
    are all shared via :func:`lookup_principal` so the two
    methods can never drift on those concerns.
    """

    user: User
    user_session: UserSession | None = None
    api_key_record: APIKey | None = None
    # The OAuth client a session was issued to, whose grant caps its scopes.
    client: OAuthClientInformation | None = None


def lookup_principal(
    token: str, session: DBSession, record_use: bool = True
) -> TokenLookup | None:
    """Resolve a bearer token to its (user, credential) pair.

    Tries the token as a ``UserSession`` row first (OAuth access tokens and
    frontend cookie sessions are both keyed on ``UserSession.id``); on miss,
    falls back to ``lookup_api_key`` for bot / discord / mcp
    keys.

    Side effects on success:

    * For UserSession matches: none — the caller decides whether to refresh
      anything based on its own scope/return-type contract.
    * For APIKey matches: ``handle_api_key_use`` is called *here* so the
      last_used_at bump happens with the lookup. Centralising it means both callers run it exactly once, and
      a future revocation column / audit hook / key-was-used webhook
      added to ``handle_api_key_use`` reaches both call sites for free.
      ``record_use=False`` skips it, for re-resolving a token that already
      authenticated this request.

    Returns ``None`` on:
    * unknown token
    * a UserSession that :func:`live_session` refuses: expired, without a
      User, bound to a dead API key, or issued to an OAuth client whose
      redirect URIs the current rules refuse
    * APIKey not in valid state per ``is_valid``
    * APIKey with no attached User (fail-closed; symmetric with the
      session-path guard above. Schema-level FK constraints make this
      shape unreachable today, but pinning it here keeps a stale-FK or
      cascade-delete race from turning into a 500 — and lets downstream
      ``principal.user.id`` be a non-Optional access without comment.)
    """
    if found := live_session_and_client(session, token):
        user_session, client = found
        return TokenLookup(
            user=user_session.user,
            user_session=user_session,
            api_key_record=user_session.api_key,
            client=client,
        )

    api_key_record = lookup_api_key(token, session)
    if api_key_record is not None and api_key_record.is_valid():
        if api_key_record.user is None:
            # Match the session-path fail-closed above. Today's FK
            # constraints rule this out, but a future cascade race or
            # detached-row bug shouldn't escalate to 500.
            return None
        # Doing it here means every caller of lookup_principal bumps
        # last_used_at exactly once — never twice, never zero.
        if record_use:
            handle_api_key_use(api_key_record, session)
        return TokenLookup(user=api_key_record.user, api_key_record=api_key_record)

    return None


def token_api_key(token: str, db: DBSession) -> APIKey | None:
    """The API key a bearer token acts through: the key itself, or the key a
    minted session is bound to. None for a login session or invalid token.

    Work a caller leaves behind (subscriptions, timers, claimed runs) acts later
    with this key's scopes, or its user's when there is none. That can't carry an
    OAuth client's cap, so a client capped below its user is refused here."""
    principal = lookup_principal(token, db, record_use=False)
    if principal is None:
        return None
    if client_capped(principal):
        raise PermissionError(
            "This MCP client's access is limited, so it can't do this. "
            "Widen the client's scopes on the MCP clients page, or use an API key."
        )
    return principal.api_key_record


def system_scopes(principal: TokenLookup) -> list[str]:
    """The system scopes that gate a principal's MCP tools; see ``verify_token``."""
    return credential_scopes(principal.user, principal.api_key_record, principal.client)


def client_capped(principal: TokenLookup) -> bool:
    """Whether the principal's OAuth client holds fewer scopes than the credential would without it."""
    uncapped = credential_scopes(principal.user, principal.api_key_record)
    return set(system_scopes(principal)) != set(uncapped)


def authenticate_request(
    request: Request, db: DBSession, allowed_key_types: list[str] | None = None
) -> tuple[User | None, APIKey | None]:
    """Authenticate a request.

    Returns:
        Tuple of (user, api_key) where:
        - user: The authenticated User or None
        - api_key: The key that authenticated, None for session tokens
    """
    token = get_token(request)
    if not token:
        return None, None

    # Check if this looks like an API key (various prefixes)
    if any(token.startswith(prefix) for prefix in API_KEY_PREFIXES):
        return authenticate_by_api_key(token, db, allowed_key_types)

    # Otherwise treat as session token
    if session := get_user_session(request, db):
        return session.user, session.api_key
    return None, None


def get_session_user(
    request: Request, db: DBSession, allowed_key_types: list[str] | None = None
) -> User | None:
    """Get user from session ID or API key if valid.

    Supports two authentication methods:
    - Session tokens (UserSession, looked up by hash)
    - API keys (from api_keys table)

    Args:
        request: The HTTP request.
        db: Database session.
        allowed_key_types: Optional list of allowed API key types. If None, all types allowed.
    """
    user, _ = authenticate_request(request, db, allowed_key_types)
    return user


class CredentialUser:
    """Read-through account view with credential scopes, never ORM scope mutation."""

    def __init__(self, user: User, scopes: list[str]):
        self.account = user
        self.scopes = scopes

    def __getattr__(self, name: str) -> Any:
        return getattr(self.account, name)


def credential_user(
    user: User, key: APIKey | None, client: OAuthClientInformation | None = None
) -> User:
    # The ORM row where nothing narrows it, so endpoints can still write to it.
    if key is None and (client is None or SCOPE_ADMIN in client.granted_scopes):
        return user
    # Endpoint annotations describe the account interface; this view forwards
    # its fields while keeping authorization scopes separate from the ORM row.
    return cast(User, CredentialUser(user, credential_scopes(user, key, client)))


def get_current_user(request: Request, db: DBSession = Depends(get_session)) -> User:
    """FastAPI dependency to get current authenticated user.

    First checks if user was already authenticated by middleware (stored in
    request.state.authenticated_user_id), so endpoints don't re-authenticate.
    """
    # Check if middleware already authenticated this request
    if hasattr(request.state, "authenticated_user_id"):
        user = db.get(User, request.state.authenticated_user_id)
        if user:
            return credential_user(user, request_api_key(request, db), request_client(request, db))
        # User was deleted after middleware authenticated - fall through to re-auth
        # which will also fail, returning appropriate 401

    # Fall back to normal authentication. This handles:
    # 1. Whitelisted paths where middleware doesn't run
    # 2. User deleted after middleware auth (db.get returned None above)
    user, key = authenticate_request(request, db)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid or expired session")

    return credential_user(user, key, request_client(request, db))


DEFAULT_PORTS = {"http": 80, "https": 443}


def origin_of(url: str) -> tuple[str, str, int | None]:
    """The (scheme, host, port) a browser loads ``url`` from: userinfo dropped,
    host lowercased, the scheme's default port filled in."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    return scheme, parts.hostname or "", parts.port or DEFAULT_PORTS.get(scheme)


def has_userinfo(url: str) -> bool:
    """Whether ``url`` carries a user or password before its host. No OAuth
    client needs one, and it makes the URL read as a different host."""
    return "@" in urlsplit(url).netloc


def web_ui_origins() -> set[tuple[str, str, int | None]]:
    """Where this server's own web UI runs: SERVER_URL, plus the dev
    origins when ALLOW_LOCALHOST_CORS is on."""
    dev = settings.LOCALHOST_CORS_ORIGINS if settings.ALLOW_LOCALHOST_CORS else []
    return {origin_of(settings.SERVER_URL), *(origin_of(o) for o in dev)}


# The web UI's OAuth callback is its root; browsers that registered before the
# UI moved there still hold clients for /ui, which refresh but no longer authorize.
WEB_UI_CALLBACK_PATHS = frozenset({"", "/", "/ui", "/ui/"})


def on_web_ui_origin(uri: str) -> bool:
    return origin_of(uri) in web_ui_origins()


def is_web_ui_callback(uri: str) -> bool:
    """Whether ``uri`` is exactly where the web UI receives its OAuth codes.

    Other paths on the same origin serve content users upload (reports, files),
    so a code sent there could be read by whoever wrote the page.
    """
    parts = urlsplit(uri)
    return (
        on_web_ui_origin(uri)
        and not has_userinfo(uri)
        and parts.path in WEB_UI_CALLBACK_PATHS
        and not parts.query
        and not parts.fragment
    )


# Per RFC 8252 §7.3, native-app OAuth clients (Claude Code, Claude Desktop,
# mcp-inspector, …) bind a loopback HTTP listener on an OS-assigned ephemeral
# port and use that port in the redirect_uri. The port is unknowable at
# allowlist-config time, so we match loopback by (scheme, host) and ignore
# the port. Non-loopback hosts keep strict (scheme, host, port) matching so
# lookalikes such as localhost.evil.com are rejected.
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# One path segment that cannot climb out of its parent once a browser resolves it.
OPAQUE_SEGMENT = re.compile(r"[A-Za-z0-9_-]+")


def same_origin(uri: str, entry: str) -> bool:
    uri_origin, entry_origin = origin_of(uri), origin_of(entry)
    if uri_origin == entry_origin:
        return True
    scheme, host, _ = uri_origin
    return host in LOOPBACK_HOSTS and (scheme, host) == entry_origin[:2]


def is_redirect_uri_allowed(uri: str, allowlist: list[str]) -> bool:
    """Whether ``uri`` matches an entry of ``allowlist``.

    An entry without a path allows any URI on its origin (loopback on any
    port). An entry with a path allows exactly that path with no query or
    fragment; a trailing ``/*`` allows one opaque segment in its place.
    """
    parts = urlsplit(uri)
    has_extras = bool(parts.query or parts.fragment)

    def matches(entry: str) -> bool:
        if not same_origin(uri, entry):
            return False
        path = urlsplit(entry).path
        if path in ("", "/"):
            return True
        if has_extras:
            return False
        if path.endswith("/*"):
            prefix = path[:-1]
            return parts.path.startswith(prefix) and bool(OPAQUE_SEGMENT.fullmatch(parts.path[len(prefix):]))
        return parts.path == path

    return any(matches(entry) for entry in allowlist)


def redirect_allowed(uri: str) -> bool:
    allowlist = settings.OAUTH_REDIRECT_URI_ALLOWLIST
    return allowlist == ["*"] or is_redirect_uri_allowed(uri, allowlist)


def is_misplaced_on_web_ui_origin(uri: str) -> bool:
    """Whether ``uri`` is on the web UI's origin but not its OAuth callback.

    The rest of that origin serves pages users upload, which could pass on a
    code sent there, and a redirect on it would pass for the web UI's own.
    """
    return on_web_ui_origin(uri) and not is_web_ui_callback(uri)


def redirect_refused(uri: str) -> bool:
    return has_userinfo(uri) or is_misplaced_on_web_ui_origin(uri) or not redirect_allowed(uri)


def client_redirects_refused(client: OAuthClientInformation | OAuthClientInformationFull) -> bool:
    """Whether any of a stored client's redirect URIs is refused under the current rules.

    Its registrant controls all of them, so one refused URI taints the client.
    """
    return any(redirect_refused(str(uri)) for uri in client.redirect_uris or [])


def session_oauth_client(db: DBSession, session: UserSession) -> OAuthClientInformation | None:
    """The OAuth client a session was issued to: through its authorization, or
    through the refresh token issued with it (refreshed sessions have no
    authorization of their own). Sessions acting through an API key are minted
    for runs, never issued to a client, so they skip the lookup."""
    if session.oauth_state is not None:
        return session.oauth_state.client
    if session.api_key_id is not None:
        return None
    refresh = (
        db.query(OAuthRefreshToken)
        .options(joinedload(OAuthRefreshToken.client))
        .filter(OAuthRefreshToken.access_token_session_id == session.id)
        .first()
    )
    return refresh.client if refresh else None


def is_web_ui_session(db: DBSession, session: UserSession) -> bool:
    """Whether the session is a person's own login to the web UI.

    The web UI is an OAuth client whose redirect URIs are exactly its callback
    on this server, so its codes and tokens land nowhere else. Sessions from
    other OAuth clients, and sessions agent runs act through, are not. A session
    with no client counts only when first-run setup made it.
    """
    if session.api_key_id is not None:
        return False
    client = session_oauth_client(db, session)
    if client is None:
        return session.from_setup and session.oauth_state_id is None
    return is_web_ui_client(client)


def is_web_ui_client(client: OAuthClientInformation) -> bool:
    """Whether the client is the web UI: its redirect URIs are exactly its callback on
    this server, so its codes and tokens land nowhere else."""
    uris = client.redirect_uris or []
    return bool(uris) and all(is_web_ui_callback(str(uri)) for uri in uris)


def get_interactive_user(
    request: Request,
    user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> User:
    """Account management, API keys and stored credentials are for a person at
    the web UI only: not API keys, agent runs or other OAuth clients such as
    MCP connectors, which a third party holds."""
    if settings.DISABLE_AUTH:
        return user
    session = None if request_api_key(request, db) else get_user_session(request, db)
    if session is None or not is_web_ui_session(db, session):
        raise HTTPException(status_code=403, detail="Sign in to the web UI to do this")
    return user


def require_rest_access(
    request: Request,
    user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> User:
    """General REST reads require read; mutations require write."""
    scope = "read" if request.method in {"GET", "HEAD", "OPTIONS"} else "write"
    if not has_scope(request_scopes(request, db, user), scope):
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    return user


def request_api_key(request: Request, db: DBSession) -> APIKey | None:
    """The API key that authenticated ``request``; None for a session token."""
    if hasattr(request.state, "authenticated_user_id"):
        key_id = getattr(request.state, "authenticated_api_key_id", None)
        if key_id is None:
            return None
        key = db.get(APIKey, key_id)
        if key is None or not key.is_valid() or key.user_id != request.state.authenticated_user_id:
            raise HTTPException(status_code=401, detail="Invalid or expired API key")
        return key
    token = get_token(request)
    if token and any(token.startswith(prefix) for prefix in API_KEY_PREFIXES):
        return lookup_api_key(token, db)
    session = get_user_session(request, db)
    return session.api_key if session else None


def request_client(request: Request, db: DBSession) -> OAuthClientInformation | None:
    """The OAuth client the session that authenticated ``request`` was issued to;
    None for an API key or a session issued to no client."""
    if hasattr(request.state, "authenticated_user_id"):
        client_id = getattr(request.state, "authenticated_client_id", None)
        if client_id is None:
            return None
        client = db.get(OAuthClientInformation, client_id)
        # Deleted since the middleware ran: its tokens are revoked.
        if client is None:
            raise HTTPException(status_code=401, detail="Invalid or expired session")
        return client
    return token_client(db, get_token(request))


def token_client(db: DBSession, token: str | None) -> OAuthClientInformation | None:
    if not token or any(token.startswith(prefix) for prefix in API_KEY_PREFIXES):
        return None
    found = live_session_and_client(db, token)
    return found and found[1]


def request_scopes(request: Request, db: DBSession, user: User) -> list[str]:
    """The system scopes of the credential that authenticated ``request``."""
    return credential_scopes(user, request_api_key(request, db), request_client(request, db))


def require_scope(scope: str):
    """Dependency that checks if user has required scope.

    Usage:
        @router.get("/admin")
        def admin_endpoint(user: User = require_scope("admin:users")):
            ...
    """

    def checker(
        request: Request,
        user: User = Depends(get_current_user),
        db: DBSession = Depends(get_session),
    ) -> User:
        # An API key's own scopes apply, so a narrow key can't borrow its
        # owner's wider grant.
        if has_scope(request_scopes(request, db, user), scope):
            return user
        raise HTTPException(status_code=403, detail="Insufficient permissions")

    return Depends(checker)


def get_user_account(db: DBSession, model: type[T], account_id: int, user: User) -> T:
    """Get an account by ID, ensuring it belongs to the user or user is admin.

    Generic helper for verifying ownership of user-scoped resources.
    Returns 404 for both "not found" and "not yours" to avoid leaking info.
    Admins can access any account.

    Args:
        db: Database session
        model: SQLAlchemy model class (must have user_id column)
        account_id: ID of the account to retrieve
        user: Current authenticated user

    Returns:
        The account if found and owned by user (or user is admin)

    Raises:
        HTTPException: 404 if account not found or not owned by user (and not admin)
    """
    account = db.get(model, account_id)
    if not account:
        raise HTTPException(status_code=404, detail="Account not found")
    if account.user_id != user.id and not has_admin_scope(user):  # pyright: ignore[reportAttributeAccessIssue]
        raise HTTPException(status_code=404, detail="Account not found")
    return account


def placement_refusal(
    db: DBSession, user: User, project_id: int | None, sensitivity: str
) -> str | None:
    """Why `user` may not file content in `project_id` at `sensitivity`, or
    None if they may: an admin, or a member whose role there allows that
    sensitivity. Without a project the content is its creator's, so there is
    nothing to check."""
    if project_id is None or has_admin_scope(user):
        return None
    roles = get_user_project_roles(db, user)
    if project_id not in roles:
        return "Not a member of target project"
    # "hidden" takes content out of every read, so filing at it grants no one anything.
    if sensitivity != "hidden" and not user_can_create_in_project(user, project_id, sensitivity, roles):
        return f"Your role in this project can't file {sensitivity} content"
    return None


def assert_can_place(
    db: DBSession, user: User, project_id: int | None, sensitivity: str
) -> None:
    """Raise 403 unless `user` may file content in `project_id` at `sensitivity`."""
    if reason := placement_refusal(db, user, project_id, sensitivity):
        raise HTTPException(status_code=403, detail=reason)


@contextmanager
def placement_checked(db: DBSession, user: User, chains: list[list[Any]]) -> Iterator[None]:
    """`assert_can_place` for each data-source chain (a source, or a channel
    followed by the sources it inherits from) whose effective placement the
    body changes, at both its new and its old placement. Placements left as
    they were need no role, so saving other settings of a source an admin
    filed higher still works, but moving it out of there, even to "hidden",
    needs the role to have filed it there: a hidden source can be unhidden to
    any level the role allows. That holds for owners too: one who has left the
    source's project needs an admin to move it."""
    before = [chain_placement(chain) for chain in chains]
    yield
    moves = {
        (old, new)
        for chain, old in zip(chains, before)
        if (new := chain_placement(chain)) != old
    }
    for project_id, sensitivity in {old for old, _ in moves}:
        if placement_refusal(db, user, project_id, cast(str, sensitivity)):
            raise HTTPException(
                status_code=403,
                detail="Your role in this source's current project can't move it",
            )
    for project_id, sensitivity in {new for _, new in moves}:
        assert_can_place(db, user, project_id, cast(str, sensitivity))


def tree_chains(source: Any, children: list[Any]) -> list[list[Any]]:
    """The chains of a source and of each channel inheriting from it."""
    return [[source], *([child, source] for child in children)]


def resolve_user_filter(
    user_id: int | None, current_user: User, db: DBSession
) -> int | None:
    """Resolve user_id filter for admin queries.

    Used by endpoints that support admin viewing of other users' data.
    Non-admin users always see only their own data regardless of the
    user_id parameter.

    Args:
        user_id: Requested user ID filter (None for all users)
        current_user: The authenticated user making the request
        db: Database session for user validation

    Returns:
        - None if admin requests all users (user_id omitted)
        - Specific user_id if admin requests specific user
        - current_user.id if non-admin (ignores user_id param)

    Raises:
        HTTPException 404 if requested user doesn't exist
    """
    if not has_admin_scope(current_user):
        # Non-admins can only see their own data
        return current_user.id

    if user_id is None:
        # Admin with no filter - return all users
        return None

    # Admin requesting specific user - verify they exist
    target_user = db.get(User, user_id)
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")
    return user_id


def list_user_accounts(db: DBSession, model: type[T], user_id: int | None, user: User) -> list[T]:
    """The accounts `resolve_user_filter` lets `user` list."""
    query = db.query(model)
    if (owner := resolve_user_filter(user_id, user, db)) is not None:
        query = query.filter(model.user_id == owner)  # pyright: ignore[reportAttributeAccessIssue]
    return query.all()


def delete_user_account(db: DBSession, model: type[Any], account_id: int, user: User) -> dict[str, str]:
    db.delete(get_user_account(db, model, account_id, user))
    db.commit()
    return {"status": "deleted"}


def apply_set_fields(target: Any, updates: BaseModel, fields: Iterable[str]) -> None:
    """Copy each of `fields` the PATCH body gave a value; null means unchanged."""
    for field in fields:
        if (value := getattr(updates, field)) is not None:
            setattr(target, field, value)


def create_user(
    email: str, password: str, name: str, db: DBSession, scopes: list[str] | None = None
) -> HumanUser:
    """Create a new human user.

    The select-then-insert is a TOCTOU race: two concurrent registrations
    with the same email both pass the existence check, then one
    db.commit() lands and the other raises IntegrityError. Catching
    IntegrityError on commit converts that into a clean 400 instead of a
    500, matching the UX of the early-existence path. The unique
    constraint on users.email is the actual safety net.
    """
    # Best-effort early check so the common "duplicate email" path
    # returns a friendly 400 without churning a transaction. Real
    # serialization happens on commit.
    existing_user = db.query(User).filter(User.email == email).first()
    if existing_user:
        raise HTTPException(status_code=400, detail="User already exists")

    user = HumanUser.create_with_password(email, name, password)
    if scopes is not None:
        user.scopes = scopes
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=400, detail="User with this email already exists"
        )
    db.refresh(user)

    return user


@cache
def dummy_password_hash() -> str:
    """Return a real bcrypt hash used as a constant-time dummy.

    The cached value is generated on first call (paying the ~250ms bcrypt cost
    once per process) and reused thereafter. We deliberately use the same cost
    factor (12) as :func:`hash_password` so that ``verify_password`` against
    this hash performs the *same amount of work* as a real-user check —
    that's the whole point of the dummy in :func:`authenticate_user`.

    The previous implementation used a hard-coded 46-character string that was
    not a valid bcrypt hash. ``bcrypt.checkpw`` raised ``ValueError("Invalid
    salt")`` almost immediately, defeating the timing-attack mitigation and
    letting attackers enumerate accounts by response latency.
    """
    return bcrypt.hashpw(b"dummy", bcrypt.gensalt(rounds=12)).decode("utf-8")


def authenticate_user(email: str, password: str, db: DBSession) -> HumanUser | None:
    """Authenticate a human user by email and password.

    Uses constant-time comparison to prevent timing-based user enumeration.
    """
    user = db.query(HumanUser).filter(HumanUser.email == email).first()
    stored = user.password_hash if user is not None else None
    # A missing or passwordless account pays the same bcrypt check as a wrong
    # password, so latency can't enumerate accounts. The dummy is a real bcrypt hash
    # so checkpw runs the full computation rather than failing fast.
    valid = verify_password(password, stored or dummy_password_hash())
    return user if stored is not None and valid else None


@router.post("/logout")
def logout(request: Request, db: DBSession = Depends(get_session)):
    """Logout and clear session.

    Deleting the ``UserSession`` row alone is not enough: any
    ``OAuthRefreshToken`` minted alongside this session via
    ``make_token_from_data`` is keyed on
    ``access_token_session_id == session.id`` and can be replayed by
    anyone who already exfiltrated the refresh token (browser leak,
    malicious extension, stolen device). Without revoking those, "logout"
    silently leaves the OAuth refresh-token family alive and there is no
    user-facing way to kill it.

    Fix: in the same transaction as the session delete, mark every
    refresh token paired with this exact session ``revoked=True``. We
    intentionally do NOT call ``revoke_refresh_token_family`` (which
    would nuke every refresh token for the (user, client) pair) because
    that tears down sessions on the user's *other* devices too — not
    what a single-device logout should do.
    """
    user_session = get_user_session(request, db)
    if user_session:
        # Revoke every active refresh token paired with this access-token
        # session. Use a bulk UPDATE so the operation is one statement
        # regardless of how many refresh-token rotations have happened.
        db.execute(
            update(OAuthRefreshToken)
            .where(
                OAuthRefreshToken.access_token_session_id == user_session.id,
                OAuthRefreshToken.revoked == False,  # noqa: E712
            )
            .values(revoked=True)
        )
        db.delete(user_session)
        db.commit()
    return {"message": "Logged out successfully"}


def setup_warnings(user: User, db: Session) -> list[str]:
    """Settings an admin still has to set for the instance to work fully."""
    if not has_admin_scope(user):
        return []
    return [] if instance_settings.value(VOYAGE_API_KEY, db) else [VOYAGE_API_KEY.key]


@router.get("/me")
def get_me(user: User = Depends(get_current_user), db: Session = Depends(get_session)):
    """Get current user info, with their own Person and the modules this instance runs."""
    person = user.person
    return user.serialize() | {
        "person": person and {"id": person.id, "display_name": person.display_name},
        # The credential's scopes; serialize() reads the account row's.
        "scopes": user.scopes or [],
        "modules": sorted(enabled_modules()),
        "setup_warnings": setup_warnings(user, db),
    }


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def cross_origin_cookie_write(request: Request) -> bool:
    """A state-changing request authenticated by cookie alone, from a page not
    on this origin. Cookies are SameSite=Lax, which still sends them from
    sibling subdomains. Browsers send Sec-Fetch-Site or Origin on such requests;
    a client sending neither isn't a browser some other page could drive."""
    cookie_auth = request.cookies.get(settings.SESSION_COOKIE_NAME) or request.cookies.get("access_token")
    if request.method in SAFE_METHODS or get_bearer_token(request) or not cookie_auth:
        return False
    if fetch_site := request.headers.get("sec-fetch-site"):
        return fetch_site not in ("same-origin", "none")
    origin = request.headers.get("origin")
    if origin is None:
        return False
    server = urlsplit(settings.SERVER_URL)
    return origin != f"{server.scheme}://{server.netloc}" and urlsplit(origin).netloc != request.headers.get("host")


class AuthenticationMiddleware(BaseHTTPMiddleware):
    """Middleware to require authentication for all endpoints except whitelisted ones."""

    async def dispatch(self, request: Request, call_next):
        global _auth_disabled_warning_logged
        if settings.DISABLE_AUTH:
            # Log warning only once to avoid flooding logs during development
            if not _auth_disabled_warning_logged:
                logger.warning(
                    "DISABLE_AUTH is enabled - all endpoints are publicly accessible. "
                    "This should ONLY be used for local development."
                )
                _auth_disabled_warning_logged = True
            return await call_next(request)

        path = request.url.path

        # Skip authentication for whitelisted endpoints. Use the explicit
        # exact-or-child-segment matcher rather than a raw `startswith` so
        # adding a future route like `/mcphost` doesn't accidentally
        # whitelist itself.
        if is_whitelisted_path(path):
            return await call_next(request)

        # Check for session ID in header or cookie
        session_id = get_token(request)
        if not session_id:
            return Response(
                content=AUTH_REQUIRED_BODY,
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

        if cross_origin_cookie_write(request):
            return Response(content="Cross-origin request refused", status_code=403)

        # A pool checkout on the event loop blocks it until a connection is free, and
        # with the pool exhausted no finished request could then give its own back.
        if not await run_in_threadpool(authenticate_into_state, request):
            return Response(
                content="Invalid or expired session",
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

        return await call_next(request)


def authenticate_into_state(request: Request) -> bool:
    """Authenticate the request, storing who in request.state so endpoints don't re-authenticate."""
    with make_session() as session:
        user, api_key = authenticate_request(request, session)
        if not user:
            return False
        client = token_client(session, get_token(request))
        request.state.authenticated_user_id = user.id
        request.state.authenticated_client_id = client and client.client_id
        # Both None for session tokens
        request.state.authenticated_key_type = api_key and api_key.key_type
        request.state.authenticated_api_key_id = api_key and api_key.id
        # Log user ID instead of email for privacy
        logger.debug(f"Authenticated request from user_id={user.id} to {request.url.path}")
    return True
