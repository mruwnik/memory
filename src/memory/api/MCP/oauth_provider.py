import asyncio
import functools
import logging
import re
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from types import CoroutineType
from typing import Any, Optional, ParamSpec, TypeVar, cast
from urllib.parse import parse_qs, urlencode, urlparse, urlsplit, urlunparse

from fastmcp.server.auth import OAuthProvider
from fastmcp.server.auth.auth import AccessToken as FastMCPAccessToken  # type: ignore[reportPrivateImportUsage]
from mcp.server.auth.provider import (
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    TokenErrorCode,
)
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from memory.common import settings
from sqlalchemy import update
from sqlalchemy.orm import Session

from memory.common.db.connection import make_session
from memory.common.db.models.users import (
    OAuthClientInformation,
    OAuthRefreshToken,
    OAuthState,
    UserSession,
)
from memory.common.db.models.users import (
    OAuthToken as TokenBase,
    hash_token,
    utc_timestamp,
)
from memory.api.auth import (
    has_userinfo,
    is_expired,
    is_web_ui_callback,
    lookup_principal,
    on_web_ui_origin,
    origin_of,
    system_scopes,
)
from memory.common.scopes import (
    SCOPE_ADMIN,
    SCOPE_AGENTS_WORK,
    SCOPE_CLAUDE_AI,
    SCOPE_READ,
    SCOPE_WRITE,
)

logger = logging.getLogger(__name__)

P = ParamSpec("P")
R = TypeVar("R")


def token_id(token: str) -> str:
    """Create a safe identifier for logging tokens without exposing them.

    Returns first 8 chars of SHA256 hash - enough for correlation, not enough for brute-force.
    """
    return hash_token(token)[:8]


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


def client_redirects_refused(client: OAuthClientInformationFull) -> bool:
    """Whether any of a stored client's redirect URIs is refused under the current rules.

    Its registrant controls all of them, so one refused URI taints the client.
    """
    return any(redirect_refused(str(uri)) for uri in client.redirect_uris or [])


class GrantError(Exception):
    """A rejected grant, raised inside a DB session in place of TokenError.

    TokenError is a frozen dataclass, and make_session's @contextmanager
    assigns __traceback__ when re-raising, which turns a TokenError into a
    FrozenInstanceError and the token endpoint's 400 into a 500.
    """

    def __init__(self, error: TokenErrorCode, description: str):
        super().__init__(description)
        self.error: TokenErrorCode = error
        self.description = description


def raises_token_error(fn):
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except GrantError as e:
            raise TokenError(e.error, e.description) from None

    return wrapper


# Quoted: types.CoroutineType isn't subscriptable at runtime, and the base class's async
# methods return it, not typing.Coroutine.
def off_event_loop(fn: Callable[P, R]) -> "Callable[P, CoroutineType[Any, Any, R]]":
    """Run the sync ``fn`` in a worker thread. Its pool checkout would otherwise block the
    event loop while the pool is exhausted, and with it every request that could free one."""

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        return await asyncio.to_thread(fn, *args, **kwargs)

    return wrapper


ALLOWED_SCOPES = [SCOPE_READ, SCOPE_WRITE, SCOPE_CLAUDE_AI]
BASE_SCOPES = [SCOPE_READ]
RW_SCOPES = [SCOPE_READ, SCOPE_WRITE]

# FastMCP's gate demands every one of its required scopes, but a credential may enter
# with any one of these (an agents:work key must not need read), so verify_token adds
# MCP_GATE_SCOPE for them and the per-tool checks decide everything past the gate.
MCP_ENTRY_SCOPES = {SCOPE_READ, SCOPE_AGENTS_WORK, SCOPE_ADMIN}
MCP_GATE_SCOPE = "mcp"


def with_gate_scope(scopes: list[str]) -> list[str]:
    if MCP_ENTRY_SCOPES.isdisjoint(scopes):
        return scopes
    return [*scopes, MCP_GATE_SCOPE]


# Token configuration constants
ACCESS_TOKEN_LIFETIME = 3600 * 30 * 24  # 30 days
REFRESH_TOKEN_LIFETIME = 30 * 24 * 3600  # 30 days


