import base64
import contextlib
import imaplib
import ipaddress
import pathlib
import re
import socket
import threading
import time
from datetime import datetime, timezone
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
import ssl

from memory.common import embedding, paths, settings
from memory.common.db.connection import make_session
from memory.common.people import find_or_create_person
from memory.common.db.models import (
    EmailAccount,
    EmailAttachment,
    GoogleAccount,
    MailMessage,
)
from memory.parsers.email import Attachment, parse_email_message
from memory.workers import email as email_module
from memory.workers.email import (
    FolderUidsError,
    FolderUnavailableError,
    ImapFolder,
    create_mail_message,
    decode_imap_utf7,
    encode_imap_utf7,
    delete_emails,
    delete_removed_emails,
    fetch_email,
    fetch_emails,
    folder_uids_since,
    fetch_gmail_message,
    fetch_gmail_messages_by_ids,
    find_removed_emails,
    FolderSearch,
    get_folder_uids,
    get_gmail_label_ids,
    get_gmail_service,
    gmail_gone_message_ids,
    imap_mailbox,
    imap_connection,
    CappedIMAP4,
    oversized_uids,
    list_gmail_message_ids,
    list_imap_folders,
    parse_fetch_response,
    parse_folder_line,
    process_attachment,
    process_attachments,
    process_folder,
    repeated_flags,
    search_folder,
    should_delete_email,
    vectorize_email,
)
from tests.providers.email_provider import MockEmailProvider
from tests.providers.gmail_provider import FakeGmailService


@pytest.fixture
def mock_uuid4():
    i = 0

    def uuid4():
        nonlocal i
        i += 1
        return f"00000000-0000-0000-0000-00000000000{i}"

    with patch("uuid.uuid4", side_effect=uuid4):
        yield


@pytest.mark.parametrize(
    "attachment_size, max_inline_size, message_id",
    [
        # Small attachment, should be base64 encoded and returned inline
        (100, 1000, "<test@example.com>"),
        # Edge case: exactly at max size, should be base64 encoded
        (100, 100, "<test@example.com>"),
    ],
)
def test_process_attachment_inline(
    attachment_size: int, max_inline_size: int, message_id: str
):
    attachment = {
        "filename": "test.txt",
        "content_type": "text/plain",
        "size": attachment_size,
        "content": b"a" * attachment_size,
        "text": "\u00e9" * attachment_size,
    }
    message = MailMessage(
        id=1,
        message_id=message_id,
        sender="sender@example.com",
        folder="INBOX",
    )

    with patch.object(settings, "MAX_INLINE_ATTACHMENT_SIZE", max_inline_size):
        result = process_attachment(cast(Attachment, attachment), message)

    assert result is not None
    assert result.content == attachment["text"]
    assert result.filename is None


@pytest.mark.parametrize(
    "attachment_size, max_inline_size, message_id",
    [
        # Large attachment, should be saved to disk
        (1000, 100, "<test@example.com>"),
        # Message ID with special characters that need escaping
        (1000, 100, "<test/with:special\\chars>"),
    ],
)
def test_process_attachment_disk(attachment_size, max_inline_size, message_id):
    attachment = {
        "filename": "test/with:special\\chars.txt",
        "content_type": "text/plain",
        "size": attachment_size,
        "content": b"a" * attachment_size,
    }
    message = MailMessage(
        id=1,
        message_id=message_id,
        sender="sender@example.com",
        folder="INBOX",
    )
    with patch.object(settings, "MAX_INLINE_ATTACHMENT_SIZE", max_inline_size):
        result = process_attachment(cast(Attachment, attachment), message)

    assert result is not None
    assert not cast(str, result.content)
    assert re.fullmatch(
        r"emails/sender_example_com/INBOX/[0-9a-f]{16}/test_with_special_chars\.txt",
        cast(str, result.filename),
    )


def test_process_attachment_same_name_from_same_sender_kept_apart():
    def store(message_id: str, content: bytes, account_id: int = 1) -> EmailAttachment | None:
        attachment = {
            "filename": "invoice.pdf",
            "content_type": "application/pdf",
            "size": len(content),
            "content": content,
        }
        message = MailMessage(
            message_id=message_id, sender="billing@example.com", folder="INBOX", email_account_id=account_id
        )
        return process_attachment(cast(Attachment, attachment), message)

    october = store("<october@example.com>", b"october invoice")
    november = store("<november@example.com>", b"november invoice")
    october_again = store("<october@example.com>", b"october invoice")
    forged = store("<october@example.com>", b"forged invoice", account_id=2)

    assert october and november and october_again and forged
    assert october.filename != november.filename
    assert october_again.filename == october.filename
    assert forged.filename != october.filename
    assert (settings.FILE_STORAGE_DIR / cast(str, october.filename)).read_bytes() == (
        b"october invoice"
    )
    assert (settings.FILE_STORAGE_DIR / cast(str, november.filename)).read_bytes() == (
        b"november invoice"
    )


@pytest.mark.parametrize(
    "first, second", [("invoice.pdf", "invoice.pdf"), ("a b.pdf", "a_b.pdf")]
)
def test_process_attachments_same_name_in_one_message_kept_apart(first, second):
    attachments = [
        {"filename": name, "content_type": "application/pdf", "size": len(content), "content": content}
        for name, content in [(first, b"first pdf"), (second, b"second pdf")]
    ]
    message = MailMessage(
        message_id=f"<{first}{second}@example.com>", sender="a@example.com", folder="INBOX"
    )

    stored = process_attachments(cast(list[Attachment], attachments), message)
    again = process_attachments(cast(list[Attachment], attachments), message)

    assert [a.filename for a in again] == [a.filename for a in stored]
    assert [
        (settings.FILE_STORAGE_DIR / cast(str, a.filename)).read_bytes() for a in stored
    ] == [b"first pdf", b"second pdf"]


@pytest.mark.parametrize(
    "values, expected",
    [
        ([], []),
        (["a", "b", "c"], [False, False, False]),
        (["a", "a", "b", "a"], [False, True, False, True]),
    ],
)
def test_repeated_flags(values, expected):
    assert repeated_flags(values) == expected


def test_process_attachments_three_same_names_get_distinct_paths():
    attachments = [
        {"filename": "invoice.pdf", "content_type": "application/pdf", "size": 1, "content": c}
        for c in [b"1", b"2", b"3"]
    ]
    message = MailMessage(message_id="<three@example.com>", sender="a@example.com", folder="INBOX")

    stored = process_attachments(cast(list[Attachment], attachments), message)

    assert len({a.filename for a in stored}) == 3


def test_process_attachment_tags_skip_sender():
    attachment = {"filename": "a.txt", "content_type": "text/plain", "size": 1, "content": b"a"}
    message = MailMessage(
        id=1,
        message_id="<m@example.com>",
        sender='"mBank" <kontakt@mbank.pl>',
        folder="INBOX",
        tags=["bank"],
    )

    result = process_attachment(cast(Attachment, attachment), message)

    assert result is not None
    assert result.tags == ["email", "bank"]


def test_process_attachment_write_error():
    # Create test attachment
    attachment = {
        "filename": "test_error.txt",
        "content_type": "text/plain",
        "size": 100,
        "content": b"a" * 100,
    }
    message = MailMessage(
        id=1,
        message_id="<test@example.com>",
        sender="sender@example.com",
        folder="INBOX",
    )

    # Mock write_bytes to raise an exception
    def mock_write_bytes(self, content):
        raise IOError("Test write error")

    with (
        patch.object(settings, "MAX_INLINE_ATTACHMENT_SIZE", 10),
        patch.object(pathlib.Path, "write_bytes", mock_write_bytes),
    ):
        assert process_attachment(cast(Attachment, attachment), message) is None


def test_process_attachments_empty():
    assert process_attachments([], MagicMock()) == []


def test_process_attachments_mixed():
    # Create test attachments
    attachments = [
        # Small attachment - should be kept inline
        {
            "filename": "small.txt",
            "content_type": "text/plain",
            "size": 20,
            "content": b"a" * 20,
        },
        # Large attachment - should be stored on disk
        {
            "filename": "large.txt",
            "content_type": "text/plain",
            "size": 100,
            "content": b"b" * 100,
        },
        # Another small attachment
        {
            "filename": "another_small.txt",
            "content_type": "text/plain",
            "size": 30,
            "content": b"c" * 30,
        },
    ]
    message = MailMessage(
        id=1,
        tags=["test"],
        message_id="<test@example.com>",
        sender="sender@example.com",
        folder="INBOX",
    )

    with patch.object(settings, "MAX_INLINE_ATTACHMENT_SIZE", 50):
        # Process attachments
        results = process_attachments(cast(list[Attachment], attachments), message)

    # Verify we have all attachments processed
    assert len(results) == 3

    assert cast(str, results[0].content) == "a" * 20
    assert cast(str, results[2].content) == "c" * 30

    # Verify large attachment has a path
    assert re.fullmatch(
        r"emails/sender_example_com/INBOX/[0-9a-f]{16}/large\.txt",
        cast(str, results[1].filename),
    )


