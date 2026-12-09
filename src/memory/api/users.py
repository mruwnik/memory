"""API endpoints for User management."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import partial
from typing import Callable, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel, EmailStr, Field, TypeAdapter, ValidationError, field_validator
from sqlalchemy.orm import Session

from memory.agents.clock import reschedule_user
from memory.common import settings
from memory.common.db.connection import get_session
from memory.common.db.models import (
    APIKey,
    APIKeyType,
    BeeperAccount,
    BotUser,
    ExternalMCPServer,
    HumanUser,
    OAuthRefreshToken,
    User,
    UserSession,
)
from memory.common.db.models.slack import SlackUserCredentials
from memory.common.db.models.sources import GithubAccount, GoogleAccount
from memory.common.db.models.users import check_timezone, hash_password, hash_token, verify_password
from memory.common.rate_limit import check_rate_limit_spec
from memory.common.module_settings import enabled_modules
from memory.common.modules import MULTI_USER, scopes_hidden
from memory.common.scopes import (
    SCOPE_ADMIN,
    VALID_SCOPES,
    known_scopes,
    validate_scopes,
)
from memory.api.auth import (
    get_current_user,
    get_interactive_user,
    get_token,
    require_scope,
)
from memory.api.field_errors import field_error
from memory.common.access_control import credential_scopes, has_admin_scope, narrow_scopes
from memory.common.people import link_person_to_user
from memory.common.beeper import matrix_logout
from memory.common.mcp_oauth import revoke
from memory.parsers.google_drive import revoke_google_token
from memory.api.github_sources import hook_removal
from memory.api.slack import revocation_clients, revoke_tokens

logger = logging.getLogger(__name__)

# Valid API key types for validation (derived from APIKeyType constants)
VALID_KEY_TYPES = frozenset(APIKeyType.ALL_TYPES)

router = APIRouter(prefix="/api/users", tags=["users"], dependencies=[Depends(get_interactive_user)])


EMAIL_ADDRESS = TypeAdapter(EmailStr)


class UserCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    email: EmailStr
    password: str | None = Field(default=None, min_length=8, max_length=128)
    user_type: Literal["human", "bot"] = "human"
    scopes: list[str] = ["read"]


class UserUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    # Checked only when it changes: stored addresses EmailStr refuses (admin@localhost)
    # must not block edits of the user's other fields.
    email: str | None = None
    scopes: list[str] | None = None
    timezone: str | None = None
    # Required to change your own email, which password resets are sent to.
    current_password: str | None = Field(default=None, max_length=128)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, v: str | None) -> str | None:
        return v if v is None else check_timezone(v)


class PasswordChange(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=8, max_length=128)


class PasswordReset(BaseModel):
    new_password: str = Field(..., min_length=8, max_length=128)


MIN_PASSWORD_LENGTH = 8


def validate_password_strength(password: str) -> None:
    """Validate password meets minimum requirements."""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Password must be at least {MIN_PASSWORD_LENGTH} characters",
        )


class UserResponse(BaseModel):
    id: int
    name: str
    email: str
    user_type: str
    scopes: list[str]
    timezone: str
    api_key_count: int = 0
    created_at: str | None = None

    model_config = {"from_attributes": True}


def user_to_response(user: User) -> UserResponse:
    """Convert a User model to a response model."""
    key_count = sum(1 for k in (user.api_keys or []) if not k.revoked)

    return UserResponse(
        id=cast(int, user.id),
        name=cast(str, user.name),
        email=cast(str, user.email),
        user_type=cast(str, user.user_type),
        scopes=known_scopes(user.scopes),
        timezone=user.timezone,
        api_key_count=key_count,
    )


def require_self_or_admin(user_id: int, user: User) -> None:
    """Raise 403 unless ``user`` is either the target ``user_id`` or an admin.

    Centralises the standard self-or-admin authorisation check used
    across this module's endpoints. The previous implementation had
    five verbatim copies of ``if user_id != user.id and not
    has_admin_scope(user): raise HTTPException(403, ...)``, which is
    fertile ground for an audit-readability divergence (one site
    grows an extra check; the others don't).
    """
    if user_id != user.id and not has_admin_scope(user):
        raise HTTPException(status_code=403, detail="Insufficient permissions")


def authorize_user_self_or_admin(
    db: Session, user_id: int, user: User
) -> User:
    """Return the target ``User`` if caller is that user or an admin.

    Raises 403 if not authorised; 404 if the user does not exist.
    Convenience wrapper around :func:`require_self_or_admin` + a
    ``db.get(User, user_id)`` 404 fetch.
    """
    require_self_or_admin(user_id, user)
    target_user = db.get(User, user_id)
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")
    return target_user


def check_single_user(db: Session, enabled: frozenset[str]) -> None:
    """Refuse to boot a single-user install that has several humans, and warn if its one human can't do everything."""
    if MULTI_USER in enabled:
        return
    count = db.query(HumanUser).count()
    if count > 1:
        raise SystemExit(
            f"{count} human users exist; set ENABLE_MODULES=multi_user or remove users"
        )
    if count == 0:
        return
    human = db.query(HumanUser).one()
    if SCOPE_ADMIN not in (human.scopes or []):
        logger.warning(
            "The only human user, user_id=%s, lacks the * scope, so parts of this single-user install are out of reach",
            human.id,
        )


@router.get("")
def list_users(
    user: User = require_scope(SCOPE_ADMIN),
    db: Session = Depends(get_session),
) -> list[UserResponse]:
    """List all users. Requires admin:users scope."""
    users = db.query(User).all()
    return [user_to_response(u) for u in users]


@router.post("")
def create_user(
    data: UserCreate,
    user: User = require_scope(SCOPE_ADMIN),
    db: Session = Depends(get_session),
) -> UserResponse:
    """Create a new user. Requires admin:users scope."""
    # Check for duplicate email
    existing = db.query(User).filter(User.email == data.email).first()
    if existing:
        raise field_error(("body", "email"), "User with this email already exists")

    # Validate that all scopes are known
    invalid_scopes = validate_scopes(data.scopes)
    if invalid_scopes:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid scopes: {', '.join(invalid_scopes)}",
        )

    # Prevent scope escalation: only users with * scope can grant * scope
    user_scopes = user.scopes or []
    if SCOPE_ADMIN in data.scopes and SCOPE_ADMIN not in user_scopes:
        raise HTTPException(
            status_code=403,
            detail="Only users with full admin (*) scope can grant full admin scope",
        )

    if data.user_type == "human":
        if MULTI_USER not in enabled_modules() and db.query(HumanUser).count():
            raise HTTPException(
                status_code=403,
                detail="Only one human user is allowed; turn on the multi_user module in Server settings for more",
            )
        if not data.password:
            raise HTTPException(status_code=400, detail="Password is required for human users")
        validate_password_strength(data.password)
        new_user = HumanUser.create_with_password(
            email=data.email,
            name=data.name,
            password=data.password,
        )
        new_user.scopes = data.scopes
    else:
        new_user = BotUser(email=data.email, name=data.name)
        new_user.scopes = data.scopes

    db.add(new_user)
    # Catch the TOCTOU race: two concurrent admin POSTs with the same
    # email both pass the existence check above, then one commit() lands
    # and the other raises IntegrityError. Convert to a clean 400 so the
    # second admin sees the same UX as the early-existence path.
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise field_error(("body", "email"), "User with this email already exists")
    db.refresh(new_user)

    # Auto-link to Person record if one exists with matching email
    link_person_to_user(db, new_user)

    return user_to_response(new_user)


