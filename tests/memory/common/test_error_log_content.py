"""ERROR records reach the appliance operator, so they carry ids, never content.
Records of every level sit in the docker logs, outside the DB's access control,
so none carries content, people's details or secrets either."""

import ast
import logging
import pathlib
import smtplib
from types import SimpleNamespace

import pytest

from memory.common import extract
from memory.common.email_sender import SmtpConfig, send_via_smtp
from memory.common.github import GithubClient, GithubCredentials

SECRET = "confidential-merger-plan"
SRC = pathlib.Path(__file__).parents[3] / "src" / "memory"
OPERATOR_LEVELS = {"error", "critical", "exception"}
ALL_LEVELS = OPERATOR_LEVELS | {"debug", "info", "warning", "warn", "log"}
BANNED_NAMES = {
    "secrets": {"token", "access_token", "refresh_token", "stderr"},
    "people": {"email", "emails", "to", "recipient", "recipients", "sender", "address", "display_name", "username"},
    "content": {
        "title", "subject", "filename", "file_name", "file_path", "relative_path", "query", "query_text",
        "summary", "content", "text", "recalled_content", "hyde_doc",
    },
}
# What these return says nothing about the value they're given.
OPAQUE_CALLS = {"len", "type", "bool", "log_url", "token_id"}
EXCEPTION_NAMES = {"e", "ex", "exc", "err", "error", "exception"}


def error_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


def test_docx_to_pdf_failure_keeps_document_text_out_of_error_log(
    caplog, monkeypatch, tmp_path
):
    def fail(*args, **kwargs):
        raise RuntimeError(f"! LaTeX Error. l.12 {SECRET}")

    monkeypatch.setattr(extract, "PANDOC_PATH", "pandoc")
    monkeypatch.setattr(extract, "run_pandoc", fail)

    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError):
        extract.docx_to_pdf(pathlib.Path(tmp_path / "a.docx"), tmp_path / "a.pdf")

    messages = error_messages(caplog)
    assert messages
    assert not [m for m in messages if SECRET in m]


class FailingSMTP:
    def __init__(self, error: Exception):
        self.error = error

    def __call__(self, *args, **kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def starttls(self, **kwargs):
        pass

    def login(self, *args):
        raise self.error


@pytest.mark.parametrize(
    "error",
    [
        smtplib.SMTPAuthenticationError(535, f"bad password for {SECRET}@example.com".encode()),
        smtplib.SMTPException(f"550 rejected {SECRET}@example.com"),
        RuntimeError(f"connection to {SECRET}@example.com dropped"),
    ],
)
def test_smtp_failure_keeps_mailbox_out_of_error_log(caplog, monkeypatch, error):
    monkeypatch.setattr(
        "memory.common.email_sender.mail_connect.PublicSMTP", FailingSMTP(error)
    )
    config = SmtpConfig(
        email_address=f"{SECRET}@example.com",
        username=None,
        password="pw",
        smtp_server="smtp.example.com",
        smtp_port=587,
        imap_server=None,
    )

    with caplog.at_level(logging.ERROR):
        result = send_via_smtp(config=config, to=["to@example.com"], subject="s", body="b")

    assert result.success is False
    messages = error_messages(caplog)
    assert messages
    assert not [m for m in messages if SECRET in m]


def github_client(monkeypatch, response) -> GithubClient:
    client = GithubClient(GithubCredentials(auth_type="pat", access_token="token"))
    monkeypatch.setattr(client.session, "post", lambda *a, **kw: response)
    monkeypatch.setattr(client.session, "patch", lambda *a, **kw: response)
    return client


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.create_milestone("owner", SECRET, SECRET),
        lambda c: c.update_milestone("owner", SECRET, 7, title=SECRET),
        lambda c: c.create_repository(SECRET, org="owner"),
    ],
)
def test_github_write_failure_keeps_titles_and_response_out_of_error_log(
    caplog, monkeypatch, call
):
    response = SimpleNamespace(
        ok=False, status_code=422, text=f'{{"message": "Validation Failed", "title": "{SECRET}"}}'
    )
    client = github_client(monkeypatch, response)

    with caplog.at_level(logging.ERROR):
        assert call(client) is None

    messages = error_messages(caplog)
    assert messages
    assert not [m for m in messages if SECRET in m]


def leaky_value(node: ast.expr) -> bool:
    """An exception, its text, or a URL: what an ERROR message line must not carry."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"str", "repr"}:
        return any(leaky_value(arg) for arg in node.args)
    name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""
    return name in EXCEPTION_NAMES or name.lower().endswith("url")


def message_values(call: ast.Call) -> list[ast.expr]:
    """The values formatted into a log call's message: f-string fields and %-args."""
    fields = [
        part.value
        for arg in call.args[:1]
        if isinstance(arg, ast.JoinedStr)
        for part in arg.values
        if isinstance(part, ast.FormattedValue)
    ]
    return fields + list(call.args[1:])


