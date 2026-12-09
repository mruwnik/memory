"""Keep every log record's logged content on its own line.

tools/ops/logs.sh shows the operator lines that start like an ERROR record, and
logged titles, subjects, filenames and exception messages come from outsiders
(an email sender, a feed, an invite). A line break in one would start a line of
their choosing. Tracebacks stay multi-line: their frame lines are code locations.
"""

import logging
import traceback
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

# Everything a reader of the log splits lines on: docker on \n, Python's
# universal newlines on \r too, str.splitlines on the rest.
LINE_BREAKS = str.maketrans(
    {"\n": "\\n", "\r": "\\r"} | {c: f"\\u{ord(c):04x}" for c in "\v\f\x1c\x1d\x1e\x85\u2028\u2029"}
)


def log_url(url: str | None) -> str:
    """A URL as logs may show it: scheme and host. Paths and queries can carry
    tokens (private feeds, signed links) and userinfo a password."""
    if not url:
        return "<no url>"
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return "<unparseable url>"
    if not parts.scheme or not host:
        return "<unparseable url>"
    host = f"[{host}]" if ":" in host else host
    return f"{parts.scheme}://{host}" + (f":{port}" if port else "")


def one_line(text: str) -> str:
    return text.translate(LINE_BREAKS)


def exception_lines(exc: traceback.TracebackException) -> Iterator[str]:
    """Each exception's "Type: message" block in the chain, as the traceback prints it."""
    pending, seen = [exc], set()
    while pending:
        exc = pending.pop()
        if id(exc) in seen:
            continue
        seen.add(id(exc))
        yield "".join(exc.format_exception_only())
        pending += [e for e in (exc.__cause__, exc.__context__, *(exc.exceptions or [])) if e is not None]


def format_exception(exc_info) -> str:
    text = "".join(traceback.format_exception(*exc_info)).rstrip("\n")
    for block in exception_lines(traceback.TracebackException(*exc_info)):
        text = text.replace(block.rstrip("\n"), one_line(block.rstrip("\n")))
    return text


def escaped(value: Any) -> Any:
    """`value`, or its text with line breaks escaped when that text has any.
    Numbers and other break-free values keep their type for %d-style formats."""
    if isinstance(value, str):
        return one_line(value)
    if isinstance(value, int | float | bool) or value is None:
        return value
    text = str(value)
    return one_line(text) if one_line(text) != text else value


class OneLineRecords(logging.Filter):
    """Escapes line breaks in a record's message and in each of its args, and
    formats its exception with each exception message on one line. The args
    stay args, for formatters that read them (uvicorn's access log); a
    handler filter, so logger filters see the record unchanged."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = escaped(record.msg)
        if isinstance(record.args, dict):
            record.args = {key: escaped(value) for key, value in record.args.items()}
        elif record.args:
            record.args = tuple(escaped(arg) for arg in record.args)
        if record.exc_info and not record.exc_text:
            record.exc_text = format_exception(record.exc_info)
        return True


ONE_LINE_RECORDS = OneLineRecords()


def keep_records_on_one_line(logger: logging.Logger) -> None:
    for handler in logger.handlers:
        if ONE_LINE_RECORDS not in handler.filters:
            handler.addFilter(ONE_LINE_RECORDS)
