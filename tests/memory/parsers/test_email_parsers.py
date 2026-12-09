import base64
import email
import email.mime.multipart
import email.mime.text
import email.mime.base

from datetime import datetime
from email.utils import formatdate
from unittest.mock import ANY
import pytest
from memory.common import settings
from memory.common.db.models.source_items import mail_addresses
from memory.parsers.email import (
    compute_message_hash,
    decode_mime_header,
    decode_raw_email,
    extract_attachments,
    extract_body,
    extract_date,
    extract_recipients,
    MimeTooDeep,
    parse_email_message,
)
from tests.data.mime import DIGEST, MULTIPART, RFC822, nested


# Use a simple counter to generate unique message IDs without calling make_msgid
_msg_id_counter = 0


def _generate_test_message_id():
    """Generate a simple message ID for testing without expensive calls"""
    global _msg_id_counter
    _msg_id_counter += 1
    return f"<test-message-{_msg_id_counter}@example.com>"


def create_email_message(
    subject="Test Subject",
    from_addr="sender@example.com",
    to_addrs="recipient@example.com",
    cc_addrs=None,
    bcc_addrs=None,
    date=None,
    body="Test body content",
    attachments=None,
    multipart=True,
    message_id=None,
):
    """Helper function to create email.message.Message objects for testing"""
    if multipart:
        msg = email.mime.multipart.MIMEMultipart()
        msg.attach(email.mime.text.MIMEText(body))

        if attachments:
            for attachment in attachments:
                attachment_part = email.mime.base.MIMEBase(
                    "application", "octet-stream"
                )
                attachment_part.set_payload(attachment["content"])
                attachment_part.add_header(
                    "Content-Disposition",
                    f"attachment; filename={attachment['filename']}",
                )
                msg.attach(attachment_part)
    else:
        msg = email.mime.text.MIMEText(body)

    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addrs

    if cc_addrs:
        msg["Cc"] = cc_addrs
    if bcc_addrs:
        msg["Bcc"] = bcc_addrs
    if date:
        msg["Date"] = formatdate(float(date.timestamp()))
    if message_id:
        msg["Message-ID"] = message_id
    else:
        msg["Message-ID"] = _generate_test_message_id()

    return msg


@pytest.mark.parametrize(
    "to_addr, cc_addr, bcc_addr, expected",
    [
        # Single recipient in To field
        ("recipient@example.com", None, None, ["recipient@example.com"]),
        # Multiple recipients in To field
        (
            "recipient1@example.com, recipient2@example.com",
            None,
            None,
            ["recipient1@example.com", "recipient2@example.com"],
        ),
        # To, Cc fields
        (
            "recipient@example.com",
            "cc@example.com",
            None,
            ["recipient@example.com", "cc@example.com"],
        ),
        # To, Cc, Bcc fields
        (
            "recipient@example.com",
            "cc@example.com",
            "bcc@example.com",
            ["recipient@example.com", "cc@example.com", "bcc@example.com"],
        ),
        # Empty fields
        ("", "", "", []),
        # Display name is stripped down to the bare address
        ("Jane Doe <jane@example.com>", None, None, ["jane@example.com"]),
        # Comma inside a quoted display name must NOT split into two bogus
        # recipients (the bug a naive split(",") introduced).
        (
            '"Doe, Jane" <jane@example.com>',
            None,
            None,
            ["jane@example.com"],
        ),
        # MIME-encoded display name still yields the plaintext address
        (
            "=?UTF-8?B?UmFkZWsgQnVkennFhHNraQ==?= <radek@example.com>",
            None,
            None,
            ["radek@example.com"],
        ),
    ],
)
def test_extract_recipients(to_addr, cc_addr, bcc_addr, expected):
    msg = create_email_message(to_addrs=to_addr, cc_addrs=cc_addr, bcc_addrs=bcc_addr)
    assert sorted(extract_recipients(msg)) == sorted(expected)


def test_extract_date_missing():
    msg = create_email_message(date=None)
    assert extract_date(msg) is None


@pytest.mark.parametrize(
    "date_str",
    [
        "Invalid Date Format",
        "2023-01-01",  # ISO format but not RFC compliant
        "Monday, Jan 1, 2023",  # Descriptive but not RFC compliant
        "01/01/2023",  # Common format but not RFC compliant
        "",  # Empty string
    ],
)
def test_extract_date_invalid_formats(date_str):
    msg = create_email_message()
    msg["Date"] = date_str
    assert extract_date(msg) is None


