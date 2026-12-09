from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest
from google.oauth2.credentials import Credentials

from memory.common.db.models.sources import GoogleAccount
from memory.parsers import google_drive as google_drive_parser
from memory.parsers.google_drive import refresh_credentials


def fake_refresh(credentials: Credentials, request) -> None:
    credentials.token = "new-token"
    credentials.expiry = datetime(2030, 1, 1, 12, 0)


@pytest.mark.parametrize(
    "expires_in, token",
    [
        (timedelta(hours=-1), "new-token"),
        (timedelta(hours=1), "old-token"),
    ],
)
def test_refresh_credentials_refreshes_and_stores_an_expired_token(
    db_session, test_user, expires_in, token
):
    account = GoogleAccount(
        name="Google",
        email="g@example.com",
        access_token="old-token",
        refresh_token="refresh",
        token_expires_at=datetime.now(timezone.utc) + expires_in,
        scopes=[],
        active=True,
        user_id=test_user.id,
    )
    db_session.add(account)
    db_session.commit()

    with patch.object(Credentials, "refresh", fake_refresh):
        credentials = refresh_credentials(account, db_session)

    db_session.expire_all()
    stored = db_session.get(GoogleAccount, account.id)
    assert (credentials.token, stored.access_token) == (token, token)


def google_down():
    raise httpx.ConnectError("down")


@pytest.mark.parametrize(
    "reply, revoked",
    [
        (lambda: httpx.Response(200), True),
        # Already revoked or expired: the grant is gone either way.
        (lambda: httpx.Response(400, json={"error": "invalid_token"}), True),
        (lambda: httpx.Response(400, json={"error": "unsupported_token_type"}), False),
        (lambda: httpx.Response(503), False),
        (google_down, False),
    ],
)
def test_revoke_google_token_says_whether_the_grant_is_gone(monkeypatch, reply, revoked):
    sent = []

    def handler(request):
        sent.append(request.content)
        return reply()

    monkeypatch.setattr(
        google_drive_parser, "public_sync_http_client", lambda **_: httpx.Client(transport=httpx.MockTransport(handler))
    )

    assert google_drive_parser.revoke_google_token("refresh-1") is revoked
    assert sent == [b"token=refresh-1"]
