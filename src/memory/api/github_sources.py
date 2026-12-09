"""API endpoints for GitHub Account and Repo management."""

import json
import logging
import secrets
from datetime import datetime, timezone
from typing import Callable, Literal, cast

import requests
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from memory.api.auth import apply_set_fields, get_interactive_user, get_user_account, list_user_accounts, resolve_user_filter
from memory.api.llm_keys import LLMKeyInput, LLMKeyView, apply_llm_key, llm_key_view
from memory.api.sync_status import PushHealthResponse, SyncStatusResponse, push_health_fields, sync_status_fields
from memory.common.access_control import has_admin_scope
from memory.common.celery_app import (
    app as celery_app,
    ENSURE_GITHUB_WEBHOOKS,
    REMOVE_GITHUB_WEBHOOKS,
    SYNC_GITHUB_REPO,
    SYNC_GITHUB_PROJECTS,
)
from memory.common.db.connection import get_session
from memory.common.db.models import User, GithubProject
from memory.common.db.models.sources import CONTENT_FULL, GithubAccount, GithubRepo
from memory.common.identity import link_proven_person
from memory.common.github import GithubClient, GithubCredentials, GithubQueryError, installed_hooks, webhook_url
from memory.common.push_health import GITHUB_PUSH_STATUSES, push_stale
from memory.common.redis_pool import get_redis

# The modes of GithubRepo.content_mode (memory.common.db.models.sources).
ContentMode = Literal["full", "metadata"]
CONTENT_MODE_DESCRIPTION = (
    "full: store and index bodies, comments and diffs. metadata: store titles, state "
    "and activity (authors, branch names, labels, assignees, milestone, project fields, "
    "SHAs, timestamps, review and comment ids) but not issue or PR text, comments, "
    "review text or code; subscriptions still fire but nothing is indexed. A change "
    "applies to what later syncs store."
)

logger = logging.getLogger(__name__)

# Cache TTL for available repos (5 minutes)
AVAILABLE_REPOS_CACHE_TTL = 300


router = APIRouter(prefix="/github", tags=["github"])


# --- Account Models ---


class GithubAccountCreate(BaseModel):
    name: str
    auth_type: Literal["pat", "app"]
    # For PAT auth
    access_token: str | None = None
    # For App auth
    app_id: int | None = None
    installation_id: int | None = None
    private_key: str | None = None
    llm_key: LLMKeyInput | None = None


class GithubAccountUpdate(BaseModel):
    name: str | None = None
    access_token: str | None = None
    app_id: int | None = None
    installation_id: int | None = None
    private_key: str | None = None
    active: bool | None = None
    llm_key: LLMKeyInput | None = None


class GithubRepoResponse(SyncStatusResponse, PushHealthResponse):
    id: int
    account_id: int
    github_id: int | None  # GitHub's numeric repo ID
    owner: str
    name: str
    repo_path: str
    track_issues: bool
    track_prs: bool
    track_comments: bool
    track_project_fields: bool
    content_mode: ContentMode
    labels_filter: list[str]
    state_filter: str | None
    tags: list[str]
    check_interval: int
    full_sync_interval: int
    last_sync_at: str | None
    last_full_sync_at: str | None
    active: bool
    created_at: str
    webhook_status: str | None
    webhook_checked_at: str | None
    last_event_at: str | None
    # GitHub withheld some fields: items are stored without them, rather than not at all.
    sync_incomplete: bool
    push_stale: bool


class GithubAccountResponse(BaseModel):
    id: int
    name: str  # Self-attested display name — not an identity claim.
    verified_login: str | None  # GitHub-verified login; None if unverified.
    auth_type: str
    has_access_token: bool
    has_private_key: bool
    webhook_secret_hint: str | None
    webhook_url: str
    app_id: int | None
    installation_id: int | None
    active: bool
    last_sync_at: str | None
    created_at: str
    updated_at: str
    repos: list[GithubRepoResponse]
    # No event on any active repo within PUSH_STALE_HOURS, whatever installed the hooks.
    push_stale: bool
    llm_key: LLMKeyView