@pytest.mark.parametrize(
    "date_str",
    [
        "Mon, 01 Jan 2023 12:00:00 +0000",  # RFC 5322 format
        "01 Jan 2023 12:00:00 +0000",  # RFC 822 format
        "Mon, 01 Jan 2023 12:00:00 GMT",  # With timezone name
    ],
)
def test_extract_date(date_str):
    msg = create_email_message()
    msg["Date"] = date_str
    result = extract_date(msg)

    assert result is not None
    assert result.year == 2023
    assert result.month == 1
    assert result.day == 1


@pytest.mark.parametrize("multipart", [True, False])
def test_extract_body_text_plain(multipart):
    body_content = "This is a test email body"
    msg = create_email_message(body=body_content, multipart=multipart)
    extracted = extract_body(msg)

    # Strip newlines for comparison since multipart emails often add them
    assert extracted.strip() == body_content.strip()


HEADERS = b"From: a@example.com\r\nSubject: s\r\nMIME-Version: 1.0\r\n"


def single_part(part: bytes) -> bytes:
    return HEADERS + part


def multipart_alternative(part: bytes) -> bytes:
    return (
        HEADERS
        + b'Content-Type: multipart/alternative; boundary="b"\r\n\r\n--b\r\n'
        + part
        + b"--b--\r\n"
    )


@pytest.mark.parametrize("wrap", [single_part, multipart_alternative])
@pytest.mark.parametrize(
    "charset, encoding, body, expected",
    [
        ("iso-8859-1", "quoted-printable", b"Caf=E9 d=E9j=E0 vu", "Café déjà vu"),
        # Mail labelled Latin-1 is often Windows-1252, as browsers assume.
        ("iso-8859-1", "quoted-printable", b"=80 5", "€ 5"),
        ("koi8-r", "base64", base64.b64encode("Привет, как дела?".encode("koi8-r")), "Привет, как дела?"),
        ("iso-2022-jp", "7bit", "会議は明日です".encode("iso-2022-jp"), "会議は明日です"),
        ("utf-8", "8bit", "naïve 日本 café".encode(), "naïve 日本 café"),
        # One stray byte costs that byte, not the rest of the UTF-8 message.
        ("utf-8", "8bit", "café".encode() + b" \xff", "café \ufffd"),
        ("windows-1252", "8bit", "naïve café €".encode("cp1252"), "naïve café €"),
        ("x-no-such-charset", "base64", base64.b64encode("naïve".encode()), "naïve"),
        # A charset that can't spell the headers isn't used for the whole message.
        ("utf-16", "base64", base64.b64encode("naïve".encode("utf-16")), "naïve"),
        # Labels naming bytes-to-bytes codecs aren't text charsets
        ("zlib", "8bit", "café".encode("cp1252"), "café"),
        ("hex", "8bit", "café".encode("cp1252"), "café"),
        # Python's own text codecs, which no mailer means
        ("idna", "8bit", "café".encode("cp1252"), "café"),
        ("undefined", "8bit", "café".encode("cp1252"), "café"),
        ("punycode", "8bit", "café".encode("cp1252"), "café"),
        ("unicode_escape", "8bit", rb"a\x41 " + "café".encode("cp1252"), r"a\x41 café"),
        ("raw_unicode_escape", "8bit", rb"a\u0041 " + "café".encode("cp1252"), r"a\u0041 café"),
        ("base64", "base64", base64.b64encode("naïve".encode()), "naïve"),
    ],
)
def test_parse_email_decodes_body_by_its_charset(wrap, charset, encoding, body, expected):
    part = (
        f'Content-Type: text/plain; charset="{charset}"\r\n'
        f"Content-Transfer-Encoding: {encoding}\r\n\r\n"
    ).encode() + body + b"\r\n"
    parsed = parse_email_message(decode_raw_email(wrap(part)))
    assert parsed["body"].strip() == expected


