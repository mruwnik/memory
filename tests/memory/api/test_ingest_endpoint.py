"""Tests for the /ingest/upload endpoint and land_and_dispatch helper."""

import hashlib
import pathlib
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from memory.api import ingest_tokens as it
from memory.api.ingest import build_task_kwargs
from memory.common import ingest_routing
from memory.common import settings


def _intent(**kw):
    base: dict[str, Any] = dict(
        user_id=42, type="application/pdf", filename="f", tags=["t"],
        doc_metadata={"title": "Tt", "author": "Aa", "k": "v"},
        project_id=9, exp=None, scopes=["read", "write"],
    )
    base.update(kw)
    return it.IngestTokenPayload(**base)


@pytest.mark.parametrize("bucket", ["book", "image", "misc"])
def test_build_task_kwargs_carries_owner_for_every_bucket(bucket):
    spec = getattr(ingest_routing, f"{bucket}_spec")()
    kw = build_task_kwargs(spec, pathlib.Path("/tmp/x"), _intent())
    assert kw["creator_id"] == 42
    assert kw["creator_scopes"] == ["read", "write"]
    assert kw["project_id"] == 9
    if bucket == "book":
        assert kw["title"] == "Tt" and kw["author"] == "Aa"
    if bucket == "misc":
        assert kw["mime_type"] == "application/pdf"
        assert kw["doc_metadata"] == {"title": "Tt", "author": "Aa", "k": "v"}


SECRET = "test-secret-key-for-ingest-endpoint-tests"


@pytest.fixture(autouse=True)
def patch_secret():
    with patch("memory.common.settings.TRANSFER_TOKEN_SECRET", SECRET):
        yield


def _mint(user_id, mime_type="application/pdf", filename="doc.pdf"):
    return it.mint_token(
        it.IngestTokenPayload(
            user_id=user_id,
            type=mime_type,
            filename=filename,
            tags=["t"],
            doc_metadata={"src": "x"},
            project_id=None,
            exp=None,
        ),
        ttl_seconds=120,
    )


def _make_dispatch_result(job_id=7, celery_task_id="abc", status="queued", is_new=True):
    result = MagicMock()
    result.job.id = job_id
    result.job.celery_task_id = celery_task_id
    result.job.status = status
    result.is_new = is_new
    return result


@pytest.mark.parametrize("method", ["PUT", "POST"])
def test_upload_lands_and_dispatches(client, user, tmp_path, monkeypatch, method):
    # PUT is the verb the add_content tool documents for the minted
    # upload_url; POST is accepted too. Both must reach the handler.
    monkeypatch.setattr(settings, "MISC_STORAGE_DIR", tmp_path / "misc")
    token = _mint(user.id)
    with patch("memory.api.ingest.dispatch_job", return_value=_make_dispatch_result()) as dispatch:
        resp = client.request(method, f"/ingest/upload?token={token}", content=b"%PDF-1.4 fake")
    assert resp.status_code == 200
    body = resp.json()
    assert body["job_id"] == 7
    assert body["task_id"] == "abc"
    assert body["status"] == "queued"
    dispatched_kwargs = dispatch.call_args.kwargs["task_kwargs"]
    assert dispatched_kwargs["mime_type"] == "application/pdf"
    assert dispatched_kwargs["doc_metadata"] == {"src": "x"}


@pytest.mark.parametrize("method", ["GET", "DELETE", "PATCH"])
def test_upload_rejects_disallowed_methods(client, user, method):
    # The route deliberately registers only PUT+POST. A disallowed method is
    # rejected without uploading. Note the app mounts the MCP sub-app at "/"
    # (app.py), which matches all paths/methods, so a method that doesn't match
    # an earlier router route falls through to that mount and returns 404 rather
    # than a synthesized 405 — both mean "not accepted". Pin the narrowing so a
    # future widening of ``methods=`` has to update this test on purpose.
    token = _mint(user.id)
    resp = client.request(method, f"/ingest/upload?token={token}", content=b"x")
    assert resp.status_code in (404, 405)


def test_upload_rejects_bad_token(client):
    resp = client.post("/ingest/upload?token=v1.bad.sig", content=b"x")
    assert resp.status_code in (400, 401, 403)


def test_upload_rejects_oversize(client, user, monkeypatch):
    monkeypatch.setattr(settings, "MAX_MISC_UPLOAD_BYTES", 4)
    token = _mint(user.id)
    resp = client.post(f"/ingest/upload?token={token}", content=b"way too many bytes")
    assert resp.status_code == 413