def operator_log_calls(tree: ast.AST, levels: set[str] = OPERATOR_LEVELS) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in levels
        and isinstance(node.func.value, ast.Name)
        and "log" in node.func.value.id.lower()
    ]


def named(node: ast.expr) -> set[str]:
    """Every name whose value could show through in ``node``'s text."""
    match node:
        case ast.Call(func=ast.Name(id=func)) if func in OPAQUE_CALLS:
            return set()
        case ast.Call(func=ast.Attribute(value=value, attr="get"), args=[ast.Constant(value=str(key)), *_]):
            return {key} | named(value)
        case ast.Call(func=func, args=args, keywords=keywords):
            inner = named(func.value) if isinstance(func, ast.Attribute) else set()
            return inner.union(*map(named, args), *(named(k.value) for k in keywords))
        case ast.Name(id=name):
            return {name}
        case ast.Attribute(attr=attr):
            # What shows is the attribute: request.url.path is a path, not the URL.
            return {attr}
        case ast.Subscript(value=value, slice=ast.Constant(value=str(key))):
            return {key} | named(value)
        case ast.Subscript(value=value):
            return named(value)
        case ast.JoinedStr(values=values):
            return set().union(*(named(v.value) for v in values if isinstance(v, ast.FormattedValue)))
        case ast.BinOp(left=left, right=right):
            return named(left) | named(right)
        case ast.Tuple(elts=elts) | ast.List(elts=elts):
            return set().union(*map(named, elts))
        case ast.IfExp(body=body, orelse=orelse):
            return named(body) | named(orelse)
    return set()


def banned(names: set[str], group: str) -> set[str]:
    urls = {n for n in names if n.lower().endswith(("url", "urls"))} if group == "secrets" else set()
    return names & BANNED_NAMES[group] | urls


def content_log_calls(path: pathlib.Path, group: str) -> list[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    return [
        f"{path.relative_to(SRC.parent)}:{call.lineno} {sorted(found)}"
        for call in operator_log_calls(tree, ALL_LEVELS)
        if (found := banned(set().union(*map(named, message_values(call))), group))
    ]


def leaky_log_calls(path: pathlib.Path) -> list[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    return [
        f"{path.relative_to(SRC.parent)}:{call.lineno}"
        for call in operator_log_calls(tree)
        if any(leaky_value(value) for value in message_values(call))
    ]


def test_no_error_log_formats_an_exception_or_url_into_its_message():
    """The operator filter keeps the message line and cuts a traceback to its
    type, so exception text and URLs go to logger.exception's traceback, never
    the message."""
    leaks = [leak for path in sorted(SRC.rglob("*.py")) for leak in leaky_log_calls(path)]

    assert leaks == []


@pytest.mark.parametrize(
    "source, leaks",
    [
        ('logger.error(f"failed: {e}")', True),
        ('logger.critical(f"failed: {str(exc)}")', True),
        ('logger.exception(f"fetching {feed.url} failed")', True),
        ('logger.error("failed: %s", err)', True),
        ('log.error(f"bad {rss_url}")', True),
        ('logger.exception(f"failed for item {item.id}")', False),
        ('logger.warning(f"failed: {e}")', False),
        ('logger.error("failed for account %s", account_id)', False),
    ],
)
def test_the_guard_recognises_leaky_log_calls(source, leaks):
    tree = ast.parse(source)

    found = [call for call in operator_log_calls(tree) if any(leaky_value(v) for v in message_values(call))]

    assert bool(found) is leaks


@pytest.mark.parametrize("group", BANNED_NAMES)
def test_no_log_formats_content_peoples_details_or_secrets(group):
    """Log ids, counts and hosts (log_url) instead."""
    leaks = [leak for path in sorted(SRC.rglob("*.py")) for leak in content_log_calls(path, group)]

    assert leaks == []


@pytest.mark.parametrize(
    "source, group, leaks",
    [
        ('logger.info(f"fetched {feed.url}")', "secrets", True),
        ('logger.debug("token=%s", access_token)', "secrets", True),
        ('logger.info(f"fetched {log_url(feed.url)}")', "secrets", False),
        ('logger.info("stored %s", token_id(token.access_token))', "secrets", False),
        ('logger.info("sent to %s", ", ".join(to))', "people", True),
        ('logger.info(f"sent to {len(to)} recipients")', "people", False),
        ('logger.warning(f"bad book {book.title[:50]}")', "content", True),
        ('logger.info("search %s", str(query))', "content", True),
        ('logger.info(f"saved item {item.id}")', "content", False),
        ("logger.info(f\"syncing {event.get('title')}\")", "content", True),
        ("logger.info(f\"changed {data['title']}\")", "content", True),
        ("logger.info(f\"changed {data['id']}\")", "content", False),
    ],
)
def test_the_guard_recognises_logs_of_content(source, group, leaks):
    tree = ast.parse(source)

    found = [
        call for call in operator_log_calls(tree, ALL_LEVELS)
        if banned(set().union(*map(named, message_values(call))), group)
    ]

    assert bool(found) is leaks
