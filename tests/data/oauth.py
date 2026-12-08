"""OAuth clients, authorizations and tokens as the provider would make them."""

import uuid
from datetime import datetime, timedelta, timezone

from memory.api.MCP.oauth_provider import make_token_from_data
from memory.common import settings
from memory.common.db.models.users import OAuthClientInformation, OAuthState

THIRD_PARTY = "https://claude.ai/api/mcp/auth_callback"


def web_ui_redirect() -> str:
    return settings.SERVER_URL.rstrip("/") + "/"


def register_client(db_session, redirect_uri: str, name: str = "Some Client") -> str:
    client_id = uuid.uuid4().hex
    db_session.add(
        OAuthClientInformation(
            client_id=client_id,
            client_id_issued_at=0,
            redirect_uris=[redirect_uri],
            token_endpoint_auth_method="none",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope="read write",
            client_name=name,
            granted_scopes=["*"],
        )
    )
    db_session.flush()
    return client_id


def authorization(db_session, client_id: str, redirect_uri: str, user_id: int | None = None) -> OAuthState:
    state = OAuthState(
        state=uuid.uuid4().hex,
        client_id=client_id,
        redirect_uri=redirect_uri,
        redirect_uri_provided_explicitly=True,
        code_challenge="c",
        scopes=["read"],
        user_id=user_id,
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=10),
    )
    db_session.add(state)
    db_session.commit()
    return state


def oauth_token(db_session, user, redirect_uri: str, refreshed: bool) -> str:
    client_id = register_client(db_session, redirect_uri)
    state = authorization(db_session, client_id, redirect_uri, user.id)
    # A refresh exchange issues a session with no authorization of its own.
    state_id = None if refreshed else state.id
    return make_token_from_data(db_session, state_id, user.id, client_id, ["read"]).access_token


def registration(redirect_uri: str) -> dict:
    return {
        "client_name": "React Memory App",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": "read write",
        "token_endpoint_auth_method": "none",
    }
