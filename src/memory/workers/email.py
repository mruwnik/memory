import base64
import email as email_parser
import hashlib
import imaplib
import ssl
import logging
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parseaddr
from collections.abc import Buffer as ReadableBuffer
from typing import Callable, Generator, Hashable, Iterable, Iterator, NamedTuple, Sequence, cast

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from sqlalchemy.orm import Session, object_session, scoped_session

from memory.common import collections, embedding, mail_connect, paths, settings
from memory.common.content_processing import (
    chunk_ids_by_collection,
    delete_vectors,
    push_chunks_to_qdrant,
)
from memory.common.db.models import EmailAccount, EmailAttachment, MailMessage
from memory.common.people import link_people
from memory.parsers.email import (
    Attachment,
    EmailMessage,
    RawEmailResponse,
    decode_raw_email,
    normalize_message_id,
)
from memory.parsers.google_drive import refresh_credentials

logger = logging.getLogger(__name__)


def process_attachment(
    attachment: Attachment, message: MailMessage, tag: str = ""
) -> EmailAttachment | None:
    """Process an attachment, storing large files on disk and returning metadata.

    Args:
        attachment: Attachment dictionary with metadata and content
        message: MailMessage instance to use for file path generation

    Returns:
        Processed attachment dictionary with appropriate metadata
    """
    content, file_path = None, None
    if not (real_content := attachment.get("content")):
        pass  # No content, so just save the metadata
    elif attachment["size"] <= settings.MAX_INLINE_ATTACHMENT_SIZE and attachment[
        "content_type"
    ].startswith("text/"):
        content = attachment.get("text") or real_content.decode("utf-8", errors="replace")
    else:
        file_path = message.safe_filename(attachment["filename"], tag)
        try:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_bytes(real_content)
        except Exception:
            logger.exception("Failed to save an attachment to disk")
            return None

    return EmailAttachment(
        modality=collections.get_modality(attachment["content_type"]),
        sha256=account_hash(
            hashlib.sha256(real_content if real_content else str(attachment).encode()).digest(),
            message.email_account_id,
        ),
        tags=["email"] + (message.tags or []),
        size=attachment["size"],
        mime_type=attachment["content_type"],
        mail_message=message,
        content=content,
        filename=file_path and paths.to_db_filename(file_path),
    )


def repeated_flags(values: Sequence[Hashable]) -> list[bool]:
    """For each value, whether it already occurred earlier in the sequence."""
    seen: set[Hashable] = set()
    flags = []
    for value in values:
        flags.append(value in seen)
        seen.add(value)
    return flags


def process_attachments(
    attachments: list[Attachment], message: MailMessage
) -> list[EmailAttachment]:
    """
    Process email attachments, storing large files on disk and returning metadata.

    Args:
        attachments: List of attachment dictionaries with metadata and content
        message_id: Email message ID to use in file path generation

    Returns:
        List of processed attachment dictionaries with appropriate metadata
    """
    names = [message.safe_filename(a["filename"]) for a in attachments]
    # A repeated name gets a content-hash tag: stable across reingests, and two
    # copies of the same file may share a path.
    repeated = repeated_flags(names)
    tags = [
        hashlib.sha256(a.get("content") or b"").hexdigest()[:8] if again else ""
        for a, again in zip(attachments, repeated)
    ]
    return [
        attachment
        for a, tag in zip(attachments, tags)
        if (attachment := process_attachment(a, message, tag))
    ]


def account_hash(content_hash: bytes, email_account_id: int | None) -> bytes:
    """Each account keeps its own copy of mail that reached several accounts,
    attachments included, so the stored hash, unique across all items, is the
    account's."""
    return hashlib.sha256(f"{email_account_id}:".encode() + content_hash).digest()


def create_mail_message(
    db_session: Session | scoped_session,
    tags: list[str],
    folder: str,
    parsed_email: EmailMessage,
    email_account_id: int | None = None,
    imap_uid: str | None = None,
) -> MailMessage:
    """
    Create a new mail message record and associated attachments.

    Args:
        db_session: Database session
        tags: Tags to apply to the message
        folder: IMAP folder name
        parsed_email: Parsed email data
        email_account_id: ID of the EmailAccount this message belongs to
        imap_uid: IMAP UID for deletion tracking

    Returns:
        Newly created MailMessage
    """
    raw_email = parsed_email["raw_email"]
    mail_message = MailMessage(
        modality="mail",
        sha256=account_hash(parsed_email["hash"], email_account_id),
        tags=tags,
        size=len(raw_email),
        mime_type="message/rfc822",
        embed_status="RAW",
        message_id=parsed_email["message_id"],
        subject=parsed_email["subject"],
        sender=parsed_email["sender"],
        recipients=parsed_email["recipients"],
        sent_at=parsed_email["sent_at"],
        content=raw_email,
        parsed_body=parsed_email["body"],
        folder=folder,
        email_account_id=email_account_id,
        imap_uid=imap_uid,
    )

    db_session.add(mail_message)

    if parsed_email["attachments"]:
        attachments = process_attachments(parsed_email["attachments"], mail_message)
        db_session.add_all(attachments)
        mail_message.attachments = attachments

    # sender keeps the From header as written, display name included, so it is
    # reduced to its address to match a Person.
    sender_address = parseaddr(parsed_email["sender"] or "")[1]
    email_addresses = set(parsed_email["recipients"] or []) | {sender_address}
    link_people(db_session, mail_message, email_addresses)

    return mail_message


INTERNALDATE_PATTERN = re.compile(r'INTERNALDATE "([^"]+)"')