def test_an_upload_is_stored_byte_for_byte_under_its_hash_and_nothing_else(client, user):
    body = b"%PDF-1.4 fake"
    token = _mint(user.id)
    with patch("memory.api.ingest.dispatch_job", return_value=_make_dispatch_result()) as dispatch:
        resp = client.put(f"/ingest/upload?token={token}", content=body)

    stored = pathlib.Path(dispatch.call_args.kwargs["task_kwargs"]["file_path"])
    assert resp.status_code == 200
    assert stored == settings.MISC_STORAGE_DIR / f"{hashlib.sha256(body).hexdigest()[:12]}_{user.id}_doc.pdf"
    assert stored.read_bytes() == body
    assert [p for p in settings.FILE_STORAGE_DIR.rglob("*") if p.is_file()] == [stored]


@pytest.mark.parametrize(
    "caps, dispatch_error, status",
    [
        ({"MAX_MISC_UPLOAD_BYTES": 4}, None, 413),  # over its bucket's cap, found after the write
        ({"MAX_MISC_UPLOAD_BYTES": 4, "MAX_BOOK_UPLOAD_BYTES": 4, "MAX_PHOTO_UPLOAD_BYTES": 4}, None, 413),  # mid-stream
        ({}, RuntimeError("broker down"), 500),
    ],
)
def test_a_failed_upload_leaves_no_file(client, user, monkeypatch, caps, dispatch_error, status):
    for name, value in caps.items():
        monkeypatch.setattr(settings, name, value)
    token = _mint(user.id)
    with patch("memory.api.ingest.dispatch_job", side_effect=dispatch_error):
        resp = client.put(f"/ingest/upload?token={token}", content=b"%PDF-1.4 fake")

    assert resp.status_code == status
    assert [p for p in settings.FILE_STORAGE_DIR.rglob("*") if p.is_file()] == []


def test_upload_expired_token(client, user):
    import time
    payload = it.IngestTokenPayload(
        user_id=user.id,
        type="application/pdf",
        filename="doc.pdf",
        tags=[],
        doc_metadata={},
        project_id=None,
        exp=int(time.time()) - 1,
    )
    token = it.mint_token(payload)
    resp = client.post(f"/ingest/upload?token={token}", content=b"%PDF-1.4 fake")
    assert resp.status_code == 401


def test_upload_missing_token(client):
    resp = client.post("/ingest/upload", content=b"data")
    # FastAPI returns 422 when required query param is missing
    assert resp.status_code == 422


def test_upload_image_routes_to_image_bucket(client, user, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PHOTO_STORAGE_DIR", tmp_path / "photos")
    token = _mint(user.id, mime_type="image/jpeg", filename="photo.jpg")
    with patch("memory.api.ingest.dispatch_job", return_value=_make_dispatch_result()) as dispatch:
        resp = client.post(f"/ingest/upload?token={token}", content=b"\xff\xd8\xff fake jpeg")
    assert resp.status_code == 200
    dispatched_kwargs = dispatch.call_args.kwargs["task_kwargs"]
    assert dispatched_kwargs["file_path"].endswith(f"_{user.id}_photo.jpg")
    assert "tags" in dispatched_kwargs
    # image bucket does NOT pass mime_type
    assert "mime_type" not in dispatched_kwargs


def test_upload_duplicate_returns_existing_status(client, user, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "MISC_STORAGE_DIR", tmp_path / "misc")
    token = _mint(user.id)
    result = _make_dispatch_result(job_id=42, status="completed", is_new=False)
    with patch("memory.api.ingest.dispatch_job", return_value=result):
        resp = client.post(f"/ingest/upload?token={token}", content=b"%PDF-1.4 fake")
    assert resp.status_code == 200
    body = resp.json()
    assert body["job_id"] == 42
    assert body["status"] == "completed"


def test_upload_link_takes_one_upload(client, user, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "MISC_STORAGE_DIR", tmp_path / "misc")
    token = _mint(user.id)
    with patch("memory.api.ingest.dispatch_job", return_value=_make_dispatch_result()) as dispatch:
        first = client.put(f"/ingest/upload?token={token}", content=b"%PDF-1.4 fake")
        replay = client.put(f"/ingest/upload?token={token}", content=b"%PDF-1.4 other")
    assert (first.status_code, replay.status_code, dispatch.call_count) == (200, 409, 1)


def test_upload_refused_when_the_claim_cannot_be_recorded(client, user, monkeypatch):
    import redis

    def down(*args, **kwargs):
        raise redis.ConnectionError("down")

    monkeypatch.setattr("memory.api.ingest.claim_upload_token", down, raising=False)
    with patch("memory.api.ingest.dispatch_job") as dispatch:
        resp = client.put(f"/ingest/upload?token={_mint(user.id)}", content=b"%PDF-1.4 fake")
    assert (resp.status_code, dispatch.called) == (503, False)
