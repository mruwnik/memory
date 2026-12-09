import email
import re
from datetime import datetime, timezone
from typing import Any, List

from memory.workers.email import decode_imap_utf7, encode_imap_utf7

# Characters an unquoted IMAP atom may not hold (RFC 3501 §9 atom-specials)
ATOM_SPECIALS = re.compile(r'[(){ %*"\\\]\x00-\x1f\x7f]')


class MockEmailProvider:
    """
    Mock IMAP email provider for integration testing.
    Can be initialized with predefined emails to return.
    """

    def __init__(
        self,
        emails_by_folder: dict[str, list[dict[str, Any]]] | None = None,
        folder_flags: dict[str, str] | None = None,
        unselectable: set[str] | None = None,
        unfetchable: set[int] | None = None,
        select_code: str | None = None,
        uidvalidity: dict[str, int] | None = None,
        uid_after_literal: bool = False,
    ):
        """
        Initialize with a dictionary of emails organized by folder.

        Args:
            emails_by_folder: A dictionary mapping folder names to lists of email dictionaries.
                Each email dict should have: 'uid', 'flags', 'date', 'from', 'to', 'subject',
                'message_id', 'body', and optionally 'attachments', or 'raw': the
                message's exact bytes.
            folder_flags: Extra LIST attributes per folder, e.g. ``{"Bin": "\\Trash"}``.
            unselectable: Folders whose SELECT the server answers NO.
            unfetchable: UIDs whose FETCH the server answers NO.
            select_code: Response code of that NO (e.g. "NONEXISTENT"), if any.
            uidvalidity: UIDVALIDITY per folder that SELECT reports (default 1).
            uid_after_literal: FETCH responses put ``UID n`` after the header
                literal, as some servers do, rather than before it.
        """
        self.uid_after_literal = uid_after_literal
        self.uidvalidity = uidvalidity or {}
        # Message-ID header SEARCH commands sent
        self.header_searches = 0
        self.unselectable = unselectable or set()
        self.unfetchable = unfetchable or set()
        self.select_code = select_code
        # When the latest UID SEARCH ran
        self.searched_at: datetime | None = None
        self.folder_flags = folder_flags or {}
        self.emails_by_folder = emails_by_folder or {
            "INBOX": [],
            "Sent": [],
            "Archive": [],
        }
        self.current_folder = None
        # CappedResponses drops untagged responses before each command it sends
        self.untagged_uidvalidity: int | None = None
        self.is_connected = False
        # UIDs whose body a FETCH returned, in order
        self.fetched_bodies: List[int] = []

    def _generate_email_string(self, email_data: dict[str, Any]) -> str:
        """Generate a raw email string from the provided email data."""
        msg = email.message.EmailMessage()  # pyright: ignore[reportAttributeAccessIssue]
        msg["From"] = email_data.get("from", "sender@example.com")
        msg["To"] = email_data.get("to", "recipient@example.com")
        msg["Subject"] = email_data.get("subject", "Test Subject")
        msg["Message-ID"] = email_data.get(
            "message_id", f"<test-{email_data['uid']}@example.com>"
        )
        msg["Date"] = email_data.get(
            "date", datetime.now().strftime("%a, %d %b %Y %H:%M:%S +0000")
        )

        # Set the body content
        msg.set_content(
            email_data.get("body", f"This is test email body {email_data['uid']}")
        )

        # Add attachments if present
        for attachment in email_data.get("attachments", []):
            if (
                isinstance(attachment, dict)
                and "filename" in attachment
                and "content" in attachment
            ):
                msg.add_attachment(
                    attachment["content"],
                    maintype=attachment.get("maintype", "application"),
                    subtype=attachment.get("subtype", "octet-stream"),
                    filename=attachment["filename"],
                )

        return msg.as_string()

    def login(self, username: str, password: str) -> tuple[str, list[bytes]]:
        """Mock login method."""
        self.is_connected = True
        return ("OK", [b"Login successful"])

    def logout(self) -> tuple[str, list[bytes]]:
        """Mock logout method."""
        self.is_connected = False
        return ("OK", [b"Logout successful"])

    def select(self, folder: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        """
        Select a folder and make it the current active folder.

        Args:
            folder: Folder name to select
            readonly: Whether to open in readonly mode

        Returns:
            IMAP-style response with message count
        """
        self.untagged_uidvalidity = None
        wire = folder.decode() if isinstance(folder, bytes) else folder
        # imaplib sends str arguments ASCII-encoded, unquoted
        wire.encode("ascii")
        if len(wire) >= 2 and wire.startswith('"') and wire.endswith('"'):
            wire = re.sub(r"\\(.)", r"\1", wire[1:-1])
        elif ATOM_SPECIALS.search(wire):
            return ("BAD", [b"Invalid mailbox name"])
        folder_name = decode_imap_utf7(wire)
        if folder_name in self.unselectable:
            code = f"[{self.select_code}] " if self.select_code else ""
            return ("NO", [f"{code}Mailbox unavailable".encode()])
        self.current_folder = folder_name
        self.untagged_uidvalidity = self.uidvalidity.get(folder_name, 1)
        message_count = len(self.emails_by_folder.get(folder_name, []))
        return ("OK", [str(message_count).encode()])

    def response(self, code: str):
        """Like ``CappedResponses.response``: the untagged data for ``code`` that
        the latest command received, so UIDVALIDITY only right after a SELECT."""
        if code == "UIDVALIDITY" and self.untagged_uidvalidity is not None:
            return (code, [str(self.untagged_uidvalidity).encode()])
        return (code, [None])

    def list(self, directory: str = "", pattern: str = "*") -> tuple[str, list[bytes]]:
        """List available folders."""
        self.untagged_uidvalidity = None
        folders = []
        for folder in self.emails_by_folder.keys():
            flags = " ".join(["\\HasNoChildren", self.folder_flags.get(folder, "")]).strip()
            name = encode_imap_utf7(folder).replace("\\", "\\\\").replace('"', '\\"')
            folders.append(f'({flags}) "/" "{name}"'.encode())
        return ("OK", folders)

    def _current_emails(self) -> List[dict[str, Any]]:
        """Emails in the currently-selected folder (empty if none/unknown).

        Annotated with ``typing.List`` rather than ``list[...]`` because the IMAP
        ``list()`` method below shadows the builtin within this class body, so a
        bare ``list[...]`` annotation here would resolve to the method.
        """
        if not self.current_folder or self.current_folder not in self.emails_by_folder:
            return []
        return self.emails_by_folder[self.current_folder]

    def _fetch_response(self, email_data: dict[str, Any], seqno: int):
        """Build an IMAP FETCH response tuple for a single message.

        The leading token is the message *sequence number*; ``UID <uid>`` carries
        the real UID. This mirrors real IMAP, where the two are distinct and the
        UID must be read from the ``UID`` data item, not the leading token.
        """
        raw = email_data.get("raw") or self._generate_email_string(email_data).encode()
        uid = email_data["uid"]
        flags = email_data.get("flags", "\\Seen")
        date = email_data.get("date_internal", "01-Jan-2023 00:00:00 +0000")
        header = (
            f'{seqno} (UID {uid} FLAGS ({flags}) INTERNALDATE "{date}" RFC822 '
            f"{{{len(raw)}}}"
        ).encode()
        return ("OK", [(header, raw)])

    def _size_response(self, emails: List[dict[str, Any]], uid_set: str):
        """``UID FETCH <uid,uid,...> (UID RFC822.SIZE)``: one line per existing message."""
        wanted = {int(uid) for uid in uid_set.split(",")}
        return ("OK", [
            f"{seqno} (UID {e['uid']} RFC822.SIZE {len(self._generate_email_string(e))})".encode()
            for seqno, e in enumerate(emails, start=1)
            if e["uid"] in wanted
        ])

    def message_id(self, email_data: dict[str, Any]) -> str:
        return email_data.get("message_id", f"<test-{email_data['uid']}@example.com>")

    def _message_id_response(self, emails: List[dict[str, Any]], uid_set: str):
        """``UID FETCH <uids> (BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])``."""
        wanted = {int(uid) for uid in uid_set.split(",")}
        data: list = []
        for seqno, e in enumerate(emails, start=1):
            if e["uid"] not in wanted:
                continue
            header = f"Message-ID: {self.message_id(e)}\r\n\r\n".encode()
            literal = f"BODY[HEADER.FIELDS (MESSAGE-ID)] {{{len(header)}}}"
            before, after = (
                (f"{seqno} ({literal}", f" UID {e['uid']})")
                if self.uid_after_literal
                else (f"{seqno} (UID {e['uid']} {literal}", ")")
            )
            data += [(before.encode(), header), after.encode()]
        return ("OK", data)

    def search(self, charset, *criteria):
        """Sequence-number SEARCH: returns 1-based message positions.

        Like ``imaplib.IMAP4.search``, this returns message *sequence numbers*,
        NOT UIDs. Criteria are ignored (the mock returns the whole folder).
        """
        self.untagged_uidvalidity = None
        emails = self._current_emails()
        seqs = [str(i + 1).encode() for i in range(len(emails))]
        return ("OK", [b" ".join(seqs) if seqs else b""])

    def uid(self, command: str, *args):
        """UID command dispatch (``SEARCH`` / ``FETCH``) keyed on real UIDs.

        Mirrors ``imaplib.IMAP4.uid``: ``SEARCH`` returns the messages' real
        UIDs; ``FETCH`` selects the message whose UID matches the argument.
        """
        self.untagged_uidvalidity = None
        cmd = command.upper()
        emails = self._current_emails()
        # imaplib sends str arguments ASCII-encoded; a strict server rejects CR/LF
        for arg in (a for a in args if isinstance(a, str)):
            arg.encode("ascii")
            if "\r" in arg or "\n" in arg:
                return ("BAD", [b"Invalid command"])
        # RFC 7162 only asks servers to take 8192-octet command lines
        if len(" ".join(str(a) for a in (command, *args))) > 8192:
            return ("BAD", [b"Command line too long"])
        if cmd == "SEARCH" and "HEADER" in args:
            self.header_searches += 1
            # Each HEADER Message-ID "<id>" term, ORed: substring match, as RFC 3501
            wanted = [
                re.sub(r"\\(.)", r"\1", args[i + 2][1:-1])
                for i, arg in enumerate(args)
                if arg == "HEADER"
            ]
            emails = [e for e in emails if any(w in self.message_id(e) for w in wanted)]
        if cmd == "SEARCH":
            self.searched_at = datetime.now(timezone.utc)
            uids = [str(e["uid"]).encode() for e in emails]
            return ("OK", [b" ".join(uids) if uids else b""])
        if cmd == "FETCH" and "HEADER.FIELDS (MESSAGE-ID)" in args[1]:
            return self._message_id_response(emails, str(args[0]))
        if cmd == "FETCH" and "BODY" not in args[1]:
            return self._size_response(emails, str(args[0]))
        if cmd == "FETCH":
            target = int(args[0].decode() if isinstance(args[0], bytes) else args[0])
            if target in self.unfetchable:
                return ("NO", [b"Server busy"])
            for seqno, email_data in enumerate(emails, start=1):
                if email_data["uid"] == target:
                    self.fetched_bodies.append(target)
                    return self._fetch_response(email_data, seqno)
            return ("NO", [b"Email not found"])
        raise ValueError(f"Unsupported uid command: {command}")

    def fetch(self, message_set: bytes | str, message_parts: bytes | str):
        """Sequence-number FETCH: ``message_set`` is a 1-based position."""
        self.untagged_uidvalidity = None
        emails = self._current_emails()
        seq = int(
            message_set.decode() if isinstance(message_set, bytes) else message_set
        )
        if 1 <= seq <= len(emails):
            return self._fetch_response(emails[seq - 1], seq)
        return ("NO", [b"Email not found"])
