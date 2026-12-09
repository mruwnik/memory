import logging

import pytest

import memory.api.app  # noqa: F401  installs the uvicorn.access filter


def log_access(caplog: pytest.LogCaptureFixture, path: str, status: int = 200) -> list[str]:
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d', "10.0.0.1:5000", "GET", path, "1.1", status
        )
    return caplog.messages


@pytest.mark.parametrize(
    "path, status, shown",
    [
        ("/?code=secret-code&state=secret-state", 302, "/"),
        ("/oauth/login?state=secret-state&code_challenge=secret-challenge", 200, "/oauth/…"),
        ("/polls/respond/secret-slug", 200, "/polls/…"),
        ("/api/polls/secret-slug/results?x=1", 404, "/api/…"),
        ("/mcp", 200, "/mcp"),
        ("/health", 503, "/health"),
    ],
)
def test_access_log_keeps_only_the_first_path_segment(caplog, path, status, shown):
    assert log_access(caplog, path, status) == [f'10.0.0.1:5000 - "GET {shown} HTTP/1.1" {status}']


@pytest.mark.parametrize("path", ["/health", "/health?probe=1"])
def test_access_log_drops_passing_health_checks(caplog, path):
    assert log_access(caplog, path) == []