def test_parse_fetch_response():
    msg_data = [(b'1 (UID 12345 INTERNALDATE " 7-Nov-2026 09:05:00 +0100" RFC822 {1234}', b"raw email content")]

    assert parse_fetch_response(msg_data) == (
        b"raw email content",
        datetime(2026, 11, 7, 8, 5, tzinfo=timezone.utc),
    )


def test_create_mail_message(db_session):
    raw_email = (
        "From: sender@example.com\n"
        "To: recipient@example.com\n"
        "Subject: Test Subject\n"
        "Date: Sun, 1 Jan 2023 12:00:00 +0000\n"
        "Message-ID: 321\n"
        "MIME-Version: 1.0\n"
        'Content-Type: multipart/mixed; boundary="boundary"\n'
        "\n"
        "--boundary\n"
        "Content-Type: text/plain\n"
        "\n"
        "Test body content\n"
        "--boundary\n"
        'Content-Disposition: attachment; filename="test.txt"\n'
        "Content-Type: text/plain\n"
        "Content-Transfer-Encoding: base64\n"
        "\n"
        "YXR0YWNobWVudCBjb250ZW50\n"
        "--boundary--"
    )
    folder = "INBOX"
    parsed_email = parse_email_message(raw_email)

    # Call function
    mail_message = create_mail_message(
        db_session=db_session,
        folder=folder,
        tags=["test"],
        parsed_email=parsed_email,
    )
    db_session.commit()

    attachments = (
        db_session.query(EmailAttachment)
        .filter(EmailAttachment.mail_message_id == mail_message.id)
        .all()
    )

    # Verify the mail message was created correctly
    assert isinstance(mail_message, MailMessage)
    assert cast(str, mail_message.message_id) == "321"
    assert cast(str, mail_message.subject) == "Test Subject"
    assert cast(str, mail_message.sender) == "sender@example.com"
    assert cast(list[str], mail_message.recipients) == ["recipient@example.com"]
    assert mail_message.sent_at is not None
    assert mail_message.sent_at.isoformat()[:-6] == "2023-01-01T12:00:00"
    assert cast(str, mail_message.content) == raw_email
    assert mail_message.body == "Test body content"
    assert mail_message.attachments == attachments
    assert mail_message.display_contents == {
        "content": "Test body content",
        "subject": "Test Subject",
        "sender": "sender@example.com",
        "recipients": ["recipient@example.com"],
        "sender_email": "sender@example.com",
        "recipient_emails": ["recipient@example.com"],
        "email_account_id": None,
        "date": "2023-01-01T12:00:00+00:00",
        "mime_type": "message/rfc822",
        "folder": "INBOX",
        "message_id": "321",
        "size": 412,
        "tags": ["test"],
        "filename": None,
        "people": [],
        "project_id": None,
        "sensitivity": "basic",
        "creator_id": None,
    }


@pytest.mark.parametrize(
    "sender",
    [
        "alice@example.com",
        "Alice Smith <alice@example.com>",
        '"Smith, Alice" <Alice@Example.com>',
    ],
)
def test_mail_is_linked_to_its_senders_person(db_session, sender):
    alice, _ = find_or_create_person(db_session, name="Alice", email="alice@example.com")
    parsed_email = parse_email_message(
        f"From: {sender}\nTo: bob@example.com\nSubject: Hi\nMessage-ID: 7\n\nHello\n"
    )

    mail_message = create_mail_message(
        db_session=db_session, folder="INBOX", tags=[], parsed_email=parsed_email
    )

    assert mail_message.people == [alice]
    assert mail_message.sender == sender


def test_fetch_email(email_provider):
    # Configure the provider with sample emails
    email_provider.select("INBOX")

    # Test fetching an existing email
    result = fetch_email(email_provider, "101")

    assert result is not None
    content, received_at = result
    assert b"This is test email 1" in content
    assert received_at is not None

    # Test fetching a non-existent email
    result = fetch_email(email_provider, "999")
    assert result is None


def fetch_email_since(conn, folder: str, since_date: datetime):
    fetched = list(fetch_emails(conn, folder_uids_since(conn, folder, since_date)))
    emails = [(uid, *email) for uid, email in fetched if email]
    return emails, len(fetched) - len(emails)


def test_fetch_email_since(email_provider):
    # Fetch emails from INBOX folder
    result, unfetched = fetch_email_since(email_provider, "INBOX", datetime(1970, 1, 1))

    # Verify we got the expected number of emails
    assert (len(result), unfetched) == (2, 0)

    # Verify content of fetched emails
    uids = sorted(uid for uid, _, _ in result)
    assert uids == ["101", "102"]

    # Test with a folder that doesn't exist
    result = fetch_email_since(
        email_provider, "NonExistentFolder", datetime(1970, 1, 1)
    )
    assert result == ([], 0)


def test_fetch_email_since_counts_messages_it_could_not_fetch():
    provider = cast(
        imaplib.IMAP4,
        MockEmailProvider({"INBOX": [{"uid": 1}, {"uid": 2}]}, unfetchable={2}),
    )

    emails, unfetched = fetch_email_since(provider, "INBOX", datetime(1970, 1, 1))

    assert ([uid for uid, _, _ in emails], unfetched) == (["1"], 1)


def test_fetch_email_since_raises_when_folder_unreadable():
    provider = cast(
        imaplib.IMAP4, MockEmailProvider({"INBOX": [{"uid": 1}]}, unselectable={"INBOX"})
    )

    with pytest.raises(FolderUidsError):
        fetch_email_since(provider, "INBOX", datetime(1970, 1, 1))


def test_fetch_emails_skips_messages_over_size_cap():
    provider = MockEmailProvider({"INBOX": [{"uid": 1}, {"uid": 2, "body": "x" * 5000}, {"uid": 3}]})
    provider.select("INBOX")

    with patch.object(settings, "MAX_EMAIL_BYTES", 2000):
        fetched = list(fetch_emails(cast(imaplib.IMAP4, provider), ["1", "2", "3"]))

    assert [(uid, email is None) for uid, email in fetched] == [
        ("1", False), ("2", True), ("3", False)
    ]
    assert provider.fetched_bodies == [1, 3]


@contextlib.contextmanager
def scripted_imap_server(
    untagged: bytes,
    trickled: bytes = b"",
    byte_delay: float = 0.0,
    answers: dict[bytes, bytes] | None = None,
):
    """A one-connection IMAP server on localhost: it greets, then answers every
    command but CAPABILITY with its untagged lines in ``answers``, else
    ``untagged``, then ``trickled`` one byte every ``byte_delay`` seconds, then
    a tagged OK."""
    server = socket.create_server(("127.0.0.1", 0))

    def serve():
        conn, _ = server.accept()
        with conn, conn.makefile("rb") as lines:
            conn.sendall(b"* PREAUTH ready\r\n")
            for line in lines:
                tag, command = line.strip().split(b" ", 2)[:2]
                if command == b"CAPABILITY":
                    conn.sendall(b"* CAPABILITY IMAP4rev1\r\n" + tag + b" OK done\r\n")
                    continue
                conn.sendall((answers or {}).get(command, untagged))
                for byte in trickled:
                    time.sleep(byte_delay)
                    conn.sendall(bytes([byte]))
                conn.sendall(tag + b" OK done\r\n")

    threading.Thread(target=serve, daemon=True).start()
    try:
        yield server.getsockname()[1]
    finally:
        server.close()


def body_literals(count: int, size: int) -> bytes:
    return b"".join(
        b"* %d FETCH (UID %d BODY[] {%d}\r\n" % (n, n, size) + b"x" * size + b")\r\n"
        for n in range(1, count + 1)
    )


def selected_connection(port: int) -> CappedIMAP4:
    # The scripted server is on localhost, which the dial-time policy refuses.
    loopback = [ipaddress.ip_address("127.0.0.1")]
    with patch("memory.common.mail_connect.public_addresses", return_value=loopback):
        conn = CappedIMAP4("127.0.0.1", port, timeout=5)
    conn.state = "SELECTED"  # the scripted server skips SELECT
    return conn


def test_search_folder_reports_the_uidvalidity_its_select_received():
    answers = {
        b"SELECT": b"* 2 EXISTS\r\n* OK [UIDVALIDITY 42] ok\r\n",
        b"UID": b"* SEARCH 1 2\r\n",
    }
    with scripted_imap_server(b"", answers=answers) as port:
        result = search_folder(selected_connection(port), "INBOX", "ALL")

    assert result == FolderSearch(uids=["1", "2"], uidvalidity="42")


SIZE_WITH_LITERAL = b"* 1 FETCH (UID 1 RFC822.SIZE {2}\r\n99)\r\n"


