import codecs
import email
import email.message
import email.policy
import hashlib
import logging
import pathlib
import re
from datetime import datetime
from email.utils import getaddresses, parsedate_to_datetime
from typing import NotRequired, TypedDict, cast

from memory.common import settings
from memory.common.html_text import html_to_markdown

logger = logging.getLogger(__name__)

# Python's recursion limit makes where the parser fails depend on the caller's
# stack, so parsing could succeed when mail is queued and fail in the worker.
# A fixed depth bound far below that limit gives every caller the same answer.
MAX_MIME_DEPTH = 100


class MimeTooDeep(ValueError):
    """The mail has more nested MIME parts than is safe to parse."""


class Attachment(TypedDict):
    filename: str
    content_type: str
    size: int
    content: bytes
    path: pathlib.Path
    # A text/* part's content decoded by its declared charset.
    text: NotRequired[str]


class EmailMessage(TypedDict):
    message_id: str
    subject: str
    sender: str
    recipients: list[str]
    sent_at: datetime | None
    body: str
    attachments: list[Attachment]
    hash: bytes
    raw_email: str


# (raw email, when the mail server received it)
RawEmailResponse = tuple[bytes, datetime | None]


# Labels that senders apply to text in a superset encoding, mapped as browsers do.
CHARSET_SUPERSETS = {
    "ascii": "cp1252",
    "iso8859_1": "cp1252",
    "gb2312": "gb18030",
    "gbk": "gb18030",
}
BOUNDARY_PARAM = re.compile(rb"""boundary\s*=\s*(?:"([^"]+)"|([^\s;"]+))""", re.IGNORECASE)
NESTED_MESSAGE_TYPE = re.compile(rb"^content-type\s*:\s*message/(rfc822|global)\b", re.IGNORECASE)
CHARSET_PARAM = re.compile(rb"""charset\s*=\s*["']?([A-Za-z0-9_.:-]+)""", re.IGNORECASE)
# Transfer encodings whose payload is ASCII that get_payload(decode=True) turns into bytes.
BYTE_ENCODINGS = {"quoted-printable", "base64", "x-uuencode", "uuencode", "uue", "x-uue"}


# Python's own text codecs, which no mailer means: they rewrite escapes, refuse
# errors="replace" or raise on ordinary text
PYTHON_ONLY_CODECS = {"unicode-escape", "raw-unicode-escape", "punycode", "idna", "undefined"}


def codec_for(charset: str | None) -> str:
    """The Python codec for a MIME charset label, UTF-8 when it names no codec
    that decodes mail to text (zlib, hex, unicode-escape, ...)."""
    try:
        name = codecs.lookup(charset or "utf-8").name
        if name in PYTHON_ONLY_CODECS:
            return "utf-8"
        b"x".decode(name, errors="replace")
    except LookupError:
        return "utf-8"
    return CHARSET_SUPERSETS.get(name.replace("-", "_"), name)


def decode_raw_email(data: bytes) -> str:
    """A fetched message as text: UTF-8 when it is valid UTF-8. Otherwise each
    line that isn't UTF-8 is decoded in the charset its part's headers declare,
    so an 8bit part in its own charset survives as text rather than as U+FFFD
    even beside a UTF-8 part, such as a mailing list's footer."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    lines = header_flagged_lines(data)
    labels = [
        m.group(1).decode()
        for line, in_headers in lines
        if in_headers and (m := CHARSET_PARAM.search(line))
    ]
    declared = [codec_for(label) for label in labels]
    # Mail that declares only UTF-8 is UTF-8 with a few bad bytes, not cp1252
    fallback = "utf-8" if any(names_utf8(label) for label in labels) else "cp1252"
    charset = next(
        (c for c in declared if c not in ("utf-8", "cp1252") and spells_headers(c)), fallback
    )
    decoded = []
    for line, in_headers in lines:
        if in_headers and (match := CHARSET_PARAM.search(line)):
            charset = line_codec(match.group(1).decode())
        try:
            decoded.append(line.decode("utf-8"))
        except UnicodeDecodeError:
            decoded.append(line.decode(charset, errors="replace"))
    return "".join(decoded)


def header_flagged_lines(data: bytes) -> list[tuple[bytes, bool]]:
    """Each line of `data`, and whether it is in a header block: the
    message's own, one after a delimiter of a boundary declared above it, or
    that of a message/rfc822 part's message. A `charset=` in a part's body,
    such as an HTML <meta>, is content."""
    boundaries: set[bytes] = set()
    in_headers, nested_message = True, False
    flagged = []
    for line in data.splitlines(keepends=True):
        stripped = line.rstrip(b"\r\n")
        if in_headers and not stripped:
            # A message/rfc822 part's content starts with its message's headers
            in_headers, nested_message = nested_message, False
        elif in_headers:
            boundaries.update(m.group(1) or m.group(2) for m in BOUNDARY_PARAM.finditer(line))
            nested_message = nested_message or bool(NESTED_MESSAGE_TYPE.search(line))
        elif stripped.startswith(b"--") and stripped[2:].rstrip() in boundaries:
            in_headers = True
        flagged.append((line, in_headers))
    return flagged


def line_codec(label: str) -> str:
    """The codec for the lines of a part labelled `label`: cp1252 when the label
    names no charset that can also spell the part's ASCII."""
    if names_utf8(label):
        return "utf-8"
    codec = codec_for(label)
    return codec if codec != "utf-8" and spells_headers(codec) else "cp1252"