class WebhookSecretResponse(BaseModel):
    secret: str
    webhook_secret_hint: str
    webhook_url: str


# --- Repo Models ---


class GithubRepoCreate(BaseModel):
    owner: str
    name: str
    track_issues: bool = True
    track_prs: bool = True
    track_comments: bool = True
    track_project_fields: bool = True
    content_mode: ContentMode = Field(CONTENT_FULL, description=CONTENT_MODE_DESCRIPTION)
    labels_filter: list[str] = []
    state_filter: str | None = None
    tags: list[str] = []
    check_interval: int = Field(60, ge=1, description="Minutes between syncs")
    full_sync_interval: int = 1440


class GithubRepoUpdate(BaseModel):
    track_issues: bool | None = None
    track_prs: bool | None = None
    track_comments: bool | None = None
    track_project_fields: bool | None = None
    content_mode: ContentMode | None = Field(None, description=CONTENT_MODE_DESCRIPTION)
    labels_filter: list[str] | None = None
    state_filter: str | None = None
    tags: list[str] | None = None
    check_interval: int | None = Field(None, ge=1)
    full_sync_interval: int | None = None
    active: bool | None = None


# --- Helper Functions ---


def repo_to_response(repo: GithubRepo) -> GithubRepoResponse:
    """Convert a GithubRepo model to a response model."""
    return GithubRepoResponse(
        id=cast(int, repo.id),
        account_id=cast(int, repo.account_id),
        github_id=cast(int | None, repo.github_id),
        owner=cast(str, repo.owner),
        name=cast(str, repo.name),
        repo_path=repo.repo_path,
        track_issues=cast(bool, repo.track_issues),
        track_prs=cast(bool, repo.track_prs),
        track_comments=cast(bool, repo.track_comments),
        track_project_fields=cast(bool, repo.track_project_fields),
        content_mode=cast(ContentMode, repo.content_mode),
        labels_filter=list(repo.labels_filter or []),
        state_filter=cast(str | None, repo.state_filter),
        tags=list(repo.tags or []),
        check_interval=cast(int, repo.check_interval),
        full_sync_interval=cast(int, repo.full_sync_interval),
        last_sync_at=repo.last_sync_at.isoformat() if repo.last_sync_at else None,
        last_full_sync_at=repo.last_full_sync_at.isoformat()
        if repo.last_full_sync_at
        else None,
        active=cast(bool, repo.active),
        created_at=repo.created_at.isoformat() if repo.created_at else "",
        webhook_status=repo.webhook_status,
        webhook_checked_at=repo.webhook_checked_at.isoformat() if repo.webhook_checked_at else None,
        last_event_at=repo.last_event_at.isoformat() if repo.last_event_at else None,
        push_stale=repo.webhook_status in GITHUB_PUSH_STATUSES and push_stale(repo.last_event_at),
        sync_incomplete=repo.sync_incomplete,
        **sync_status_fields(repo),
        **push_health_fields(repo),
    )


def hook_removal(account: GithubAccount, repos: list[GithubRepo]) -> Callable[[], bool]:
    """Removes the hooks of ours that ``repos`` left installed, with the account's
    credentials; built before the delete drops them and run after it commits, so
    no GitHub call happens inside the transaction. Whether every hook is gone."""
    targets = installed_hooks(repos)
    if not targets:
        return lambda: True
    account_id = account.id
    url = webhook_url(account_id)
    credentials = account_credentials(account)

    def remove() -> bool:
        # App auth mints a token here and fails on broken credentials in several ways
        # (ValueError, PyJWT errors); a broken account must still be deletable.
        try:
            client = GithubClient(credentials)
        except Exception:
            logger.warning("github client unavailable for webhook removal account=%s", account_id)
            return False
        removed = True
        for target in targets:
            try:
                client.delete_our_hook(target, url)
            except requests.RequestException:
                logger.warning("github webhook removal failed account=%s", account_id)
                removed = False
        return removed

    return remove