def test_capped_connection_reads_response_within_budget():
    with scripted_imap_server(body_literals(2, 1000)) as port, patch.object(settings, "MAX_EMAIL_BYTES", 2500):
        status, data = selected_connection(port).uid("FETCH", "1:*", "(BODY.PEEK[])")

    assert (status, [part[1] for part in data if isinstance(part, tuple)]) == ("OK", [b"x" * 1000] * 2)


def test_capped_connection_aborts_when_literals_together_pass_the_cap():
    # Each literal is under the cap; three of them in one response are not.
    with scripted_imap_server(body_literals(3, 1000)) as port, patch.object(settings, "MAX_EMAIL_BYTES", 2500):
        conn = selected_connection(port)
        with pytest.raises(imaplib.IMAP4.abort):
            conn.uid("FETCH", "1:*", "(BODY.PEEK[])")


def test_capped_connection_aborts_a_response_past_its_deadline():
    with scripted_imap_server(body_literals(1, 10)) as port:
        conn = selected_connection(port)
        with patch.object(settings, "IMAP_COMMAND_TIMEOUT_SEC", -1), pytest.raises(imaplib.IMAP4.abort):
            conn.uid("FETCH", "1:*", "(BODY.PEEK[])")


def test_size_fetch_refuses_a_literal(caplog):
    with scripted_imap_server(SIZE_WITH_LITERAL) as port:
        conn = selected_connection(port)
        assert oversized_uids(conn, ["1"]) == set()

    assert "IMAP server refused a size FETCH" in caplog.text
    assert conn.refuse_literals is False


def test_size_answer_with_a_literal_parses_outside_a_size_fetch():
    with scripted_imap_server(SIZE_WITH_LITERAL) as port:
        status, _ = selected_connection(port).uid("FETCH", "1", "(UID RFC822.SIZE)")

    assert status == "OK"


def junk_literals(count: int, size: int) -> bytes:
    """Untagged responses of a type no command collects, so imaplib keeps them."""
    return b"".join(b"* %d XJUNK {%d}\r\n" % (n, size) + b"x" * size + b"\r\n" for n in range(1, count + 1))


def test_capped_connection_drops_leftover_responses_between_commands():
    with scripted_imap_server(junk_literals(2, 1000)) as port, patch.object(settings, "MAX_EMAIL_BYTES", 2500):
        conn = selected_connection(port)
        conn.uid("FETCH", "1:*", "(BODY.PEEK[])")
        after_one = list(conn.untagged_responses["XJUNK"])
        conn.uid("FETCH", "1:*", "(BODY.PEEK[])")
        conn.uid("FETCH", "1:*", "(BODY.PEEK[])")

    assert conn.untagged_responses["XJUNK"] == after_one


def test_capped_connection_aborts_past_its_connection_budget():
    with (
        scripted_imap_server(junk_literals(2, 1000)) as port,
        patch.object(settings, "MAX_EMAIL_BYTES", 2500),
        patch.object(settings, "MAX_IMAP_CONNECTION_BYTES", 5000),
    ):
        conn = selected_connection(port)
        conn.uid("FETCH", "1:*", "(BODY.PEEK[])")
        conn.uid("FETCH", "1:*", "(BODY.PEEK[])")
        within_budget = conn.over_connection_budget
        with pytest.raises(imaplib.IMAP4.abort):
            conn.uid("FETCH", "1:*", "(BODY.PEEK[])")
        past_budget = conn.over_connection_budget

    assert (within_budget, past_budget) == (False, True)


def test_capped_connection_reads_wait_no_longer_than_the_command_has_left():
    with (
        scripted_imap_server(body_literals(1, 10)) as port,
        patch.object(settings, "REMOTE_SERVER_TIMEOUT_SEC", 60),
        patch.object(settings, "IMAP_COMMAND_TIMEOUT_SEC", 2),
    ):
        conn = selected_connection(port)
        conn.uid("FETCH", "1:*", "(BODY.PEEK[])")

    assert 0 < (conn.sock.gettimeout() or 0) <= 2


@pytest.mark.parametrize(
    "untagged, trickled",
    [
        (b"* 1 FETCH (UID 1 BODY[] {80}\r\n", b"x" * 80 + b")\r\n"),
        (b"", b"* 1 FETCH (UID 1 FLAGS (" + b"x" * 80 + b"))\r\n"),
    ],
    ids=["literal", "line"],
)
def test_capped_connection_aborts_a_trickled_response_at_its_deadline(untagged, trickled):
    with (
        scripted_imap_server(untagged, trickled, byte_delay=0.05) as port,
        patch.object(settings, "REMOTE_SERVER_TIMEOUT_SEC", 60),
        patch.object(settings, "IMAP_COMMAND_TIMEOUT_SEC", 1),
    ):
        conn = selected_connection(port)
        started = time.monotonic()
        with pytest.raises(imaplib.IMAP4.abort):
            conn.uid("FETCH", "1:*", "(BODY.PEEK[])")

    assert time.monotonic() - started < 2


@pytest.mark.parametrize("line_length, outcome", [(40, "OK"), (41, "error")])
def test_capped_connection_refuses_a_line_over_the_imap_line_limit(line_length, outcome):
    # "* 1 FETCH (UID 1 FLAGS (" is 24 bytes, "))\r\n" is 4.
    line = b"* 1 FETCH (UID 1 FLAGS (" + b"x" * (line_length - 28) + b"))\r\n"
    with scripted_imap_server(line) as port, patch.object(email_module, "IMAP_MAX_LINE", 40):
        conn = selected_connection(port)
        result = run_fetch(conn)

    assert result == outcome


def run_fetch(conn: CappedIMAP4) -> str:
    try:
        return conn.uid("FETCH", "1:*", "(BODY.PEEK[])")[0]
    except imaplib.IMAP4.error:
        return "error"


def handed_over_uids(messages) -> dict:
    return {"uids": [message and message[0] for message in messages]}


@pytest.mark.parametrize(
    "folder, provider_kwargs, expected",
    [
        ("INBOX", {}, {"uids": ["1", "2"], "unavailable": False}),
        ("INBOX", {"unfetchable": {2}}, {"uids": ["1", None], "unavailable": False}),
        # Not among the provider's folders, so a UID SEARCH returns nothing
        ("Empty", {}, {"uids": [], "unavailable": False}),
        (
            "INBOX",
            {"unselectable": {"INBOX"}},
            {"messages_found": 0, "new_messages": 0, "errors": 1, "unavailable": False},
        ),
        (
            "INBOX",
            {"unselectable": {"INBOX"}, "select_code": "NONEXISTENT"},
            {"messages_found": 0, "new_messages": 0, "errors": 0, "unavailable": True},
        ),
    ],
)
def test_process_folder(folder, provider_kwargs, expected):
    provider = cast(
        imaplib.IMAP4,
        MockEmailProvider({"INBOX": [{"uid": 1}, {"uid": 2}]}, **provider_kwargs),
    )
    account = MagicMock(spec=EmailAccount)
    account.id = 123

    result = process_folder(provider, folder, account, datetime(1970, 1, 1), handed_over_uids)

    assert result == expected


def test_process_folder_decodes_an_8bit_part_by_its_own_charset():
    raw = (
        b"From: a@example.com\r\nMessage-ID: <latin@example.com>\r\n"
        b'Content-Type: multipart/mixed; boundary="b"\r\n\r\n'
        b'--b\r\nContent-Type: text/html; charset="iso-8859-1"\r\n'
        b"Content-Transfer-Encoding: 8bit\r\n\r\n"
        b'<meta charset="utf-8">\r\n' + "Café déjà vu".encode("latin-1") + b"\r\n"
        b'--b\r\nContent-Type: text/plain; charset="utf-8"\r\n\r\n'
        + "list — footer\r\n--b--\r\n".encode()
    )
    provider = cast(imaplib.IMAP4, MockEmailProvider({"INBOX": [{"uid": 1, "raw": raw}]}))
    account = MagicMock(spec=EmailAccount)
    account.id = 123

    result = process_folder(
        provider,
        "INBOX",
        account,
        datetime(1970, 1, 1),
        lambda messages: {"bodies": [message and message[1] for message in messages]},
    )

    assert ["Café déjà vu" in body and "list — footer" in body for body in result["bodies"]] == [True]


def test_vectorize_email_basic(db_session, qdrant, mock_uuid4):
    mail_message = MailMessage(
        sha256=b"test_hash" + bytes(24),
        tags=["test"],
        size=100,
        mime_type="message/rfc822",
        embed_status="RAW",
        message_id="<test-vector@example.com>",
        subject="Test Vectorization",
        sender="sender@example.com",
        recipients=["recipient@example.com"],
        content="This is a test email for vectorization",
        folder="INBOX",
        modality="mail",
    )
    db_session.add(mail_message)
    db_session.flush()

    assert cast(str, mail_message.embed_status) == "RAW"

    with patch.object(embedding, "embed_text", return_value=[[0.1] * 1024]):
        vectorize_email(mail_message)
        assert [c.id for c in mail_message.chunks] == [
            "00000000-0000-0000-0000-000000000001"
        ]

    db_session.commit()
    assert cast(str, mail_message.embed_status) == "STORED"