def names_utf8(label: str) -> bool:
    try:
        return codecs.lookup(label).name == "utf-8"
    except LookupError:
        return False


def spells_headers(codec: str) -> bool:
    """Whether `codec` reads ASCII as ASCII, as the headers and MIME
    structure of the whole message need."""
    return b"From: a@b\r\n".decode(codec, errors="replace") == "From: a@b\r\n"


def part_text(part: email.message.Message) -> str:
    """A text part's content, decoded by its declared charset."""
    payload = part.get_payload()
    if not isinstance(payload, str):
        return ""
    encoding = str(part.get("Content-Transfer-Encoding", "")).strip().lower()
    # 8bit text was decoded along with the whole message by decode_raw_email.
    if encoding not in BYTE_ENCODINGS and not payload.isascii():
        return payload
    data = part.get_payload(decode=True)
    if not isinstance(data, bytes):
        return ""
    return data.decode(codec_for(part.get_content_charset()), errors="replace")


def message_ref(msg: email.message.Message) -> str:
    """The message's Message-ID, shortened, for log lines."""
    return repr(str(msg.get("Message-ID") or "")[:100])


def kept(items: list, limit: int, kind: str, msg: email.message.Message) -> list:
    """The first ``limit`` items, logging when some are dropped."""
    if len(items) > limit:
        logger.warning(
            "Mail %s: keeping %d of its %d %s", message_ref(msg), limit, len(items), kind
        )
    return items[:limit]


def extract_recipients(msg: email.message.Message) -> list[str]:
    """
    Extract email recipient addresses from message headers.

    Uses ``email.utils.getaddresses`` for RFC 5322-correct parsing: a naive
    ``split(",")`` corrupts addresses whose display name contains a comma
    (``"Doe, John" <j@x>`` becomes two bogus recipients). Returns the bare
    address (``j@x``) so a mailbox is stored under one canonical form rather
    than smeared across display-name variants. At most MAX_EMAIL_RECIPIENTS
    are returned, as each one is looked up among the people.

    Args:
        msg: Email message object

    Returns:
        List of recipient email addresses
    """
    headers = [value for field in ["To", "Cc", "Bcc"] if (value := msg.get(field))]
    addresses = [addr for _name, addr in getaddresses(headers) if addr]
    return kept(addresses, settings.MAX_EMAIL_RECIPIENTS, "recipients", msg)


def header_addresses(value: str) -> list[str]:
    return [addr.lower() for _name, addr in getaddresses([value]) if "@" in addr]


def decode_mime_header(name: str, value: str) -> str:
    """Header text with MIME encoded-words decoded; address headers come back
    re-quoted (``"Doe, John" <j@x>``) so they still parse as addresses. A value
    that doesn't decode cleanly is kept raw rather than lost. Only the first
    MAX_EMAIL_HEADER_CHARS characters are kept, as decoding is superlinear."""
    value = value[: settings.MAX_EMAIL_HEADER_CHARS]
    try:
        decoded = str(email.policy.default.header_fetch_parse(name, value))
    # The stdlib header parser has crash bugs on malformed input (AttributeError on "a@[1.2.3").
    except Exception:
        return value
    if not decoded:
        return value
    if name.lower() != "from":
        return decoded
    # The parser can silently drop a mailbox it can't make sense of ("@" -> "<>").
    if header_addresses(decoded) != header_addresses(value) or decoded.count("@") < value.count("@"):
        return value
    return decoded


def extract_date(msg: email.message.Message) -> datetime | None:
    """
    Parse date from email header.

    Args:
        msg: Email message object

    Returns:
        Parsed datetime or None if parsing failed
    """
    if date_str := msg.get("Date"):
        try:
            return parsedate_to_datetime(date_str)
        except Exception:
            logger.warning("Could not parse a Date header")
    return None


