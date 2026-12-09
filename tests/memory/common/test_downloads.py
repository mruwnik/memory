"""Tests for the streaming-download-with-cap helpers."""

import gzip
import pathlib
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from memory.common import downloads
from memory.common.downloads import (
    DEFAULT_MAX_REDIRECTS,
    safe_get,
    stream_download_to_bytes,
    stream_download_to_path,
)
from memory.common.safe_http import NetworkPolicy, public_sync_http_client
from memory.common.ssrf import UnsafeURLError
from memory.parsers import html


def serve(monkeypatch, routes: dict[str, httpx.Response | Exception]) -> list[httpx.Request]:
    """Answer each URL from ``routes`` and return the requests sent, in order."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        reply = routes[str(request.url)]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(
        downloads, "public_sync_http_client", lambda **kwargs: httpx.Client(transport=httpx.MockTransport(handler))
    )
    return sent


def redirect(location: str, status: int = 302) -> httpx.Response:
    return httpx.Response(status, headers={"Location": location})


def body(chunks: list[bytes], **headers: str) -> httpx.Response:
    return httpx.Response(200, headers=headers, content=iter(chunks))


URL = "http://example.com/f"


def test_stream_download_to_bytes_returns_the_body(monkeypatch):
    serve(monkeypatch, {URL: body([b"hel", b"lo"])})
    assert stream_download_to_bytes(URL, max_bytes=1024) == b"hello"


@pytest.mark.parametrize(
    "reply",
    [
        httpx.ConnectError("boom"),
        httpx.Response(404),
        body([b"X" * 1024] * 4),
        httpx.Response(200, headers={"Content-Length": "4096"}, content=b"X" * 4096),
    ],
    ids=["network failure", "error status", "cap exceeded mid-stream", "Content-Length over cap"],
)
def test_a_failed_download_is_none(monkeypatch, reply):
    serve(monkeypatch, {URL: reply})
    assert stream_download_to_bytes(URL, max_bytes=2048) is None


@pytest.mark.parametrize(
    "reply, expected",
    [
        (body([b"%PDF"], **{"Content-Type": "application/pdf"}), ("application/pdf", b"%PDF")),
        (httpx.ConnectError("boom"), (None, None)),
    ],
)
def test_stream_download_to_bytes_can_return_the_content_type(monkeypatch, reply, expected):
    serve(monkeypatch, {URL: reply})
    assert stream_download_to_bytes(URL, max_bytes=1024, return_content_type=True) == expected


@pytest.mark.parametrize("invalid_cl", ["not-a-number", "  "])
def test_an_unparseable_content_length_leaves_the_streaming_cap_to_decide(monkeypatch, invalid_cl):
    serve(monkeypatch, {URL: body([b"ok"], **{"Content-Length": invalid_cl})})
    assert stream_download_to_bytes(URL, max_bytes=1024) == b"ok"


def test_stream_download_to_path_writes_the_file_creating_its_directory(monkeypatch, tmp_path: pathlib.Path):
    serve(monkeypatch, {URL: body([b"abc", b"def"])})
    dest = tmp_path / "a" / "b" / "file.bin"

    assert stream_download_to_path(URL, dest, max_bytes=1024) is True
    assert dest.read_bytes() == b"abcdef"


@pytest.mark.parametrize(
    "reply",
    [httpx.ConnectError("boom"), httpx.Response(404), body([b"X" * 1024] * 4)],
    ids=["network failure", "error status", "cap exceeded mid-stream"],
)
def test_a_failed_download_keeps_the_file_already_there(monkeypatch, tmp_path: pathlib.Path, reply):
    """A failure leaves no partial file, and never removes one a previous download wrote."""
    serve(monkeypatch, {URL: reply})
    dest = tmp_path / "download" / "kept.bin"
    dest.parent.mkdir()
    dest.write_bytes(b"earlier download")

    assert stream_download_to_path(URL, dest, max_bytes=2048) is False
    assert (dest.read_bytes(), [p.name for p in dest.parent.iterdir()]) == (b"earlier download", ["kept.bin"])


@pytest.mark.parametrize("text", ["<html>comic</html>", ""])
def test_safe_get_reads_the_whole_body(monkeypatch, text):
    serve(monkeypatch, {URL: httpx.Response(200, text=text)})
    response = safe_get(URL)
    assert (response.text, response.content) == (text, text.encode())


def test_redirects_are_followed_relative_ones_included(monkeypatch):
    sent = serve(
        monkeypatch,
        {
            "http://start.example/1": redirect("http://a.example/2", 301),
            "http://a.example/2": redirect("/3", 307),
            "http://a.example/3": httpx.Response(200, text="final"),
        },
    )

    assert safe_get("http://start.example/1").text == "final"
    assert [str(r.url) for r in sent] == ["http://start.example/1", "http://a.example/2", "http://a.example/3"]


def test_a_redirect_without_location_is_the_answer(monkeypatch):
    serve(monkeypatch, {URL: httpx.Response(302)})
    assert safe_get(URL).status_code == 302


# Third-party pages link to hosts that fail IDNA encoding
@pytest.mark.parametrize(
    "url, routes",
    [
        ("http://xn--a.com/", {}),
        (URL, {URL: redirect("http://xn--a.com/")}),
    ],
    ids=["invalid host", "invalid Location"],
)
def test_an_invalid_url_is_refused_not_raised(monkeypatch, tmp_path: pathlib.Path, url, routes):
    serve(monkeypatch, routes)

    assert stream_download_to_bytes(url, max_bytes=1024) is None
    assert stream_download_to_path(url, tmp_path / "f", max_bytes=1024) is False
    with pytest.raises(UnsafeURLError):
        safe_get(url)


# httpx parses a redirect's Location inside send, before safe_stream joins it
@pytest.mark.parametrize("location", ["http://a:abc/", "//[1::2::3]/", "http://[::1/", "http://a\x01b/"])
def test_an_unparseable_location_is_refused_not_raised(monkeypatch, tmp_path: pathlib.Path, location):
    serve(monkeypatch, {URL: redirect(location)})

    assert stream_download_to_bytes(URL, max_bytes=1024) is None
    assert stream_download_to_path(URL, tmp_path / "f", max_bytes=1024) is False
    with pytest.raises(httpx.HTTPError):
        safe_get(URL)


def test_redirects_are_capped(monkeypatch):
    # A loop, or any chain longer than the cap, ends in a refusal.
    sent = serve(monkeypatch, {URL: redirect(URL)})

    with pytest.raises(UnsafeURLError, match="redirects"):
        safe_get(URL)
    assert len(sent) == DEFAULT_MAX_REDIRECTS + 1


@pytest.mark.parametrize(
    "header, target, kept",
    [
        ("Authorization", "http://other.example/x", False),
        ("authorization", "http://other.example/x", False),
        ("AUTHORIZATION", "http://other.example/x", False),
        ("Proxy-Authorization", "http://other.example/x", False),
        ("Cookie", "http://other.example/x", False),
        ("Authorization", "https://example.com/x", False),
        ("Authorization", "http://example.com:8080/x", False),
        ("Authorization", "http://EXAMPLE.com/x", True),
        ("Authorization", "http://example.com/x", True),
        ("X-Custom", "http://other.example/x", True),
    ],
)
def test_credentials_do_not_follow_a_redirect_to_another_origin(monkeypatch, header, target, kept):
    sent = serve(monkeypatch, {URL: redirect(target), target.replace("EXAMPLE", "example"): httpx.Response(200)})

    assert stream_download_to_bytes(URL, max_bytes=1024, headers={header: "secret"}) == b""
    assert (sent[0].headers.get(header), sent[1].headers.get(header)) == ("secret", "secret" if kept else None)


def test_stripped_credentials_stay_stripped_down_the_chain(monkeypatch):
    sent = serve(
        monkeypatch,
        {
            URL: redirect("http://other.example/1"),
            "http://other.example/1": redirect("http://example.com/back"),
            "http://example.com/back": httpx.Response(200),
        },
    )

    stream_download_to_bytes(URL, max_bytes=1024, headers={"Authorization": "secret"})
    assert [r.headers.get("Authorization") for r in sent] == ["secret", None, None]


DRIP_BYTES = 50


class DripHandler(BaseHTTPRequestHandler):
    """/slow sends one byte every 0.1 s, each read well inside any read timeout;
    /stall sends nothing for 5 s, one read longer than the whole budget;
    /imds redirects to the cloud metadata address."""

    def do_GET(self):
        if self.path == "/imds":
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(DRIP_BYTES))
        self.end_headers()
        if self.path == "/stall":
            self.wfile.flush()
            time.sleep(5)
        for _ in range(DRIP_BYTES):
            try:
                self.wfile.write(b"x")
                self.wfile.flush()
            except OSError:
                return
            time.sleep(0.1)

    def log_message(self, format, *args):
        pass


@pytest.fixture
def drip_url(monkeypatch):
    """A local server trickling its body, reachable through the real checked client."""
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), DripHandler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    loopback = NetworkPolicy(loopback_allowed=True, public_only=True)
    monkeypatch.setattr(
        downloads, "public_sync_http_client", lambda **kwargs: public_sync_http_client(policy=loopback, **kwargs)
    )
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()


def finishes_in(seconds: float, fetch):
    started = time.monotonic()
    result = fetch()
    assert time.monotonic() - started < seconds
    return result


# The body takes 5 s to arrive and each deadline is 1 s, so each must give up mid-body.
@pytest.mark.parametrize("path", ["/slow", "/stall"])
def test_a_download_outlasting_its_time_cap_fails(drip_url, tmp_path: pathlib.Path, path):
    dest = tmp_path / "slow.bin"
    ok = finishes_in(3, lambda: stream_download_to_path(drip_url + path, dest, max_bytes=1024, max_seconds=1))
    assert (ok, dest.exists()) == (False, False)


def test_a_download_to_bytes_outlasting_its_time_cap_fails(drip_url, monkeypatch):
    monkeypatch.setattr(downloads, "download_seconds", lambda max_bytes: 1.0)
    assert finishes_in(3, lambda: stream_download_to_bytes(drip_url + "/slow", max_bytes=1024)) is None


def test_fetch_html_outlasting_its_time_cap_fails(drip_url, monkeypatch):
    monkeypatch.setattr(html, "HTML_FETCH_SECONDS", 1)
    started = time.monotonic()
    with pytest.raises(ValueError, match="took longer"):
        html.fetch_html(drip_url + "/slow", validate_url=False)
    assert time.monotonic() - started < 3


def test_a_redirect_to_a_blocked_address_is_refused_at_the_dial(drip_url, tmp_path: pathlib.Path):
    with pytest.raises(UnsafeURLError):
        safe_get(drip_url + "/imds")
    assert stream_download_to_bytes(drip_url + "/imds", max_bytes=1024) is None
    assert stream_download_to_path(drip_url + "/imds", tmp_path / "f", max_bytes=1024) is False
    with pytest.raises(ValueError, match="SSRF"):
        html.fetch_html(drip_url + "/imds", validate_url=False)


def test_safe_get_refuses_a_body_over_its_cap(monkeypatch):
    serve(monkeypatch, {URL: body([b"X" * 600] * 4)})
    with pytest.raises(downloads.ResponseTooLarge):
        safe_get(URL, max_bytes=1000)


@pytest.mark.parametrize("path", ["/slow", "/stall"])
def test_safe_get_outlasting_its_time_cap_fails(drip_url, path):
    started = time.monotonic()
    with pytest.raises((downloads.ResponseTooSlow, httpx.ReadTimeout)):
        safe_get(drip_url + path, max_seconds=1)
    assert time.monotonic() - started < 3


def test_safe_get_returns_a_compressed_body_decoded(monkeypatch):
    compressed = gzip.compress("<p>café</p>".encode())
    serve(monkeypatch, {URL: httpx.Response(
        200, headers={"Content-Encoding": "gzip", "Content-Type": "text/html; charset=utf-8"}, content=compressed
    )})
    assert safe_get(URL).text == "<p>café</p>"