def test_vectorize_email_with_attachments(db_session, qdrant, mock_uuid4):
    mail_message = MailMessage(
        sha256=b"test_hash" + bytes(24),
        tags=["test"],
        size=100,
        mime_type="message/rfc822",
        embed_status="RAW",
        message_id="<test-vector-attach@example.com>",
        subject="Test Vectorization with Attachments",
        sender="sender@example.com",
        recipients=["recipient@example.com"],
        content="This is a test email with attachments",
        folder="INBOX",
        modality="mail",
    )
    db_session.add(mail_message)
    db_session.flush()

    # Add two attachments - one with content and one with file_path
    attachment1 = EmailAttachment(
        mail_message_id=mail_message.id,
        size=100,
        content=base64.b64encode(b"This is inline content"),
        filename=None,
        modality="doc",
        sha256=b"test_hash1" + bytes(24),
        tags=["test"],
        mime_type="text/plain",
        embed_status="RAW",
    )

    file_path = mail_message.attachments_path / "stored.txt"
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_bytes(b"This is stored content")
    attachment2 = EmailAttachment(
        mail_message_id=mail_message.id,
        size=200,
        content=None,
        filename=paths.to_db_filename(file_path),
        modality="doc",
        sha256=b"test_hash2" + bytes(24),
        tags=["test"],
        mime_type="text/plain",
        embed_status="RAW",
    )

    db_session.add_all([attachment1, attachment2])
    db_session.flush()

    # Mock embedding functions but use real qdrant
    with patch.object(embedding, "embed_text", return_value=[[0.1] * 1024]):
        # Call the function
        vectorize_email(mail_message)

        # Verify results
        vector_ids = [
            c.id for c in mail_message.chunks + attachment1.chunks + attachment2.chunks
        ]
        assert vector_ids == [
            "00000000-0000-0000-0000-000000000001",
            "00000000-0000-0000-0000-000000000002",
            "00000000-0000-0000-0000-000000000003",
        ]

    db_session.commit()
    assert cast(str, mail_message.embed_status) == "STORED"
    assert cast(str, attachment1.embed_status) == "STORED"
    assert cast(str, attachment2.embed_status) == "STORED"


def test_vectorize_email_marks_failed_attachment_and_continues(
    db_session, qdrant, mock_uuid4
):
    # A poison attachment (e.g. a decompression-bomb image whose decode raises)
    # must not abort the whole email: it's marked FAILED, the body and the other
    # attachments still embed, and the email commits — so it isn't re-spooled.
    from PIL import Image

    mail_message = MailMessage(
        sha256=b"bomb_msg_hash" + bytes(19),
        tags=["test"],
        size=100,
        mime_type="message/rfc822",
        embed_status="RAW",
        message_id="<bomb-attach@example.com>",
        subject="Email with a poison attachment",
        sender="sender@example.com",
        recipients=["recipient@example.com"],
        content="Body that embeds fine",
        folder="INBOX",
        modality="mail",
    )
    db_session.add(mail_message)
    db_session.flush()

    good = EmailAttachment(
        mail_message_id=mail_message.id,
        size=100,
        content=base64.b64encode(b"fine attachment"),
        filename=None,
        modality="doc",
        sha256=b"good_att_hash" + bytes(19),
        tags=["test"],
        mime_type="text/plain",
        embed_status="RAW",
    )
    poison = EmailAttachment(
        mail_message_id=mail_message.id,
        size=200,
        content=base64.b64encode(b"poison"),
        filename=None,
        modality="photo",
        sha256=b"bomb_att_hash" + bytes(19),
        tags=["test"],
        mime_type="image/png",
        embed_status="RAW",
    )
    db_session.add_all([good, poison])
    db_session.flush()

    def fake_embed(item, before_embed):
        if item is poison:
            raise Image.DecompressionBombError("161MP boom")
        return []

    with patch.object(embedding, "embed_source_item", side_effect=fake_embed):
        vectorize_email(mail_message)  # must not raise

    db_session.commit()
    assert cast(str, poison.embed_status) == "FAILED"
    assert cast(str, mail_message.embed_status) == "STORED"
    assert cast(str, good.embed_status) == "STORED"


@pytest.mark.parametrize("size, embedded, status", [(100, True, "STORED"), (101, False, "SKIPPED")])
def test_vectorize_email_skips_attachments_over_embed_size(
    db_session, qdrant, size, embedded, status
):
    mail_message = MailMessage(
        sha256=b"big_msg_hash" + bytes(20),
        tags=["test"],
        size=100,
        mime_type="message/rfc822",
        embed_status="RAW",
        message_id="<big-attach@example.com>",
        subject="Email with a big attachment",
        sender="sender@example.com",
        recipients=["recipient@example.com"],
        content="Body",
        folder="INBOX",
        modality="mail",
    )
    db_session.add(mail_message)
    db_session.flush()
    attachment = EmailAttachment(
        mail_message_id=mail_message.id,
        size=size,
        content="attachment",
        modality="doc",
        sha256=b"big_att_hash" + bytes(20),
        tags=["test"],
        mime_type="application/pdf",
        embed_status="RAW",
    )
    db_session.add(attachment)
    db_session.flush()
    embedded_items = []

    def fake_embed(item, before_embed):
        embedded_items.append(item)
        return []

    with (
        patch.object(settings, "MAX_ATTACHMENT_EMBED_SIZE", 100),
        patch.object(embedding, "embed_source_item", side_effect=fake_embed),
    ):
        vectorize_email(mail_message)

    db_session.commit()
    assert (attachment in embedded_items) == embedded
    assert cast(str, attachment.embed_status) == status
    assert cast(str, mail_message.embed_status) == "STORED"


def test_get_folder_uids(email_provider):
    """Test getting all UIDs from a folder."""
    # Get UIDs from INBOX
    uids = get_folder_uids(email_provider, "INBOX")

    # Should return UIDs from mock email provider
    assert isinstance(uids, set)
    assert len(uids) == 2
    assert "101" in uids
    assert "102" in uids


def test_get_folder_uids_empty_folder(email_provider):
    """Test getting UIDs from an empty folder."""
    # "Empty" is not in the provider's folders, so a UID SEARCH returns nothing.
    uids = get_folder_uids(email_provider, "Empty")

    assert uids == set()


def test_get_folder_uids_error(email_provider):
    """A failed SELECT raises rather than returning an empty set, so callers
    don't confuse an unreadable folder with an empty one."""
    email_provider.select = MagicMock(return_value=("NO", [b"Error"]))

    with pytest.raises(FolderUidsError):
        get_folder_uids(email_provider, "NonExistent")


def test_get_folder_uids_search_error_raises(email_provider):
    """A failed SEARCH also raises FolderUidsError."""
    email_provider.uid = MagicMock(return_value=("NO", [b"Error"]))

    with pytest.raises(FolderUidsError):
        get_folder_uids(email_provider, "INBOX")


def test_delete_removed_emails_skips_on_read_error(
    db_session, gmail_account, email_provider
):
    """A folder read error must not delete any local mail."""
    db_session.add(
        MailMessage(
            sha256=b"hash_err" + bytes(24),
            tags=["test"],
            size=100,
            mime_type="message/rfc822",
            embed_status="RAW",
            message_id="<err@example.com>",
            subject="err",
            sender="alice@example.com",
            recipients=["bob@example.com"],
            content="err",
            folder="INBOX",
            modality="mail",
            email_account_id=gmail_account.id,
            imap_uid="999",
        )
    )
    db_session.commit()

    email_provider.select = MagicMock(return_value=("NO", [b"Error"]))
    deleted = delete_removed_emails(
        email_provider, db_session, gmail_account.id, "INBOX"
    )

    assert deleted == 0
    remaining = (
        db_session.query(MailMessage)
        .filter(MailMessage.email_account_id == gmail_account.id)
        .count()
    )
    assert remaining == 1


def add_stored_mail(db_session, account_id: int, uid: str, message_id: str) -> None:
    db_session.add(
        MailMessage(
            sha256=f"hash_{uid}".encode().ljust(32, b"\0"),
            tags=["test"],
            size=100,
            mime_type="message/rfc822",
            embed_status="RAW",
            message_id=message_id,
            subject=f"Test {uid}",
            sender="alice@example.com",
            recipients=["bob@example.com"],
            content=f"Test email {uid}",
            folder="INBOX",
            modality="mail",
            email_account_id=account_id,
            imap_uid=uid,
        )
    )


MOVED = "<moved@example.com>"


