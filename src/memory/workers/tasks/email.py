import contextlib
import enum
import logging
import pathlib
import time
from datetime import datetime, timedelta, timezone
from email.parser import HeaderParser
from email.utils import parseaddr
from typing import Callable, Generator, Iterator, cast

from sqlalchemy.exc import IntegrityError

from memory.common import settings
from memory.common.celery_app import PROCESS_EMAIL, SYNC_ACCOUNT, app
from memory.common.db.connection import DBSession, make_session, released
from memory.common.db.models import EmailAccount, MailMessage, is_backfill, item_event
from memory.common.db.models.source_item import clean_filename
from memory.common.email_sender import PASSWORD_RESET_HEADER, PASSWORD_RESET_SUBJECT
from memory.common.redis_lock import Lock, distributed_lock
from memory.parsers.email import EmailMessage, MimeTooDeep, parse_email_message
from memory.workers.email import (
    FolderMessage,
    create_mail_message,
    delete_emails,
    delete_removed_emails,
    fetch_gmail_messages_by_ids,
    get_gmail_label_ids,
    get_gmail_service,
    gmail_gone_message_ids,
    imap_connection,
    list_gmail_message_ids,
    process_folder,
    vectorize_email,
)
from memory.common.jobs import killed_its_worker, tracked_task

logger = logging.getLogger(__name__)

# Lock timeout for email sync (15 minutes - email sync can take a while)
EMAIL_SYNC_LOCK_TIMEOUT = 900


class SyncLock:
    """An account's sync lock, renewed between messages once a third of its TTL
    has passed since the last renewal. A single fetch longer than two thirds of
    the TTL still loses it."""

    def __init__(self, lock: Lock, clock: Callable[[], float] = time.monotonic):
        self.lock = lock
        self.clock = clock
        self.renewed_at = clock()
        self.lost = False

    def held(self) -> bool:
        """Renew the lock if it's due; False once it has been lost."""
        now = self.clock()
        if self.lost or now - self.renewed_at < self.lock.ttl_seconds / 3:
            return not self.lost
        self.renewed_at = now
        self.lost = not self.lock.extend()
        return not self.lost

    def taken_over(self) -> bool:
        return self.lock.taken_over()


@contextlib.contextmanager
def email_sync_lock(account_id: int) -> Generator[SyncLock | None, None, None]:
    """Distributed lock for email account sync to prevent duplicate processing.

    Yields a :class:`SyncLock` if acquired, or ``None`` if another sync is in
    progress. Atomic check-and-delete release is handled by the underlying
    helper so we never clobber another worker's lock.
    """
    lock_key = f"memory:lock:email_sync:{account_id}"
    with distributed_lock(lock_key, EMAIL_SYNC_LOCK_TIMEOUT) as lock:
        if lock is None:
            logger.info(
                f"Email sync lock already held for account {account_id}, skipping"
            )
            yield None
            return
        yield SyncLock(lock)


def spool_filename(account_id: int, message_id: str, sha256_hex: str) -> str:
    """Deterministic spool filename for a raw email awaiting processing.

    Keyed by account, server message id and content hash so re-enqueueing the
    same message overwrites its own file instead of leaking a new one. Only this
    bare filename (never an absolute path) crosses the Celery broker and the
    PendingJob params, so its length stays bounded regardless of
    ``FILE_STORAGE_DIR`` and it can't be truncated by the params snapshot's
    200-char cap — which a long absolute path could, silently breaking retry.
    """
    return f"{account_id}-{clean_filename(message_id)}-{sha256_hex[:16]}.eml"


def spool_path(filename: str) -> pathlib.Path:
    """Resolve a spool filename to its path under EMAIL_SPOOL_DIR.

    Uses only the basename so a crafted/garbled filename from job params can't
    escape the spool directory via ``..`` segments.
    """
    return settings.EMAIL_SPOOL_DIR / pathlib.Path(filename).name


