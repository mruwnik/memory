"""Tests for the MCP add_content ingest tool."""

import asyncio
import base64
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest

from memory.api.MCP.servers import ingest
from memory.api.MCP.servers.ingest import add_content
from memory.common import ingest_routing
from memory.common.safe_http import NetworkPolicy, PinnedBackend
from memory.common.db.models import APIKey, HumanUser, UserSession
from tests.conftest import mcp_auth_context, on_event_loop

SECRET = "test-secret-for-ingest-tool-tests"


@pytest.fixture(autouse=True)
def patch_transfer_secret():
    with patch("memory.common.settings.TRANSFER_TOKEN_SECRET", SECRET):
        yield


@pytest.mark.asyncio
async def test_inline_data_dispatches(db_session, admin_session):
    data = base64.b64encode(b"%PDF-1.4 small").decode()
    with mcp_auth_context(admin_session.token):
        with patch("memory.api.MCP.servers.ingest.land_and_dispatch") as land:
            land.return_value.model_dump.return_value = {"status": "queued", "job_id": 1}
            res = await add_content.fn(type="application/pdf", name="a.pdf", data=data)
    assert res["status"] == "queued"
    assert land.called


@pytest.mark.asyncio
async def test_upload_carries_the_tokens_scopes(db_session, admin_user):
    """Dedup in the worker judges the uploader by this credential, not the user."""
    key = APIKey.create(user_id=admin_user.id, name="narrow", scopes=["read", "ingest"])
    db_session.add(key)
    db_session.commit()
    data = base64.b64encode(b"%PDF-1.4 small").decode()
    with mcp_auth_context(key.key, ["read", "ingest"]):
        with patch("memory.api.MCP.servers.ingest.land_and_dispatch") as land:
            land.return_value.model_dump.return_value = {"status": "queued"}
            await add_content.fn(type="application/pdf", name="a.pdf", data=data)
    assert land.call_args.kwargs["intent"].scopes == ["read", "ingest"]


@pytest.mark.asyncio
async def test_project_id_requires_membership(db_session, user_session):
    """A non-admin cannot stamp content into a project they don't belong to."""
    data = base64.b64encode(b"some content").decode()
    with mcp_auth_context(user_session.token):
        with pytest.raises(PermissionError):
            await add_content.fn(
                type="text/plain", name="n.txt", data=data, project_id=999999
            )


@pytest.mark.asyncio
async def test_admin_bypasses_membership(db_session, admin_session):
    """Admins may assign any project_id (membership check exempts them)."""
    data = base64.b64encode(b"some content").decode()
    with mcp_auth_context(admin_session.token):
        with patch("memory.api.MCP.servers.ingest.land_and_dispatch") as land:
            land.return_value.model_dump.return_value = {"status": "queued"}
            res = await add_content.fn(
                type="text/plain", name="n.txt", data=data, project_id=999999
            )
    assert res["status"] == "queued"
    # The project_id reached the dispatch layer.
    assert land.call_args.kwargs["intent"].project_id == 999999


@pytest.mark.asyncio
async def test_project_id_accepted_for_all_types(db_session, admin_session):
    """Book/image content now carries project_id too (no per-bucket rejection)."""
    data = base64.b64encode(b"fake epub bytes").decode()
    with mcp_auth_context(admin_session.token):
        with patch("memory.api.MCP.servers.ingest.land_and_dispatch") as land:
            land.return_value.model_dump.return_value = {"status": "queued"}
            res = await add_content.fn(
                type="application/epub+zip", name="b.epub", data=data, project_id=7
            )
    assert res["status"] == "queued"
    assert land.call_args.kwargs["intent"].project_id == 7


@pytest.mark.asyncio
async def test_too_big_returns_upload_url(db_session, admin_session, monkeypatch):
    from memory.common import settings
    monkeypatch.setattr(settings, "INGEST_INLINE_MAX_BYTES", 4)
    big = base64.b64encode(b"way more than four bytes").decode()
    with mcp_auth_context(admin_session.token):
        res = await add_content.fn(type="application/pdf", name="a.pdf", data=big)
    assert res["status"] == "awaiting_upload"
    assert "/ingest/upload?token=" in res["upload_url"]


@pytest.mark.asyncio
async def test_no_data_no_url_returns_upload_url(db_session, admin_session):
    with mcp_auth_context(admin_session.token):
        res = await add_content.fn(type="application/pdf", name="a.pdf")
    assert res["status"] == "awaiting_upload"
    assert "/ingest/upload?token=" in res["upload_url"]


@pytest.mark.asyncio
async def test_url_and_data_both_rejected(db_session, admin_session):
    with mcp_auth_context(admin_session.token):
        with pytest.raises(ValueError):
            await add_content.fn(
                type="application/pdf",
                name="a.pdf",
                url="https://example.com/doc.pdf",
                data="abc",
            )