@pytest.mark.parametrize(
    "elsewhere,folder_flags,expected",
    [
        # Moved (e.g. archived) to a folder that isn't synced: kept, and tracked there
        ({"Archive": [{"uid": 7, "message_id": MOVED}]}, {}, ("Archive", "7")),
        ({"[Gmail]/All Mail": [{"uid": 9, "message_id": MOVED}]}, {}, ("[Gmail]/All Mail", "9")),
        # Moved to the bin or junk: gone
        ({"Trash": [{"uid": 7, "message_id": MOVED}]}, {}, None),
        ({"INBOX.Junk": [{"uid": 7, "message_id": MOVED}]}, {}, None),
        ({"Bin": [{"uid": 7, "message_id": MOVED}]}, {"Bin": "\\Trash"}, None),
        # Moved out and back (or a server re-assigned its UID): still here
        ({"INBOX": [{"uid": 102}, {"uid": 150, "message_id": MOVED}]}, {}, ("INBOX", "150")),
        # A copy is kept elsewhere too: it stays in the folder it was synced from
        (
            {
                "INBOX": [{"uid": 102}, {"uid": 150, "message_id": MOVED}],
                "Archive": [{"uid": 7, "message_id": MOVED}],
            },
            {},
            ("INBOX", "150"),
        ),
        # Expunged: gone
        ({"Archive": []}, {}, None),
    ],
)
@pytest.mark.parametrize("uid_after_literal", [False, True])
def test_delete_removed_emails_keeps_mail_moved_to_another_folder(
    db_session, gmail_account, qdrant, elsewhere, folder_flags, expected, uid_after_literal
):
    provider = cast(
        imaplib.IMAP4,
        MockEmailProvider(
            {"INBOX": [{"uid": 102}], **elsewhere},
            folder_flags=folder_flags,
            uid_after_literal=uid_after_literal,
        ),
    )
    add_stored_mail(db_session, gmail_account.id, "101", MOVED)
    add_stored_mail(db_session, gmail_account.id, "102", "<test-102@example.com>")
    db_session.commit()

    delete_removed_emails(provider, db_session, gmail_account.id, "INBOX")

    locations = {
        m.message_id: (m.folder, m.imap_uid)
        for m in db_session.query(MailMessage).filter(
            MailMessage.email_account_id == gmail_account.id
        )
    }
    assert locations.get(MOVED) == expected
    assert locations["<test-102@example.com>"] == ("INBOX", "102")


@pytest.mark.parametrize(
    "stored_id,expected",
    [
        # Can't be searched for, so where it went can't be told: kept as it was
        ("<caf\u00e9@x>", ("INBOX", "101")),
        ("generated-" + "ab" * 32, ("INBOX", "101")),
        ("<" + "a" * 300 + "@x>", ("INBOX", "101")),
        # A folded header stored before ids were unfolded: found by its unfolded form
        ("<fold\r\n ed@x>", ("Archive", "8")),
    ],
)
def test_delete_removed_emails_handles_ids_that_cannot_be_sent_raw(
    db_session, gmail_account, qdrant, stored_id, expected
):
    provider = MockEmailProvider(
        {
            "INBOX": [{"uid": 102}],
            "Archive": [{"uid": 7, "message_id": MOVED}, {"uid": 8, "message_id": "<fold ed@x>"}],
            "Trash": [{"uid": 3, "message_id": "<binned@x>"}],
        }
    )
    add_stored_mail(db_session, gmail_account.id, "101", stored_id)
    add_stored_mail(db_session, gmail_account.id, "103", MOVED)
    add_stored_mail(db_session, gmail_account.id, "104", "<binned@x>")
    db_session.commit()

    delete_removed_emails(cast(imaplib.IMAP4, provider), db_session, gmail_account.id, "INBOX")

    locations = {
        m.message_id: (m.folder, m.imap_uid)
        for m in db_session.query(MailMessage).filter(
            MailMessage.email_account_id == gmail_account.id
        )
    }
    # One unusable id doesn't stop the rest of the folder's pass
    assert locations == {stored_id: expected, MOVED: ("Archive", "7")}


def test_delete_removed_emails_remaps_a_folder_whose_uidvalidity_changed(
    db_session, gmail_account, qdrant
):
    # After a mailbox rebuild UIDs restart, so an old UID can name another message
    gmail_account.imap_uidvalidity = {"INBOX": "1"}
    add_stored_mail(db_session, gmail_account.id, "101", "<a@x>")
    add_stored_mail(db_session, gmail_account.id, "102", "<b@x>")
    db_session.commit()
    provider = MockEmailProvider(
        {"INBOX": [{"uid": 1, "message_id": "<a@x>"}, {"uid": 101, "message_id": "<b@x>"}]},
        uidvalidity={"INBOX": 2},
    )

    deleted = delete_removed_emails(
        cast(imaplib.IMAP4, provider), db_session, gmail_account.id, "INBOX"
    )

    locations = {
        m.message_id: m.imap_uid
        for m in db_session.query(MailMessage).filter(
            MailMessage.email_account_id == gmail_account.id
        )
    }
    assert (deleted, locations) == (0, {"<a@x>": "1", "<b@x>": "101"})
    db_session.refresh(gmail_account)
    assert gmail_account.imap_uidvalidity == {"INBOX": "2"}


def test_delete_removed_emails_searches_each_folder_in_batches(
    db_session, gmail_account, qdrant
):
    provider = MockEmailProvider({"INBOX": [{"uid": 1}], "Archive": [], "Sent": []})
    for uid in range(100, 220):
        add_stored_mail(db_session, gmail_account.id, str(uid), f"<gone-{uid}@x>")
    db_session.commit()

    deleted = delete_removed_emails(
        cast(imaplib.IMAP4, provider), db_session, gmail_account.id, "INBOX"
    )

    # 120 ids in batches of 50, in each of the 3 folders
    assert (deleted, provider.header_searches) == (120, 9)


def test_delete_removed_emails_keeps_search_lines_within_server_limits(
    db_session, gmail_account, qdrant
):
    provider = MockEmailProvider(
        {"INBOX": [{"uid": 1}], "Archive": [{"uid": 7, "message_id": MOVED}]}
    )
    long_ids = [f"<{uid}{'a' * 230}@x>" for uid in range(100, 150)]
    for uid, message_id in zip(range(100, 150), long_ids):
        add_stored_mail(db_session, gmail_account.id, str(uid), message_id)
    add_stored_mail(db_session, gmail_account.id, "150", MOVED)
    db_session.commit()

    deleted = delete_removed_emails(
        cast(imaplib.IMAP4, provider), db_session, gmail_account.id, "INBOX"
    )

    locations = {
        m.message_id: (m.folder, m.imap_uid)
        for m in db_session.query(MailMessage).filter(
            MailMessage.email_account_id == gmail_account.id
        )
    }
    assert (deleted, locations) == (50, {MOVED: ("Archive", "7")})


def test_delete_removed_emails_deletes_nothing_once_the_lock_is_lost(
    db_session, gmail_account, qdrant
):
    provider = MockEmailProvider({"INBOX": [{"uid": 1}], "Archive": []})
    add_stored_mail(db_session, gmail_account.id, "101", "<gone@x>")
    db_session.commit()

    deleted = delete_removed_emails(
        cast(imaplib.IMAP4, provider), db_session, gmail_account.id, "INBOX", lambda: False
    )

    assert deleted == 0
    assert db_session.query(MailMessage).filter_by(message_id="<gone@x>").count() == 1


@pytest.mark.transactional_db
def test_delete_removed_emails_holds_no_transaction_while_searching_other_folders(
    db_session, gmail_account, qdrant
):
    # Postgres kills a session left idle in a transaction for over a minute,
    # and searching every folder of a large mailbox takes longer.
    provider = MockEmailProvider({"INBOX": [{"uid": 102}], "Archive": []})
    list_folders = provider.list
    open_while_searching = []

    def recording_list(*args):
        open_while_searching.append(db_session.in_transaction())
        return list_folders(*args)

    provider.list = MagicMock(side_effect=recording_list)
    add_stored_mail(db_session, gmail_account.id, "101", MOVED)
    db_session.commit()

    delete_removed_emails(cast(imaplib.IMAP4, provider), db_session, gmail_account.id, "INBOX")

    assert set(open_while_searching) == {False}


def test_delete_removed_emails_tolerates_mail_deleted_while_searching(
    db_session, gmail_account, qdrant
):
    provider = MockEmailProvider(
        {"INBOX": [{"uid": 102}], "Archive": [{"uid": 7, "message_id": MOVED}]}
    )
    list_folders = provider.list

    def deleted_meanwhile(*args):
        with make_session() as other:
            other.query(MailMessage).filter_by(message_id=MOVED).delete()
            other.commit()
        return list_folders(*args)

    provider.list = MagicMock(side_effect=deleted_meanwhile)
    add_stored_mail(db_session, gmail_account.id, "101", MOVED)
    db_session.commit()

    delete_removed_emails(cast(imaplib.IMAP4, provider), db_session, gmail_account.id, "INBOX")

    assert db_session.query(MailMessage).filter_by(message_id=MOVED).count() == 0


