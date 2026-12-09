"""Generic OAuth2 client utilities for CSRF state management.

This module provides reusable functions for OAuth2 client flows:
- Random state generation for CSRF protection
- Database-backed, user-bound, one-time state storage and validation

Provider-specific logic (authorization URLs, token exchange, response parsing)
remains in the respective API modules (slack.py, google_drive.py, etc.).
"""

import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete
from sqlalchemy.orm import Session

from memory.common.db.models import OAuthClientState

logger = logging.getLogger(__name__)


def log_corr_id(value: str | None) -> str:
    """Build a stable, non-reversible correlation id for logging secret values.

    Returns the first 8 hex chars of SHA256(value). Two log lines for the
    same secret produce the same correlation id (so traces can be joined
    across components), but the id is computationally infeasible to invert,
    so an operator with log access cannot recover the secret.

    Used for OAuth `state`, signed_state, OAuth `code`, and similar values
    that must not reach logs (CWE-532). For non-secret values pass them in directly.
    """
    if not value:
        return "<empty>"
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:8]


def generate_state() -> str:
    """Generate a cryptographically secure random state string."""
    return secrets.token_urlsafe(32)


def store_state(
    db: Session,
    state: str,
    provider: str,
    user_id: int,
    expires_minutes: int = 10,
) -> OAuthClientState:
    """Store OAuth state in database for CSRF validation.

    Args:
        db: Database session
        state: The state string (unsigned)
        provider: OAuth provider name (e.g., "slack", "google")
        user_id: User initiating the OAuth flow
        expires_minutes: State validity period (default 10 minutes)

    Returns:
        Created OAuthClientState record
    """
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=expires_minutes)
    logger.info(
        f"Storing OAuth state: provider={provider}, user_id={user_id}, "
        f"state_corr={log_corr_id(state)}, expires_at={expires_at.isoformat()}"
    )
    oauth_state = OAuthClientState(
        state=state,
        provider=provider,
        user_id=user_id,
        expires_at=expires_at,
    )
    db.add(oauth_state)
    db.commit()
    logger.info(f"OAuth state stored successfully: id={oauth_state.id}")
    return oauth_state


def consume_state(db: Session, state: str, provider: str, user_id: int) -> bool:
    """Whether ``state`` is a live state ``provider`` issued to ``user_id``; consumes it.

    A single ``DELETE ... RETURNING`` claims the row, so of two concurrent callbacks
    only one succeeds. Another user's state is left alone, so whoever learns it
    can't spend it for the user it was issued to.
    """
    expires_at = db.execute(
        delete(OAuthClientState)
        .where(
            OAuthClientState.state == state,
            OAuthClientState.provider == provider,
            OAuthClientState.user_id == user_id,
        )
        .returning(OAuthClientState.expires_at)
    ).scalar()
    db.commit()

    if expires_at is None:
        # Log a count rather than the in-flight states, which would be an oracle
        # for anyone reading logs (CWE-532).
        active_count = db.query(OAuthClientState).filter(OAuthClientState.provider == provider).count()
        logger.warning(
            f"State not found for user {user_id}: state_corr={log_corr_id(state)}, "
            f"provider={provider}, active_states_for_provider={active_count}"
        )
        return False
    if expires_at < datetime.now(timezone.utc):
        logger.warning(f"State expired: user_id={user_id}, expires_at={expires_at.isoformat()}")
        return False
    logger.info(f"State validated and consumed: user_id={user_id}")
    return True