@pytest.mark.parametrize(
    "encoding, latin1, footer",
    [
        ("quoted-printable", b"Caf=E9 d=E9j=E0 vu", "-- \r\nlist footer"),
        ("8bit", "Café déjà vu".encode("latin-1"), "-- \r\nlist footer"),
        # A footer that is really UTF-8 keeps its own text too.
        ("8bit", "Café déjà vu".encode("latin-1"), "-- \r\nlist — footer"),
        # A charset named in the part's body, not its headers, doesn't apply to it
        (
            "8bit",
            b'<meta http-equiv="Content-Type" content="text/html; charset=utf-8">\r\n'
            + "Café déjà vu".encode("latin-1"),
            "-- \r\nlist footer",
        ),
    ],
)
def test_each_part_is_decoded_by_its_own_charset(encoding, latin1, footer):
    raw = (
        HEADERS
        + b'Content-Type: multipart/mixed; boundary="b"\r\n\r\n'
        + b'--b\r\nContent-Type: text/plain; charset="iso-8859-1"\r\n'
        + f"Content-Transfer-Encoding: {encoding}\r\n\r\n".encode()
        + latin1
        + b'\r\n--b\r\nContent-Type: text/plain; charset="utf-8"\r\nContent-Transfer-Encoding: 8bit\r\n\r\n'
        + footer.encode()
        + b"\r\n--b--\r\n"
    )
    body = parse_email_message(decode_raw_email(raw))["body"]
    assert "Café déjà vu" in body
    assert footer.split("\r\n")[1] in body


def test_a_forwarded_message_is_decoded_by_its_own_headers_charset():
    raw = (
        b'From: a@example.com\r\nContent-Type: multipart/mixed; boundary="b"\r\n\r\n'
        b"--b\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
        + "list — footer".encode()
        + b"\r\n--b\r\nContent-Type: message/rfc822\r\nContent-Transfer-Encoding: 8bit\r\n\r\n"
        b"From: c@example.com\r\nContent-Type: text/plain; charset=iso-8859-1\r\n\r\n"
        + "Café déjà vu".encode("latin-1")
        + b"\r\n--b--\r\n"
    )

    decoded = decode_raw_email(raw)

    assert ("Café déjà vu" in decoded, "list — footer" in decoded) == (True, True)


def test_decode_raw_email_ignores_charsets_that_cannot_spell_headers():
    raw = (
        b'From: a@example.com\r\nContent-Type: multipart/mixed; boundary="b"\r\n\r\n'
        b'--b\r\nContent-Type: text/plain; charset="utf-16"\r\nContent-Transfer-Encoding: binary\r\n\r\n'
        + "hi".encode("utf-16")
        + b'\r\n--b\r\nContent-Type: text/plain; charset="windows-1252"\r\n'
        b"Content-Transfer-Encoding: 8bit\r\n\r\ncaf\xe9\r\n--b--\r\n"
    )
    assert decode_raw_email(raw).startswith("From: a@example.com\r\n")


def test_extract_body_with_attachments():
    body_content = "This is a test email body"
    attachments = [{"filename": "test.txt", "content": b"attachment content"}]
    msg = create_email_message(body=body_content, attachments=attachments)
    assert body_content in extract_body(msg)


def test_extract_attachments_none():
    msg = create_email_message(multipart=True)
    assert extract_attachments(msg) == []


def test_extract_attachments_with_files():
    attachments = [
        {"filename": "test1.txt", "content": b"content1"},
        {"filename": "test2.pdf", "content": b"content2"},
    ]
    msg = create_email_message(attachments=attachments)

    result = extract_attachments(msg)
    assert len(result) == 2
    assert result[0]["filename"] == "test1.txt"
    assert result[1]["filename"] == "test2.pdf"


CYRILLIC_NOTE = (
    "MIME-Version: 1.0\n"
    'Content-Type: multipart/mixed; boundary="b"\n\n'
    "--b\nContent-Type: text/plain\n\nbody\n"
    '--b\nContent-Type: text/plain; charset="koi8-r"\nContent-Disposition: attachment; filename="note.txt"\n'
    "Content-Transfer-Encoding: {cte}\n\n{payload}\n--b--\n"
)