def test_delete_removed_emails_keeps_mail_when_other_folders_unreadable(
    db_session, gmail_account
):
    provider = cast(imaplib.IMAP4, MockEmailProvider({"INBOX": [], "Archive": []}))
    provider.list = MagicMock(return_value=("NO", [b"error"]))
    add_stored_mail(db_session, gmail_account.id, "101", MOVED)
    db_session.commit()

    deleted = delete_removed_emails(provider, db_session, gmail_account.id, "INBOX")

    assert deleted == 0
    stored = db_session.query(MailMessage).filter_by(message_id=MOVED).one()
    assert (stored.folder, stored.imap_uid) == ("INBOX", "101")


@pytest.mark.parametrize(
    "line,name,flags,selectable",
    [
        (b'(\\HasNoChildren) "/" INBOX', "INBOX", ["\\HasNoChildren"], True),
        (
            b'(\\HasNoChildren \\Archive) "/" "Archive"',
            "Archive",
            ["\\HasNoChildren", "\\Archive"],
            True,
        ),
        (b'(\\HasNoChildren) "/" "AI orgs"', "AI orgs", ["\\HasNoChildren"], True),
        (
            b'(\\HasNoChildren) "/" logs/Archives/2022',
            "logs/Archives/2022",
            ["\\HasNoChildren"],
            True,
        ),
        (
            b'(\\Noselect \\HasChildren) "/" virtual',
            "virtual",
            ["\\Noselect", "\\HasChildren"],
            False,
        ),
        (
            b'(\\NonExistent \\HasChildren) "/" placeholder',
            "placeholder",
            ["\\NonExistent", "\\HasChildren"],
            False,
        ),
        (
            b'(\\NOSELECT) "/" shouty',
            "shouty",
            ["\\NOSELECT"],
            False,
        ),
        (
            b'(\\HasNoChildren) "/" "weird \\"quoted\\" name"',
            'weird "quoted" name',
            ["\\HasNoChildren"],
            True,
        ),
        (b"(\\HasNoChildren) NIL INBOX", "INBOX", ["\\HasNoChildren"], True),
    ],
)
def test_parse_folder_line(line, name, flags, selectable):
    folder = cast(ImapFolder, parse_folder_line(line))
    assert (folder.name, folder.flags, folder.selectable) == (name, flags, selectable)


@pytest.mark.parametrize(
    "line,mailbox",
    [
        (b'(\\HasNoChildren) "/" INBOX', "INBOX"),
        (b'(\\HasNoChildren) "/" "AI orgs"', '"AI orgs"'),
        (b'(\\HasNoChildren) "/" "&AOQ-rger"', '"&AOQ-rger"'),
    ],
)
def test_parse_folder_line_keeps_the_name_as_sent(line, mailbox):
    """SELECT needs the name as the server printed it, not the decoded one."""
    assert cast(ImapFolder, parse_folder_line(line)).mailbox == mailbox


@pytest.mark.parametrize("line", [b"", b"* OK noise", b"garbage"])
def test_parse_folder_line_ignores_non_list_lines(line):
    assert parse_folder_line(line) is None


@pytest.mark.parametrize(
    "encoded,decoded",
    [
        ("INBOX", "INBOX"),
        ("Archive", "Archive"),
        ("&-", "&"),  # literal ampersand
        ("Sent &- Received", "Sent & Received"),
        ("&AOQ-", "ä"),  # single non-ASCII char
        ("Drafts &APY- test", "Drafts ö test"),
    ],
)
def test_decode_imap_utf7(encoded, decoded):
    assert decode_imap_utf7(encoded) == decoded


@pytest.mark.parametrize(
    "decoded,encoded",
    [
        ("INBOX", "INBOX"),
        ("Sent & Received", "Sent &- Received"),
        ("Ärger", "&AMQ-rger"),
        ("Drafts ö test", "Drafts &APY- test"),
        ("日本語", "&ZeVnLIqe-"),
        ("~peter/mail/台北/日本語", "~peter/mail/&U,BTFw-/&ZeVnLIqe-"),
    ],
)
def test_encode_imap_utf7(decoded, encoded):
    assert encode_imap_utf7(decoded) == encoded
    assert decode_imap_utf7(encoded) == decoded


@pytest.mark.parametrize(
    "name,wire",
    [
        ("INBOX", '"INBOX"'),
        ("AI orgs", '"AI orgs"'),
        ("Ärger", '"&AMQ-rger"'),
        ('say "hi"', '"say \\"hi\\""'),
    ],
)
def test_imap_mailbox(name, wire):
    assert imap_mailbox(name) == wire


SPECIAL_FOLDERS = ["AI orgs", "Ärger", "Projects (old)"]


@pytest.mark.parametrize("folder", SPECIAL_FOLDERS)
def test_fetch_email_since_selects_folder_with_special_name(folder):
    provider = cast(imaplib.IMAP4, MockEmailProvider({folder: [{"uid": 5}]}))

    emails, _ = fetch_email_since(provider, folder, datetime(1970, 1, 1))

    assert [uid for uid, _, _ in emails] == ["5"]


@pytest.mark.parametrize("folder", SPECIAL_FOLDERS)
def test_get_folder_uids_selects_folder_with_special_name(folder):
    provider = cast(imaplib.IMAP4, MockEmailProvider({folder: [{"uid": 5}]}))

    assert get_folder_uids(provider, folder) == {"5"}


def test_decode_imap_utf7_malformed_falls_back_to_raw():
    # Unterminated shift sequence — keep the raw value rather than dropping it.
    assert decode_imap_utf7("Broken &AOQ") == "Broken &AOQ"


def test_list_imap_folders_parses_folder_names(email_provider):
    folders = list_imap_folders(email_provider)

    names = {f.name for f in folders}
    assert names == {"INBOX", "Archive"}
    assert all(f.selectable for f in folders)


def test_list_imap_folders_raises_when_list_fails(email_provider):
    email_provider.list = MagicMock(return_value=("NO", [b"error"]))
    with pytest.raises(RuntimeError):
        list_imap_folders(email_provider)


def test_list_imap_folders_marks_noselect(email_provider):
    email_provider.list = MagicMock(
        return_value=(
            "OK",
            [
                b'(\\HasNoChildren) "/" INBOX',
                b'(\\Noselect \\HasChildren) "/" virtual',
            ],
        )
    )
    folders = {f.name: f for f in list_imap_folders(email_provider)}
    assert folders["INBOX"].selectable is True
    assert folders["virtual"].selectable is False


def test_should_delete_email():
    """Test the should_delete_email function."""
    mail_message = MailMessage(
        id=1,
        message_id="<test@example.com>",
        sender="sender@example.com",
        folder="INBOX",
    )

    # Currently always returns True
    assert should_delete_email(mail_message) is True


def test_create_mail_message_with_account(db_session, test_user):
    """Test creating a mail message with account_id and imap_uid."""
    # Create a real email account for the foreign key
    email_account = EmailAccount(
        name="Test Account",
        email_address="test@example.com",
        account_type="imap",
        folders=["INBOX"],
        tags=["test"],
        active=True,
        user_id=test_user.id,
    )
    db_session.add(email_account)
    db_session.flush()

    raw_email = (
        "From: sender@example.com\n"
        "To: recipient@example.com\n"
        "Subject: Test Subject\n"
        "Date: Sun, 1 Jan 2023 12:00:00 +0000\n"
        "Message-ID: test-with-account\n"
        "MIME-Version: 1.0\n"
        "Content-Type: text/plain\n"
        "\n"
        "Test body content\n"
    )
    folder = "INBOX"
    parsed_email = parse_email_message(raw_email)

    # Create with account_id and imap_uid
    mail_message = create_mail_message(
        db_session=db_session,
        folder=folder,
        tags=["test"],
        parsed_email=parsed_email,
        email_account_id=email_account.id,
        imap_uid="456",
    )
    db_session.commit()

    # Verify the new fields
    assert mail_message.email_account_id == email_account.id
    assert mail_message.imap_uid == "456"