def extract_body(msg: email.message.Message) -> str:
    """
    Extract body from email message, preferring HTML converted to markdown.

    Args:
        msg: Email message object

    Returns:
        Body content as markdown (if HTML found) or plain text
    """
    html_body = ""
    plain_body = ""

    if not msg.is_multipart():
        try:
            content = part_text(msg)
            content_type = msg.get_content_type()
            if content_type == "text/html":
                return html_to_markdown(content)
            else:
                return content
        except Exception:
            logger.exception("Error decoding message body")
            return ""

    # Extract both HTML and plain text parts
    for part in msg.walk():
        content_type = part.get_content_type()
        content_disposition = str(part.get("Content-Disposition", ""))

        if "attachment" in content_disposition or content_type not in (
            "text/plain",
            "text/html",
        ):
            continue

        try:
            content = part_text(part)
            if content_type == "text/html":
                html_body += content + "\n"
            else:
                plain_body += content + "\n"
        except Exception:
            logger.exception("Error decoding message part")

    # Prefer HTML (converted to markdown) over plain text
    if html_body.strip():
        return html_to_markdown(html_body)
    else:
        return plain_body.strip()


def attachment_parts(msg: email.message.Message) -> list[email.message.Message]:
    """The parts of a multipart message that are named attachments."""
    if not msg.is_multipart():
        return []
    return [
        part
        for part in msg.walk()
        if "attachment" in part.get("Content-Disposition", "") and part.get_filename()
    ]


def decode_attachment(part: email.message.Message) -> Attachment | None:
    """An attachment part's metadata and decoded content; None when it has no content."""
    filename = part.get_filename()
    try:
        content = part.get_payload(decode=True)
    except Exception:
        logger.exception("Error extracting attachment content")
        return None
    if not isinstance(content, bytes):
        logger.warning("An attachment has no content, skipping")
        return None
    attachment = {
        "filename": filename,
        "content_type": part.get_content_type(),
        "size": len(content),
        "content": content,
    }
    if part.get_content_maintype() == "text":
        attachment["text"] = part_text(part)
    return cast(Attachment, attachment)


def extract_attachments(msg: email.message.Message) -> list[Attachment]:
    """
    Extract attachment metadata and content from email. Only the first
    MAX_EMAIL_ATTACHMENTS are decoded, since each becomes its own item.

    Args:
        msg: Email message object

    Returns:
        List of attachment dictionaries with metadata and content
    """
    parts = kept(attachment_parts(msg), settings.MAX_EMAIL_ATTACHMENTS, "attachments", msg)
    return [attachment for part in parts if (attachment := decode_attachment(part))]


def compute_message_hash(msg_id: str, subject: str, sender: str, body: str) -> bytes:
    """
    Compute a SHA-256 hash of message content.

    Args:
        msg_id: Message ID
        subject: Email subject
        sender: Sender email
        body: Message body

    Returns:
        SHA-256 hash as bytes
    """
    hash_content = (msg_id + subject + sender + body).encode()
    return hashlib.sha256(hash_content).digest()


def generated_message_id(raw_email: str) -> str:
    """An id for mail without a Message-ID header, derived from its content so
    different messages never share one and refetching a message reuses it."""
    return f"generated-{hashlib.sha256(raw_email.encode()).hexdigest()}"


def normalize_message_id(value: str) -> str:
    """A Message-ID header unfolded, without the CR, LF and NUL that an IMAP
    command line can't carry."""
    return re.sub(r"[\r\n\x00]", "", value).strip()


def mime_depth(msg: email.message.Message) -> int:
    """How deeply the parts nest, walked without recursion."""
    deepest = 0
    stack = [(msg, 0)]
    while stack:
        part, depth = stack.pop()
        deepest = max(deepest, depth)
        if depth <= MAX_MIME_DEPTH and part.is_multipart():
            children = cast(list[email.message.Message], part.get_payload())
            stack.extend((child, depth + 1) for child in children)
    return deepest


def parse_email_message(raw_email: str, with_attachments: bool = True) -> EmailMessage:
    """
    Parse raw email into structured data.

    Args:
        raw_email: Raw email content as string
        with_attachments: Decode attachment bytes; readers of the body alone
            skip it, since a large attachment costs its full size again in RAM.

    Returns:
        Dict with parsed email data
    """
    try:
        msg = email.message_from_string(raw_email)
    except RecursionError as e:
        raise MimeTooDeep() from e
    if mime_depth(msg) > MAX_MIME_DEPTH:
        raise MimeTooDeep()
    message_id = normalize_message_id(msg.get("Message-ID") or "") or generated_message_id(
        raw_email
    )
    subject = msg.get("Subject", "")
    from_ = msg.get("From", "")
    body = extract_body(msg)

    return EmailMessage(
        raw_email=raw_email,
        message_id=message_id,
        subject=decode_mime_header("Subject", subject),
        sender=decode_mime_header("From", from_),
        recipients=extract_recipients(msg),
        sent_at=extract_date(msg),
        body=body,
        attachments=extract_attachments(msg) if with_attachments else [],
        hash=compute_message_hash(message_id, subject, from_, body),
    )