@pytest.mark.parametrize(
    "raw",
    [
        CYRILLIC_NOTE.format(cte="base64", payload=base64.b64encode("Привет".encode("koi8-r")).decode()),
        # 8bit text was decoded with the whole message, in the charset it declares.
        decode_raw_email(CYRILLIC_NOTE.format(cte="8bit", payload="Привет").encode("koi8-r")),
    ],
)
def test_a_text_attachment_is_decoded_by_its_charset(raw):
    assert [a.get("text") for a in parse_email_message(raw)["attachments"]] == ["Привет"]


def test_extract_attachments_non_multipart():
    msg = create_email_message(multipart=False)
    assert extract_attachments(msg) == []


def test_extract_attachments_with_null_content():
    """Attachment with None payload should be skipped."""
    # Create a message with an attachment that has no content
    msg = email.mime.multipart.MIMEMultipart()
    msg.attach(email.mime.text.MIMEText("body"))

    # Create an attachment part with None payload
    attachment_part = email.mime.base.MIMEBase("application", "octet-stream")
    # Don't set payload - it will return None
    attachment_part.add_header(
        "Content-Disposition",
        "attachment; filename=empty.txt",
    )
    msg.attach(attachment_part)

    # Should skip the null-content attachment without error
    result = extract_attachments(msg)
    assert result == []


@pytest.mark.parametrize(
    "msg_id, subject, sender, body, expected",
    [
        (
            "<test@example.com>",
            "Test Subject",
            "sender@example.com",
            "Test body",
            b"\xf2\xbd",  # First two bytes of the actual hash
        ),
        (
            "<different@example.com>",
            "Test Subject",
            "sender@example.com",
            "Test body",
            b"\xa4\x15",  # Will be different from the first hash
        ),
    ],
)
def test_compute_message_hash(msg_id, subject, sender, body, expected):
    result = compute_message_hash(msg_id, subject, sender, body)

    # Verify it's bytes and correct length for SHA-256 (32 bytes)
    assert isinstance(result, bytes)
    assert len(result) == 32

    # Verify first two bytes match expected
    assert result[:2] == expected


def test_hash_consistency():
    args = ("<test@example.com>", "Test Subject", "sender@example.com", "Test body")
    assert compute_message_hash(*args) == compute_message_hash(*args)


def test_parse_simple_email():
    test_date = datetime(2023, 1, 1, 12, 0, 0)
    msg_id = "<test123@example.com>"
    msg = create_email_message(
        subject="Test Subject",
        from_addr="sender@example.com",
        to_addrs="recipient@example.com",
        date=test_date,
        body="Test body content",
        message_id=msg_id,
    )

    result = parse_email_message(msg.as_string())

    assert result == {
        "message_id": msg_id,
        "subject": "Test Subject",
        "sender": "sender@example.com",
        "recipients": ["recipient@example.com"],
        "body": "Test body content",
        "attachments": [],
        "sent_at": ANY,
        "raw_email": msg.as_string(),
        "hash": b"\xa8\x8c\xa9\x16\xae\xe7\x99\xca\xc9\xd1q\x8e\xcb\xfc5+ \x03aZLz\xea\xd2\x05\xb9B\xf1i\xde\xa6\xe2",
    }
    assert abs(result["sent_at"].timestamp() - test_date.timestamp()) < 86400  # pyright: ignore[reportOptionalMemberAccess]


@pytest.mark.parametrize(
    "raw_from, raw_subject, sender, subject, address",
    [
        (
            "=?UTF-8?Q?Karolina_Wal=C4=99cik?= <Karolina@far.ai>",
            "=?UTF-8?B?WmHFvMOzxYLEhyBnxJnFm2zEhSBqYcW6xYQ=?=",
            "Karolina Walęcik <Karolina@far.ai>",
            "Zażółć gęślą jaźń",
            "karolina@far.ai",
        ),
        (
            "=?UTF-8?Q?Doe=2C_John?= <j@example.com>",
            "Plain =?ISO-8859-1?Q?caf=E9?= menu",
            '"Doe, John" <j@example.com>',
            "Plain café menu",
            "j@example.com",
        ),
        ("sender@example.com", "Test Subject", "sender@example.com", "Test Subject", "sender@example.com"),
        ("a@x.com", "=?UTF-8?B?!!!?=", "a@x.com", "=?UTF-8?B?!!!?=", "a@x.com"),
    ],
)
def test_parse_email_decodes_mime_headers(raw_from, raw_subject, sender, subject, address):
    raw = f"From: {raw_from}\nTo: r@example.com\nSubject: {raw_subject}\nMessage-ID: <m@x>\n\nbody"

    result = parse_email_message(raw)

    assert (result["sender"], result["subject"]) == (sender, subject)
    assert mail_addresses([result["sender"]]) == [address]


