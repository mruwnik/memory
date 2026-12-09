"""
Centralized orphan detection system.

Verifies that database items still exist at their remote source (email server,
GitHub, Google Drive, etc.). Items confirmed missing are eventually deleted.

Uses graduated deletion: items must fail verification multiple times before
removal, to handle transient API failures gracefully.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Sequence, cast

from sqlalchemy import select

from memory.common import settings
from memory.common.content_processing import delete_chunk_vectors
from memory.common.db.connection import DBSession, released
from memory.common.github import WORKER_MAX_RATE_LIMIT_WAIT, GithubClient, GithubCredentials
from memory.common.db.models import GithubItem, MailMessage, SourceItem
from memory.common.db.models.sources import EmailAccount, GithubRepo
from memory.workers.email import (
    MessageLocations,
    get_folder_uids,
    get_gmail_service,
    gmail_gone_message_ids,
    imap_connection,
    locate_imap_messages,
    message_id_search_term,
)

logger = logging.getLogger(__name__)


@dataclass
class VerificationResult:
    """Result of verifying a single item's existence."""

    item_id: int
    exists: bool
    error: str | None = None


@dataclass
class BatchVerificationResult:
    """Aggregate result of verifying a batch of items."""

    verified: int = 0  # Items confirmed to exist
    orphaned: int = 0  # Items confirmed missing at source
    errors: int = 0  # Items where verification failed (API error)
    deleted: int = 0  # Items removed from DB


# =============================================================================
# Email Verification
# =============================================================================


def get_email_batch_key(item: SourceItem) -> tuple[str, Any]:
    """Return batch key for grouping email items by account."""
    msg = cast(MailMessage, item)
    return ("mail_message", msg.email_account_id)


def verify_gmail_messages(
    gone_ids: set[str],
    items: Sequence[SourceItem],
) -> dict[int, VerificationResult]:
    """Archived or relabelled mail exists; deleted, trashed or spammed mail doesn't."""
    return {
        item.id: VerificationResult(
            item.id, exists=cast(MailMessage, item).imap_uid not in gone_ids
        )
        for item in items
    }


def verify_imap_messages(
    imap_uids: dict[str, set[str]],
    locations: MessageLocations,
    items: Sequence[SourceItem],
) -> dict[int, VerificationResult]:
    """Mail whose UID is still in its folder exists. Mail whose UID left it is
    re-pointed where its Message-ID turns up, and missing only if it turned
    up nowhere; with no Message-ID to look it up by it is kept."""
    results: dict[int, VerificationResult] = {}

    for item in items:
        msg = cast(MailMessage, item)
        remote_id = cast(str | None, msg.imap_uid)
        folder = cast(str, msg.folder) or "INBOX"
        message_id = cast(str, msg.message_id)

        if remote_id is None or folder not in imap_uids or remote_id in imap_uids[folder]:
            results[item.id] = VerificationResult(item.id, exists=True)
        elif location := locations.found.get(message_id):
            msg.folder, msg.imap_uid = location
            results[item.id] = VerificationResult(item.id, exists=True)
        elif message_id in locations.gone:
            results[item.id] = VerificationResult(item.id, exists=False)
        elif locations.complete or not message_id_search_term(message_id):
            results[item.id] = VerificationResult(item.id, exists=True)
        else:
            results[item.id] = VerificationResult(
                item.id, exists=True, error="Could not search every folder"
            )

    return results


def verify_emails(
    session: DBSession,
    account_id: int,
    items: Sequence[SourceItem],
) -> dict[int, VerificationResult]:
    """Verify email messages exist in IMAP or Gmail."""

    account = session.get(EmailAccount, account_id)
    if not account:
        return {
            item.id: VerificationResult(item.id, exists=True, error="Account deleted")
            for item in items
        }

    account_type = cast(str, account.account_type) or "imap"
    mail = cast(Sequence[MailMessage], items)

    # Listing and searching a big mailbox can outlast Postgres' idle-in-transaction
    # timeout, so it runs outside one; re-points are applied after.
    try:
        if account_type == "gmail":
            service = get_gmail_service(account, session)
            remote_ids = {cast(str, msg.imap_uid) for msg in mail if msg.imap_uid is not None}
            with released(session):
                gone = gmail_gone_message_ids(service, remote_ids)
            return verify_gmail_messages(gone, items)

        folders = cast(list[str], account.folders) or ["INBOX"]
        # Polymorphic rows load their mail columns lazily, which released() forbids
        stored = [
            (cast(str, msg.message_id), cast(str, msg.folder) or "INBOX", msg.imap_uid)
            for msg in mail
            if msg.imap_uid is not None
        ]
        with released(session), imap_connection(account) as conn:
            imap_uids = {folder: get_folder_uids(conn, folder) for folder in folders}
            moved = {
                message_id
                for message_id, folder, uid in stored
                if (uids := imap_uids.get(folder)) is not None and uid not in uids
            }
            locations = locate_imap_messages(conn, moved)
        return verify_imap_messages(imap_uids, locations, items)

    except Exception as e:
        logger.exception(f"Email verification failed for account {account_id}")
        return {
            item.id: VerificationResult(item.id, exists=True, error=str(e))
            for item in items
        }