@router.get("/me")
def get_current_user_details(
    user: User = Depends(get_current_user),
) -> UserResponse:
    """Get current user's details."""
    return user_to_response(user)


class ScopeResponse(BaseModel):
    """Response model for scope information."""

    value: str
    label: str
    description: str
    category: str


@router.get("/scopes")
def list_available_scopes(
    user: User = require_scope(SCOPE_ADMIN),
) -> list[ScopeResponse]:
    """List all available scopes. Requires admin:users scope."""
    hidden = scopes_hidden(enabled_modules())
    return [ScopeResponse(**scope) for scope in VALID_SCOPES if scope["value"] not in hidden]


@router.get("/api-key-types")
def list_api_key_types() -> list[str]:
    """The key types an API key can be created with."""
    return list(APIKeyType.ALL_TYPES)


@router.patch("/{user_id}")
def update_user(
    user_id: int,
    updates: UserUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> UserResponse:
    """Update a user. Admins can update any user, others can only update their own
    name/email/timezone. Changing your own email needs your current password."""
    is_admin = has_admin_scope(user)

    target_user = authorize_user_self_or_admin(db, user_id, user)

    if updates.name is not None:
        target_user.name = updates.name

    if updates.email is not None and updates.email != target_user.email:
        try:
            EMAIL_ADDRESS.validate_python(updates.email)
        except ValidationError:
            raise HTTPException(status_code=422, detail="Not an email address")
        if target_user.id == user.id:
            require_current_password(db, user, updates.current_password)
        # Check for duplicate email
        existing = db.query(User).filter(User.email == updates.email, User.id != user_id).first()
        if existing:
            raise HTTPException(status_code=400, detail="Email already in use")
        target_user.email = updates.email

    if updates.timezone is not None and updates.timezone != target_user.timezone:
        target_user.timezone = updates.timezone
        reschedule_user(db, target_user.id, updates.timezone)

    # Only admins can update scopes
    if updates.scopes is not None:
        if not is_admin:
            raise HTTPException(status_code=403, detail="Only admins can modify scopes")

        # Validate that all scopes are known
        invalid_scopes = validate_scopes(updates.scopes)
        if invalid_scopes:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid scopes: {', '.join(invalid_scopes)}",
            )

        # Prevent scope escalation: only users with * scope can grant * scope
        user_scopes = user.scopes or []
        if SCOPE_ADMIN in updates.scopes and SCOPE_ADMIN not in user_scopes:
            raise HTTPException(
                status_code=403,
                detail="Only users with full admin (*) scope can grant full admin scope",
            )

        # Dropping your own * would lock you out of user management with no one to restore it
        if target_user.id == user.id and SCOPE_ADMIN in user_scopes and SCOPE_ADMIN not in updates.scopes:
            raise HTTPException(status_code=400, detail="You can't remove your own full admin (*) scope")

        target_user.scopes = updates.scopes

    db.commit()
    db.refresh(target_user)

    return user_to_response(target_user)