@pytest.mark.parametrize(
    "name, value, expected",
    [
        ("From", "a@[1.2.3", "a@[1.2.3"),
        ("From", "@", "@"),
        ("From", "Foo <a@b.com>, @", "Foo <a@b.com>, @"),
        ("From", "", ""),
        ("From", "undisclosed-recipients:;", "undisclosed-recipients:;"),
        ("From", "=?UTF-8?Q?J=C3=B6rg?=", "Jörg"),
        ("From", "=?UTF-8?Q?J=C3=B6rg?= <J@X.com>", "Jörg <J@X.com>"),
        ("Subject", "=?UTF-8?Q?caf=C3=A9?=", "café"),
        ("Subject", "=?UTF-8?B?!!!?=", "=?UTF-8?B?!!!?="),
        ("Subject", "", ""),
    ],
)
def test_decode_mime_header_never_raises_or_loses_addresses(name, value, expected):
    assert decode_mime_header(name, value) == expected


def test_parse_email_hash_uses_raw_headers():
    raw_from, raw_subject = "=?UTF-8?Q?Wal=C4=99cik?= <k@far.ai>", "=?UTF-8?Q?Cze=C5=9B=C4=87?="
    raw = f"From: {raw_from}\nSubject: {raw_subject}\nMessage-ID: <m@x>\n\nbody"

    result = parse_email_message(raw)

    assert result["hash"] == compute_message_hash("<m@x>", raw_subject, raw_from, "body")


@pytest.mark.parametrize("with_attachments, filenames", [(True, ["test.txt"]), (False, [])])
def test_parse_email_with_attachments(with_attachments, filenames):
    attachments = [{"filename": "test.txt", "content": b"attachment content"}]
    msg = create_email_message(attachments=attachments)

    result = parse_email_message(msg.as_string(), with_attachments=with_attachments)

    assert [a["filename"] for a in result["attachments"]] == filenames
    assert result["body"] == parse_email_message(msg.as_string())["body"]


NO_ID_EMAIL = "From: a@example.com\nTo: b@example.com\nSubject: {subject}\n\nbody"


@pytest.mark.parametrize(
    "first, second, same",
    [
        (NO_ID_EMAIL.format(subject="one"), NO_ID_EMAIL.format(subject="two"), False),
        (NO_ID_EMAIL.format(subject="one"), NO_ID_EMAIL.format(subject="one"), True),
    ],
)
def test_parse_email_generates_message_id_from_content(first, second, same):
    first_id = parse_email_message(first)["message_id"]
    second_id = parse_email_message(second)["message_id"]

    assert first_id.startswith("generated-")
    assert (first_id == second_id) is same


def html_mail(html: str) -> str:
    return (
        "From: a@example.com\nTo: b@example.com\nSubject: hi\nMessage-ID: <big@example.com>\n"
        "MIME-Version: 1.0\nContent-Type: text/html; charset=utf-8\n\n" + html
    )


@pytest.mark.parametrize("multipart", [False, True])
def test_parse_email_converts_html_only_up_to_the_limit(monkeypatch, multipart):
    monkeypatch.setattr(settings, "MAX_HTML_TO_MARKDOWN_CHARS", 45)
    html = "<p><b>x</b></p>" * 10
    msg = email.mime.multipart.MIMEMultipart("alternative")
    msg.attach(email.mime.text.MIMEText(html, "html"))
    raw = msg.as_string() if multipart else html_mail(html)

    assert parse_email_message(raw)["body"] == "**x**\n\n**x**\n\n**x**\n\nx x x x x x x"


def test_parse_email_survives_deeply_nested_html():
    assert parse_email_message(html_mail("<div>" * 3000 + "hello"))["body"] == "hello"