# =============================================================================
# GitHub Verification
# =============================================================================


def get_github_batch_key(item: SourceItem) -> tuple[str, Any]:
    """Return batch key for grouping GitHub items by repo."""
    gh_item = cast(GithubItem, item)
    return (cast(str, gh_item.type), gh_item.repo_id)


def verify_github_items(
    session: DBSession,
    repo_id: int,
    items: Sequence[SourceItem],
) -> dict[int, VerificationResult]:
    """Verify GitHub issues/PRs exist using batch API."""
    repo = session.get(GithubRepo, repo_id)
    if not repo:
        return {
            item.id: VerificationResult(item.id, exists=True, error="Repo deleted")
            for item in items
        }

    account = repo.account
    if not account or not cast(bool, account.active):
        return {
            item.id: VerificationResult(item.id, exists=True, error="Account inactive")
            for item in items
        }

    results: dict[int, VerificationResult] = {}

    # Separate verifiable items (issues/PRs with numbers) from non-verifiable ones
    verifiable: list[tuple[SourceItem, int, str]] = []  # (item, number, kind)
    for item in items:
        gh_item = cast(GithubItem, item)
        kind = cast(str, gh_item.kind)
        number = cast(int | None, gh_item.number)

        if kind not in ("issue", "pr") or number is None:
            # Non-verifiable items (comments, project_cards) - preserve
            results[item.id] = VerificationResult(item.id, exists=True)
        else:
            verifiable.append((item, number, kind))

    if not verifiable:
        return results

    try:
        credentials = GithubCredentials(
            auth_type=cast(str, account.auth_type),
            access_token=cast(str | None, account.access_token),
            app_id=cast(int | None, account.app_id),
            installation_id=cast(int | None, account.installation_id),
            private_key=cast(str | None, account.private_key),
        )
        owner = cast(str, repo.owner)
        name = cast(str, repo.name)
        batch_items = [(number, kind) for _, number, kind in verifiable]

        # A rate limit can hold these for minutes; building an App client fetches a token.
        with released(session):
            client = GithubClient(credentials, max_rate_limit_wait=WORKER_MAX_RATE_LIMIT_WAIT)
            existence_map = client.items_exist(owner, name, batch_items)

        for item, number, kind in verifiable:
            exists = existence_map.get((number, kind), False)
            results[item.id] = VerificationResult(item.id, exists=exists)

    except Exception as e:
        logger.exception(f"GitHub verification failed for repo {repo_id}")
        # On error, preserve all verifiable items (don't mark as missing)
        for item, _, _ in verifiable:
            results[item.id] = VerificationResult(item.id, exists=True, error=str(e))

    return results


# =============================================================================
# Verifier Registry
# =============================================================================

# Maps source type to (batch_key_fn, verify_fn)
BatchKeyFn = Callable[[SourceItem], tuple[str, Any]]
VerifyFn = Callable[[DBSession, int, Sequence[SourceItem]], dict[int, VerificationResult]]

VERIFIERS: dict[str, tuple[BatchKeyFn, VerifyFn]] = {
    "mail_message": (get_email_batch_key, verify_emails),
    "github_pr": (get_github_batch_key, verify_github_items),
    "github_issue": (get_github_batch_key, verify_github_items),
}


# =============================================================================
# Core Verification Logic
# =============================================================================


