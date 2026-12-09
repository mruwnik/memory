"""The OAuth clients (MCP connectors) that act for users: list them, change the scopes
granted to one, or delete one with all its tokens. A web UI login only, or a client
could widen itself."""

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import delete, func, select, union
from sqlalchemy.orm import Session

from memory.api.auth import get_interactive_user, get_user_session, is_web_ui_client
from memory.api.users import ScopeResponse, scopes_beyond
from memory.common.audit import record_audit
from memory.common.access_control import credential_scopes, has_admin_scope, narrow_scopes
from memory.common.db.connection import get_session
from memory.common.db.models import (
    OAuthClientInformation,
    OAuthRefreshToken,
    OAuthState,
    User,
    UserSession,
)
from memory.common.module_settings import enabled_modules
from memory.common.modules import scopes_hidden
from memory.common.scopes import ALL_SCOPE_VALUES, VALID_SCOPES, validate_scopes

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/mcp-clients", tags=["mcp-clients"], dependencies=[Depends(get_interactive_user)]
)


class ClientUser(BaseModel):
    id: int
    name: str
    email: str


class MCPClient(BaseModel):
    client_id: str
    name: str
    redirect_uris: list[str]
    client_uri: str | None
    token_endpoint_auth_method: str
    created_at: datetime
    # Every code or refresh exchange issues a refresh token, so this is the latest of either.
    last_token_at: datetime | None
    granted_scopes: list[str]
    # The web UI's own client: always its user's full access.
    web_ui: bool
    # Everyone who has signed in through the client.
    users: list[ClientUser]
    # The client the caller is signed in through.
    current: bool


class ScopesUpdate(BaseModel):
    scopes: list[str]


def client_user_ids(db: Session) -> dict[str, set[int]]:
    signed_in = union(
        select(OAuthState.client_id, OAuthState.user_id).where(OAuthState.user_id.is_not(None)),
        select(OAuthRefreshToken.client_id, OAuthRefreshToken.user_id).where(
            OAuthRefreshToken.user_id.is_not(None)
        ),
    )
    users: dict[str, set[int]] = {}
    for client_id, user_id in db.execute(signed_in):
        users.setdefault(client_id, set()).add(user_id)
    return users


def as_utc(naive: datetime | None) -> datetime | None:
    return naive and naive.replace(tzinfo=timezone.utc)


def client_view(
    client: OAuthClientInformation, users: list[User], last_token_at: datetime | None, current: bool
) -> MCPClient:
    return MCPClient(
        client_id=client.client_id,
        name=client.client_name,
        redirect_uris=list(client.redirect_uris or []),
        client_uri=client.client_uri,
        token_endpoint_auth_method=client.token_endpoint_auth_method,
        created_at=datetime.fromtimestamp(float(client.client_id_issued_at), tz=timezone.utc),
        last_token_at=as_utc(last_token_at),
        granted_scopes=list(client.granted_scopes),
        web_ui=is_web_ui_client(client),
        users=[ClientUser(id=u.id, name=u.name or "", email=u.email) for u in users],
        current=current,
    )


def caller_client_id(request: Request, db: Session) -> str | None:
    session = get_user_session(request, db)
    return session and session.oauth_client_id


def views(
    db: Session, clients: list[OAuthClientInformation], user_ids: dict[str, set[int]], current: str | None
) -> list[MCPClient]:
    ids = {client.client_id for client in clients}
    accounts = {
        u.id: u
        for u in db.query(User).filter(User.id.in_(set().union(*(user_ids.get(i, set()) for i in ids))))
    }
    latest = (
        db.query(OAuthRefreshToken.client_id, func.max(OAuthRefreshToken.created_at))
        .filter(OAuthRefreshToken.client_id.in_(ids))
        .group_by(OAuthRefreshToken.client_id)
    )
    last_tokens: dict[str, datetime | None] = {client_id: at for client_id, at in latest}
    return [
        client_view(
            client,
            sorted((accounts[i] for i in user_ids.get(client.client_id, set()) if i in accounts), key=lambda u: u.id),
            last_tokens.get(client.client_id),
            client.client_id == current,
        )
        for client in clients
    ]