@pytest.mark.asyncio
async def test_bad_type_rejected(db_session, admin_session):
    with mcp_auth_context(admin_session.token):
        with pytest.raises(ValueError):
            await add_content.fn(type="not-a-mime", name="a.pdf", data="YWJj")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in REDIRECTS:
            self.send_response(302)
            self.send_header("Location", REDIRECTS[self.path])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path not in PAGES:
            self.send_error(404)
            return
        content_type, body = PAGES[self.path]
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        drip = self.path == "/drip.pdf"
        for chunk in [body[i : i + 1] for i in range(len(body))] if drip else [body]:
            try:
                self.wfile.write(chunk)
                self.wfile.flush()
            except OSError:
                return
            time.sleep(0.2 if drip else 0)

    def log_message(self, format, *args):
        pass


PDF = b"%PDF-1.4 content"
REDIRECTS = {
    "/to-doc": "/doc.pdf",
    "/to-bad-idna": "http://xn--a.com/doc.pdf",
}
PAGES = {
    "/doc.pdf": ("application/pdf", PDF),
    "/page.html": ("text/html; charset=utf-8", b"<html>"),
    "/big.pdf": ("application/pdf", b"x" * 100),
    "/drip.pdf": ("application/pdf", b"x" * 50),
}


@pytest.fixture
def server(monkeypatch):
    """A local server add_content may reach; every other destination keeps the real policy."""
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    policy = NetworkPolicy(loopback_allowed=True, public_only=True)
    monkeypatch.setattr(ingest, "public_only_backend", lambda: PinnedBackend(policy=policy))
    monkeypatch.setattr(ingest_routing, "max_ingest_bytes", lambda: 50)
    monkeypatch.setattr(ingest, "download_seconds", lambda max_bytes: 1.0)
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/doc.pdf", "/to-doc"])
async def test_url_fetches_and_dispatches(db_session, admin_session, server, path):
    with mcp_auth_context(admin_session.token):
        with patch("memory.api.MCP.servers.ingest.land_and_dispatch") as land:
            land.return_value.model_dump.return_value = {"status": "queued", "job_id": 2}
            res = await add_content.fn(type="application/pdf", name="doc.pdf", url=server + path)
    assert res["status"] == "queued"
    assert land.call_args.kwargs["content"] == PDF


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path, error",
    [
        ("/page.html", "content-type"),
        ("/missing.pdf", "(?i)could not fetch"),
        ("/big.pdf", "maximum ingest size"),
        ("/to-bad-idna", "(?i)could not fetch"),
    ],
)
async def test_url_fetch_problems_raise(db_session, admin_session, server, path, error):
    with mcp_auth_context(admin_session.token):
        with pytest.raises(ValueError, match=error):
            await add_content.fn(type="application/pdf", name="doc.pdf", url=server + path)


@pytest.mark.asyncio
async def test_slow_url_does_not_block_the_event_loop(db_session, admin_session, server):
    ticks = 0

    async def tick():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.05)

    ticker = asyncio.create_task(tick())
    with mcp_auth_context(admin_session.token):
        with pytest.raises(ValueError, match="(?i)could not fetch"):
            await add_content.fn(type="application/pdf", name="doc.pdf", url=server + "/drip.pdf")
    ticker.cancel()
    assert ticks > 10


@pytest.mark.asyncio
async def test_a_url_sending_below_the_minimum_rate_loses_its_slot(
    db_session, admin_session, server, monkeypatch
):
    monkeypatch.setattr(ingest, "download_seconds", lambda max_bytes: 60.0)
    monkeypatch.setattr(ingest, "URL_RATE_GRACE_SECONDS", 0.5)
    started = time.monotonic()
    with mcp_auth_context(admin_session.token):
        with pytest.raises(ValueError, match="(?i)could not fetch"):
            await add_content.fn(type="application/pdf", name="doc.pdf", url=server + "/drip.pdf")
    assert time.monotonic() - started < 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/doc.pdf",
        "http://10.0.0.1/doc.pdf",
        "http://169.254.169.254/",
        "http://[::1/doc.pdf",
        "http://xn--a.com/doc.pdf",
    ],
)
async def test_private_or_malformed_urls_are_refused(db_session, admin_session, url):
    with mcp_auth_context(admin_session.token):
        with pytest.raises(ValueError, match="(?i)could not fetch"):
            await add_content.fn(type="application/pdf", name="doc.pdf", url=url)


@pytest.mark.asyncio
async def test_invalid_base64_raises(db_session, admin_session):
    """Bad base64 in data raises ValueError."""
    with mcp_auth_context(admin_session.token):
        with pytest.raises(ValueError, match="base64"):
            await add_content.fn(
                type="application/pdf",
                name="a.pdf",
                data="!!!not-valid-base64!!!",
            )