@pytest.mark.parametrize(
    "attachment, on_disk",
    [
        ("Content-Type: text/plain\n\nTotal: 10", False),
        # Each account's copy has a file of its own
        ("Content-Type: application/pdf\nContent-Transfer-Encoding: base64\n\nJVBERi0xLjQK", True),
    ],
)
def test_mail_reaching_two_accounts_keeps_its_attachments_in_both(
    db_session, test_user, attachment, on_disk
):
    accounts = [
        EmailAccount(
            name=name, email_address=f"{name}@example.com", account_type="imap",
            folders=["INBOX"], tags=[], active=True, user_id=test_user.id,
        )
        for name in ("a", "b")
    ]
    db_session.add_all(accounts)
    db_session.flush()
    raw_email = (
        "From: sender@example.com\nTo: a@example.com, b@example.com\nSubject: Invoice\n"
        "Message-ID: <invoice@example.com>\nMIME-Version: 1.0\n"
        'Content-Type: multipart/mixed; boundary="b"\n\n'
        "--b\nContent-Type: text/plain\n\nSee attached\n"
        '--b\nContent-Disposition: attachment; filename="invoice"\n'
        f"{attachment}\n--b--"
    )

    mails = [
        create_mail_message(
            db_session, [], "INBOX", parse_email_message(raw_email), email_account_id=account.id
        )
        for account in accounts
    ]
    db_session.commit()

    stored = [
        db_session.query(EmailAttachment).filter_by(mail_message_id=mail.id).one().filename
        for mail in mails
    ]
    assert [f is not None for f in stored] == [on_disk, on_disk]
    assert len(set(stored)) == len(stored) - (not on_disk)


# -----------------------------------------------------------------------------
# Gmail sync tests
# -----------------------------------------------------------------------------


@pytest.fixture
def gmail_account(db_session, test_user):
    """Create a test Gmail account with linked GoogleAccount."""
    google_account = GoogleAccount(
        name="Test Google Account",
        email="test@gmail.com",
        access_token="test_access_token",
        refresh_token="test_refresh_token",
        scopes=["https://www.googleapis.com/auth/gmail.readonly"],
        active=True,
        user_id=test_user.id,
    )
    db_session.add(google_account)
    db_session.flush()

    email_account = EmailAccount(
        name="Test Gmail Account",
        email_address="test@gmail.com",
        account_type="gmail",
        google_account_id=google_account.id,
        folders=["INBOX"],
        tags=["test", "gmail"],
        active=True,
        user_id=test_user.id,
    )
    db_session.add(email_account)
    db_session.commit()
    return email_account


@pytest.fixture
def mock_gmail_service():
    """Create a mock Gmail API service."""
    service = MagicMock()
    return service


def test_get_gmail_label_ids_standard_labels(mock_gmail_service):
    """Test mapping standard Gmail labels."""
    labels = get_gmail_label_ids(mock_gmail_service, ["INBOX", "SENT", "TRASH"])

    assert "INBOX" in labels
    assert "SENT" in labels
    assert "TRASH" in labels


def test_get_gmail_label_ids_sent_folder(mock_gmail_service):
    """Test that 'Sent' folder maps to 'SENT' label."""
    labels = get_gmail_label_ids(mock_gmail_service, ["Sent"])

    assert "SENT" in labels


def test_get_gmail_label_ids_custom_label(mock_gmail_service):
    """Test mapping custom labels via API lookup."""
    # Mock the labels list response
    mock_gmail_service.users().labels().list().execute.return_value = {
        "labels": [
            {"id": "Label_123", "name": "Work"},
            {"id": "Label_456", "name": "Personal"},
        ]
    }

    labels = get_gmail_label_ids(mock_gmail_service, ["Work"])

    assert "Label_123" in labels


def test_get_gmail_label_ids_unknown_label(mock_gmail_service):
    """Unknown labels must not expand the sync to the entire mailbox."""
    mock_gmail_service.users().labels().list().execute.return_value = {
        "labels": [{"id": "Label_123", "name": "Other"}]
    }

    with pytest.raises(ValueError, match="no longer exists"):
        get_gmail_label_ids(mock_gmail_service, ["NonExistent"])


@pytest.mark.parametrize(
    "raw, raw_email",
    [
        (b"From: test@example.com\nSubject: Test\n\nBody", "From: test@example.com\nSubject: Test\n\nBody"),
        ("From: test@example.com\nSubject: Test\n\nCafé 日本".encode(), "From: test@example.com\nSubject: Test\n\nCafé 日本"),
        (
            "From: t@example.com\nContent-Type: text/plain; charset=windows-1252\n"
            "Content-Transfer-Encoding: 8bit\n\nCafé €5".encode("cp1252"),
            "From: t@example.com\nContent-Type: text/plain; charset=windows-1252\n"
            "Content-Transfer-Encoding: 8bit\n\nCafé €5",
        ),
        # A Latin-1 part beside a UTF-8 list footer: each keeps its own text.
        (
            b'From: t@example.com\nContent-Type: multipart/mixed; boundary="b"\n\n'
            b"--b\nContent-Type: text/plain; charset=iso-8859-1\nContent-Transfer-Encoding: 8bit\n\n"
            + "Café déjà vu".encode("latin-1")
            + b"\n--b\nContent-Type: text/plain; charset=utf-8\nContent-Transfer-Encoding: 8bit\n\n"
            + "list — footer".encode()
            + b"\n--b--\n",
            'From: t@example.com\nContent-Type: multipart/mixed; boundary="b"\n\n'
            "--b\nContent-Type: text/plain; charset=iso-8859-1\nContent-Transfer-Encoding: 8bit\n\n"
            "Café déjà vu"
            "\n--b\nContent-Type: text/plain; charset=utf-8\nContent-Transfer-Encoding: 8bit\n\n"
            "list — footer"
            "\n--b--\n",
        ),
    ],
)
def test_fetch_gmail_message(mock_gmail_service, raw, raw_email):
    """Test fetching a raw Gmail message."""
    import base64

    encoded = base64.urlsafe_b64encode(raw).decode()

    mock_gmail_service.users().messages().get().execute.return_value = {
        "raw": encoded,
        "internalDate": "1704067200000",
    }

    result = fetch_gmail_message(mock_gmail_service, "msg123")

    assert result == (raw_email, datetime(2024, 1, 1, tzinfo=timezone.utc))


def test_fetch_gmail_message_error(mock_gmail_service):
    """Test error handling when fetching Gmail message."""
    mock_gmail_service.users().messages().get().execute.side_effect = Exception(
        "API Error"
    )

    result = fetch_gmail_message(mock_gmail_service, "msg123")

    assert result is None


def test_find_and_delete_removed_emails(db_session, gmail_account, qdrant, mock_uuid4):
    """Test finding and deleting emails that are no longer on the server."""
    # Create some emails in the database
    for i in range(3):
        mail_message = MailMessage(
            sha256=f"hash_{i}".encode() + bytes(24),
            tags=["test"],
            size=100,
            mime_type="message/rfc822",
            embed_status="RAW",
            message_id=f"<test-{i}@gmail.com>",
            subject=f"Test {i}",
            sender="sender@gmail.com",
            recipients=["recipient@example.com"],
            content=f"Test email {i}",
            folder="INBOX",
            modality="mail",
            email_account_id=gmail_account.id,
            imap_uid=f"gmail_id_{i}",
        )
        db_session.add(mail_message)
    db_session.commit()

    # Simulate that only gmail_id_0 and gmail_id_1 are still on server
    # gmail_id_2 should be deleted
    server_message_ids = {"gmail_id_0", "gmail_id_1"}

    emails_to_delete = find_removed_emails(
        db_session, gmail_account.id, server_message_ids
    )
    deleted = delete_emails(emails_to_delete, db_session)
    db_session.flush()  # Persist deletes before querying

    assert deleted == 1

    # Verify only 2 messages remain
    remaining = (
        db_session.query(MailMessage)
        .filter(MailMessage.email_account_id == gmail_account.id)
        .all()
    )
    assert len(remaining) == 2
    assert all(m.imap_uid in server_message_ids for m in remaining)


def test_delete_removed_emails_keeps_messages_with_high_uids(
    db_session, gmail_account, qdrant, mock_uuid4, email_provider
):
    """Regression: deletion must compare real UIDs, not sequence numbers.

    The email_provider's INBOX holds two messages with UIDs 101 and 102 but
    only two messages, so their sequence numbers are 1 and 2. A reconciliation
    that searched by sequence number would see ``{1, 2}``, judge the stored
    rows (imap_uid 101/102) as "no longer on server", and delete live mail.
    """
    for uid in ("101", "102"):
        db_session.add(
            MailMessage(
                sha256=f"hash_{uid}".encode() + bytes(24),
                tags=["test"],
                size=100,
                mime_type="message/rfc822",
                embed_status="RAW",
                message_id=f"<test-{uid}@example.com>",
                subject=f"Test {uid}",
                sender="alice@example.com",
                recipients=["bob@example.com"],
                content=f"Test email {uid}",
                folder="INBOX",
                modality="mail",
                email_account_id=gmail_account.id,
                imap_uid=uid,
            )
        )
    db_session.commit()

    deleted = delete_removed_emails(
        email_provider, db_session, gmail_account.id, "INBOX"
    )

    assert deleted == 0
    remaining = (
        db_session.query(MailMessage)
        .filter(MailMessage.email_account_id == gmail_account.id)
        .count()
    )
    assert remaining == 2