def now_naive_utc() -> datetime:
    """Return ``datetime.now(timezone.utc)`` stripped of tzinfo.

    UserSession/OAuth* tables store ``expires_at`` as naive UTC; this helper
    keeps the conversion in one place so a future ``datetime.now()`` slip
    (which would silently use *local* time) can't drift the bookkeeping.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def create_expiration(lifetime_seconds: int) -> datetime:
    """Create a UTC-aware expiration datetime from a lifetime in seconds.

    Returns a naive UTC datetime (tzinfo=None) for consistency with how
    expires_at is stored in the database. Using UTC ensures correct behaviour
    on servers whose local timezone is not UTC.
    """
    return (datetime.now(timezone.utc) + timedelta(seconds=lifetime_seconds)).replace(
        tzinfo=None
    )


def resolve_session_scopes(user_session: UserSession) -> tuple[str, list[str]]:
    """Return ``(client_id, scopes)`` for a UserSession.

    When the session has no associated OAuthState (frontend logins, scheduled-
    task helper sessions, etc.), fall back to ``"frontend"`` as the client_id
    and the user's own scopes.  This is the *intentional* fallback for
    password-login sessions; if a future code path creates a UserSession with
    ``oauth_state_id=None`` that should NOT receive the user's full scopes,
    the right fix is to add an explicit per-session scope column rather than
    rely on this implicit grant.
    """
    oauth_state = user_session.oauth_state
    if oauth_state is not None:
        return cast(str, oauth_state.client_id), list(cast(list[str], oauth_state.scopes) or [])
    user_scopes = user_session.user.scopes if user_session.user else []
    return "frontend", list(user_scopes or [])


def create_refresh_token_record(
    client_id: str,
    user_id: int,
    scopes: list[str],
    access_token_session_id: Optional[str] = None,
) -> OAuthRefreshToken:
    """Create a new refresh token record."""
    return OAuthRefreshToken(
        client_id=client_id,
        user_id=user_id,
        scopes=scopes,
        expires_at=create_expiration(REFRESH_TOKEN_LIFETIME),
        access_token_session_id=access_token_session_id,
    )


def session_expires_at_unix(user_session: UserSession) -> int:
    exp = cast(datetime, user_session.expires_at)
    return int(exp.timestamp() if exp.tzinfo else utc_timestamp(exp))


def revoke_refresh_token_family(
    db: Session, *, user_id: int, client_id: str
) -> int:
    """Revoke every active refresh token + paired access-token session for a (user, client) pair.

    Used when a replay is detected (a revoked refresh token is re-presented,
    or two concurrent exchanges race) — RFC 6819 §5.2.2.3 recommends treating
    the whole family as compromised.

    Returns the number of refresh tokens revoked. The caller is responsible
    for committing the session.
    """
    # Find all currently-live refresh tokens for this (user, client) pair.
    family = (
        db.query(OAuthRefreshToken)
        .filter(
            OAuthRefreshToken.user_id == user_id,
            OAuthRefreshToken.client_id == client_id,
            OAuthRefreshToken.revoked == False,  # noqa: E712
        )
        .all()
    )
    if not family:
        return 0

    paired_session_ids = [
        cast(str, t.access_token_session_id)
        for t in family
        if t.access_token_session_id is not None
    ]

    # Mark them all revoked in one UPDATE.
    db.execute(
        update(OAuthRefreshToken)
        .where(
            OAuthRefreshToken.user_id == user_id,
            OAuthRefreshToken.client_id == client_id,
            OAuthRefreshToken.revoked == False,  # noqa: E712
        )
        .values(revoked=True)
    )

    # Delete every paired access-token UserSession so the access tokens
    # they minted die immediately too.
    db.query(UserSession).filter(UserSession.id.in_(paired_session_ids)).delete(
        synchronize_session=False
    )

    return len(family)


def validate_refresh_token(db_refresh_token: OAuthRefreshToken) -> None:
    """Validate a refresh token, raising GrantError if invalid.

    Reuses memory.api.auth.is_expired so a tz-aware non-UTC expires_at
    (which can happen with some Postgres drivers / pool configs) is
    properly converted instead of silently relabeled.
    """
    if is_expired(db_refresh_token.expires_at):
        logger.error(f"Refresh token expired: id={db_refresh_token.token_hash[:8]}")
        db_refresh_token.revoked = True  # type: ignore
        raise GrantError("invalid_grant", "Refresh token expired")


def create_oauth_token(
    access_token: str, scopes: list[str], refresh_token: Optional[str] = None
) -> OAuthToken:
    """Create an OAuth token response."""
    return OAuthToken(
        access_token=access_token,
        token_type="Bearer",
        expires_in=ACCESS_TOKEN_LIFETIME,
        refresh_token=refresh_token,
        scope=" ".join(scopes),
    )


def make_token_from_data(
    db: Session,
    oauth_state_id: int | None,
    user_id: int,
    client_id: str,
    scopes: list[str],
) -> OAuthToken:
    """Create OAuth token from extracted data (after auth code deletion)."""
    new_session = UserSession(
        user_id=user_id,
        oauth_state_id=oauth_state_id,
        expires_at=create_expiration(ACCESS_TOKEN_LIFETIME),
    )

    # Create refresh token
    refresh_token = create_refresh_token_record(
        client_id,
        user_id,
        scopes,
        new_session.id,
    )

    db.add(new_session)
    db.add(refresh_token)
    db.commit()

    return create_oauth_token(new_session.token, scopes, refresh_token.token)


def make_token(
    db: Session,
    auth_state: TokenBase,
    scopes: list[str],
) -> OAuthToken:
    """Create OAuth token from auth state object (for refresh token flow)."""
    # Only set oauth_state_id if this is an OAuthState (not a refresh token)
    oauth_state_id = auth_state.id if isinstance(auth_state, OAuthState) else None
    return make_token_from_data(
        db,
        oauth_state_id=oauth_state_id,
        user_id=cast(int, auth_state.user_id),
        client_id=cast(str, auth_state.client_id),
        scopes=scopes,
    )


class SimpleOAuthProvider(OAuthProvider):
    """OAuth provider that extends fastmcp's OAuthProvider with custom login flow."""

    def __init__(self):
        super().__init__(
            base_url=settings.SERVER_URL,
            issuer_url=settings.SERVER_URL,
            client_registration_options=ClientRegistrationOptions(
                enabled=True,
                valid_scopes=ALLOWED_SCOPES,
                default_scopes=BASE_SCOPES,
            ),
            required_scopes=[MCP_GATE_SCOPE],
        )

    @off_event_loop
    def verify_token(self, token: str) -> FastMCPAccessToken | None:
        """Verify an access token and return token info if valid.

        Two distinct scope concepts coexist in this system; do NOT conflate them:

        1. **OAuth scopes** (``read``, ``write``, ``claudeai`` — see
           ``ALLOWED_SCOPES``) gate the OAuth handshake itself. FastMCP's auth
           middleware refuses tokens that don't carry the configured
           ``required_scopes``; that's all these are for. They're negotiated
           between the OAuth client and server at registration / authorization
           time and stored on ``OAuthState.scopes``.

        2. **System scopes** (``github``, ``slack``, ``*``, …) are set by an
           admin on the ``User.scopes`` column and determine which MCP tools
           the user can see and call. The user has no say in these — they
           cannot grant themselves access to ``people`` tools by asking for
           the ``people`` scope at OAuth registration. The visibility
           middleware reads the scopes returned here and gates tools against
           what the admin configured.

        The token returned here is consumed by the visibility middleware, so
        it carries the credential's system scopes (``credential_scopes``: a
        login session's are its user's plus ``read``/``write``, an API key's
        are its own capped by its user's), plus ``MCP_GATE_SCOPE`` when they
        include one of ``MCP_ENTRY_SCOPES``, which is what FastMCP's gate
        checks. PR #76 briefly conflated the two by sourcing scopes from
        ``OAuthState.scopes`` here, which silently dropped admin privileges
        from any OAuth-authenticated user — the token would carry only what
        the MCP client requested at registration (``[read, write]``), so
        account-level admin (``user.scopes = ["*"]``) never reached the
        visibility checker.

        ``load_access_token`` separately uses the OAuth scopes (via
        ``resolve_session_scopes``), for the SDK's own token endpoints.

        Implementation note: the lookup, expiry check, and last-used bump
        are shared with ``load_access_token`` via
        :func:`lookup_principal`. Each method only contains its own
        scope-projection / return-type logic. This is the structural fix
        for the PR-#76 / audit-2bb3e9c6 class of drift bug — neither
        method can quietly diverge from the other on lookup semantics.
        """
        with make_session() as session:
            principal = lookup_principal(token, session)
            if principal is None:
                return None

            scopes = with_gate_scope(system_scopes(principal))
            if principal.user_session is not None:
                client_id = (
                    cast(str, principal.user_session.oauth_state.client_id)
                    if principal.user_session.oauth_state is not None
                    else "frontend"
                )
                # Tokens themselves stay out of the log; correlate via the
                # SHA-prefix id so a leaked log can't be replayed.
                logger.info(
                    f"verify_token: token_id={token_id(token)}, "
                    f"user={principal.user.id}, scopes={scopes}, client={client_id}"
                )
                return FastMCPAccessToken(
                    token=token,
                    client_id=client_id,
                    scopes=scopes,
                )

            logger.info(
                f"User {principal.user.name} (id={principal.user.id}) "
                f"authenticated via API key"
            )
            return FastMCPAccessToken(
                token=token,
                client_id=cast(
                    str, principal.user.name or principal.user.email
                ),
                scopes=scopes,
            )

    @off_event_loop
    def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        """Get OAuth client information."""
        with make_session() as session:
            client = session.get(OAuthClientInformation, client_id)
            return client and OAuthClientInformationFull(**client.serialize())

    @off_event_loop
    def register_client(self, client_info: OAuthClientInformationFull):
        """Register a new OAuth client.

        Every redirect_uri must match OAUTH_REDIRECT_URI_ALLOWLIST (see
        is_redirect_uri_allowed), so open dynamic registration can't send
        authorization codes to a page an attacker picks. Origins are compared
        parsed, never as string prefixes, so ``http://localhost.evil.com``
        doesn't pass for ``http://localhost``. ``*`` disables the check.
        """
        with_userinfo = [str(uri) for uri in client_info.redirect_uris or [] if has_userinfo(str(uri))]
        if with_userinfo:
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description=f"redirect_uri {with_userinfo[0]!r} is not permitted: it names a user before the host.",
            )

        allowlist = settings.OAUTH_REDIRECT_URI_ALLOWLIST
        if allowlist == ["*"]:
            logger.warning(
                "OAUTH_REDIRECT_URI_ALLOWLIST=['*'] — dynamic client "
                "registration accepts any redirect_uri. This is unsafe in "
                "production."
            )
        refused = [str(uri) for uri in client_info.redirect_uris or [] if not redirect_allowed(str(uri))]
        if refused:
            logger.warning("Rejected OAuth client registration: redirect_uri not in allowlist")
            # RFC 7591 §3.2.2: invalid_redirect_uri is a 400 with a
            # structured error body. The SDK's register handler turns
            # RegistrationError into that; a plain ValueError became a 500.
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description=(
                    f"redirect_uri {refused[0]!r} is not permitted. "
                    "Set OAUTH_REDIRECT_URI_ALLOWLIST to allow additional URIs."
                ),
            )

        misplaced = [
            str(uri) for uri in client_info.redirect_uris or [] if is_misplaced_on_web_ui_origin(str(uri))
        ]
        if misplaced:
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description=(
                    f"redirect_uri {misplaced[0]!r} is not permitted: on this server, "
                    "only the web UI's own callback is."
                ),
            )

        with make_session() as session:
            existing = session.get(OAuthClientInformation, client_info.client_id)
            if existing is not None:
                # Squatting protection (RFC 7591 §3 / RFC 7592):
                # dynamic registration is for *creating* clients. Updates
                # require a registration access token (which we don't issue
                # here). Without auth on the update path, anyone who can
                # guess a client_id (e.g. a publicly-known name like
                # "cursor-mcp" or "claude-desktop") could overwrite the
                # legitimate client's secret/scope/redirect_uris and either
                # DoS the real client or impersonate it.
                logger.warning(
                    "Rejected duplicate OAuth client registration for client_id=%r",
                    client_info.client_id,
                )
                raise ValueError(
                    f"client_id {client_info.client_id!r} is already registered"
                )

            client = OAuthClientInformation(client_id=client_info.client_id)
            for key, value in client_info.model_dump().items():
                if key == "redirect_uris":
                    value = [str(uri) for uri in value]
                elif value and key in [
                    "client_uri",
                    "logo_uri",
                    "tos_uri",
                    "policy_uri",
                    "jwks_uri",
                ]:
                    value = str(value)
                setattr(client, key, value)
            # client_name is optional in RFC 7591, but the column is required.
            client.client_name = client_info.client_name or ""
            session.add(client)
            session.commit()

    @off_event_loop
    def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        """Redirect to login page for user authentication."""
        redirect_uri_str = str(params.redirect_uri)
        registered_uris = [str(uri) for uri in getattr(client, "redirect_uris", [])]
        if redirect_uri_str not in registered_uris:
            logger.error(
                f"Redirect URI {redirect_uri_str} not in registered URIs: {registered_uris}"
            )
            raise ValueError(f"Invalid redirect_uri: {redirect_uri_str}")
        # Registration refuses these; this catches clients stored before it did.
        if redirect_refused(redirect_uri_str):
            raise AuthorizeError(
                error="unauthorized_client",
                error_description="This client may not redirect to that page on this server.",
            )

        # PKCE is mandatory (RFC 7636; OAuth 2.1). Reject empty/missing
        # code_challenge here so a malicious client can't strip PKCE by
        # submitting an empty value at /authorize and later exchanging the
        # auth code with no verifier. Upstream TokenHandler does compare
        # SHA256(code_verifier) to code_challenge, but its Pydantic schema
        # accepts an empty string, and an empty stored code_challenge would
        # only fail-closed by accident (no SHA256 output equals ""). We
        # fail-closed by intent instead.
        code_challenge = (params.code_challenge or "").strip()
        if not code_challenge:
            raise ValueError(
                "Missing PKCE code_challenge — PKCE is required (RFC 7636)"
            )

        # Determine which scopes to grant
        requested_scopes = getattr(params, "scopes", None) or []

        if not requested_scopes:
            # Use default scopes if none requested
            requested_scopes = BASE_SCOPES

        # Validate requested scopes are allowed
        requested_scopes_set = set(requested_scopes)
        allowed_scopes_set = set(ALLOWED_SCOPES)

        if not requested_scopes_set.issubset(allowed_scopes_set):
            invalid_scopes = requested_scopes_set - allowed_scopes_set
            raise ValueError(f"Invalid scopes: {', '.join(invalid_scopes)}")

        # Check if requested scopes are in client's registered scopes
        client_scopes = (
            getattr(client, "scope", "").split() if hasattr(client, "scope") else []
        )
        client_scopes_set = set(client_scopes)

        if client_scopes and not requested_scopes_set.issubset(client_scopes_set):
            invalid_scopes = requested_scopes_set - client_scopes_set
            logger.error(
                f"❌ Client was not registered with scope(s): {invalid_scopes}"
            )
            raise ValueError(
                f"Client was not registered with scope {', '.join(invalid_scopes)}"
            )

        # Store the authorization parameters in database
        with make_session() as session:
            oauth_state = OAuthState(
                state=params.state or secrets.token_hex(16),
                client_id=client.client_id,
                redirect_uri=str(params.redirect_uri),
                redirect_uri_provided_explicitly=str(
                    params.redirect_uri_provided_explicitly
                ).lower()
                == "true",
                code_challenge=code_challenge,
                scopes=requested_scopes,
                expires_at=create_expiration(600),  # 10 min expiry
            )
            session.add(oauth_state)
            session.commit()

            return f"{settings.SERVER_URL}/oauth/login?" + urlencode(
                {
                    "state": oauth_state.state,
                    "client_id": client.client_id,
                    "redirect_uri": oauth_state.redirect_uri,
                    "redirect_uri_provided_explicitly": oauth_state.redirect_uri_provided_explicitly,
                    "code_challenge": cast(str, oauth_state.code_challenge),
                }
            )

    @off_event_loop
    def complete_authorization(self, oauth_params: dict, user_id: int) -> str:
        """Complete authorization after successful login."""
        logger.info(f"Completing authorization with params: {oauth_params}")
        if not (state := oauth_params.get("state")):
            logger.error("No state parameter provided")
            raise ValueError("Missing state parameter")

        with make_session() as session:
            # Load OAuth state from database
            oauth_state = (
                session.query(OAuthState).filter(OAuthState.state == state).first()
            )
            if not oauth_state:
                logger.error(f"State {token_id(state)} not found in database")
                raise ValueError("Invalid state parameter")

            # Check if state has expired (compare naive UTC datetimes)
            now = now_naive_utc()
            if oauth_state.expires_at < now:
                logger.error(f"State {token_id(state)} has expired")
                oauth_state.stale = True  # type: ignore
                session.commit()
                raise ValueError("State has expired")

            oauth_state.code = f"code_{secrets.token_hex(16)}"  # type: ignore
            oauth_state.stale = False  # type: ignore
            oauth_state.user_id = user_id

            session.add(oauth_state)
            session.commit()

            parsed_uri = urlparse(str(oauth_state.redirect_uri))
            query_params = {
                k: ",".join(v) for k, v in parse_qs(parsed_uri.query).items()
            }
            query_params |= {
                "code": oauth_state.code,
                "state": state,
            }
            return urlunparse(parsed_uri._replace(query=urlencode(query_params)))

    @off_event_loop
    def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> Optional[AuthorizationCode]:
        """Load an authorization code."""
        # Log a SHA-prefix correlation id, never the raw code. Auth codes
        # are short-lived single-use credentials; whoever can grep the logs
        # can replay them otherwise.
        logger.info(f"Loading authorization code: id={token_id(authorization_code)}")
        with make_session() as session:
            auth_code = (
                session.query(OAuthState)
                .filter(OAuthState.code == authorization_code)
                .first()
            )
            if not auth_code:
                logger.error(
                    f"Invalid authorization code: id={token_id(authorization_code)}"
                )
                return None

            # RFC 6749 §4.1.3: verify the code was issued to THIS client
            if auth_code.client_id != client.client_id:
                logger.warning(
                    "Authorization code id=%s requested by client %r but issued to %r",
                    token_id(authorization_code),
                    client.client_id,
                    auth_code.client_id,
                )
                return None

            # RFC 6749 §4.1.2: auth codes MUST be short-lived ("a maximum
            # authorization code lifetime of 10 minutes is RECOMMENDED").
            # We pin to the same expires_at the row was issued with so a code
            # someone scraped from referer/logs/etc. can't outlive the login
            # window indefinitely.
            if auth_code.expires_at < now_naive_utc():
                logger.warning(
                    "Authorization code id=%s expired", token_id(authorization_code)
                )
                return None

            return AuthorizationCode(**auth_code.serialize(code=True))

    @raises_token_error
    @off_event_loop
    def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        """Exchange authorization code for tokens."""
        # Same redaction as load_authorization_code — never log the raw code.
        logger.info(
            f"Exchanging authorization code: id={token_id(authorization_code.code)}"
        )
        with make_session() as session:
            auth_code = (
                session.query(OAuthState)
                .filter(OAuthState.code == authorization_code.code)
                .first()
            )

            if not auth_code:
                logger.error(
                    f"Invalid authorization code: id={token_id(authorization_code.code)}"
                )
                raise GrantError("invalid_grant", "Invalid authorization code")

            # RFC 6749 §4.1.3: verify the code was issued to THIS client
            if auth_code.client_id != client.client_id:
                logger.warning(
                    "Authorization code id=%s exchange attempted by client %r but issued to %r",
                    token_id(authorization_code.code),
                    client.client_id,
                    auth_code.client_id,
                )
                raise GrantError(
                    "invalid_grant", "Authorization code not issued to this client"
                )

            # authorize() checked this redirect, but the code may predate the current rules.
            if client_redirects_refused(client):
                raise GrantError("invalid_grant", "This client's redirect URIs are not permitted")

            if not auth_code.user:
                logger.error(
                    f"No user found for auth code: id={token_id(authorization_code.code)}"
                )
                raise GrantError("invalid_grant", "Invalid authorization code")

            # RFC 6749 §4.1.2: enforce short lifetime on the exchange path
            # too — load_authorization_code already checks, but we re-check
            # here so callers that skip the load step still get the guarantee.
            if auth_code.expires_at < now_naive_utc():
                logger.warning(
                    "Authorization code id=%s expired",
                    token_id(authorization_code.code),
                )
                raise GrantError("invalid_grant", "Authorization code expired")

            # RFC 7636 PKCE defence-in-depth. The upstream MCP TokenHandler
            # already verifies SHA256(code_verifier) == code_challenge before
            # this method is called, but we fail-closed on an empty stored
            # code_challenge here too: if we ever load an AuthorizationCode
            # with an empty challenge (e.g. legacy row, future library
            # change), do NOT exchange it. authorize() now refuses to store
            # an empty challenge in the first place; this check guards the
            # bottom of the funnel.
            if not (authorization_code.code_challenge or "").strip():
                logger.warning(
                    "Authorization code id=%s has empty code_challenge — refusing exchange",
                    token_id(authorization_code.code),
                )
                raise GrantError(
                    "invalid_grant", "Authorization code is missing PKCE code_challenge"
                )

            # Extract data needed for token creation
            auth_code_id = auth_code.id
            user_id = auth_code.user.id
            client_id = auth_code.client_id
            scopes = authorization_code.scopes

            # Atomically invalidate: UPDATE … WHERE code=:code RETURNING id.
            # If two requests race, only one's WHERE clause matches (the other
            # already saw NULL). We keep the OAuthState row because
            # UserSession references it for client_id/scopes lookup in
            # load_access_token() — clearing the code is enough to prevent
            # replay. (CWE-367 single-use enforcement.)
            #
            # We also clear ``code_challenge`` so the row can't be re-used as
            # a PKCE oracle if a new ``code`` is ever forged into this id by
            # a future bug — defence in depth, cheap to do.
            consumed = session.execute(
                update(OAuthState)
                .where(
                    OAuthState.id == auth_code_id,
                    OAuthState.code == authorization_code.code,
                )
                .values(code=None, code_challenge=None)
                .returning(OAuthState.id)
            ).scalar_one_or_none()
            if consumed is None:
                logger.warning(
                    "Authorization code id=%s already consumed (race)",
                    token_id(authorization_code.code),
                )
                raise GrantError("invalid_grant", "Authorization code already used")
            session.commit()

            # Create token linked to the (now code-less) OAuthState
            token = make_token_from_data(
                session,
                oauth_state_id=auth_code_id,
                user_id=user_id,
                client_id=client_id,
                scopes=scopes,
            )
            logger.info(f"Exchanged authorization code for user {user_id}")

            return token

    @off_event_loop
    def load_access_token(self, token: str) -> Optional[FastMCPAccessToken]:
        """Load and validate an access token (or bot API key).

        Companion to :meth:`verify_token`; both share lookup + expiry +
        last-used bump via :func:`lookup_principal`. This
        method differs only in projecting OAuth-grant scopes (via
        :func:`resolve_session_scopes`) instead of system scopes.
        """
        with make_session() as session:
            principal = lookup_principal(token, session)
            if principal is None:
                return None

            if principal.user_session is not None:
                # OAuth-grant scopes path — what FastMCP checks at the
                # OAuth gate, NOT the system scopes that gate tool
                # visibility (those live on verify_token's path).
                client_id, scopes = resolve_session_scopes(
                    principal.user_session
                )
                return FastMCPAccessToken(
                    token=token,
                    client_id=client_id,
                    scopes=scopes,
                    expires_at=session_expires_at_unix(
                        principal.user_session
                    ),
                )

            # API key path — same scope source as verify_token, just
            # different return type.
            scopes = system_scopes(principal)
            logger.info(
                f"User {principal.user.name} (id={principal.user.id}) "
                f"authenticated via API key"
            )
            return FastMCPAccessToken(
                token=token,
                client_id=cast(
                    str, principal.user.name or principal.user.email
                ),
                scopes=scopes,
                expires_at=2147483647,  # Far future (2038)
            )

    @off_event_loop
    def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> Optional[RefreshToken]:
        """Load and validate a refresh token."""
        # client_id is optional on OAuthClientInformationFull (URL-based
        # client IDs may omit it); a client without one has no tokens.
        if client.client_id is None:
            return None

        with make_session() as session:
            now = now_naive_utc()

            # Query for the refresh token
            db_refresh_token = (
                session.query(OAuthRefreshToken)
                .filter(
                    OAuthRefreshToken.token_hash == hash_token(refresh_token),
                    OAuthRefreshToken.client_id == client.client_id,
                    OAuthRefreshToken.revoked == False,  # noqa: E712
                    OAuthRefreshToken.expires_at > now,
                )
                .first()
            )

            if not db_refresh_token:
                logger.error(
                    f"Invalid or expired refresh token: {token_id(refresh_token)}"
                )
                return None

            return RefreshToken(
                token=refresh_token,
                client_id=client.client_id,
                scopes=cast(list[str], db_refresh_token.scopes),
                expires_at=int(utc_timestamp(db_refresh_token.expires_at)),
            )

    @raises_token_error
    @off_event_loop
    def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        """Exchange refresh token for new access token (single-use rotation).

        OAuth 2.1 / RFC 6819 §5.2.2.3 mandates single-use refresh tokens with
        replay detection: a refresh token presented after it's already been
        used is assumed compromised, so we revoke the *entire token family*
        for that (user, client) pair.

        Steps:
          1. Look up the token without filtering on ``revoked`` so we can
             distinguish "never existed" from "already used".
          2. If the row is already revoked → replay attack assumed; revoke
             every other refresh token for the same user+client and delete
             their paired UserSessions, then refuse the exchange.
          3. Atomically flip ``revoked`` from False to True
             (``UPDATE ... WHERE revoked=False RETURNING id``). Race-losers
             see no row and are treated as replays too.
          4. Delete the paired access-token UserSession so the old access
             token is dead.
          5. Issue the replacement pair via ``make_token``.
        """
        with make_session() as session:
            # Load WITHOUT the revoked filter — we need to tell apart
            # "token never existed" (genuine bad token) from "token was
            # already used" (potential replay).
            db_refresh_token = (
                session.query(OAuthRefreshToken)
                .filter(
                    OAuthRefreshToken.token_hash == hash_token(refresh_token.token),
                    OAuthRefreshToken.client_id == client.client_id,
                )
                .first()
            )

            if not db_refresh_token:
                logger.error(f"Refresh token not found: {token_id(refresh_token.token)}")
                raise GrantError("invalid_grant", "Invalid refresh token")

            # Tokens granted before the redirect rules tightened would otherwise
            # outlive them: authorize() is the only other place they're checked.
            if client_redirects_refused(client):
                logger.warning("Refresh refused: client %s has a refused redirect URI", client.client_id)
                revoke_refresh_token_family(
                    session,
                    user_id=cast(int, db_refresh_token.user_id),
                    client_id=cast(str, db_refresh_token.client_id),
                )
                session.commit()
                raise GrantError("invalid_grant", "This client's redirect URIs are not permitted")

            # Replay detection (RFC 6819 §5.2.2.3): a revoked refresh token
            # presented again is treated as compromise — revoke the whole
            # family so any in-flight attacker copy is dead too.
            if cast(bool, db_refresh_token.revoked):
                logger.warning(
                    "Refresh token replay detected: id=%s user=%s client=%s — revoking family",
                    token_id(refresh_token.token),
                    db_refresh_token.user_id,
                    client.client_id,
                )
                revoke_refresh_token_family(
                    session,
                    user_id=cast(int, db_refresh_token.user_id),
                    client_id=cast(str, db_refresh_token.client_id),
                )
                session.commit()
                raise GrantError(
                    "invalid_grant", "Refresh token already used — token family revoked"
                )

            # Validate refresh token (expiry; also flips revoked=True if expired)
            validate_refresh_token(db_refresh_token)

            # Validate requested scopes are subset of original scopes
            original_scopes = set(cast(list[str], db_refresh_token.scopes))
            requested_scopes = set(scopes) if scopes else original_scopes

            if not requested_scopes.issubset(original_scopes):
                logger.error(
                    f"Requested scopes {requested_scopes} exceed original scopes {original_scopes}"
                )
                raise GrantError(
                    "invalid_scope", "Requested scopes exceed original authorization"
                )

            # Atomic single-use rotation. ``UPDATE … WHERE revoked=False
            # RETURNING id`` lets only one of N concurrent exchanges win.
            # The race-loser sees no row and is treated as a replay (per
            # RFC 6819 — be conservative when in doubt).
            consumed = session.execute(
                update(OAuthRefreshToken)
                .where(
                    OAuthRefreshToken.id == db_refresh_token.id,
                    OAuthRefreshToken.revoked == False,  # noqa: E712
                )
                .values(revoked=True)
                .returning(OAuthRefreshToken.id)
            ).scalar_one_or_none()
            if consumed is None:
                logger.warning(
                    "Refresh token race-lost: id=%s — revoking family as suspected replay",
                    token_id(refresh_token.token),
                )
                revoke_refresh_token_family(
                    session,
                    user_id=cast(int, db_refresh_token.user_id),
                    client_id=cast(str, db_refresh_token.client_id),
                )
                session.commit()
                raise GrantError(
                    "invalid_grant", "Refresh token already used — token family revoked"
                )

            # Kill the paired access-token session so the old access token
            # is dead the moment its refresh token is rotated. Without this,
            # an attacker who already has a copy of the access token can
            # keep using it for up to ACCESS_TOKEN_LIFETIME after the user
            # legitimately rotates.
            session.query(UserSession).filter(
                UserSession.id == db_refresh_token.access_token_session_id
            ).delete(synchronize_session=False)

            return make_token(session, db_refresh_token, scopes)

    async def revoke_token(self, token: FastMCPAccessToken | RefreshToken) -> None:
        """Token revocation isn't offered: the /revoke endpoint isn't mounted."""
        raise NotImplementedError

    def get_protected_resource_metadata(self) -> dict[str, Any]:
        """Return metadata about the protected resource."""
        return {
            "resource_server": settings.SERVER_URL,
            "scopes_supported": ALLOWED_SCOPES,
            "bearer_methods_supported": ["header"],
            "resource_documentation": f"{settings.SERVER_URL}/docs",
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_basic"],
            "refresh_token_rotation_enabled": True,
            "protected_resources": [
                {
                    "resource_uri": f"{settings.SERVER_URL}/mcp",
                    "scopes": RW_SCOPES,
                    "http_methods": ["POST", "GET"],
                },
                {
                    "resource_uri": f"{settings.SERVER_URL}/mcp/",
                    "scopes": RW_SCOPES,
                    "http_methods": ["POST", "GET"],
                },
            ],
        }