def parse_fetch_response(
    msg_data: Sequence[bytes | tuple[bytes, bytes]],
) -> RawEmailResponse:
    """
    The raw email and its INTERNALDATE from a FETCH response.

    ``msg_data`` is what ``imaplib``'s ``uid("FETCH", ...)`` returns: a list whose
    literal/header bytes come back as bare ``bytes`` and whose body parts come
    back as ``(header, payload)`` tuples. RFC 3501 does not guarantee the server
    echoes data items in request order, so INTERNALDATE may land in any of the
    string/tuple-header parts; scan them all rather than only the first.
    """
    received_at: datetime | None = None
    raw_email = b""
    for part in msg_data:
        header, payload = part if isinstance(part, tuple) else (part, None)
        if received_at is None and (match := INTERNALDATE_PATTERN.search(_as_text(header))):
            received_at = parse_internaldate(match.group(1))
        if payload is not None and not raw_email:
            raw_email = payload
    return raw_email, received_at


def parse_internaldate(value: str) -> datetime | None:
    try:
        return datetime.strptime(value.strip(), "%d-%b-%Y %H:%M:%S %z")
    except ValueError:
        return None


def _as_text(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def fetch_email(conn: imaplib.IMAP4, uid: str) -> RawEmailResponse | None:
    try:
        status, msg_data = conn.uid("FETCH", uid, "(UID INTERNALDATE BODY.PEEK[])")
        if status != "OK" or not msg_data or not msg_data[0]:
            logger.error(f"Error fetching message {uid!r}")
            return None

        return parse_fetch_response(msg_data)
    except Exception:
        logger.exception(f"Error processing message {uid!r}")
        return None


def folder_uids_since(conn: imaplib.IMAP4, folder: str, since_date: datetime) -> list[str]:
    """UIDs of the messages ``folder`` received on or after ``since_date``'s day
    (IMAP SEARCH ignores the time).

    Raises:
        FolderUidsError: if the folder can't be selected or searched.
    """
    return search_folder(conn, folder, f'(SINCE "{since_date.strftime("%d-%b-%Y")}")').uids


SIZED_UID_PATTERN = re.compile(rb"UID (\d+)")
SIZE_PATTERN = re.compile(rb"RFC822\.SIZE (\d+)")
# UIDs per size FETCH, keeping the command line short for servers that cap it.
SIZE_BATCH = 500


def oversized_uids(conn: imaplib.IMAP4, uids: list[str]) -> set[str]:
    """The ``uids`` whose RFC822.SIZE exceeds MAX_EMAIL_BYTES. A size answer
    carries no literal, so one is refused. A batch the server won't size is
    fetched anyway, under the response cap of the connection."""
    oversized: set[str] = set()
    for start in range(0, len(uids), SIZE_BATCH):
        batch = ",".join(uids[start:start + SIZE_BATCH])
        try:
            with refusing_literals(conn):
                status, data = conn.uid("FETCH", batch, "(UID RFC822.SIZE)")
        except (imaplib.IMAP4.error, OSError):
            logger.warning("IMAP server refused a size FETCH")
            continue
        if status != "OK":
            continue
        for line in data:
            if not isinstance(line, bytes):
                continue
            uid, size = SIZED_UID_PATTERN.search(line), SIZE_PATTERN.search(line)
            if uid and size and int(size.group(1)) > settings.MAX_EMAIL_BYTES:
                oversized.add(uid.group(1).decode())
    return oversized


def fetch_emails(
    conn: imaplib.IMAP4, uids: list[str]
) -> Iterator[tuple[str, RawEmailResponse | None]]:
    """Fetch each of ``uids`` in turn, paired with its uid: None for one that
    couldn't be fetched or is larger than MAX_EMAIL_BYTES."""
    oversized = oversized_uids(conn, uids)
    if oversized:
        logger.warning("Skipping %d messages over MAX_EMAIL_BYTES", len(oversized))
    return ((uid, None if uid in oversized else fetch_email(conn, uid)) for uid in uids)


# The response code at the start of a tagged NO, e.g. b"[NONEXISTENT] No such mailbox"
RESPONSE_CODE = re.compile(rb"^\[([\w-]+)")


def folder_is_gone(conn: imaplib.IMAP4, folder: str, response: Sequence) -> bool:
    """Whether the server refused to SELECT ``folder`` because it doesn't exist,
    rather than for a passing reason (throttling, a lock, a busy server).

    A response code decides when there is one: only RFC 5530 NONEXISTENT means
    gone. Without one, the folder is gone if LIST doesn't show it as selectable.
    An unreadable LIST counts as passing, the side that keeps the mail.
    """
    first = response[0] if response else b""
    code = RESPONSE_CODE.match(first) if isinstance(first, bytes) else None
    if code:
        return code.group(1).upper() == b"NONEXISTENT"
    try:
        listed = list_imap_folders(conn)
    except Exception:
        logger.warning("IMAP LIST failed while checking a refused folder")
        return False
    return not any(f.name == folder and f.selectable for f in listed)


class FolderSearch(NamedTuple):
    uids: list[str]
    # What the SELECT reported, if the server sent it
    uidvalidity: str | None


def search_folder(conn: imaplib.IMAP4, folder: str, criteria: str) -> FolderSearch:
    """UIDs of the messages in ``folder`` matching ``criteria``, and the
    folder's UIDVALIDITY, read before the SEARCH drops SELECT's responses.

    Raises FolderUidsError if the folder can't be selected or searched, so a
    read failure is never mistaken for a folder with nothing in it.
    """
    try:
        status, response = conn.select(imap_mailbox(folder))
    except Exception as e:
        raise FolderUidsError(f"Error selecting folder {folder}: {e}") from e
    if status != "OK" and folder_is_gone(conn, folder, response):
        raise FolderUnavailableError(f"Error selecting folder {folder}")
    if status != "OK":
        raise FolderUidsError(f"Error selecting folder {folder}")
    uidvalidity = folder_uidvalidity(conn)

    try:
        status, data = conn.uid("SEARCH", criteria)
    except Exception as e:
        raise FolderUidsError(f"Error searching folder {folder}: {e}") from e
    if status != "OK":
        raise FolderUidsError(f"Error searching folder {folder}")

    if not data or not data[0]:
        return FolderSearch([], uidvalidity)
    return FolderSearch([uid.decode() for uid in data[0].split()], uidvalidity)


# (uid, raw email, received at), or None for a message that couldn't be fetched
FolderMessage = tuple[str, str, datetime | None] | None


def process_folder(
    conn: imaplib.IMAP4,
    folder: str,
    account: EmailAccount,
    since_date: datetime,
    process_messages: Callable[[Iterator[FolderMessage]], dict],
) -> dict:
    """
    Process a single folder from an email account.

    Args:
        conn: Active IMAP connection
        folder: Folder name to process
        account: Email account configuration
        since_date: Only fetch messages newer than this date
        process_messages: Consumes the folder's messages, fetched one at a
            time, and returns their stats

    Returns:
        ``process_messages``' stats plus ``unavailable``, True when the server
        refused to open the folder. A folder that couldn't be read counts as
        one of ``errors``; an unavailable one doesn't.
    """
    try:
        uids = folder_uids_since(conn, folder, since_date)
    except FolderUnavailableError:
        logger.warning(f"Account {account.id} lists a folder the server won't open")
        return {"messages_found": 0, "new_messages": 0, "errors": 0, "unavailable": True}
    except FolderUidsError:
        logger.exception(f"Could not read a folder of account {account.id}")
        return {"messages_found": 0, "new_messages": 0, "errors": 1, "unavailable": False}

    messages = (
        None if fetched is None else (uid, decode_raw_email(fetched[0]), fetched[1])
        for uid, fetched in fetch_emails(conn, uids)
    )
    return {**process_messages(messages), "unavailable": False}


# imaplib's own limit on one response line (imaplib._MAXLINE).
IMAP_MAX_LINE = 1_000_000


class CappedResponses:
    """Bound what the server can make imaplib buffer or wait for.

    One command's response, lines and literals together, may be at most
    MAX_EMAIL_BYTES and must arrive within IMAP_COMMAND_TIMEOUT_SEC. Reads go
    through the buffered file one socket receive at a time, each waiting no
    longer than what is left of that, so a server trickling bytes in is cut off
    at the deadline rather than once the whole line or literal has arrived. The budget restarts with each
    command sent, after leftover untagged responses are dropped (imaplib reads
    a command's own responses right after it). The whole connection may
    receive at most MAX_IMAP_CONNECTION_BYTES. A literal is refused before it
    is read, from the size the server announces.
    """

    response_bytes = 0
    connection_bytes = 0
    deadline: float | None = None
    refuse_literals = False

    def send(self, data: ReadableBuffer) -> None:
        self.untagged_responses.clear()  # pyright: ignore[reportAttributeAccessIssue]
        self.response_bytes = 0
        self.deadline = time.monotonic() + settings.IMAP_COMMAND_TIMEOUT_SEC
        super().send(data)  # pyright: ignore[reportAttributeAccessIssue]

    def read(self, size: int) -> bytes:
        if self.refuse_literals:
            raise imaplib.IMAP4.abort("server sent a literal where none was expected")
        self.count_response(size)
        parts: list[bytes] = []
        left = size
        while left:
            self.bound_wait()
            chunk = self.file.read1(left)  # pyright: ignore[reportAttributeAccessIssue]
            self.check_deadline()
            if not chunk:
                break
            parts.append(chunk)
            left -= len(chunk)
        return b"".join(parts)

    def readline(self) -> bytes:
        """One line; like imaplib, a line over IMAP_MAX_LINE is an error."""
        limit = IMAP_MAX_LINE + 1
        parts: list[bytes] = []
        length = 0
        while length < limit:
            self.bound_wait()
            buffered = self.file.peek(1)  # pyright: ignore[reportAttributeAccessIssue]
            if not buffered:
                break
            end = buffered.find(b"\n")
            take = min(end + 1 if end >= 0 else len(buffered), limit - length)
            chunk = self.file.read(take)  # pyright: ignore[reportAttributeAccessIssue]
            parts.append(chunk)
            length += len(chunk)
            self.count_response(len(chunk))
            if chunk.endswith(b"\n"):
                break
        if length > IMAP_MAX_LINE:
            raise imaplib.IMAP4.error(f"got more than {IMAP_MAX_LINE} bytes")
        return b"".join(parts)

    @property
    def over_connection_budget(self) -> bool:
        """Whether the connection was cut off at MAX_IMAP_CONNECTION_BYTES; every
        read after that aborts too."""
        return self.connection_bytes > settings.MAX_IMAP_CONNECTION_BYTES

    def bound_wait(self) -> None:
        """Let the next read wait no longer than the command has left."""
        timeout = settings.REMOTE_SERVER_TIMEOUT_SEC
        if self.deadline is not None:
            timeout = min(timeout, self.deadline - time.monotonic())
        self.sock.settimeout(max(0.1, timeout))  # pyright: ignore[reportAttributeAccessIssue]

    def count_response(self, size: int) -> None:
        self.response_bytes += size
        self.connection_bytes += size
        if self.response_bytes > settings.MAX_EMAIL_BYTES:
            raise imaplib.IMAP4.abort("server response is over MAX_EMAIL_BYTES")
        if self.connection_bytes > settings.MAX_IMAP_CONNECTION_BYTES:
            raise imaplib.IMAP4.abort("server sent over MAX_IMAP_CONNECTION_BYTES")
        self.check_deadline()

    def check_deadline(self) -> None:
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise imaplib.IMAP4.abort("server response took over IMAP_COMMAND_TIMEOUT_SEC")


@contextmanager
def refusing_literals(conn: imaplib.IMAP4) -> Generator[None, None, None]:
    """Make a capped ``conn`` abort on any literal while the block runs."""
    if not isinstance(conn, CappedResponses):
        yield
        return
    conn.refuse_literals = True
    try:
        yield
    finally:
        conn.refuse_literals = False


class CappedIMAP4(CappedResponses, mail_connect.PublicIMAP4):
    pass


class CappedIMAP4SSL(CappedResponses, mail_connect.PublicIMAP4SSL):
    pass


@contextmanager
def imap_connection(account: EmailAccount) -> Generator[imaplib.IMAP4, None, None]:
    host = cast(str, account.imap_server)
    port = cast(int, account.imap_port)
    timeout = settings.REMOTE_SERVER_TIMEOUT_SEC
    context = ssl.create_default_context()
    # Port 143 requires STARTTLS before any credentials are sent.
    if account.use_ssl is False:
        conn: imaplib.IMAP4 = CappedIMAP4(host=host, port=port, timeout=timeout)
    else:
        conn = CappedIMAP4SSL(host=host, port=port, ssl_context=context, timeout=timeout)
    try:
        if account.use_ssl is False:
            conn.starttls(ssl_context=context)
        conn.login(cast(str, account.username), cast(str, account.password))
        yield conn
    finally:
        # Always try to logout and close the connection
        try:
            conn.logout()
        except Exception:
            logger.exception(f"Error logging out of IMAP for account {account.id}")
            # If logout fails, explicitly close the socket to prevent resource leak
            try:
                conn.shutdown()
            except Exception:
                pass  # Socket may already be closed


def vectorize_email(email: MailMessage, release: Callable[[], None] = lambda: None):
    """Embed the email and its attachments and push them to Qdrant. `release`
    runs before each slow step, to end a DB transaction it would outlast."""
    if not embedding.configured():
        for item in [email, *email.attachments]:
            item.embed_status = "FAILED"
        embedding.warn_not_configured()
        return

    email.chunks = embedding.embed_source_item(email, release)
    chunks = list(email.chunks)

    # The flush drops attachments whose content is already stored
    # (handle_duplicate_sha256); chunking those only writes chunk images
    # that no row will ever reference.
    stored = [a for a in email.attachments if object_session(a) is not None]
    for attachment in stored:
        if not attachment.should_embed:
            attachment.embed_status = "SKIPPED"
            continue
        try:
            attachment_chunks = embedding.embed_source_item(attachment, release)
        except Exception:
            # One undecodable attachment (e.g. a decompression-bomb image) must
            # not abort the whole email: marking it FAILED and continuing lets
            # the message commit, so it isn't re-spooled into an endless retry.
            logger.exception(
                f"Failed to embed attachment {attachment.id}; marking FAILED"
            )
            attachment.embed_status = "FAILED"
            continue

        attachment.chunks = attachment_chunks
        # Page and image rasters are on disk by now; holding every
        # attachment's at once is what can take a worker past its memory cap.
        for chunk in attachment_chunks:
            chunk.images = []
        chunks.extend(attachment_chunks)

    release()
    push_chunks_to_qdrant(chunks)

    email.embed_status = "STORED"
    for attachment in email.attachments:
        if cast(str, attachment.embed_status) not in ("FAILED", "SKIPPED"):
            attachment.embed_status = "STORED"

    logger.info(f"Stored embedding for mail message {email.id}")


class FolderUidsError(Exception):
    """Raised when a folder's UIDs cannot be read (SELECT/SEARCH failed).

    Distinct from a legitimately-empty folder, which returns an empty set, so
    callers can avoid treating a transient read failure as "the folder is empty"
    (which would mass-delete the local copies).
    """


class FolderUnavailableError(FolderUidsError):
    """The server refused to open a folder that doesn't exist (renamed or
    deleted): the account's folder list is wrong."""


def get_folder_uids(conn: imaplib.IMAP4, folder: str) -> set[str]:
    """
    Get all message UIDs in a folder.

    Returns:
        Set of UID strings. Empty set means the folder is genuinely empty.

    Raises:
        FolderUidsError: if SELECT or SEARCH fails, or the connection errors,
            so callers don't confuse a read failure with an empty folder.
    """
    return set(search_folder(conn, folder, "ALL").uids)


@dataclass
class ImapFolder:
    """A mailbox returned by an IMAP ``LIST``."""

    name: str
    flags: list[str]
    selectable: bool
    # The name exactly as LIST printed it (quoted, modified UTF-7), which is
    # what SELECT must be sent; ``name`` is the decoded form shown to users.
    mailbox: str


def decode_imap_utf7(value: str) -> str:
    """Decode an IMAP modified-UTF-7 folder name (RFC 3501 §5.1.3).

    ``&`` shifts into modified BASE64 (``,`` for ``/``, UTF-16BE payload) until
    ``-``; ``&-`` is a literal ``&``. Falls back to the raw value if a shifted
    run is malformed, since a best-effort name is better than dropping a folder.
    """
    if "&" not in value:
        return value

    result: list[str] = []
    i = 0
    while i < len(value):
        char = value[i]
        if char != "&":
            result.append(char)
            i += 1
            continue
        end = value.find("-", i + 1)
        if end == -1:
            return value  # unterminated shift — give up, keep the raw name
        chunk = value[i + 1 : end]
        if chunk == "":
            result.append("&")
        else:
            b64 = chunk.replace(",", "/")
            b64 += "=" * (-len(b64) % 4)
            try:
                result.append(base64.b64decode(b64).decode("utf-16-be"))
            except Exception:
                return value
        i = end + 1
    return "".join(result)


def encode_imap_utf7(value: str) -> str:
    """Encode a folder name as IMAP modified UTF-7 (RFC 3501 §5.1.3).

    Printable ASCII stays as is, ``&`` becomes ``&-``, and every other run of
    characters becomes ``&`` + modified BASE64 of its UTF-16BE bytes + ``-``.
    """
    result: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if not pending:
            return
        payload = base64.b64encode("".join(pending).encode("utf-16-be"))
        result.append("&" + payload.decode("ascii").rstrip("=").replace("/", ",") + "-")
        pending.clear()

    for char in value:
        if not 0x20 <= ord(char) <= 0x7E:
            pending.append(char)
            continue
        flush()
        result.append("&-" if char == "&" else char)
    flush()
    return "".join(result)


def imap_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def imap_mailbox(name: str) -> str:
    """A decoded folder name in the form a command must send it: modified
    UTF-7, as a quoted string, so spaces and non-ASCII names select."""
    return imap_quote(encode_imap_utf7(name))


# (flags) "<delimiter>" <name>  — delimiter may be NIL; name may be quoted.
LIST_RESPONSE_RE = re.compile(
    rb'^\((?P<flags>[^)]*)\)\s+(?P<delim>"[^"]*"|NIL)\s+(?P<name>.+)$'
)


def parse_folder_line(line: bytes) -> ImapFolder | None:
    """Parse one IMAP ``LIST`` response line into an ``ImapFolder``.

    Returns ``None`` for lines that don't match (e.g. continuation noise), so
    callers can filter them out.
    """
    match = LIST_RESPONSE_RE.match(line.strip())
    if not match:
        return None

    flags = match.group("flags").decode("ascii", "replace").split()
    mailbox = match.group("name").decode("utf-8", "replace").strip()
    name = mailbox
    if len(name) >= 2 and name.startswith('"') and name.endswith('"'):
        # IMAP quoted-string: strip the surrounding quotes and unescape the only
        # two characters a quoted-string may backslash-escape (RFC 3501 §4.3):
        # \" and \\. Embedded escapes are rare but otherwise leak a literal
        # backslash into the folder name.
        name = re.sub(r"\\(.)", r"\1", name[1:-1])
    name = decode_imap_utf7(name)
    # RFC 3501 \Noselect and RFC 5258 \NonExistent both mark a mailbox that
    # can't be SELECTed. Attribute names are case-insensitive per spec, so
    # compare case-folded (\NOSELECT is valid too).
    non_selectable = {"\\noselect", "\\nonexistent"}
    selectable = not any(f.lower() in non_selectable for f in flags)
    return ImapFolder(name=name, flags=flags, selectable=selectable, mailbox=mailbox)


def list_imap_folders(conn: imaplib.IMAP4) -> list[ImapFolder]:
    """Return all mailboxes on the server, parsed from ``LIST``.

    Raises if the ``LIST`` command itself fails; individual unparseable lines
    are skipped rather than aborting the whole listing.
    """
    status, data = conn.list()
    if status != "OK":
        raise RuntimeError(f"IMAP LIST failed: {status}")
    folders = [
        folder
        for raw in (data or [])
        if isinstance(raw, (bytes, bytearray))
        and (folder := parse_folder_line(bytes(raw))) is not None
    ]
    return folders


def should_delete_email(_email: MailMessage) -> bool:
    """
    Determine if an email should be deleted when it's no longer on the server.

    This function can be customized to preserve certain emails based on:
    - Sender (keep emails from important contacts)
    - Age (keep emails older than X days)
    - Attachments (keep emails with attachments)
    - Tags (keep emails with certain tags)
    - etc.

    Args:
        email: The MailMessage to check

    Returns:
        True if the email should be deleted, False to keep it
    """
    # For now, always delete. Customize this function as needed.
    return True


def extract_vector_deletion_info(email: MailMessage) -> dict[str, list[str]]:
    """Chunk ids of the email and its attachments, by collection.

    Call this before commit, while the session can still load the chunks.
    """
    chunks = [*(email.chunks or [])]
    for attachment in email.attachments:
        chunks.extend(attachment.chunks or [])
    return chunk_ids_by_collection(chunks)


def folder_uidvalidity(conn: imaplib.IMAP4) -> str | None:
    """The UIDVALIDITY of the SELECT just sent, if the server sent one: the
    next command drops it."""
    _, data = conn.response("UIDVALIDITY")
    value = data[-1] if data else None
    return value.decode() if isinstance(value, bytes) else None


def remember_uidvalidity(
    db_session: Session | scoped_session, account_id: int, folder: str, value: str | None
) -> None:
    account = db_session.get(EmailAccount, account_id)
    if account is None or value is None:
        return
    account.imap_uidvalidity = {**(account.imap_uidvalidity or {}), folder: value}


def delete_removed_emails(
    conn: imaplib.IMAP4,
    db_session: Session | scoped_session,
    account_id: int,
    folder: str,
    still_held: Callable[[], bool] | None = None,
) -> int:
    """
    Delete emails from the database that are no longer on the IMAP server.

    A stored email whose UID left the folder is looked up by Message-ID in
    this folder and the others (except Trash/Junk) and re-pointed where it
    turns up; only mail found nowhere is deleted. Mail that can't be looked up
    (no usable Message-ID, a folder that couldn't be read, the sync lock lost
    via ``still_held``) is kept as it is. When the folder's UIDVALIDITY
    changed, every stored email of the folder is looked up again.

    Returns:
        Number of emails deleted
    """
    try:
        listed, uidvalidity = search_folder(conn, folder, "ALL")
    except FolderUidsError:
        # Could not read the folder. Skip reconciliation rather than risk
        # mass-deleting local mail on a transient SELECT/SEARCH failure.
        logger.exception(f"Skipping deletion for a folder of account {account_id}")
        return 0
    server_uids = set(listed)
    # An empty folder can't be told from an unreadable one, so it deletes nothing
    if not server_uids:
        return 0

    account = db_session.get(EmailAccount, account_id)
    known = (account.imap_uidvalidity or {}).get(folder) if account else None
    if known is not None and uidvalidity is not None and known != uidvalidity:
        departed = (
            db_session.query(MailMessage)
            .filter(
                MailMessage.email_account_id == account_id,
                MailMessage.folder == folder,
                MailMessage.imap_uid.isnot(None),
            )
            .all()
        )
    else:
        departed = find_removed_emails(db_session, account_id, server_uids, folder)
    if not departed:
        remember_uidvalidity(db_session, account_id, folder, uidvalidity)
        db_session.commit()
        return 0

    message_ids = {cast(str, email.message_id) for email in departed}
    departed_ids = [email.id for email in departed]
    # Searching every folder can outlast Postgres' idle-in-transaction timeout
    db_session.commit()
    locations = locate_imap_messages(conn, message_ids, folder, still_held)

    # Re-read: a row deleted while the folders were searched would make the
    # re-point UPDATE match nothing and raise StaleDataError
    departed = db_session.query(MailMessage).filter(MailMessage.id.in_(departed_ids)).all()
    gone = []
    for email in departed:
        message_id = cast(str, email.message_id)
        if location := locations.found.get(message_id):
            email.folder, email.imap_uid = location
        elif message_id in locations.gone:
            gone.append(email)
    if locations.complete:
        remember_uidvalidity(db_session, account_id, folder, uidvalidity)
    db_session.commit()
    return delete_emails(gone, db_session)


IMAP_DISCARD_FLAGS = {"\\trash", "\\junk"}
IMAP_DISCARD_NAMES = {"trash", "junk", "spam", "bin", "deleted items", "deleted messages"}
# Message-IDs ORed into one SEARCH, and that SEARCH's bytes of criteria: RFC
# 7162 only asks servers to accept 8192-octet command lines
MESSAGE_ID_SEARCH_BATCH = 50
MESSAGE_ID_SEARCH_BYTES = 4096
# Longer ids are kept unsearched, so a few sent on purpose can't fill a batch
SEARCHABLE_MESSAGE_ID = re.compile(r"[\x20-\x7e]{1,250}")
FETCHED_UID = re.compile(rb"\bUID (\d+)")


def is_discard_folder(folder: ImapFolder) -> bool:
    """Trash or Junk, by RFC 6154 special-use flag or, for servers without it, by name."""
    leaf = re.split(r"[/.]", folder.name)[-1].casefold()
    return leaf in IMAP_DISCARD_NAMES or any(
        flag.casefold() in IMAP_DISCARD_FLAGS for flag in folder.flags
    )


def message_id_search_term(message_id: str) -> str | None:
    """The form a HEADER search sends ``message_id`` in, or None when no search
    can find it: an id generated for mail without one, or one holding
    characters a quoted IMAP string can't carry."""
    term = normalize_message_id(message_id)
    if term.startswith("generated-") or not SEARCHABLE_MESSAGE_ID.fullmatch(term):
        return None
    return term


@dataclass
class MessageLocations:
    """Where stored mail is now, keyed by stored Message-ID."""

    found: dict[str, tuple[str, str]]
    # Searched for in every folder and found in none
    gone: set[str]
    # Every folder was searched; mail in neither found nor gone couldn't be
    # searched for at all
    complete: bool


def or_criteria(criteria: list[list[str]]) -> list[str]:
    """SEARCH keys matching any of ``criteria``: RFC 3501's OR is binary and prefix."""
    return ["OR"] * (len(criteria) - 1) + [key for criterion in criteria for key in criterion]


def search_criteria_batches(terms: Sequence[str]) -> Iterator[list[str]]:
    """``terms`` as ORed ``HEADER Message-ID`` searches, each within
    MESSAGE_ID_SEARCH_BATCH ids and MESSAGE_ID_SEARCH_BYTES."""
    batch: list[list[str]] = []
    size = 0
    for term in terms:
        criterion = ["HEADER", "Message-ID", imap_quote(term)]
        cost = len(" ".join(criterion)) + len(" OR ")
        if batch and (len(batch) == MESSAGE_ID_SEARCH_BATCH or size + cost > MESSAGE_ID_SEARCH_BYTES):
            yield or_criteria(batch)
            batch, size = [], 0
        batch.append(criterion)
        size += cost
    if batch:
        yield or_criteria(batch)


def search_folder_message_ids(
    conn: imaplib.IMAP4, folder: ImapFolder, terms: Sequence[str]
) -> dict[str, str]:
    """``{term: uid}`` for the search terms whose message is in ``folder``."""
    status, _ = conn.select(folder.mailbox, readonly=True)
    if status != "OK":
        raise FolderUidsError(f"Error selecting folder {folder.name}")
    wanted = set(terms)
    found: dict[str, str] = {}
    for criteria in search_criteria_batches(terms):
        status, data = conn.uid("SEARCH", "UNDELETED", *criteria)
        if status != "OK":
            raise FolderUidsError(f"Error searching folder {folder.name}")
        uids = [uid.decode() for uid in (data[0] or b"").split()] if data else []
        if not uids:
            continue
        # HEADER search matches substrings, so read back which id each hit has
        status, data = conn.uid(
            "FETCH", ",".join(uids), "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])"
        )
        if status != "OK":
            raise FolderUidsError(f"Error fetching from folder {folder.name}")
        headers = fetched_message_ids(data or [])
        # A hit that can't be read back could be the very message looked for
        if not set(uids) <= headers.keys():
            raise FolderUidsError(f"Unreadable search hits in folder {folder.name}")
        for uid, header in headers.items():
            if (term := normalize_message_id(header)) in wanted:
                found[term] = uid
    return found


def fetched_message_ids(data: list) -> dict[str, str]:
    """``{uid: Message-ID}`` from a ``FETCH (BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])``
    response; servers put ``UID n`` before the header literal or after it."""
    found: dict[str, str] = {}
    for i, part in enumerate(data):
        if not isinstance(part, tuple):
            continue
        trailer = data[i + 1] if i + 1 < len(data) and isinstance(data[i + 1], bytes) else b""
        if not (uid := FETCHED_UID.search(part[0]) or FETCHED_UID.search(trailer)):
            continue
        header = email_parser.message_from_bytes(part[1]).get("Message-ID", "")
        found[uid.group(1).decode()] = str(header)
    return found


def locate_imap_messages(
    conn: imaplib.IMAP4,
    message_ids: set[str],
    first_folder: str | None = None,
    still_held: Callable[[], bool] | None = None,
) -> MessageLocations:
    """Find where each Message-ID lives now.

    Searches every selectable folder except Trash/Junk, ``first_folder``
    first (and even if it is Trash/Junk), one batched search per folder. A
    folder that can't be read, or a lost lock, leaves the lookup incomplete
    rather than failing it, so the mail found elsewhere is still found.
    """
    terms: dict[str, set[str]] = {}
    for message_id in message_ids:
        if term := message_id_search_term(message_id):
            terms.setdefault(term, set()).add(message_id)

    try:
        folders = list_imap_folders(conn)
        complete = True
    except (RuntimeError, imaplib.IMAP4.error, OSError):
        logger.exception("Could not list IMAP folders to find moved mail")
        folders, complete = [], False
    candidates = sorted(
        (
            f
            for f in folders
            if f.selectable and (f.name == first_folder or not is_discard_folder(f))
        ),
        key=lambda f: f.name != first_folder,
    )

    found: dict[str, tuple[str, str]] = {}
    for folder in candidates:
        remaining = [term for term in terms if term not in found]
        if not remaining:
            break
        if still_held and not still_held():
            complete = False
            break
        try:
            uids = search_folder_message_ids(conn, folder, remaining)
        except (FolderUidsError, imaplib.IMAP4.error, OSError):
            logger.exception("Could not search an IMAP folder for moved mail")
            complete = False
            continue
        found |= {term: (folder.name, uid) for term, uid in uids.items()}

    return MessageLocations(
        found={
            message_id: location
            for term, location in found.items()
            for message_id in terms[term]
        },
        gone={
            message_id
            for term, ids in terms.items()
            if complete and term not in found
            for message_id in ids
        },
        complete=complete,
    )


# -----------------------------------------------------------------------------
# Gmail API functions
# -----------------------------------------------------------------------------

# Standard Gmail labels that match by name
STANDARD_GMAIL_LABELS = {
    "INBOX",
    "SENT",
    "DRAFT",
    "SPAM",
    "TRASH",
    "STARRED",
    "IMPORTANT",
}


def get_gmail_service(
    account: EmailAccount,
    session: Session | scoped_session,
):
    """
    Get an authenticated Gmail API service for an account.

    Args:
        account: EmailAccount with linked GoogleAccount
        session: Database session for credential refresh

    Returns:
        Gmail API service object
    """
    google_account = account.google_account
    if not google_account:
        raise ValueError("Gmail account requires linked GoogleAccount")

    credentials = refresh_credentials(google_account, session)
    return build("gmail", "v1", credentials=credentials)


def get_gmail_label_ids(service, folder_names: list[str]) -> list[str]:
    """
    Map folder names to Gmail label IDs.

    Gmail uses label IDs internally. Common mappings:
    - INBOX -> INBOX
    - Sent -> SENT
    - Archive -> (no label, or custom)
    """
    requested = {folder.upper() for folder in folder_names}

    # Standard labels that map directly
    label_ids = requested & STANDARD_GMAIL_LABELS

    # Handle "Sent" folder mapping to "SENT" label
    if "SENT" in requested or any(f.lower() == "sent" for f in folder_names):
        label_ids.add("SENT")

    # Custom folders need API lookup
    custom_folders = (
        {f.lower() for f in folder_names}
        - {s.lower() for s in STANDARD_GMAIL_LABELS}
        - {"sent"}
    )

    if not custom_folders:
        return list(label_ids)

    # Fail closed: a missing label or API failure must never expand the sync
    # to the entire mailbox or make deletion tracking use a partial result.
    labels_response = service.users().labels().list(userId="me").execute()
    api_labels = {
        label["name"].lower(): label["id"]
        for label in labels_response.get("labels", [])
    }
    if custom_folders - api_labels.keys():
        raise ValueError("A selected Gmail folder no longer exists; refresh the folder selection")
    return list(label_ids) + [api_labels[folder] for folder in custom_folders]


def fetch_gmail_message(service, message_id: str) -> tuple[str, datetime | None] | None:
    """A Gmail message's raw RFC 2822 text and when Gmail received it, or None on error."""
    try:
        message = (
            service.users()
            .messages()
            .get(userId="me", id=message_id, format="raw")
            .execute()
        )
        raw_email = decode_raw_email(base64.urlsafe_b64decode(message.get("raw", "")))
        internal_date = message.get("internalDate")
        received_at = internal_date and datetime.fromtimestamp(int(internal_date) / 1000, timezone.utc)
    except Exception:
        logger.exception(f"Error fetching Gmail message {message_id}")
        return None
    return raw_email, received_at or None


def iterate_gmail_messages(
    service,
    label_ids: list[str] | None = None,
    query: str | None = None,
) -> Generator[str, None, None]:
    """Ids of the Gmail messages carrying `label_ids` and matching `query`."""
    request = (
        service.users()
        .messages()
        .list(
            userId="me",
            q=query,
            labelIds=label_ids if label_ids else None,
            maxResults=500,
            includeSpamTrash=bool(set(label_ids or []) & {"SPAM", "TRASH"}),
        )
    )

    while request:
        response = request.execute()
        for msg_info in response.get("messages", []):
            yield msg_info["id"]
        request = service.users().messages().list_next(request, response)


def fetch_gmail_messages_by_ids(
    service,
    message_ids: set[str],
) -> Generator[tuple[str, str, datetime | None], None, None]:
    """(gmail message id, raw email, received at) of each message that could be fetched."""
    for msg_id in message_ids:
        fetched = fetch_gmail_message(service, msg_id)
        if fetched and fetched[0]:
            yield (msg_id, *fetched)


GMAIL_MAILBOX_QUERY = "-in:drafts -in:chats"


def list_gmail_message_ids(service, label_ids: list[str] | None = None) -> set[str]:
    """IDs of the messages carrying any of ``label_ids``, or with ``None`` of
    every mail outside Spam and Trash (Gmail's own default for a listing)."""
    if label_ids is None:
        # An unfiltered listing also returns unsent drafts and Hangouts chats.
        return {
            msg_id
            for msg_id in iterate_gmail_messages(service, query=GMAIL_MAILBOX_QUERY)
        }
    # labelIds on one listing means "carries all of these", so union per label
    return {
        msg_id
        for label_id in label_ids
        for msg_id in iterate_gmail_messages(service, label_ids=[label_id])
    }


GMAIL_GONE_LABELS = {"TRASH", "SPAM"}
# Google advises at most 50 calls per batch; larger ones get rate limited
GMAIL_BATCH_SIZE = 50


def gmail_gone_message_ids(service, message_ids: Iterable[str]) -> set[str]:
    """The messages that are deleted (404) or sit in Trash or Spam.

    A message whose status can't be read (rate limit, server error) is not
    reported gone, so it is kept and asked about again next time.
    """
    gone: set[str] = set()

    def record(message_id: str, response: dict | None, exception: Exception | None):
        if exception is None:
            if GMAIL_GONE_LABELS & set((response or {}).get("labelIds", [])):
                gone.add(message_id)
        elif isinstance(exception, HttpError) and exception.resp.status == 404:
            gone.add(message_id)
        else:
            logger.warning(f"Could not check Gmail message {message_id}: {exception}")

    ids = sorted(message_ids)
    for start in range(0, len(ids), GMAIL_BATCH_SIZE):
        batch = service.new_batch_http_request(callback=record)
        for message_id in ids[start : start + GMAIL_BATCH_SIZE]:
            batch.add(
                service.users()
                .messages()
                .get(userId="me", id=message_id, format="minimal", fields="id,labelIds"),
                request_id=message_id,
            )
        batch.execute()
    return gone


def find_removed_emails(
    db_session: Session | scoped_session,
    account_id: int,
    server_message_ids: set[str],
    folder: str | None = None,
) -> list[MailMessage]:
    """
    Find emails in the database that are no longer on the server.

    Args:
        db_session: Database session
        account_id: ID of the EmailAccount
        server_message_ids: Set of message IDs currently on server
        folder: Optional folder to filter by (for IMAP)

    Returns:
        List of MailMessage objects that should be deleted
    """
    if not server_message_ids:
        return []

    query = db_session.query(MailMessage).filter(
        MailMessage.email_account_id == account_id,
        MailMessage.imap_uid.isnot(None),
        MailMessage.imap_uid.notin_(server_message_ids),
    )

    if folder:
        query = query.filter(MailMessage.folder == folder)

    return query.all()


def delete_emails(
    emails: list[MailMessage], db_session: Session | scoped_session
) -> int:
    """
    Delete emails and their vectors from the database.

    Deletes from DB first, commits, then deletes vectors. This ensures
    that if commit fails, we don't have orphaned DB records without vectors.

    Note: This function commits internally to ensure DB deletion completes before
    vector deletion. Callers should NOT wrap this in their own transaction that
    expects to control commit timing.

    Args:
        emails: List of MailMessage objects to delete
        db_session: Database session

    Returns:
        Number of emails deleted
    """
    # Collect emails to delete and extract vector info BEFORE commit
    # (after commit, the ORM objects are detached and relationships inaccessible)
    deletion_info = []
    for email in emails:
        if should_delete_email(email):
            logger.info(
                f"Deleting email {email.message_id} "
                f"(UID {email.imap_uid}) - no longer on server"
            )
            # Extract vector info while session is still active
            deletion_info.append(extract_vector_deletion_info(email))
            db_session.delete(email)

    if not deletion_info:
        return 0

    # Commit DB deletions first
    db_session.commit()

    # Now safe to delete vectors using pre-extracted info
    for info in deletion_info:
        try:
            delete_vectors(info)
        except IOError:
            logger.warning("Error deleting vectors of a removed email", exc_info=True)

    return len(deletion_info)