def test_find_removed_emails_empty_server(db_session, gmail_account):
    """Test that no emails are found when server_message_ids is empty."""
    mail_message = MailMessage(
        sha256=b"test_hash" + bytes(24),
        tags=["test"],
        size=100,
        mime_type="message/rfc822",
        embed_status="RAW",
        message_id="<test@gmail.com>",
        subject="Test",
        sender="sender@gmail.com",
        recipients=["recipient@example.com"],
        content="Test email",
        folder="INBOX",
        modality="mail",
        email_account_id=gmail_account.id,
        imap_uid="gmail_id_1",
    )
    db_session.add(mail_message)
    db_session.commit()

    # Empty set - should not find any emails to delete
    emails_to_delete = find_removed_emails(db_session, gmail_account.id, set())

    assert emails_to_delete == []
    assert (
        db_session.query(MailMessage)
        .filter(MailMessage.email_account_id == gmail_account.id)
        .count()
        == 1
    )


def test_fetch_gmail_messages_by_ids(mock_gmail_service):
    """Test fetching messages by IDs from Gmail API."""
    import base64

    raw_email = "From: test@example.com\nSubject: Test\n\nBody"
    encoded = base64.urlsafe_b64encode(raw_email.encode()).decode()

    # Mock message get for raw content
    mock_gmail_service.users().messages().get().execute.return_value = {"raw": encoded}

    messages = list(fetch_gmail_messages_by_ids(mock_gmail_service, {"msg1", "msg2"}))

    assert len(messages) == 2
    assert all((content, received_at) == (raw_email, None) for _, content, received_at in messages)


def test_get_gmail_service_requires_google_account(db_session, test_user):
    email_account = EmailAccount(
        name="Bad Gmail Account",
        email_address="bad@gmail.com",
        account_type="gmail",
        google_account_id=None,
        folders=["INBOX"],
        tags=["test"],
        active=True,
        user_id=test_user.id,
    )
    db_session.add(email_account)
    db_session.commit()

    with pytest.raises(ValueError, match="Gmail account requires linked GoogleAccount"):
        get_gmail_service(email_account, db_session)


GMAIL_MAILBOX = {
    "inbox": ["INBOX", "UNREAD"],
    "archived": ["CATEGORY_UPDATES"],
    "sent": ["SENT"],
    "both": ["INBOX", "SENT"],
    "trashed": ["TRASH"],
    "spam": ["SPAM", "INBOX"],
}


@pytest.mark.parametrize(
    "label_ids,expected",
    [
        (None, {"inbox", "archived", "sent", "both"}),
        (["INBOX"], {"inbox", "both"}),
        (["INBOX", "SENT"], {"inbox", "sent", "both"}),
        (["SPAM"], {"spam"}),
    ],
)
def test_list_gmail_message_ids(label_ids, expected):
    service = FakeGmailService(dict(GMAIL_MAILBOX))
    assert list_gmail_message_ids(service, label_ids) == expected


def test_gmail_listing_failure_is_not_an_empty_mailbox():
    service = MagicMock()
    service.users().messages().list().execute.side_effect = RuntimeError("API unavailable")
    with pytest.raises(RuntimeError, match="API unavailable"):
        list_gmail_message_ids(service)


@pytest.mark.parametrize(
    "mailbox,errors,expected_gone",
    [
        ({"m": ["INBOX"]}, {}, set()),
        ({"m": []}, {}, set()),
        ({"m": ["CATEGORY_PROMOTIONS"]}, {}, set()),
        ({"m": ["TRASH"]}, {}, {"m"}),
        ({"m": ["SPAM"]}, {}, {"m"}),
        ({}, {}, {"m"}),
        # Rate limits and server errors can't prove the message is gone
        ({"m": ["INBOX"]}, {"m": 429}, set()),
        ({}, {"m": 500}, set()),
    ],
)
def test_gmail_gone_message_ids(mailbox, errors, expected_gone):
    service = FakeGmailService(mailbox, errors=errors)
    assert gmail_gone_message_ids(service, {"m"}) == expected_gone


def test_gmail_gone_message_ids_batches_requests():
    service = FakeGmailService({})
    ids = {f"m{i}" for i in range(120)}

    assert gmail_gone_message_ids(service, ids) == ids
    assert service.batch_sizes == [50, 50, 20]


def test_gmail_gone_message_ids_makes_no_request_for_nothing():
    service = FakeGmailService({})
    assert gmail_gone_message_ids(service, set()) == set()
    assert service.batch_sizes == []


@patch("memory.workers.email.CappedIMAP4")
@patch("memory.workers.email.CappedIMAP4SSL")
def test_imap_connection_uses_ssl_by_default(ssl_connect, plain_connect):
    account = EmailAccount(
        name="t",
        email_address="t@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        imap_port=993,
        username="u",
        password="p",
        use_ssl=True,
    )
    with imap_connection(account):
        pass
    kwargs = ssl_connect.call_args.kwargs
    assert kwargs["host"] == "imap.example.com"
    assert kwargs["port"] == 993
    assert kwargs["timeout"] == settings.REMOTE_SERVER_TIMEOUT_SEC
    assert kwargs["ssl_context"].verify_mode == ssl.CERT_REQUIRED
    assert kwargs["ssl_context"].check_hostname is True
    plain_connect.assert_not_called()


@patch("memory.workers.email.CappedIMAP4")
@patch("memory.workers.email.CappedIMAP4SSL")
def test_imap_connection_starttls_when_ssl_disabled(ssl_connect, plain_connect):
    account = EmailAccount(
        name="t",
        email_address="t2@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        imap_port=143,
        username="u",
        password="p",
        use_ssl=False,
    )
    with imap_connection(account):
        pass
    plain_connect.assert_called_once_with(
        host="imap.example.com", port=143, timeout=settings.REMOTE_SERVER_TIMEOUT_SEC
    )
    ssl_connect.assert_not_called()
    conn = plain_connect.return_value
    assert [call[0] for call in conn.method_calls] == ["starttls", "login", "logout"]
    context = conn.starttls.call_args.kwargs["ssl_context"]
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname


@patch("memory.workers.email.CappedIMAP4")
def test_imap_starttls_failure_never_sends_password(connect):
    account = EmailAccount(imap_server="imap.example.com", imap_port=143,
                           username="u", password="p", use_ssl=False)
    connect.return_value.starttls.side_effect = ssl.SSLCertVerificationError("untrusted")
    with pytest.raises(ssl.SSLCertVerificationError):
        with imap_connection(account):
            pytest.fail("connection must not be yielded")
    connect.return_value.login.assert_not_called()
    context = connect.return_value.starttls.call_args.kwargs["ssl_context"]
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    connect.return_value.logout.assert_called_once()


@pytest.mark.parametrize(
    "folder, code, flags, gone",
    [
        # Still listed, no code: a passing refusal (throttling, a lock)
        ("INBOX", None, {}, False),
        ("Gone", None, {}, True),
        ("Parent", None, {"Parent": "\\Noselect"}, True),
        ("INBOX", "NONEXISTENT", {}, True),
        ("Gone", "UNAVAILABLE", {}, False),
        ("Gone", "INUSE", {}, False),
    ],
)
def test_search_folder_tells_a_missing_folder_from_a_passing_refusal(
    folder, code, flags, gone
):
    provider = cast(
        imaplib.IMAP4,
        MockEmailProvider(
            {"INBOX": [], "Parent": []},
            unselectable={folder},
            select_code=code,
            folder_flags=flags,
        ),
    )

    with pytest.raises(FolderUidsError) as raised:
        search_folder(provider, folder, "ALL")

    assert isinstance(raised.value, FolderUnavailableError) is gone


def test_stored_mail_body_is_read_without_reparsing(db_session, monkeypatch):
    raw_email = (
        "From: sender@example.com\nTo: recipient@example.com\nSubject: S\n"
        "Message-ID: <stored-body@example.com>\nMIME-Version: 1.0\n"
        "Content-Type: text/html\n\n<p>Hello <b>there</b></p>"
    )
    mail_message = create_mail_message(
        db_session=db_session, folder="INBOX", tags=[], parsed_email=parse_email_message(raw_email)
    )
    db_session.commit()
    db_session.expire_all()

    def no_parse(*args, **kwargs):
        raise AssertionError("the stored body was re-extracted")

    monkeypatch.setattr("memory.parsers.email.parse_email_message", no_parse)
    stored = db_session.get(MailMessage, mail_message.id)

    assert stored.parsed_body == "Hello **there**"
    assert (stored.body, stored.preview_text) == ("Hello **there**", "Hello **there**")
    assert [chunk.data for chunk in stored._chunk_contents()] == [
        ["Subject: S\nFrom: sender@example.com\nTo: recipient@example.com\nDate: \nBody:\nHello **there**"]
    ]