def queue_hooks(task: str, account_id: int) -> str:
    return celery_app.send_task(task, args=[account_id]).id


def account_to_response(
    account: GithubAccount, db: Session, user: User
) -> GithubAccountResponse:
    """Convert a GithubAccount model to a response model."""
    secret = account.webhook_secret
    return GithubAccountResponse(
        id=cast(int, account.id),
        name=cast(str, account.name),
        verified_login=cast(str | None, account.verified_login),
        auth_type=cast(str, account.auth_type),
        has_access_token=bool(account.access_token),
        has_private_key=bool(account.private_key),
        webhook_secret_hint=secret[-4:] if secret else None,
        webhook_url=webhook_url(account.id),
        app_id=cast(int | None, account.app_id),
        installation_id=cast(int | None, account.installation_id),
        active=cast(bool, account.active),
        last_sync_at=account.last_sync_at.isoformat() if account.last_sync_at else None,
        created_at=account.created_at.isoformat() if account.created_at else "",
        updated_at=account.updated_at.isoformat() if account.updated_at else "",
        repos=[repo_to_response(repo) for repo in account.repos],
        push_stale=push_stale(max((r.last_event_at for r in account.repos if r.active and r.last_event_at), default=None)),
        llm_key=llm_key_view(db, user, account),
    )


def account_credentials(account: GithubAccount) -> GithubCredentials:
    """Build a GithubCredentials object from a stored account."""
    return GithubCredentials(
        auth_type=cast(str, account.auth_type),
        access_token=cast(str | None, account.access_token),
        app_id=cast(int | None, account.app_id),
        installation_id=cast(int | None, account.installation_id),
        private_key=cast(str | None, account.private_key),
    )


def verify_account_identity(account: GithubAccount) -> None:
    """Store the real GitHub login (and, for a PAT, user id) of an account's
    stored credentials, or clear them if they can't be verified (invalid, or
    GitHub unreachable).

    The values come from GitHub, never from user input, so they are safe to
    use as a verified identity. Verification failures are non-fatal: the
    account is still usable, it just stays unverified until
    ``validate_account`` succeeds.
    """
    try:
        client = GithubClient(account_credentials(account))
        account.verified_login, account.verified_github_id = client.get_authenticated_identity()
    except Exception as e:
        logger.warning(
            "GitHub identity verification failed for account %s: %s", account.id, e
        )
        account.verified_login, account.verified_github_id = None, None


# --- Account Endpoints ---


