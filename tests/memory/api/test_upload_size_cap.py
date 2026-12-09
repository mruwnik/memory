# pyright: reportArgumentType=false
"""Uploads are written to disk under a size cap as they arrive, hashed on the way,
and leave nothing behind unless kept."""

import hashlib
from io import BytesIO
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException, UploadFile

from memory.api.request_body import Staged, stage_upload
from memory.common import settings


def upload(body: bytes) -> UploadFile:
    return UploadFile(filename="test.bin", file=BytesIO(body))


def request(content_length: str | None) -> MagicMock:
    r = MagicMock()
    r.headers = {} if content_length is None else {"content-length": content_length}
    return r


def stored_files() -> list:
    return [p for p in settings.FILE_STORAGE_DIR.rglob("*") if p.is_file()]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body, content_length",
    [
        (b"hello world" * 90, None),
        (b"x" * 1000, "1000"),  # exactly at the cap
        (b"", None),
        (b"x" * 10, "not a number"),
    ],
)
async def test_an_upload_within_the_cap_is_kept_byte_for_byte_under_its_hash(body, content_length):
    books = settings.FILE_STORAGE_DIR / "books"
    with Staged(1000) as staged:
        await stage_upload(upload(body), staged, request(content_length))
        kept = staged.keep(books, f"{staged.digest}_1_b.epub")

    assert kept == books / f"{hashlib.sha256(body).hexdigest()[:12]}_1_b.epub"
    assert (kept.read_bytes(), staged.size) == (body, len(body))
    assert stored_files() == [kept]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body, content_length",
    [
        (b"x" * 1001, None),  # one byte over
        (b"x" * 10, "5000"),  # declared too large: refused before reading
        (b"x" * 5000, "100"),  # declared small, sends more
    ],
)
async def test_an_upload_over_the_cap_is_refused_and_leaves_nothing(body, content_length):
    with pytest.raises(HTTPException) as exc:
        with Staged(1000) as staged:
            await stage_upload(upload(body), staged, request(content_length))

    assert (exc.value.status_code, exc.value.detail) == (413, "Upload too large. Maximum size is 0 MB")
    assert stored_files() == []


def test_a_staged_upload_left_unkept_is_removed():
    with Staged(1000) as staged:
        staged.write(b"abc")
        staged.close()
        assert staged.path.read_bytes() == b"abc"

    assert stored_files() == []