@router.get("")
def list_clients(
    request: Request, user: User = Depends(get_interactive_user), db: Session = Depends(get_session)
) -> list[MCPClient]:
    """The clients the caller has signed in through; an admin gets every client and
    everyone who uses each. Anyone else sees only themselves among a client's users."""
    user_ids = client_user_ids(db)
    query = db.query(OAuthClientInformation).order_by(OAuthClientInformation.client_id_issued_at.desc())
    if not has_admin_scope(user):
        user_ids = {client_id: {user.id} for client_id, ids in user_ids.items() if user.id in ids}
        query = query.filter(OAuthClientInformation.client_id.in_(user_ids))
    return views(db, query.all(), user_ids, caller_client_id(request, db))


@router.get("/scopes")
def grantable_scopes(user: User = Depends(get_interactive_user)) -> list[ScopeResponse]:
    """The scopes the caller can grant a client: the ones they hold."""
    held = set(narrow_scopes(credential_scopes(user, None), sorted(ALL_SCOPE_VALUES)))
    hidden = scopes_hidden(enabled_modules())
    return [
        ScopeResponse(**scope)
        for scope in VALID_SCOPES
        if scope["value"] in held and scope["value"] not in hidden
    ]


def managed_client(db: Session, client_id: str, user: User) -> OAuthClientInformation:
    """The client, if ``user`` may change it: an admin any, anyone else only one
    no other account has signed in through, since a change reaches every user's tokens."""
    client = db.get(OAuthClientInformation, client_id)
    users = client_user_ids(db).get(client_id, set())
    if client is None or not (has_admin_scope(user) or user.id in users):
        raise HTTPException(status_code=404, detail="Client not found")
    if not has_admin_scope(user) and users != {user.id}:
        raise HTTPException(
            status_code=403, detail="Other accounts use this client too; ask an admin to change it"
        )
    return client


@router.patch("/{client_id}")
def update_client_scopes(
    client_id: str,
    data: ScopesUpdate,
    request: Request,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> MCPClient:
    """Set the scopes granted to a client. Only scopes the caller holds can be granted,
    and each user's tokens stay capped by that user's own scopes."""
    client = managed_client(db, client_id, user)
    if is_web_ui_client(client):
        raise HTTPException(status_code=400, detail="The web UI's own client always has full access")
    if invalid := validate_scopes(data.scopes):
        raise HTTPException(status_code=400, detail=f"Invalid scopes: {', '.join(invalid)}")
    if disallowed := scopes_beyond(user, data.scopes):
        raise HTTPException(
            status_code=403, detail=f"Cannot grant scopes you do not possess: {', '.join(disallowed)}"
        )
    old = list(client.granted_scopes)
    client.granted_scopes = sorted(set(data.scopes))
    db.commit()
    logger.info("OAuth client %s scopes set to %s by user %s", client_id, client.granted_scopes, user.id)
    record_audit(
        "mcp_client.update",
        actor_id=user.id,
        target=client_id,
        attributes={"old": old, "new": client.granted_scopes},
    )
    return views(db, [client], client_user_ids(db), caller_client_id(request, db))[0]


@router.delete("/{client_id}")
def delete_client(
    client_id: str,
    request: Request,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> dict:
    """Delete a client and every token issued to it. It can register and ask to sign in again."""
    client = managed_client(db, client_id, user)
    # Anyone can register a client shaped like the web UI's, so an admin may remove one. A browser
    # keeps reusing its stored client id and can't sign in again until its storage is cleared, so
    # nobody deletes the one they're signed in through, and only an admin judges the others.
    if is_web_ui_client(client):
        if caller_client_id(request, db) == client_id:
            raise HTTPException(status_code=400, detail="The client you're signed in through can't be deleted; sign out instead")
        if not has_admin_scope(user):
            raise HTTPException(status_code=403, detail="Only an admin can delete a web UI client")
    # Sessions first: they reference the client's authorizations as well as the client.
    db.execute(
        delete(UserSession)
        .where(UserSession.oauth_client_id == client_id)
        .execution_options(synchronize_session=False)
    )
    db.execute(delete(OAuthRefreshToken).where(OAuthRefreshToken.client_id == client_id))
    db.execute(delete(OAuthState).where(OAuthState.client_id == client_id))
    deleted = {"name": client.client_name, "granted_scopes": list(client.granted_scopes)}
    db.delete(client)
    db.commit()
    logger.info("OAuth client %s deleted by user %s", client_id, user.id)
    record_audit("mcp_client.delete", actor_id=user.id, target=client_id, attributes=deleted)
    return {"deleted": client_id}
