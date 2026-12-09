"""Tests for memory.common.oauth_client (OAuth CSRF state helpers).

Most of the test surface here is the logging-discipline guarantees
introduced by SECURITY/MED 7c02ac7c (CWE-532). The functional behavior
of state generation and consumption is also exercised.
"""

from datetime import datetime, timedelta, timezone

import pytest

from memory.common.db.models import OAuthClientState, User
from memory.common.oauth_client import (
    consume_state,
    generate_state,
    log_corr_id,
    store_state,
)


@pytest.fixture
def oauth_user(db_session):
    user = User(
        name="OAuth User",
        email="oauth@example.com",
        password_hash="bcrypt_hash_placeholder",
    )
    db_session.add(user)
    db_session.commit()
    return user


# ---------------------------------------------------------------------------
# log_corr_id — non-reversible correlation IDs for sensitive values
# ---------------------------------------------------------------------------


def test_log_corr_id_is_deterministic():
    """Same input → same correlation id; useful for joining log lines."""
    assert log_corr_id("hello") == log_corr_id("hello")


def test_log_corr_id_differs_for_different_inputs():
    assert log_corr_id("a") != log_corr_id("b")


def test_log_corr_id_handles_empty():
    assert log_corr_id("") == "<empty>"
    assert log_corr_id(None) == "<empty>"


def test_log_corr_id_does_not_leak_input():
    """The id is a SHA256 prefix — must not contain any prefix of the input."""
    secret = "supersecret_state_value_with_characteristic_substring"
    cid = log_corr_id(secret)
    # No 4-char window of the secret appears in the correlation id.
    for i in range(len(secret) - 4):
        window = secret[i : i + 4]
        # Allow accidental hex coincidence, but the secret has chars outside
        # [0-9a-f] so any window with non-hex chars must not appear.
        if any(c not in "0123456789abcdef" for c in window.lower()):
            assert window not in cid


def test_log_corr_id_is_short_and_hex():
    cid = log_corr_id("any-state-value")
    assert len(cid) == 8
    assert all(c in "0123456789abcdef" for c in cid)


# ---------------------------------------------------------------------------
# Logging-discipline regressions (CWE-532): state values must not appear in logs
# ---------------------------------------------------------------------------


def test_validate_state_does_not_enumerate_active_states(db_session, oauth_user, caplog):
    """Previously: a missed-lookup logged ALL active state prefixes for the
    provider — an enumeration oracle. Now we log only the missing value's
    correlation id and an active-state count.
    """
    # Seed three in-flight legitimate states.
    legitimate_states = [generate_state() for _ in range(3)]
    for s in legitimate_states:
        store_state(db_session, s, "slack", oauth_user.id)

    with caplog.at_level("WARNING", logger="memory.common.oauth_client"):
        result = consume_state(db_session, "no-such-state", "slack", oauth_user.id)

    assert result is False
    full_log = "\n".join(record.getMessage() for record in caplog.records)

    # No legitimate state value (or any prefix of it) appears in the logs.
    for s in legitimate_states:
        assert s not in full_log, "Active state values must not appear in logs"
        assert s[:8] not in full_log, "Even short prefixes leak — must not appear"

    # The active-states count IS logged (useful for ops, no info leak).
    assert "active_states_for_provider=3" in full_log


def test_validate_state_logs_missing_value_as_corr_id_only(db_session, oauth_user, caplog):
    """The missing-state's value should appear only as a correlation id."""
    bogus_state = "thiswillnotmatch"

    with caplog.at_level("WARNING", logger="memory.common.oauth_client"):
        result = consume_state(db_session, bogus_state, "slack", oauth_user.id)

    assert result is False
    full_log = "\n".join(record.getMessage() for record in caplog.records)

    # The raw state must NOT appear.
    assert bogus_state not in full_log
    # But its correlation id MUST appear (so two reports of the same bad
    # state can be correlated by an operator).
    assert log_corr_id(bogus_state) in full_log


def test_store_state_logs_corr_id_only(db_session, oauth_user, caplog):
    """store_state previously logged state[:16] of the unsigned state.
    Now it should log only a correlation id.
    """
    state = generate_state()
    with caplog.at_level("INFO", logger="memory.common.oauth_client"):
        store_state(db_session, state, "slack", oauth_user.id)

    full_log = "\n".join(record.getMessage() for record in caplog.records)
    assert state not in full_log
    assert state[:16] not in full_log
    assert log_corr_id(state) in full_log


# ---------------------------------------------------------------------------
# Functional sanity (existing behavior, not regression-prone but worth pinning)
# ---------------------------------------------------------------------------


def test_consume_state_happy_path(db_session, oauth_user):
    state = generate_state()
    store_state(db_session, state, "slack", oauth_user.id)

    assert consume_state(db_session, state, "slack", oauth_user.id) is True
    # One-time use: the row is gone, so a replay fails.
    assert db_session.query(OAuthClientState).filter_by(state=state).all() == []
    assert consume_state(db_session, state, "slack", oauth_user.id) is False


def test_another_users_state_is_refused_and_left_for_them(db_session, oauth_user):
    state = generate_state()
    store_state(db_session, state, "slack", oauth_user.id)

    assert consume_state(db_session, state, "slack", oauth_user.id + 9999) is False
    assert consume_state(db_session, state, "slack", oauth_user.id) is True


def test_consume_state_refuses_and_removes_an_expired_state(db_session, oauth_user):
    state = generate_state()
    db_session.add(
        OAuthClientState(
            state=state,
            provider="slack",
            user_id=oauth_user.id,
            expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        )
    )
    db_session.commit()

    assert consume_state(db_session, state, "slack", oauth_user.id) is False
    assert db_session.query(OAuthClientState).filter_by(state=state).count() == 0