def log_out_beeper(homeserver: str, token: str) -> bool:
    asyncio.run(matrix_logout(homeserver, token))
    return True


def revoke_mcp_server(server: ExternalMCPServer) -> bool:
    return asyncio.run(revoke(server))


def grant_revocations(db: Session, user_id: int) -> list[Callable[[], bool]]:
    """What revokes each grant the user gave a provider, gathered before the
    delete: the cascade drops the rows that hold the tokens."""
    slack = revocation_clients(db.query(SlackUserCredentials).filter_by(user_id=user_id).all())
    google = [a.refresh_token or a.access_token for a in db.query(GoogleAccount).filter_by(user_id=user_id)]
    github = [
        hook_removal(a, a.repos if a.webhook_secret else [])
        for a in db.query(GithubAccount).filter_by(user_id=user_id)
    ]
    beeper = [(a.homeserver, a.token) for a in db.query(BeeperAccount).filter_by(created_by_user_id=user_id)]
    servers = db.query(ExternalMCPServer).filter_by(user_id=user_id).all()
    for server in servers:
        # Kept readable after the commit removes the row.
        db.expunge(server)
    return [
        partial(revoke_tokens, slack),
        *[partial(revoke_google_token, token) for token in google if token],
        *github,
        *[partial(log_out_beeper, hs, token) for hs, token in beeper if hs and token],
        *[partial(revoke_mcp_server, server) for server in servers],
    ]


def revoke_safely(revocation: Callable[[], bool]) -> bool:
    try:
        return revocation()
    except Exception:
        logger.exception("revoking a deleted user's grant failed")
        return False


@router.delete("/{user_id}")
def delete_user(
    user_id: int,
    user: User = require_scope(SCOPE_ADMIN),
    db: Session = Depends(get_session),
):
    """Delete a user, then revoke (best effort) the grants they gave providers:
    Slack and Google tokens, GitHub webhooks, Beeper sign-in and external MCP
    tokens. grants_revoked says whether every revocation went through.
    Requires admin:users scope."""
    if user_id == user.id:
        raise HTTPException(status_code=400, detail="Cannot delete yourself")

    target_user = db.get(User, user_id)
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")

    revocations = grant_revocations(db, user_id)
    db.delete(target_user)
    db.commit()
    # After the commit, best effort: a provider being down never blocks the offboarding.
    revoked = [revoke_safely(revocation) for revocation in revocations]

    return {"status": "deleted", "grants_revoked": all(revoked)}


