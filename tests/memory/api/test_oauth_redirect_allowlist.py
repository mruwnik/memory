"""Which redirect URIs an OAuth client may register and be sent back to."""

import pytest

from memory.common import settings
from memory.common.settings import build_redirect_allowlist
from tests.memory.api.test_oauth_clients import register_client, registration


@pytest.fixture
def default_redirect_allowlist(monkeypatch):
    monkeypatch.setattr(
        settings, "OAUTH_REDIRECT_URI_ALLOWLIST", build_redirect_allowlist("", settings.SERVER_URL)
    )


@pytest.mark.parametrize(
    "redirect_uri, status",
    [
        ("https://claude.ai/api/mcp/auth_callback", 201),
        ("https://claude.com/api/mcp/auth_callback", 201),
        ("https://chatgpt.com/connector_platform_oauth_redirect", 201),
        ("https://chatgpt.com/connector/oauth/AbC_12-x", 201),
        ("http://localhost:57573/callback", 201),
        ("http://127.0.0.1:49152/cb", 201),
        ("https://claude.ai/public/artifacts/abc", 400),
        ("https://claude.ai/api/mcp/auth_callback/extra", 400),
        ("https://claude.ai/api/mcp/auth_callback?next=/x", 400),
        ("https://claude.ai/api/mcp/auth_callback/../../public/x", 400),
        ("https://claude.ai/api/mcp/auth_callback/%2e%2e/x", 400),
        ("https://claude.ai:8443/api/mcp/auth_callback", 400),
        ("https://chatgpt.com/share/abc", 400),
        ("https://chatgpt.com/connector/oauth/a/b", 400),
        ("https://chatgpt.com/connector/oauth/..", 400),
        ("https://chatgpt.com/connector/oauth/%2e%2e", 400),
        ("https://chatgpt.com/connector/oauth/", 400),
        ("https://chatgpt.com/connector/oauth/abc?x=1", 400),
        ("https://grok.com/anything", 400),
    ],
)
def test_registration_allows_only_the_hosted_connectors_callbacks(
    client, default_redirect_allowlist, redirect_uri, status
):
    response = client.post("/register", json=registration(redirect_uri))

    assert response.status_code == status, response.text


def test_operator_listed_origin_allows_any_path_on_it(client, monkeypatch):
    monkeypatch.setattr(
        settings, "OAUTH_REDIRECT_URI_ALLOWLIST", build_redirect_allowlist("https://grok.com", settings.SERVER_URL)
    )

    response = client.post("/register", json=registration("https://grok.com/some/callback"))

    assert response.status_code == 201, response.text


def test_authorize_refuses_stored_client_off_the_allowlist(client, db_session, default_redirect_allowlist):
    redirect = "https://claude.ai/public/artifacts/abc"
    client_id = register_client(db_session, redirect)
    db_session.commit()

    response = client.get(
        "/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": redirect,
            "response_type": "code",
            "code_challenge": "x" * 43,
            "code_challenge_method": "S256",
            "state": "s",
        },
        follow_redirects=False,
    )

    assert "/oauth/login" not in response.headers.get("location", "")
    assert "error=unauthorized_client" in response.headers["location"]