def spool_raw_email(
    account_id: int, message_id: str, raw_email: str, sha256_hex: str
) -> str:
    """Persist a raw email to the spool dir; return its (bare) filename.

    A single RFC822 message carries its attachments inline as base64, so
    passing ``raw_email`` straight to the broker put hundreds of KB per task
    into Redis — a large backfill ballooned it to gigabytes and tripped
    ``stop-writes-on-bgsave-error``. Spooling the body to disk and sending only
    the filename keeps the broker message tiny.
    """
    name = spool_filename(account_id, message_id, sha256_hex)
    path = spool_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Pin UTF-8 on both write and read: raw_email is a Unicode str (decoded
    # upstream with errors="replace") that can hold arbitrary codepoints, and
    # the enqueuing and worker processes may run under different/locale-default
    # encodings (e.g. C/POSIX in a minimal container). An unpinned codec could
    # raise UnicodeEncodeError or silently corrupt the body across a mismatch.
    path.write_text(raw_email, encoding="utf-8")
    return name


def read_spooled_email(filename: str) -> str | None:
    """Read a spooled raw email by filename, or None if it is no longer present."""
    try:
        return spool_path(filename).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def find_stored_message(
    db: DBSession, account_id: int, parsed_email: EmailMessage
) -> MailMessage | None:
    """This account's stored copy of this email, matched by Message-ID, so a
    re-delivery with a changed body (GitHub re-sends notifications this way)
    isn't stored again. Other accounts' mail never counts: anyone can put any
    Message-ID on mail they send."""
    return (
        db.query(MailMessage)
        .filter_by(email_account_id=account_id, message_id=parsed_email["message_id"])
        .first()
    )


# Clocks and time zones that are a little off, not a Date written to sort first.
MAX_DATE_AHEAD = timedelta(days=1)


def trusted_sent_at(claimed: datetime | None, received_at: datetime | None) -> datetime | None:
    """The Date header, unless it is missing, unparseable, without a known zone
    (the sender's clock is then unknown) or later than the server received the
    mail: then the server's time. An earlier Date is kept, as mail moved
    between servers is received long after it was sent."""
    if received_at is None:
        return claimed
    if claimed is None or claimed.tzinfo is None:
        return received_at
    return received_at if claimed > received_at + MAX_DATE_AHEAD else claimed


def store_email_message(
    account_id: int,
    message_id: str,
    folder: str,
    raw_email: str,
    received_at: datetime | None = None,
) -> dict:
    """Parse a raw email and persist it (with attachments and embeddings).
    It is backfill when it was received, or else sent, long before now."""
    parsed_email: EmailMessage | None = None
    try:
        with make_session() as db:
            account = db.get(EmailAccount, account_id)
            if not account:
                logger.error(f"Account {account_id} not found")
                return {"status": "error", "error": "Account not found"}

            try:
                parsed_email = parse_email_message(raw_email)
            except MimeTooDeep:
                logger.warning("Not storing message %s of account %s: MIME nested too deeply", message_id, account_id)
                return {"status": "skipped", "reason": "unparseable", "message_id": message_id}
            if find_stored_message(db, account_id, parsed_email):
                return {"status": "already_exists", "message_id": message_id}
            parsed_email["sent_at"] = trusted_sent_at(parsed_email["sent_at"], received_at)

            mail_message = create_mail_message(
                db,
                account.tags,
                folder,
                parsed_email,
                email_account_id=account_id,
                imap_uid=message_id,
            )
            # The attachments are on disk or in their rows now; their decoded
            # bytes would otherwise stay in memory through vectorize_email.
            parsed_email["attachments"] = []

            db.flush()
            # The flush drops attachments whose content is already stored.
            items = [mail_message, *(a for a in mail_message.attachments if a in db)]
            for item in items:
                item.apply_inherited_access_control()
            # The receiving server's time, as a sender can forge Date.
            backfill = is_backfill(received_at or mail_message.sent_at)
            # Subscriptions match an event's item: each attachment is an item of its own.
            db.add_all(item_event(db, item, None, backfill) for item in items)
            vectorize_email(mail_message, db.commit)

            db.commit()

            logger.debug(f"Stored embedding for mail message {mail_message.id}")

            return {
                "status": "processed",
                "mail_message_id": cast(int, mail_message.id),
                "message_id": message_id,
                "chunks_count": len(mail_message.chunks),
                "attachments_count": len(mail_message.attachments),
            }
    except IntegrityError:
        # Attachments' sha256 is unique as well, so the violation may be a
        # rival's copy of an attachment rather than of this mail: only a stored
        # copy of the mail makes it handled, otherwise the job fails and keeps
        # its spool file for the retry.
        if parsed_email is None:
            raise
        with make_session() as db:
            if not find_stored_message(db, account_id, parsed_email):
                raise
        logger.info(f"Message {message_id} already exists (concurrent insert)")
        return {"status": "already_exists", "message_id": message_id}


@app.task(name=PROCESS_EMAIL)
@tracked_task
def process_message(
    account_id: int,
    message_id: str,
    folder: str,
    spool_name: str,
    received_at: str | None = None,
) -> dict:
    """
    Process a single email message and store it in the database.

    Args:
        account_id: ID of the EmailAccount
        message_id: UID of the message on the server
        folder: Folder name where the message is stored
        spool_name: Filename of the spooled raw email under EMAIL_SPOOL_DIR
            (written by ``queue_message``); read here and deleted once handled.
        received_at: ISO time the mail server received the message, if known

    Returns:
        dict with processing result
    """
    logger.debug(f"Processing message {message_id} for account {account_id}")
    raw_email = read_spooled_email(spool_name)
    if raw_email is None:
        # Spool file gone (e.g. a previous run already consumed it, or a hard
        # crash between enqueue and processing). The next account sync re-fetches
        # and re-spools the message, so this is a safe no-op rather than an error.
        logger.warning(
            f"Spool file missing for message {message_id} "
            f"(account {account_id}): {spool_name}"
        )
        return {"status": "skipped", "reason": "spool_missing"}

    if not raw_email.strip():
        logger.warning(f"Empty email message received for account {account_id}")
        spool_path(spool_name).unlink(missing_ok=True)
        return {"status": "skipped", "reason": "empty_content"}

    received = datetime.fromisoformat(received_at) if received_at else None
    result = store_email_message(account_id, message_id, folder, raw_email, received)
    # Delete only on a handled outcome. On an uncaught error this line is
    # skipped so the spool file survives and recovery can re-read it two ways:
    # the next account re-sync re-spools to the same deterministic filename (and
    # deletes on success), and a manual retry of the FAILED job re-dispatches
    # with the same spool_name — queue_message enqueues by keyword, so it's
    # captured in the job params. A repeatedly-failing message thus leaves at
    # most one stale file, so no separate orphan sweeper is needed.
    spool_path(spool_name).unlink(missing_ok=True)
    return result


def is_password_reset_mail(raw_email: str) -> bool:
    # A reset link in a synced mailbox would let anyone who can read that
    # mailbox take over the recipient's account. Headers only: the body is
    # base64/QP encoded, and spoofing these merely hides the spoofer's own mail.
    headers = HeaderParser().parsestr(raw_email)
    if headers.get(PASSWORD_RESET_HEADER):
        return True
    sender = parseaddr(str(headers.get("From", "")))[1]
    return (
        bool(settings.PASSWORD_RESET_FROM_EMAIL)
        and sender.lower() == settings.PASSWORD_RESET_FROM_EMAIL.lower()
        and str(headers.get("Subject", "")).strip() == PASSWORD_RESET_SUBJECT
    )


class QueueOutcome(enum.Enum):
    """What ``queue_message`` did with a message."""

    QUEUED = "queued"
    STORED_HERE = "stored_here"
    PASSWORD_RESET = "password_reset"
    KILLS_WORKER = "kills_worker"
    UNPARSEABLE = "unparseable"


# Declines a later sync would repeat for as long as the message exists.
LASTING_DECLINES = frozenset(
    {
        QueueOutcome.STORED_HERE,
        QueueOutcome.PASSWORD_RESET,
        QueueOutcome.KILLS_WORKER,
        QueueOutcome.UNPARSEABLE,
    }
)


def queue_message(
    db: DBSession,
    account_id: int,
    message_id: str,
    folder: str,
    raw_email: str,
    received_at: datetime | None = None,
) -> QueueOutcome:
    """Parse, dedup, spool, and queue a single message for async processing.

    Returns QUEUED if the message was newly queued, else why it was not: a
    copy is already stored by this account, it is password-reset mail, it
    killed its worker before, or it is nested too deeply to parse.

    On any failure the shared session is rolled back before the exception
    propagates: a dropped connection (e.g. Postgres' idle-in-transaction
    timeout firing mid-sync) otherwise poisons the transaction and every
    subsequent statement cascades into PendingRollbackError. pool_pre_ping
    then hands out a live connection on the next statement.
    """
    if is_password_reset_mail(raw_email):
        return QueueOutcome.PASSWORD_RESET
    try:
        parsed_email = parse_email_message(raw_email, with_attachments=False)
    except MimeTooDeep:
        logger.warning("Not queueing message %s of account %s: MIME nested too deeply", message_id, account_id)
        return QueueOutcome.UNPARSEABLE
    spooled: str | None = None
    try:
        if find_stored_message(db, account_id, parsed_email):
            return QueueOutcome.STORED_HERE
        if killed_its_worker(db, "process_message", account_id=account_id, message_id=message_id):
            logger.warning(
                "Not queueing message %s of account %s: it keeps killing its worker",
                message_id,
                account_id,
            )
            return QueueOutcome.KILLS_WORKER
        spooled = spool_raw_email(
            account_id, message_id, raw_email, parsed_email["hash"].hex()
        )
        # Enqueue by keyword (not positionally) so tracked_task's _build_job_params
        # captures these in the PendingJob params — which is what lets a manual
        # retry of a failed job reconstruct the call (including spool_name).
        process_message.delay(
            account_id=account_id,
            message_id=message_id,
            folder=folder,
            spool_name=spooled,
            received_at=received_at and received_at.isoformat(),
        )
        return QueueOutcome.QUEUED
    except Exception:
        # If we spooled the body but never got it onto the queue (e.g. the
        # broker is unreachable — the exact failure this change guards against),
        # drop the orphaned file so a failing backfill can't litter the spool
        # dir with one stale .eml per message.
        if spooled is not None:
            spool_path(spooled).unlink(missing_ok=True)
        db.rollback()
        raise


# IMAP SEARCH SINCE compares days in the server's timezone, which can be a day
# behind ours; mail fetched twice is dropped by Message-ID.
SYNC_OVERLAP = timedelta(days=1)

# How long mail that fails to fetch or queue holds an IMAP account's cutoff
# back. Every sync re-downloads all mail since the cutoff, so mail still
# failing after this long is given up on rather than re-fetching ever more.
FAILURE_HOLD_LIMIT = timedelta(days=3)
# The same for an account that never synced cleanly, whose every retry
# re-downloads the whole mailbox.
FIRST_SYNC_HOLD_LIMIT = timedelta(hours=6)


def get_cutoff_date(account: EmailAccount, since_date: str | None) -> datetime:
    """The date to sync from: ``since_date`` if given, else a day before the
    start of the last clean sync."""
    if since_date:
        return datetime.fromisoformat(since_date)
    last_sync_at = cast(datetime | None, account.last_sync_at)
    if not last_sync_at:
        return datetime(1970, 1, 1)
    return last_sync_at - SYNC_OVERLAP


def process_email_batch(
    account: EmailAccount,
    db: DBSession,
    messages: Iterator[FolderMessage],
    folder: str = "INBOX",
    lock: SyncLock | None = None,
) -> dict:
    """
    Process a batch of emails, queuing them for async processing.

    Args:
        account: EmailAccount being synced
        db: Database session
        messages: (message_id, raw_email, received_at) tuples, or None for a
            message that couldn't be fetched, which counts as an error
        folder: Folder name for the messages
        lock: The sync's lock, renewed as messages are fetched

    Returns:
        Stats dict with messages_found, new_messages, errors, and declined_ids:
        the ids of messages a later sync would decline again (see
        ``LASTING_DECLINES``; failures are not among them)
    """
    messages_found = 0
    new_messages = 0
    errors = 0
    declined_ids: list[str] = []

    for message in messages:
        messages_found += 1

        if lock and not lock.held():
            logger.warning(f"Account {account.id}: sync lost its lock - aborting")
            return {
                "messages_found": messages_found,
                "new_messages": new_messages,
                "errors": errors,
                "declined_ids": declined_ids,
                "aborted": True,
                "abort_reason": "lock_extension_failed",
            }

        if message is None:
            errors += 1
            continue
        message_id, raw_email, received_at = message
        try:
            outcome = queue_message(
                db, cast(int, account.id), message_id, folder, raw_email, received_at
            )
        except Exception:
            logger.exception(f"Error queuing message {message_id}")
            errors += 1
            continue
        # Fetching the next message can outlast Postgres' idle-in-transaction timeout
        db.commit()
        if outcome is QueueOutcome.QUEUED:
            new_messages += 1
        elif outcome in LASTING_DECLINES:
            declined_ids.append(message_id)

    return {
        "messages_found": messages_found,
        "new_messages": new_messages,
        "errors": errors,
        "declined_ids": declined_ids,
    }


def finalize_sync(
    account: EmailAccount,
    db: DBSession,
    started_at: datetime,
    error: Exception | str | None = None,
    move_cutoff: bool = False,
) -> None:
    """Record how the sync that began at ``started_at`` ended.

    ``move_cutoff`` moves ``last_sync_at`` to the sync's start, so mail that
    arrived while it ran is fetched next time; mail older than that isn't.

    ``error`` is the exception that aborted the sync, or a message for one that
    finished with failures; the latter keeps the sync's own writes.
    """
    if isinstance(error, Exception):
        # The failing sync may have left the session in a poisoned
        # transaction (e.g. a dropped connection mid-query). Roll back
        # first so the sync_error write can actually be committed instead
        # of cascading into PendingRollbackError and losing the status.
        db.rollback()
    if move_cutoff:
        account.last_sync_at = started_at
    account.record_sync(error or None)
    db.commit()


def sync_imap_messages(
    account: EmailAccount,
    db: DBSession,
    cutoff_date: datetime,
    lock: SyncLock | None = None,
) -> dict:
    """Sync emails from an IMAP account."""
    folders_to_process: list[str] = cast(list[str], account.folders) or ["INBOX"]
    messages_found = 0
    new_messages = 0
    errors = 0
    deleted_messages = 0
    unavailable_folders: list[str] = []
    over_budget = False

    def aborted() -> dict:
        return {
            "messages_found": messages_found,
            "new_messages": new_messages,
            "errors": errors,
            "aborted": True,
            "abort_reason": "lock_extension_failed",
        }

    with imap_connection(account) as conn:
        for folder in folders_to_process:
            if lock and not lock.held():
                logger.warning(f"Account {account.id}: sync lost its lock - aborting")
                return aborted()

            # Close any transaction left open by the previous folder's
            # delete pass before fetching this folder. Fetching a folder
            # can take a long time on large folders, and a session left
            # idle-in-transaction during it gets killed by Postgres.
            db.commit()

            folder_stats = process_folder(
                conn,
                folder,
                account,
                cutoff_date,
                lambda messages: process_email_batch(account, db, messages, folder, lock),
            )

            messages_found += folder_stats["messages_found"]
            new_messages += folder_stats["new_messages"]
            errors += folder_stats["errors"]
            if folder_stats.get("aborted"):
                return aborted()
            if getattr(conn, "over_connection_budget", False):
                # Every later read on this connection aborts, so stop here and
                # hold the cutoff for the mail not fetched.
                over_budget = True
                errors += 1
                break
            if folder_stats["unavailable"]:
                unavailable_folders.append(folder)
                continue

            if lock and not lock.held():
                logger.warning(f"Account {account.id}: sync lost its lock - aborting")
                return aborted()
            deleted_messages += delete_removed_emails(
                conn, db, cast(int, account.id), folder, lock and lock.held
            )

    if lock and not lock.held():
        logger.warning(f"Account {account.id}: sync lost its lock - aborting")
        return aborted()
    return {
        "messages_found": messages_found,
        "new_messages": new_messages,
        "deleted_messages": deleted_messages,
        "errors": errors,
        "unavailable_folders": unavailable_folders,
        "folders_processed": len(folders_to_process),
        "over_connection_budget": over_budget,
    }


def sync_gmail_messages(
    account: EmailAccount,
    db: DBSession,
    cutoff_date: datetime,
    lock: SyncLock | None = None,
) -> dict:
    """Sync emails from a Gmail account using the Gmail API.

    Syncs the account's selected labels, or with none selected all mail outside
    Spam and Trash. Every sync lists the ids and fetches only those not stored
    yet and not declined by an earlier sync, so it needs no date cutoff and
    picks up mail archived before it ran.
    """
    service = get_gmail_service(account, db)
    folders = cast(list[str], account.folders)
    with released(db):
        mailbox_ids = list_gmail_message_ids(service)
        synced_ids = (
            list_gmail_message_ids(service, get_gmail_label_ids(service, folders))
            if folders
            else mailbox_ids
        )

    stored_ids = {
        uid
        for (uid,) in db.query(MailMessage.imap_uid).filter(
            MailMessage.email_account_id == account.id,
            MailMessage.imap_uid.isnot(None),
        )
    }
    declined_ids = set(account.gmail_declined_ids or [])
    new_message_ids = synced_ids - stored_ids - declined_ids

    # Release the read transaction from the existing-UID query before the
    # Gmail body fetch, which is network-bound and can exceed the 60s
    # idle_in_transaction_session_timeout if a transaction is held open.
    db.commit()

    # Fetch content only for new messages
    messages = fetch_gmail_messages_by_ids(service, new_message_ids)
    stats = process_email_batch(account, db, messages, folder="INBOX", lock=lock)
    newly_declined = set(stats.pop("declined_ids"))
    if stats.get("aborted"):
        return stats
    account.gmail_declined_ids = sorted((declined_ids & mailbox_ids) | newly_declined)

    # Losing a synced label (archiving, relabelling) keeps a message; only one
    # missing from the whole mailbox might be gone, and Gmail confirms which.
    gone_ids = gmail_gone_message_ids(service, stored_ids - mailbox_ids - synced_ids)
    emails_to_delete = (
        db.query(MailMessage)
        .filter(
            MailMessage.email_account_id == account.id,
            MailMessage.imap_uid.in_(gone_ids),
        )
        .all()
    )
    deleted_count = delete_emails(emails_to_delete, db)

    return {
        "messages_found": len(synced_ids),
        "new_messages": stats["new_messages"],
        "deleted_messages": deleted_count,
        "errors": stats["errors"],
    }


def hold_limit(account: EmailAccount) -> timedelta:
    """How long failed mail may hold this account's cutoff back."""
    if account.last_sync_at is None:
        return FIRST_SYNC_HOLD_LIMIT
    return FAILURE_HOLD_LIMIT


def describe_span(span: timedelta) -> str:
    """``span`` in whole days, or whole hours when under a day."""
    if span.days:
        return f"{span.days} days"
    return f"{span.seconds // 3600} hours"


def gives_up_on_failures(account: EmailAccount, errors: int, now: datetime) -> bool:
    """Whether this IMAP sync moves the cutoff past mail it failed to fetch or
    queue, because the cutoff has been held for ``hold_limit(account)``.

    Gmail syncs retry failed mail whatever ``last_sync_at`` says.
    """
    if account.account_type == "gmail":
        return False
    held_since = cast(datetime | None, account.last_sync_at) or cast(
        datetime, account.created_at
    )
    if now - held_since < hold_limit(account):
        return False
    logger.warning(
        f"Account {account.id}: moving the sync cutoff past {errors} failed "
        f"messages or folders, held since {held_since.isoformat()}"
    )
    return True


SYNC_ABORTED = (
    "the sync went too long without renewing its lock and stopped; "
    "the next sync tries again"
)


OVER_CONNECTION_BUDGET = (
    "the sync stopped at MAX_IMAP_CONNECTION_BYTES, the most one sync may download; "
    "it starts from the same mail each time, so raise the setting above the "
    "mailbox's size"
)


def failure_notes(
    errors: int, unavailable: list[str], gave_up_after: timedelta | None
) -> list[str]:
    """The sync error lines for a sync's failures. ``gave_up_after`` is how
    long failed mail held the cutoff before this sync moved on, if it did."""
    notes = []
    if unavailable:
        notes.append(
            f"the server won't open folder(s) {', '.join(unavailable)}; "
            "check the account's folder list"
        )
    if errors and gave_up_after:
        notes.append(
            f"{errors} messages or folders could not be fetched or queued for "
            f"over {describe_span(gave_up_after)}; the sync moved on without them"
        )
    elif errors:
        notes.append(
            f"{errors} messages or folders could not be fetched or queued; "
            "the next sync tries them again"
        )
    return notes


def sync_failures(
    account: EmailAccount, stats: dict, now: datetime
) -> tuple[str | None, bool]:
    """What a finished sync tells the user (None if nothing failed), and
    whether it moves the cutoff.

    Failed mail holds the cutoff back for up to ``hold_limit(account)``. A
    folder that no longer exists never does: it fails until the folder list
    is fixed.
    """
    errors = stats.get("errors", 0)
    limit = hold_limit(account)
    gave_up = bool(errors) and gives_up_on_failures(account, errors, now)
    notes = failure_notes(
        errors, stats.get("unavailable_folders", []), limit if gave_up else None
    )
    if stats.get("over_connection_budget"):
        notes.insert(0, OVER_CONNECTION_BUDGET)
    return "; ".join(notes) or None, gave_up or not errors


@app.task(name=SYNC_ACCOUNT)
@tracked_task
def sync_account(account_id: int, since_date: str | None = None) -> dict:
    """
    Synchronize emails from a specific account.

    Args:
        account_id: ID of the EmailAccount to sync
        since_date: ISO format date string to sync since

    Returns:
        dict with stats about the sync operation
    """
    logger.info(f"Syncing account {account_id} since {since_date}")
    started_at = datetime.now(timezone.utc)

    # Use distributed lock to prevent concurrent syncs of the same account
    with email_sync_lock(account_id) as lock:
        if lock is None:
            return {"status": "skipped", "reason": "sync already in progress"}

        with make_session() as db:
            account = db.query(EmailAccount).filter(EmailAccount.id == account_id).first()
            if not account or not cast(bool, account.active):
                logger.warning(f"Account {account_id} not found or inactive")
                return {"status": "error", "error": "Account not found or inactive"}

            account_type = cast(str, account.account_type) or "imap"
            cutoff_date = get_cutoff_date(account, since_date)

            # Release the read transaction opened by loading the account
            # before the sync does network I/O (IMAP connect/fetch, Gmail
            # API calls). Otherwise the session sits "idle in transaction"
            # for the duration of the fetch and Postgres' 60s
            # idle_in_transaction_session_timeout kills the connection
            # mid-sync. expire_on_commit=False keeps `account` usable here.
            db.commit()

            try:
                if account_type == "gmail":
                    stats = sync_gmail_messages(account, db, cutoff_date, lock)
                else:
                    stats = sync_imap_messages(account, db, cutoff_date, lock)

                if stats.get("aborted"):
                    db.refresh(account)
                    # A sync that took the lock over records its own outcome:
                    # it holds the lock while running, and once finished
                    # cleanly it has moved the cutoff past our start.
                    last_sync = cast(datetime | None, account.last_sync_at)
                    superseded = last_sync is not None and last_sync > started_at
                    if not superseded and not lock.taken_over():
                        finalize_sync(account, db, started_at, SYNC_ABORTED)
                    return {"status": "aborted", **stats}

                error, move_cutoff = sync_failures(account, stats, started_at)
                finalize_sync(account, db, started_at, error, move_cutoff)

            except Exception as e:
                logger.exception(f"Error syncing account {account_id}")
                finalize_sync(account, db, started_at, error=e)
                return {"status": "error", "error": str(e)}

            return {
                "status": "completed",
                "account_type": account_type,
                "account": account.email_address,
                "since_date": cutoff_date.isoformat(),
                **stats,
            }