def revoke_user_credentials(
    db: Session, user_id: int, keep_session_token: str | None = None
) -> tuple[int, int]:
    """Invalidate a user's other sessions and OAuth refresh tokens.

    Called after a password change or admin reset so a stolen
    cookie/refresh token can't outlive the rotation. ``keep_session_token``
    optionally preserves a single session row (used by the self-change
    flow so the user isn't logged out of the tab they're using to change
    their password).

    Returns ``(deleted_sessions, revoked_refresh_tokens)``.

    NOTE: API keys are deliberately *not* revoked here. They tend to be
    long-lived integration credentials with their own rotation cadence;
    a password rotation shouldn't silently break Discord/Slack/MCP
    integrations. Operators who want to revoke keys after a password
    reset should use the API-key endpoints explicitly.
    """
    session_query = db.query(UserSession).filter(UserSession.user_id == user_id)
    if keep_session_token is not None:
        session_query = session_query.filter(UserSession.id != hash_token(keep_session_token))
    sessions_deleted = session_query.delete(synchronize_session=False)

    refresh_revoked = (
        db.query(OAuthRefreshToken)
        .filter(
            OAuthRefreshToken.user_id == user_id,
            OAuthRefreshToken.revoked.is_(False),
        )
        .update({"revoked": True}, synchronize_session=False)
    )
    return sessions_deleted, refresh_revoked


def require_current_password(db: Session, user: User, password: str | None) -> None:
    """Refuse unless ``password`` is ``user``'s current one, rate-limited per user so
    a stolen session can't guess it."""
    if not check_rate_limit_spec(f"change_password:user:{user.id}", settings.API_RATE_LIMIT_AUTH):
        raise HTTPException(status_code=429, detail="Too many attempts. Please wait and try again.")
    human_user = db.get(HumanUser, user.id)
    password_hash = human_user.password_hash if human_user else None
    if not password or not password_hash or not verify_password(password, password_hash):
        raise HTTPException(status_code=400, detail="Current password is incorrect")


@router.post("/me/change-password")
def change_password(
    data: PasswordChange,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_session),
):
    """Change current user's password. Requires current password verification."""
    if user.user_type != "human":
        raise HTTPException(status_code=400, detail="Only human users can change passwords")

    require_current_password(db, user, data.current_password)

    validate_password_strength(data.new_password)
    db.get_one(HumanUser, user.id).password_hash = hash_password(data.new_password)

    # Revoke other credentials so a stolen session/refresh-token doesn't
    # survive the rotation. Keep the *current* session (the tab the user is
    # actively using to change their password); they'll keep working.
    current_session_token = get_token(request)
    revoke_user_credentials(db, cast(int, user.id), keep_session_token=current_session_token)
    db.commit()

    return {"status": "password_changed"}


@router.post("/{user_id}/reset-password")
def reset_password(
    user_id: int,
    data: PasswordReset,
    user: User = require_scope(SCOPE_ADMIN),
    db: Session = Depends(get_session),
):
    """Reset another user's password (admin only). Does not require current password."""
    # Without a current-password check this would let any admin credential
    # lock out its own account; changing your own goes through change-password.
    if user_id == user.id:
        raise HTTPException(status_code=400, detail="Use change-password for your own account")
    # Must fetch as HumanUser to access password_hash
    human_user = db.get(HumanUser, user_id)
    if not human_user:
        raise HTTPException(status_code=404, detail="User not found")

    validate_password_strength(data.new_password)
    human_user.password_hash = hash_password(data.new_password)

    # Admin reset is the "lock the account" path — revoke EVERY session and
    # refresh token (no keep_session_token). The target user will need to log
    # back in everywhere with the new password.
    revoke_user_credentials(db, user_id)
    db.commit()

    return {"status": "password_reset"}


# --- API Key Management ---


class APIKeyCreate(BaseModel):
    """Request model for creating a new API key."""

    name: str | None = None
    key_type: str = APIKeyType.INTERNAL
    scopes: list[str] | None = None
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)
    # Revokes the user's live keys of the same name: the one being replaced
    revoke_existing: bool = False
    agent_max_run_cost_usd: Decimal | None = Field(
        default=None, gt=0, max_digits=12, decimal_places=6
    )
    agent_max_daily_cost_usd: Decimal | None = Field(
        default=None, gt=0, max_digits=12, decimal_places=6
    )

    @field_validator("key_type")
    @classmethod
    def validate_key_type(cls, v: str) -> str:
        if v not in VALID_KEY_TYPES:
            raise ValueError(f"Invalid key_type. Must be one of: {', '.join(sorted(VALID_KEY_TYPES))}")
        return v