def landed_on(calls: list):
    def land(db, content, intent):
        calls.append(on_event_loop())
        return type("Landed", (), {"model_dump": lambda self: {"status": "queued"}})()

    return land


async def quick_fetch(url, max_bytes):
    return "application/pdf", PDF


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source",
    [{"url": "https://example.com/doc.pdf"}, {"data": base64.b64encode(PDF).decode()}],
    ids=["url", "data"],
)
async def test_content_lands_off_the_event_loop(db_session, admin_session, monkeypatch, source):
    # Landing hashes and writes up to max_ingest_bytes and dispatches to Celery.
    calls = []
    monkeypatch.setattr(ingest, "fetch_url", quick_fetch)
    monkeypatch.setattr(ingest, "land_and_dispatch", landed_on(calls))

    with mcp_auth_context(admin_session.token):
        await add_content.fn(type="application/pdf", name="doc.pdf", **source)

    assert calls == [False]


def user_tokens(db, count: int) -> list[str]:
    users = [HumanUser(name=f"U{i}", email=f"u{i}@example.com", password_hash="x", scopes=["ingest"]) for i in range(count)]
    db.add_all(users)
    db.flush()
    sessions = [UserSession(user_id=u.id, expires_at=datetime.now() + timedelta(days=1)) for u in users]
    db.add_all(sessions)
    db.commit()
    return [s.token for s in sessions]


@pytest.mark.asyncio
async def test_url_ingests_beyond_the_limit_wait_their_turn(db_session, monkeypatch):
    # Each holds up to max_ingest_bytes in memory until it has landed.
    active, peak = 0, 0

    async def slow_fetch(url, max_bytes):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.05)
        active -= 1
        return "application/pdf", PDF

    monkeypatch.setattr(ingest, "URL_INGESTS", asyncio.Semaphore(2))
    monkeypatch.setattr(ingest, "fetch_url", slow_fetch)
    monkeypatch.setattr(ingest, "land_and_dispatch", landed_on([]))

    def start(token, i):
        with mcp_auth_context(token):
            return asyncio.create_task(add_content.fn(type="application/pdf", name="d.pdf", url=f"https://example.com/{i}.pdf"))

    tokens = user_tokens(db_session, 5)
    results = await asyncio.gather(*(start(t, i) for i, t in enumerate(tokens)))

    assert ([r["status"] for r in results], peak) == (["queued"] * 5, 2)


@pytest.mark.asyncio
async def test_one_users_slow_url_ingests_leave_a_slot_for_others(
    db_session, admin_session, user_session, monkeypatch
):
    release, open_gate = asyncio.Event(), asyncio.Event()
    open_gate.set()
    slow_urls = [f"https://example.com/slow{i}.pdf" for i in range(2)]
    gates = dict.fromkeys(slow_urls, release)

    async def fetch(url, max_bytes):
        await gates.get(url, open_gate).wait()
        return "application/pdf", PDF

    monkeypatch.setattr(ingest, "URL_INGESTS", asyncio.Semaphore(2))
    monkeypatch.setattr(ingest, "fetch_url", fetch)
    monkeypatch.setattr(ingest, "land_and_dispatch", landed_on([]))

    def start(session, url):
        with mcp_auth_context(session.token):
            return asyncio.create_task(add_content.fn(type="application/pdf", name="d.pdf", url=url))

    slow = [start(admin_session, url) for url in slow_urls]
    await asyncio.sleep(0.05)
    other = start(user_session, "https://example.com/quick.pdf")

    done, _ = await asyncio.wait([other], timeout=2)
    release.set()
    await asyncio.gather(*slow)

    assert done == {other}


@pytest.mark.asyncio
@pytest.mark.parametrize("same_user", [True, False])
async def test_url_ingest_refuses_when_no_slot_frees_up_in_time(
    db_session, admin_session, user_session, monkeypatch, same_user
):
    release = asyncio.Event()

    async def fetch(url, max_bytes):
        await release.wait()
        return "application/pdf", PDF

    monkeypatch.setattr(ingest, "URL_INGESTS", asyncio.Semaphore(1))
    monkeypatch.setattr(ingest, "URL_SLOT_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(ingest, "fetch_url", fetch)
    monkeypatch.setattr(ingest, "land_and_dispatch", landed_on([]))

    def start(session):
        with mcp_auth_context(session.token):
            return asyncio.create_task(add_content.fn(type="application/pdf", name="d.pdf", url="https://example.com/d.pdf"))

    holder = start(admin_session)
    await asyncio.sleep(0.02)
    waiter = start(admin_session if same_user else user_session)

    with pytest.raises(ValueError, match="(?i)busy"):
        await asyncio.wait_for(waiter, timeout=2)
    release.set()
    assert (await holder)["status"] == "queued"
