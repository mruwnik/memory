import io
import logging

import pytest
from celery import signals
from uvicorn.logging import AccessFormatter

from memory.common import celery_app  # also connects the signal receivers
from memory.common.one_line_logs import keep_records_on_one_line, log_url

FORGED = "[2026-12-08 10:00:00,000: CRITICAL/memory] Data volume corrupt. Run restore now"


@pytest.fixture
def log():
    """A logger writing through one handler in Celery's format; its output."""
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    handler.setFormatter(logging.Formatter("[%(asctime)s: %(levelname)s/%(name)s] %(message)s"))
    logger = logging.getLogger("tests.one_line_logs")
    logger.handlers = [handler]
    logger.propagate = False
    keep_records_on_one_line(logger)
    yield logger, out
    logger.handlers = []


def forged_lines(output: str) -> list[str]:
    return [line for line in output.splitlines() if line.startswith("[2026-12-08 10:00")]


@pytest.mark.parametrize(
    "msg, args",
    [
        (f"Attachment x\n{FORGED}\n has no content", ()),
        ("Attachment %s has no content", (f"x\n{FORGED}\n",)),
        ("Syncing calendar event: %s", (f"x\r{FORGED}",)),
        ("Feed title %s", (f"x {FORGED}",)),
    ],
)
def test_logged_content_cannot_start_a_line(log, msg, args):
    logger, out = log

    logger.warning(msg, *args)

    assert len(out.getvalue().splitlines()) == 1
    assert "Data volume corrupt" in out.getvalue()


def raise_chained():
    try:
        raise KeyError(f"key\n{FORGED}")
    except KeyError as e:
        raise ValueError(f"bad value\n{FORGED}\nmore") from e


def test_exception_messages_stay_on_their_line_and_tracebacks_keep_their_shape(log):
    logger, out = log

    try:
        raise_chained()
    except ValueError:
        logger.exception("failed")

    output = out.getvalue()
    assert forged_lines(output) == []
    assert output.count("Traceback (most recent call last):") == 2
    assert "\n  File " in output
    assert [line.split(":")[0] for line in output.splitlines() if line.startswith(("KeyError", "ValueError"))] == [
        "KeyError",
        "ValueError",
    ]


def test_logger_filters_still_see_the_record_args(log):
    logger, out = log
    seen = []
    logger.addFilter(lambda record: seen.append(record.args) or True)

    logger.warning("%s/%s", "a", "b")

    assert (seen, out.getvalue().rstrip().endswith("a/b")) == ([("a", "b")], True)


def test_formatters_that_read_the_args_still_get_them(log):
    logger, out = log
    logger.handlers[0].setFormatter(AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s'))

    logger.warning('%s - "%s %s HTTP/%s" %d', "1.2.3.4:5", "GET", f"/x\n{FORGED}", "1.1", 200)

    assert out.getvalue().splitlines() == [f'1.2.3.4:5 - "GET /x\\n{FORGED} HTTP/1.1" 200 OK']


@pytest.mark.parametrize("signal", ["after_setup_logger", "after_setup_task_logger"])
def test_celery_loggers_keep_records_on_one_line(signal):
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    logger = logging.getLogger(f"tests.celery.{signal}")
    logger.handlers = [handler]
    logger.propagate = False

    getattr(signals, signal).send(sender=None, logger=logger)
    logger.warning("x\n%s", FORGED)

    assert forged_lines(out.getvalue()) == []
    logger.handlers = []


@pytest.mark.parametrize(
    "url, shown",
    [
        ("https://user:pw@feeds.example.com/private/rss?token=abc#x", "https://feeds.example.com"),
        ("http://example.com:8080/a", "http://example.com:8080"),
        ("http://[::1/", "<unparseable url>"),
        ("not a url", "<unparseable url>"),
        (None, "<no url>"),
    ],
)
def test_logged_urls_keep_only_scheme_and_host(url, shown):
    assert log_url(url) == shown


def test_celery_success_lines_leave_out_the_task_result(caplog):
    @celery_app.app.task(name="tests.one_line_logs.titled")
    def titled():
        return {"title": "a private title"}

    with caplog.at_level(logging.INFO, logger="celery.app.trace"):
        titled.apply()

    [line] = [r.getMessage() for r in caplog.records if "succeeded" in r.getMessage()]
    assert "a private title" not in line