@pytest.mark.parametrize("count, kept", [(3, 3), (4, 3), (40, 3)])
def test_parse_email_keeps_at_most_max_attachments(monkeypatch, count, kept):
    monkeypatch.setattr(settings, "MAX_EMAIL_ATTACHMENTS", 3)
    attachments = [{"filename": f"a{i}.txt", "content": b"x"} for i in range(count)]
    msg = create_email_message(attachments=attachments)

    result = parse_email_message(msg.as_string())

    assert [a["filename"] for a in result["attachments"]] == [f"a{i}.txt" for i in range(kept)]


@pytest.mark.parametrize("count, kept", [(2, 2), (3, 2), (50, 2)])
def test_parse_email_keeps_at_most_max_recipients(monkeypatch, count, kept):
    monkeypatch.setattr(settings, "MAX_EMAIL_RECIPIENTS", 2)
    to_addrs = ", ".join(f"r{i}@example.com" for i in range(count))
    msg = create_email_message(to_addrs=to_addrs)

    result = parse_email_message(msg.as_string())

    assert result["recipients"] == [f"r{i}@example.com" for i in range(kept)]


def test_parse_email_logs_dropped_attachments_by_message_id(monkeypatch, caplog):
    monkeypatch.setattr(settings, "MAX_EMAIL_ATTACHMENTS", 1)
    attachments = [{"filename": f"secret{i}.txt", "content": b"x"} for i in range(3)]
    msg = create_email_message(attachments=attachments, message_id="<many@example.com>")

    parse_email_message(msg.as_string())

    assert "Mail '<many@example.com>': keeping 1 of its 3 attachments" in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.parametrize(
    "name, value, expected",
    [
        ("Subject", "x" * 20, "x" * 10),
        ("From", "a@example.com" + "x" * 20, "a@example."),
    ],
)
def test_decode_mime_header_keeps_only_max_header_chars(monkeypatch, name, value, expected):
    monkeypatch.setattr(settings, "MAX_EMAIL_HEADER_CHARS", 10)
    assert decode_mime_header(name, value) == expected


def test_parse_email_decodes_only_the_start_of_a_huge_subject():
    raw = (
        "From: a@example.com\nTo: b@example.com\nMessage-ID: <big@example.com>\n"
        "Subject: " + "=?utf-8?q?a?= " * 30_000 + "\n\nbody"
    )

    result = parse_email_message(raw)

    assert len(result["subject"]) <= settings.MAX_EMAIL_HEADER_CHARS


@pytest.mark.parametrize("depth", [1, 50])
def test_parse_email_message_reads_nested_parts(depth):
    assert parse_email_message(nested(depth))["body"].strip() == "x"


# Python's own recursion limit lets ~950 levels parse from a shallow stack and
# fail from a deep one, so the bound must reject well before it whatever the caller.
@pytest.mark.parametrize("depth", [150, 950, 3000])
@pytest.mark.parametrize("wrapper", [MULTIPART, RFC822, DIGEST], ids=["multipart", "rfc822", "digest"])
def test_parse_email_message_refuses_mime_nested_too_deep(depth, wrapper):
    with pytest.raises(MimeTooDeep):
        parse_email_message(nested(depth, wrapper), with_attachments=False)


def test_parse_email_message_reads_many_forwarded_messages_side_by_side():
    forwarded = "".join(
        f"--b\nContent-Type: message/rfc822\n\nContent-Type: multipart/alternative; boundary=\"i{i}\"\n\n"
        f"--i{i}\nContent-Type: text/plain\n\nfwd {i}\n--i{i}--\n"
        for i in range(300)
    )
    raw = f'Message-ID: <many@x>\nContent-Type: multipart/mixed; boundary="b"\n\n--b\nContent-Type: text/plain\n\nhello\n{forwarded}--b--\n'

    assert parse_email_message(raw, with_attachments=False)["body"].startswith("hello")


@pytest.mark.parametrize(
    "header, expected",
    [
        ("<plain@x>", "<plain@x>"),
        ("\n <folded-after-the-colon@x>", "<folded-after-the-colon@x>"),
        ('<abc"\r\n X1 NOOP@x>', '<abc" X1 NOOP@x>'),
        ("<a\x00b@x> ", "<ab@x>"),
    ],
)
def test_parse_email_unfolds_message_id(header, expected):
    raw = f"From: a@example.com\nSubject: s\nMessage-ID: {header}\n\nbody"

    assert parse_email_message(raw)["message_id"] == expected
