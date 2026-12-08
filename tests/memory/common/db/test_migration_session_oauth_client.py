import importlib.util
from datetime import datetime, timedelta
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from memory.api.MCP.oauth_provider import create_refresh_token_record
from memory.common.db.models import HumanUser, OAuthClientInformation, OAuthState, UserSession

MIGRATION = Path(__file__).parents[4] / "db/migrations/versions/20270107_session_oauth_client.py"


def migration():
    spec = importlib.util.spec_from_file_location("session_oauth_client", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_existing_sessions_get_the_client_they_were_issued_to(db_session):
    user = HumanUser(name="U", email="u@example.com", password_hash="x", scopes=["*"])
    client = OAuthClientInformation(
        client_id="connector",
        client_id_issued_at=datetime.now().timestamp(),
        redirect_uris=["http://localhost/callback"],
        token_endpoint_auth_method="none",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        scope="read write",
        client_name="Connector",
        granted_scopes=["read"],
    )
    db_session.add_all([user, client])
    db_session.flush()
    state = OAuthState(
        state="s",
        client_id="connector",
        redirect_uri="http://localhost/callback",
        redirect_uri_provided_explicitly=True,
        scopes=["read"],
        expires_at=datetime.now() + timedelta(minutes=5),
        user_id=user.id,
    )
    db_session.add(state)
    db_session.flush()
    expires = datetime.now() + timedelta(hours=1)
    authorized = UserSession(user_id=user.id, oauth_state_id=state.id, expires_at=expires)
    refreshed = UserSession(user_id=user.id, expires_at=expires)
    unattended = UserSession(user_id=user.id, expires_at=expires)
    db_session.add_all([authorized, refreshed, unattended])
    db_session.flush()
    db_session.add(create_refresh_token_record("connector", user.id, ["read"], refreshed.id))
    db_session.flush()
    db = db_session.connection()

    with Operations.context(MigrationContext.configure(db)):
        migration().downgrade()
        migration().upgrade()
    rows = db.execute(text("SELECT id, oauth_client_id FROM user_sessions")).all()
    db_session.rollback()

    assert {id: client for id, client in rows} == {authorized.id: "connector", refreshed.id: "connector", unattended.id: None}