def select_items_for_verification(
    session: DBSession,
    batch_size: int = settings.VERIFICATION_BATCH_SIZE,
    source_types: list[str] | None = None,
) -> list[SourceItem]:
    """
    Select items needing verification, prioritizing:
    1. Items never verified (last_verified_at IS NULL)
    2. Items with oldest last_verified_at

    Only selects from source types with registered verifiers.
    """
    verifiable_types = list(VERIFIERS.keys())
    if source_types:
        verifiable_types = [t for t in source_types if t in verifiable_types]

    if not verifiable_types:
        return []

    cutoff = datetime.now(timezone.utc) - timedelta(
        hours=settings.VERIFICATION_INTERVAL_HOURS
    )

    stmt = (
        select(SourceItem)
        .where(
            SourceItem.type.in_(verifiable_types),
            SourceItem.embed_status == "STORED",  # Only indexed items
            (SourceItem.last_verified_at.is_(None))
            | (SourceItem.last_verified_at < cutoff),
        )
        .order_by(SourceItem.last_verified_at.asc().nullsfirst())
        .limit(batch_size)
    )

    return list(session.execute(stmt).scalars().all())


def group_items_by_batch_key(
    items: Sequence[SourceItem],
) -> dict[tuple[str, Any], list[SourceItem]]:
    """Group items by their batch key for efficient verification."""
    groups: dict[tuple[str, Any], list[SourceItem]] = {}

    for item in items:
        source_type = cast(str, item.type)
        verifier = VERIFIERS.get(source_type)
        if verifier:
            get_batch_key, _ = verifier
            key = get_batch_key(item)
            groups.setdefault(key, []).append(item)

    return groups


def delete_orphaned_item(item: SourceItem, session: DBSession) -> bool:
    """
    Delete an orphaned item and its vectors from Qdrant.

    For MailMessage items, also deletes vectors from any attachments
    (which will be cascade-deleted from the database).

    Returns True if deleted, False if preserved.
    Raises exception if Qdrant deletion fails (to prevent orphaned vectors).
    """
    # Collect all items whose vectors need deletion
    items_to_delete: list[SourceItem] = [item]

    # Include attachments for email messages (cascade will delete them from DB)
    attachments = getattr(item, "attachments", None)
    if attachments:
        items_to_delete.extend(attachments)

    # Delete vectors from Qdrant first - if this fails, don't delete from DB
    delete_chunk_vectors(chunk for i in items_to_delete for chunk in i.chunks or [])

    session.delete(item)
    logger.info(f"Deleted orphaned {item.type} {item.id}")
    return True


def process_verification_results(
    session: DBSession,
    items: Sequence[SourceItem],
    results: dict[int, VerificationResult],
) -> BatchVerificationResult:
    """
    Process verification results: update timestamps, handle failures,
    delete orphans exceeding failure threshold.
    """
    now = datetime.now(timezone.utc)
    stats = BatchVerificationResult()

    for item in items:
        result = results.get(item.id)
        if result is None:
            continue

        if result.error:
            # Not a miss, so the failure count stands; stamped all the same so a
            # source that keeps erroring goes to the back instead of filling every batch.
            item.last_verified_at = now
            stats.errors += 1
            continue

        if result.exists:
            # Item confirmed to exist
            item.last_verified_at = now
            item.verification_failures = 0
            stats.verified += 1
        else:
            # Item not found at source
            stats.orphaned += 1
            # The `or 0` handles pre-migration rows where verification_failures is NULL
            item.verification_failures = (item.verification_failures or 0) + 1

            if item.verification_failures >= settings.MAX_VERIFICATION_FAILURES:
                try:
                    if delete_orphaned_item(item, session):
                        stats.deleted += 1
                except Exception:
                    logger.exception(f"Failed to delete orphaned item {item.id}")
                    stats.errors += 1
            else:
                item.last_verified_at = now
                logger.info(
                    f"{item.type} {item.id} not found at source "
                    f"(failure {item.verification_failures}/{settings.MAX_VERIFICATION_FAILURES})"
                )

    return stats


def verify_items(
    session: DBSession,
    source_type: str,
    batch_key: Any,
    item_ids: list[int],
) -> BatchVerificationResult:
    """
    Verify a batch of items from a single source/account.

    This is the main entry point for the celery task.
    """
    verifier = VERIFIERS.get(source_type)
    if not verifier:
        logger.error(f"No verifier for {source_type}")
        return BatchVerificationResult()

    _, verify_fn = verifier

    # Use SQLAlchemy polymorphism - query SourceItem and it returns the right subclass
    items = (
        session.query(SourceItem).filter(SourceItem.id.in_(item_ids)).all()
    )

    if not items:
        return BatchVerificationResult()

    results = verify_fn(session, batch_key, items)

    return process_verification_results(session, items, results)
