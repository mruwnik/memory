"""Rotating Slack user tokens are refreshed before they expire."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from memory.common.db.models import User
from memory.common.db.models.slack import SlackApp, SlackUserCredentials, SlackWorkspace
from memory.workers.tasks import slack

NOW = datetime.now(timezone.utc)
SOON = NOW + timedelta(minutes=20)
LATER = NOW + timedelta(hours=6)
PAST = NOW - timedelta(hours=2)


def add_credential(
    db_session, n: int, expires_at, refresh_token: str | None = "xoxe-1-old"
):
    user = User(name=f"U{n}", email=f"u{n}@example.com", password_hash="x")
    app = SlackApp(client_id=f"client.{n}", name=f"App {n}", setup_state="live")
    app.client_secret = "secret"
    workspace = SlackWorkspace(id=f"T{n:08d}", name=f"W{n}")
    db_session.add_all([user, app, workspace])
    db_session.flush()
    creds = SlackUserCredentials(
        slack_app_id=app.id, workspace_id=workspace.id, user_id=user.id
    )
    creds.access_token = "xoxe.xoxp-old"
    creds.refresh_token = refresh_token
    creds.token_expires_at = expires_at
    db_session.add(creds)
    db_session.commit()
    return creds


def serve(monkeypatch, reply):
    """Answers every token request with `reply(request)`; returns the requests seen."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return reply(request)

    monkeypatch.setattr(
        slack,
        "public_sync_http_client",
        lambda **_: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return seen


REFRESHED = {
    "ok": True,
    "access_token": "xoxe.xoxp-new",
    "refresh_token": "xoxe-1-new",
    "expires_in": 43200,
    "token_type": "user",
}


@pytest.mark.parametrize("expires_at", [SOON, PAST])
def test_expiring_token_is_rotated_and_stored(db_session, monkeypatch, expires_at):
    creds = add_credential(db_session, 1, expires_at)
    seen = serve(monkeypatch, lambda _: httpx.Response(200, json=REFRESHED))

    slack.refresh_slack_tokens()

    db_session.refresh(creds)
    sent = dict(httpx.QueryParams(seen[0].content.decode()))
    assert sent == {
        "client_id": "client.1",
        "client_secret": "secret",
        "grant_type": "refresh_token",
        "refresh_token": "xoxe-1-old",
    }
    assert (creds.access_token, creds.refresh_token, creds.is_usable()) == (
        "xoxe.xoxp-new",
        "xoxe-1-new",
        True,
    )
    assert creds.token_expires_at and creds.token_expires_at > NOW + timedelta(hours=11)


@pytest.mark.parametrize(
    "expires_at, refresh_token",
    [(LATER, "xoxe-1-old"), (SOON, None), (None, "xoxe-1-old")],
)
def test_tokens_not_due_or_without_rotation_are_left_alone(
    db_session, monkeypatch, expires_at, refresh_token
):
    add_credential(db_session, 1, expires_at, refresh_token)
    seen = serve(monkeypatch, lambda _: httpx.Response(200, json=REFRESHED))

    slack.refresh_slack_tokens()

    assert seen == []


@pytest.mark.parametrize(
    "reply, refresh_token",
    [
        (
            httpx.Response(200, json={"ok": False, "error": "invalid_refresh_token"}),
            None,
        ),
        (httpx.Response(200, json={"ok": False, "error": "token_revoked"}), None),
        (httpx.Response(200, json={"ok": False, "error": "ratelimited"}), "xoxe-1-old"),
        (httpx.Response(503, text="<html>"), "xoxe-1-old"),
        (httpx.Response(200, json={**REFRESHED, "token_type": "bot"}), "xoxe-1-old"),
    ],
)
def test_failed_refresh_keeps_the_token_unless_slack_says_it_is_dead(
    db_session, monkeypatch, reply, refresh_token
):
    creds = add_credential(db_session, 1, SOON)
    serve(monkeypatch, lambda _: reply)

    slack.refresh_slack_tokens()

    db_session.refresh(creds)
    assert (creds.access_token, creds.refresh_token) == ("xoxe.xoxp-old", refresh_token)


def test_reply_under_authed_user_is_read(db_session, monkeypatch):
    creds = add_credential(db_session, 1, SOON)
    reply = {
        "ok": True,
        "authed_user": {k: v for k, v in REFRESHED.items() if k != "ok"},
    }
    serve(monkeypatch, lambda _: httpx.Response(200, json=reply))

    slack.refresh_slack_tokens()

    db_session.refresh(creds)
    assert creds.refresh_token == "xoxe-1-new"


def test_one_failure_does_not_stop_the_others(db_session, monkeypatch):
    first, second = (
        add_credential(db_session, 1, SOON),
        add_credential(db_session, 2, SOON),
    )

    def reply(request: httpx.Request) -> httpx.Response:
        if b"client.1" in request.content:
            raise httpx.ConnectError("down")
        return httpx.Response(200, json=REFRESHED)

    serve(monkeypatch, reply)

    slack.refresh_slack_tokens()

    db_session.refresh(first)
    db_session.refresh(second)
    assert (first.refresh_token, second.refresh_token) == ("xoxe-1-old", "xoxe-1-new")