class APIKeyResponse(BaseModel):
    """Response model for API key details (excludes the actual key)."""

    id: int
    name: str | None
    key_type: str
    scopes: list[str] | None
    created_at: str | None
    expires_at: str | None
    last_used_at: str | None
    revoked: bool
    key_preview: str
    agent_max_run_cost_usd: str | None = None
    agent_max_daily_cost_usd: str | None = None

    model_config = {"from_attributes": True}


class APIKeyCreateResponse(APIKeyResponse):
    """Response model for newly created API key (includes the key once)."""

    key: str


def api_key_to_response(key: APIKey) -> APIKeyResponse:
    """Convert an APIKey model to a response model."""
    data = key.serialize()
    return APIKeyResponse(**{**data, "scopes": None if key.scopes is None else known_scopes(key.scopes)})


# API Key Management Endpoints
# All key management is done via /{user_id}/api-keys endpoints.
# Users can access their own keys, admins can access any user's keys.


@router.get("/{user_id}/api-keys")
def list_user_api_keys(
    user_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_session),
) -> list[APIKeyResponse]:
    """List all API keys for a user. Admins can list any user's keys."""
    authorize_user_self_or_admin(db, user_id, user)

    keys = db.query(APIKey).filter(APIKey.user_id == user_id).all()
    return [api_key_to_response(k) for k in keys]


def scopes_beyond(holder: User, requested: list[str]) -> list[str]:
    """The requested scopes ``holder`` does not have."""
    allowed = narrow_scopes(credential_scopes(holder, None), requested)
    return sorted(set(requested) - set(allowed))


@router.post("/{user_id}/api-keys")
def create_user_api_key(
    user_id: int,
    data: APIKeyCreate,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> APIKeyCreateResponse:
    """Create an API key for a user. Admins can create keys for any user. Only a
    login to the web UI can create keys: API keys, agent runs and other OAuth
    clients (MCP connectors) can't."""
    authorize_user_self_or_admin(db, user_id, user)

    requested_scopes = data.scopes or []

    # Validate scope strings against known scopes
    if requested_scopes:
        invalid_scopes = validate_scopes(requested_scopes)
        if invalid_scopes:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid scopes: {', '.join(invalid_scopes)}",
            )

        # A key can't carry what its granter lacks, nor what its user lacks
        # (credential_scopes would drop it at use anyway).
        if disallowed := scopes_beyond(user, requested_scopes):
            raise HTTPException(
                status_code=403,
                detail=f"Cannot grant scopes you do not possess: {', '.join(disallowed)}",
            )
        if disallowed := scopes_beyond(db.get_one(User, user_id), requested_scopes):
            raise HTTPException(
                status_code=400,
                detail=f"The user does not have these scopes: {', '.join(disallowed)}",
            )

    expires_at = None
    if data.expires_in_days is not None:
        expires_at = datetime.now(timezone.utc) + timedelta(days=data.expires_in_days)

    # Serialize rotations on a stable row, including when the user has no keys.
    db.query(User).filter(User.id == user_id).with_for_update().one()
    if data.revoke_existing:
        db.query(APIKey).filter(
            APIKey.user_id == user_id,
            APIKey.name.is_not_distinct_from(data.name),
            APIKey.revoked.is_(False),
        ).update({APIKey.revoked: True}, synchronize_session="fetch")

    api_key = APIKey.create(
        user_id=user_id,
        key_type=data.key_type,
        name=data.name,
        scopes=data.scopes,
        expires_at=expires_at,
    )
    api_key.agent_max_run_cost_usd = data.agent_max_run_cost_usd
    api_key.agent_max_daily_cost_usd = data.agent_max_daily_cost_usd
    db.add(api_key)
    db.commit()
    db.refresh(api_key)

    response_data = api_key.serialize()
    response_data["key"] = api_key.key
    return APIKeyCreateResponse(**response_data)


@router.delete("/{user_id}/api-keys/{key_id}")
def revoke_user_api_key(
    user_id: int,
    key_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_session),
):
    """Revoke (soft-delete) an API key. Users can revoke their own, admins can revoke any."""
    require_self_or_admin(user_id, user)

    api_key = db.get(APIKey, key_id)
    if not api_key or api_key.user_id != user_id:
        raise HTTPException(status_code=404, detail="API key not found")

    api_key.revoked = True
    db.commit()

    return {"status": "revoked"}