@router.get("/accounts")
def list_accounts(
    user_id: int | None = None,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> list[GithubAccountResponse]:
    """List GitHub accounts. Admins can view any user's accounts or all accounts."""
    accounts = list_user_accounts(db, GithubAccount, user_id, user)
    return [account_to_response(account, db, user) for account in accounts]


@router.post("/accounts")
def create_account(
    data: GithubAccountCreate,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> GithubAccountResponse:
    """Create a new GitHub account."""
    # Validate auth configuration
    if data.auth_type == "pat":
        if not data.access_token:
            raise HTTPException(
                status_code=400,
                detail="access_token is required for PAT authentication",
            )
    elif data.auth_type == "app":
        if not all([data.app_id, data.installation_id, data.private_key]):
            raise HTTPException(
                status_code=400,
                detail="app_id, installation_id, and private_key are required for App authentication",
            )

    account = GithubAccount(
        user_id=user.id,
        name=data.name,
        auth_type=data.auth_type,
        access_token=data.access_token,
        app_id=data.app_id,
        installation_id=data.installation_id,
        private_key=data.private_key,
    )
    apply_llm_key(db, user, account, data.llm_key)
    db.add(account)
    # Commit the row first, *then* verify. Identity verification makes a
    # GitHub network call (up to ~90s worst case for App auth); keeping it
    # outside the transaction means the DB connection and INSERT are not
    # held open for its duration. The account row itself is intentionally
    # decoupled from GitHub uptime (see issue #84 design notes).
    db.commit()
    # Resolve identity from the credentials themselves — never trust the
    # client-supplied ``name`` as a GitHub identity (see issue #84).
    verify_account_identity(account)
    db.flush()
    link_proven_person(db, user)
    db.commit()
    db.refresh(account)

    return account_to_response(account, db, user)


@router.get("/accounts/{account_id}")
def get_account(
    account_id: int,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> GithubAccountResponse:
    """Get a single GitHub account."""
    account = get_user_account(db, GithubAccount, account_id, user)
    return account_to_response(account, db, user)


@router.patch("/accounts/{account_id}")
def update_account(
    account_id: int,
    updates: GithubAccountUpdate,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> GithubAccountResponse:
    """Update a GitHub account."""
    account = get_user_account(db, GithubAccount, account_id, user)

    if updates.name is not None:
        account.name = updates.name
    if updates.active is not None:
        account.active = updates.active
    apply_llm_key(db, user, account, updates.llm_key)

    # Track credential changes: if any change, the previously verified
    # login no longer reflects the stored credentials and must be redone.
    credentials_changed = False
    if updates.access_token is not None:
        account.access_token = updates.access_token
        credentials_changed = True
    if updates.app_id is not None:
        account.app_id = updates.app_id
        credentials_changed = True
    if updates.installation_id is not None:
        account.installation_id = updates.installation_id
        credentials_changed = True
    if updates.private_key is not None:
        account.private_key = updates.private_key
        credentials_changed = True

    # Commit the field changes first so the transaction (and the row
    # UPDATE lock) is not held open across the GitHub network call that
    # identity verification performs. See create_account for rationale.
    db.commit()

    if credentials_changed:
        verify_account_identity(account)
        db.flush()
        link_proven_person(db, account.user)
        db.commit()
    db.refresh(account)

    return account_to_response(account, db, user)


@router.delete("/accounts/{account_id}")
def delete_account(
    account_id: int,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
):
    """Delete a GitHub account and all its repos, and the webhooks delivering to
    it, best effort. hooks_removed says whether every removal went through."""
    account = get_user_account(db, GithubAccount, account_id, user)
    removal = hook_removal(account, account.repos if account.webhook_secret else [])

    db.delete(account)
    db.commit()

    return {"status": "deleted", "hooks_removed": removal()}


@router.post("/accounts/{account_id}/webhook-secret")
def generate_webhook_secret(
    account_id: int,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> WebhookSecretResponse:
    """Generate or rotate the webhook secret. The only response that contains it."""
    account = get_user_account(db, GithubAccount, account_id, user)
    secret = secrets.token_urlsafe(32)
    account.webhook_secret = secret
    db.commit()
    queue_hooks(ENSURE_GITHUB_WEBHOOKS, account.id)
    return WebhookSecretResponse(
        secret=secret, webhook_secret_hint=secret[-4:], webhook_url=webhook_url(account.id)
    )


@router.delete("/accounts/{account_id}/webhook-secret")
def delete_webhook_secret(
    account_id: int,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> GithubAccountResponse:
    """Remove the webhook secret, which makes every delivery for the account fail,
    and delete the org and repo hooks pointing at it."""
    account = get_user_account(db, GithubAccount, account_id, user)
    account.webhook_secret = None
    db.commit()
    queue_hooks(REMOVE_GITHUB_WEBHOOKS, account.id)
    db.refresh(account)
    return account_to_response(account, db, user)


@router.post("/accounts/{account_id}/webhooks/install")
def install_webhooks(
    account_id: int,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> dict[str, str]:
    """Install or refresh the webhook on each active repo's org, or on the repo itself, generating a secret if there is none.
    Each repo's outcome appears as its webhook_status."""
    account = get_user_account(db, GithubAccount, account_id, user)
    if not account.webhook_secret:
        account.webhook_secret = secrets.token_urlsafe(32)
        db.commit()
    return {"status": "queued", "task_id": queue_hooks(ENSURE_GITHUB_WEBHOOKS, account.id)}


@router.post("/accounts/{account_id}/validate")
def validate_account(
    account_id: int,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
):
    """Validate GitHub API access for an account.

    On success this also (re)stores the GitHub-verified login, so it
    doubles as the re-verification path for accounts whose verification
    was skipped because GitHub was unreachable at create/update time.
    """
    account = get_user_account(db, GithubAccount, account_id, user)
    db.commit()

    try:
        client = GithubClient(account_credentials(account))
        login, github_id = client.get_authenticated_identity()
    except Exception as e:
        return {"status": "error", "message": str(e)}

    account.verified_login, account.verified_github_id = login, github_id
    db.flush()
    # An admin may validate someone else's account: the proof is its owner's.
    link_proven_person(db, account.user)
    db.commit()

    return {
        "status": "success",
        "message": f"Authenticated as {login}",
        "user": login,
    }


class AvailableRepoResponse(BaseModel):
    id: int  # GitHub's numeric repo ID
    owner: str
    name: str
    full_name: str
    description: str | None
    private: bool
    html_url: str | None


class AvailableProjectResponse(BaseModel):
    number: int
    title: str
    short_description: str | None
    url: str
    public: bool
    closed: bool
    items_total_count: int


def get_available_repos_cache_key(account_id: int, include_archived: bool) -> str:
    """Generate cache key for available repos."""
    return f"github:available-repos:{account_id}:archived={include_archived}"


def get_cached_available_repos(
    account_id: int, include_archived: bool
) -> list[dict] | None:
    """Get cached available repos from Redis."""
    try:
        r = get_redis()
        cache_key = get_available_repos_cache_key(account_id, include_archived)
        cached = r.get(cache_key)
        if cached:
            return json.loads(cast(bytes, cached))
    except Exception as e:
        logger.warning(f"Failed to read from cache: {e}")
    return None


def set_cached_available_repos(
    account_id: int, include_archived: bool, repos: list[dict]
) -> None:
    """Cache available repos in Redis."""
    try:
        r = get_redis()
        cache_key = get_available_repos_cache_key(account_id, include_archived)
        r.set(cache_key, json.dumps(repos), ex=AVAILABLE_REPOS_CACHE_TTL)
    except Exception as e:
        logger.warning(f"Failed to write to cache: {e}")


@router.get("/accounts/{account_id}/available-repos")
def list_available_repos(
    account_id: int,
    limit: int | None = None,
    include_archived: bool = False,
    refresh: bool = False,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> list[AvailableRepoResponse]:
    """List repositories available from GitHub for this account.

    Args:
        account_id: GitHub account ID.
        limit: Maximum number of repos to return. None or 0 means fetch all available repos.
        include_archived: Whether to include archived repos (default: False).
        refresh: Force refresh from GitHub API, bypassing cache (default: False).
    """
    account = get_user_account(db, GithubAccount, account_id, user)
    db.commit()

    # Treat 0 as "no limit" for API convenience
    max_repos = limit if limit else None

    # Try cache first (unless refresh requested or limit specified)
    if not refresh and max_repos is None:
        cached = get_cached_available_repos(account_id, include_archived)
        if cached is not None:
            return [AvailableRepoResponse(**repo) for repo in cached]

    client = GithubClient(account_credentials(account))

    repos_data = []
    for repo in client.list_repos(max_repos=max_repos, include_archived=include_archived):
        repos_data.append(repo)

    # Cache the full result (only if no limit was applied)
    if max_repos is None:
        set_cached_available_repos(account_id, include_archived, repos_data)

    return [AvailableRepoResponse(**repo) for repo in repos_data]


@router.get("/accounts/{account_id}/available-projects")
def list_available_projects(
    account_id: int,
    owner: str,
    is_org: bool = True,
    include_closed: bool = False,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> list[AvailableProjectResponse]:
    """List projects available from GitHub for this account.

    Args:
        account_id: GitHub account ID.
        owner: Organization or user login that owns the projects.
        is_org: True if owner is an organization, False if user.
        include_closed: Whether to include closed projects.
    """
    account = get_user_account(db, GithubAccount, account_id, user)
    db.commit()

    try:
        client = GithubClient(account_credentials(account))

        projects = []
        for project in client.list_projects(owner, is_org, include_closed):
            projects.append(
                AvailableProjectResponse(
                    number=project["number"],
                    title=project["title"],
                    short_description=project["short_description"],
                    url=project["url"],
                    public=project["public"],
                    closed=project["closed"],
                    items_total_count=project["items_total_count"],
                )
            )
        return projects
    except GithubQueryError as e:
        # GitHub refused: the message says what to grant.
        raise HTTPException(status_code=502, detail=str(e))


# --- Repo Endpoints ---


@router.post("/accounts/{account_id}/repos")
def add_repo(
    account_id: int,
    data: GithubRepoCreate,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> GithubRepoResponse:
    """Add a repo to track for a GitHub account."""
    account = get_user_account(db, GithubAccount, account_id, user)
    db.commit()

    # Fetch repo from GitHub to validate and get canonical info
    try:
        client = GithubClient(account_credentials(account))
        github_repo = client.get_repo(data.owner, data.name)
        if not github_repo:
            raise HTTPException(
                status_code=404,
                detail=f"Repository {data.owner}/{data.name} not found or not accessible",
            )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch repo from GitHub: {e}")

    # Use canonical owner/name from GitHub (correct casing)
    github_id = github_repo["id"]
    canonical_owner = github_repo["owner"]["login"]
    canonical_name = github_repo["name"]

    # Check for duplicate globally (case-insensitive)
    # A repo should only be tracked once, regardless of which account
    existing = (
        db.query(GithubRepo)
        .filter(
            func.lower(GithubRepo.owner) == canonical_owner.lower(),
            func.lower(GithubRepo.name) == canonical_name.lower(),
        )
        .first()
    )
    if existing:
        # If repo exists but is tracked by a different account, return it
        # (repos can be shared across accounts - access is controlled at project level)
        if existing.account_id != account_id:
            return repo_to_response(existing)
        raise HTTPException(status_code=400, detail="Repo already tracked")

    repo = GithubRepo(
        account_id=account_id,
        github_id=github_id,
        owner=canonical_owner,
        name=canonical_name,
        track_issues=data.track_issues,
        track_prs=data.track_prs,
        track_comments=data.track_comments,
        track_project_fields=data.track_project_fields,
        content_mode=data.content_mode,
        labels_filter=data.labels_filter,
        state_filter=data.state_filter,
        tags=data.tags,
        check_interval=data.check_interval,
        full_sync_interval=data.full_sync_interval,
    )
    db.add(repo)
    db.commit()
    db.refresh(repo)
    if account.webhook_secret:
        queue_hooks(ENSURE_GITHUB_WEBHOOKS, account.id)

    return repo_to_response(repo)


@router.patch("/accounts/{account_id}/repos/{repo_id}")
def update_repo(
    account_id: int,
    repo_id: int,
    updates: GithubRepoUpdate,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> GithubRepoResponse:
    """Update a repo's tracking configuration."""
    account = get_user_account(db, GithubAccount, account_id, user)
    repo = (
        db.query(GithubRepo)
        .filter(GithubRepo.account_id == account_id, GithubRepo.id == repo_id)
        .first()
    )
    if not repo:
        raise HTTPException(status_code=404, detail="Repo not found")

    apply_set_fields(repo, updates, updates.model_fields_set)

    db.commit()
    db.refresh(repo)
    if updates.active and account.webhook_secret:
        queue_hooks(ENSURE_GITHUB_WEBHOOKS, account.id)

    return repo_to_response(repo)


@router.delete("/accounts/{account_id}/repos/{repo_id}")
def remove_repo(
    account_id: int,
    repo_id: int,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
):
    """Remove a repo from tracking."""
    account = get_user_account(db, GithubAccount, account_id, user)
    repo = (
        db.query(GithubRepo)
        .filter(GithubRepo.account_id == account_id, GithubRepo.id == repo_id)
        .first()
    )
    if not repo:
        raise HTTPException(status_code=404, detail="Repo not found")
    # Hook URLs are per account, so only this account's other repos can share an org hook.
    org_shared = any(
        r.id != repo.id and r.owner.lower() == repo.owner.lower() and r.webhook_status == "org_hook"
        for r in account.repos
    )
    removal = hook_removal(account, [] if org_shared and repo.webhook_status == "org_hook" else [repo])

    db.delete(repo)
    db.commit()
    hooks_removed = removal()

    return {"status": "deleted", "hooks_removed": hooks_removed}


@router.post("/accounts/{account_id}/repos/{repo_id}/sync")
def trigger_repo_sync(
    account_id: int,
    repo_id: int,
    force_full: bool = False,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
):
    """Manually trigger a sync for a repo."""
    get_user_account(db, GithubAccount, account_id, user)  # Verify ownership
    repo = (
        db.query(GithubRepo)
        .filter(GithubRepo.account_id == account_id, GithubRepo.id == repo_id)
        .first()
    )
    if not repo:
        raise HTTPException(status_code=404, detail="Repo not found")

    task = celery_app.send_task(
        SYNC_GITHUB_REPO,
        args=[repo_id],
        kwargs={"force_full": force_full},
    )

    return {"task_id": task.id, "status": "scheduled"}


# --- Project Models ---


class GithubProjectResponse(BaseModel):
    id: int
    account_id: int
    node_id: str
    number: int
    owner_type: str
    owner_login: str
    title: str
    short_description: str | None
    readme: str | None
    url: str
    public: bool
    closed: bool
    fields: list[dict]
    items_total_count: int
    github_created_at: str | None
    github_updated_at: str | None
    last_sync_at: str | None
    created_at: str


class GithubProjectCreate(BaseModel):
    owner: str
    project_number: int
    is_org: bool = True


def project_to_response(project: GithubProject) -> GithubProjectResponse:
    """Convert a GithubProject model to a response model."""
    return GithubProjectResponse(
        id=cast(int, project.id),
        account_id=cast(int, project.account_id),
        node_id=cast(str, project.node_id),
        number=cast(int, project.number),
        owner_type=cast(str, project.owner_type),
        owner_login=cast(str, project.owner_login),
        title=cast(str, project.title),
        short_description=cast(str | None, project.short_description),
        readme=cast(str | None, project.readme),
        url=cast(str, project.url),
        public=cast(bool, project.public),
        closed=cast(bool, project.closed),
        fields=list(project.fields or []),
        items_total_count=cast(int, project.items_total_count),
        github_created_at=project.github_created_at.isoformat()
        if project.github_created_at
        else None,
        github_updated_at=project.github_updated_at.isoformat()
        if project.github_updated_at
        else None,
        last_sync_at=project.last_sync_at.isoformat() if project.last_sync_at else None,
        created_at=project.created_at.isoformat() if project.created_at else "",
    )


# --- Project Endpoints (Account-scoped) ---


@router.get("/accounts/{account_id}/projects")
def list_account_projects(
    account_id: int,
    include_closed: bool = False,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> list[GithubProjectResponse]:
    """List all synced GitHub projects for a specific account."""
    account = get_user_account(db, GithubAccount, account_id, user)

    query = db.query(GithubProject).filter(GithubProject.account_id == account.id)
    if not include_closed:
        query = query.filter(GithubProject.closed == False)  # noqa: E712

    query = query.order_by(GithubProject.title)
    projects = query.all()

    return [project_to_response(project) for project in projects]


@router.post("/accounts/{account_id}/projects")
def add_project(
    account_id: int,
    data: GithubProjectCreate,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> GithubProjectResponse:
    """Add a single GitHub project to track for an account.

    Fetches the project from GitHub and stores it locally.
    """
    account = get_user_account(db, GithubAccount, account_id, user)

    # Check for duplicate
    existing = (
        db.query(GithubProject)
        .filter(
            GithubProject.account_id == account_id,
            GithubProject.owner_login == data.owner,
            GithubProject.number == data.project_number,
        )
        .first()
    )
    if existing:
        raise HTTPException(status_code=400, detail="Project already tracked")
    db.commit()

    # Fetch project from GitHub
    client = GithubClient(account_credentials(account))

    # Fetch the specific project directly via GraphQL
    project_data = client.fetch_project(data.owner, data.project_number, data.is_org)
    if not project_data:
        raise HTTPException(
            status_code=404,
            detail=f"Project #{data.project_number} not found for {data.owner}",
        )

    # Create the project record
    project = GithubProject(
        account_id=account_id,
        node_id=project_data["node_id"],
        number=project_data["number"],
        owner_type=project_data["owner_type"],
        owner_login=project_data["owner_login"],
        title=project_data["title"],
        short_description=project_data["short_description"],
        readme=project_data["readme"],
        url=project_data["url"],
        public=project_data["public"],
        closed=project_data["closed"],
        fields=project_data["fields"],
        items_total_count=project_data["items_total_count"],
        github_created_at=project_data["github_created_at"],
        github_updated_at=project_data["github_updated_at"],
        last_sync_at=datetime.now(timezone.utc),
    )
    db.add(project)
    db.commit()
    db.refresh(project)

    return project_to_response(project)


# --- Project Endpoints (Global) ---


@router.get("/projects")
def list_projects(
    owner: str | None = None,
    include_closed: bool = False,
    user_id: int | None = None,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
) -> list[GithubProjectResponse]:
    """List synced GitHub projects.

    Non-admin users only see projects belonging to their own GitHub
    accounts. Admins can pass `user_id` to scope to a specific user, or
    omit it to see every user's projects.
    """
    resolved_user_id = resolve_user_filter(user_id, user, db)
    query = db.query(GithubProject).join(
        GithubAccount, GithubProject.account_id == GithubAccount.id
    )

    if resolved_user_id is not None:
        query = query.filter(GithubAccount.user_id == resolved_user_id)

    if owner:
        query = query.filter(GithubProject.owner_login == owner)
    if not include_closed:
        query = query.filter(GithubProject.closed == False)  # noqa: E712

    query = query.order_by(GithubProject.title)
    projects = query.all()

    return [project_to_response(project) for project in projects]


def get_owned_project(
    db: Session, project_id: int, user: User
) -> GithubProject:
    """Fetch a project, returning 404 if it doesn't belong to ``user``.

    Mirrors ``get_user_account`` but ownership is reached through the
    project's account FK rather than a direct ``user_id`` column.
    Returns 404 for both "not found" and "not yours" to avoid info leak.
    Admins bypass the ownership check.
    """
    project = db.get(GithubProject, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if project.account.user_id != user.id and not has_admin_scope(user):
        raise HTTPException(status_code=404, detail="Project not found")
    return project


@router.post("/projects/sync")
def trigger_projects_sync(
    owner: str,
    is_org: bool = True,
    include_closed: bool = False,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
):
    """Trigger a sync of all GitHub Projects for an owner."""
    # Find an active account for the current user
    account = (
        db.query(GithubAccount)
        .filter(
            GithubAccount.user_id == user.id,
            GithubAccount.active == True,  # noqa: E712
        )
        .first()
    )
    if not account:
        raise HTTPException(status_code=400, detail="No active GitHub account found")

    task = celery_app.send_task(
        SYNC_GITHUB_PROJECTS,
        args=[account.id, owner, is_org, include_closed],
    )

    return {"task_id": task.id, "status": "scheduled", "owner": owner}


@router.delete("/projects/{project_id}")
def delete_project(
    project_id: int,
    user: User = Depends(get_interactive_user),
    db: Session = Depends(get_session),
):
    """Delete a synced GitHub project."""
    project = get_owned_project(db, project_id, user)

    db.delete(project)
    db.commit()

    return {"status": "deleted"}
