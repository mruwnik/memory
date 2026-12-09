"""Take a request body under a hard size cap: buffered, for webhooks and
transcripts that need the bytes, or staged to disk as it arrives, for uploads.
"""

import hashlib
import pathlib
import shutil
import uuid
from typing import BinaryIO

from fastapi import HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from starlette.requests import Request

from memory.common import settings

UPLOAD_READ_CHUNK = 1024 * 1024


def too_large_detail(cap_bytes: int) -> str:
    return f"Upload too large. Maximum size is {cap_bytes // (1024 * 1024)} MB"


def refuse_declared_oversize(request: Request | None, cap_bytes: int) -> None:
    """413 a client whose declared Content-Length is over the cap, before reading anything."""
    declared = request.headers.get("content-length") if request is not None else None
    if declared and declared.isdigit() and int(declared) > cap_bytes:
        raise HTTPException(status_code=413, detail=too_large_detail(cap_bytes))


class Staged:
    """An upload written to a file under FILE_STORAGE_DIR/incoming as it arrives,
    hashed and counted on the way, and refused with 413 once past `cap_bytes`.
    Removed on leaving the `with` block unless kept."""

    def __init__(self, cap_bytes: int):
        self.cap_bytes = cap_bytes
        incoming = settings.FILE_STORAGE_DIR / "incoming"
        incoming.mkdir(parents=True, exist_ok=True)
        self.path = incoming / uuid.uuid4().hex
        self.file = self.path.open("xb")
        self.size = 0
        self.sha256 = hashlib.sha256()

    def __enter__(self) -> "Staged":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()
        self.path.unlink(missing_ok=True)

    def write(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if self.size > self.cap_bytes:
            raise HTTPException(status_code=413, detail=too_large_detail(self.cap_bytes))
        self.sha256.update(chunk)
        self.file.write(chunk)

    def close(self) -> None:
        self.file.close()

    @property
    def digest(self) -> str:
        """The content hash prefix stored file names start with."""
        return self.sha256.hexdigest()[:12]

    def keep(self, directory: pathlib.Path, name: str) -> pathlib.Path:
        """Move the finished file to `directory`/`name`, replacing any file there."""
        self.close()
        directory.mkdir(parents=True, exist_ok=True)
        # The storage dirs may each be on their own volume, where a rename can't reach.
        return pathlib.Path(shutil.move(self.path, directory / name))


def copy_into(source: BinaryIO, staged: Staged) -> None:
    while chunk := source.read(UPLOAD_READ_CHUNK):
        staged.write(chunk)
    staged.close()


async def stage_upload(upload: UploadFile, staged: Staged, request: Request | None = None) -> None:
    """Copy a multipart file, which Starlette has already spooled, into `staged`."""
    refuse_declared_oversize(request, staged.cap_bytes)
    await run_in_threadpool(copy_into, upload.file, staged)


async def stage_request_body(request: Request, staged: Staged) -> None:
    refuse_declared_oversize(request, staged.cap_bytes)
    async for chunk in request.stream():
        await run_in_threadpool(staged.write, chunk)
    staged.close()


async def read_request_body_with_cap(request: Request, cap_bytes: int) -> bytes:
    """Buffer the full request body, refusing to exceed ``cap_bytes``.

    Cheap pre-check on the declared Content-Length rejects an honestly-too-large
    client before any bytes are read; the running total then catches chunked
    uploads and Content-Length-lying clients. Peak memory is bounded by
    ``cap_bytes`` (plus a transient join), not by the chunk size.
    """
    refuse_declared_oversize(request, cap_bytes)
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > cap_bytes:
            raise HTTPException(status_code=413, detail=too_large_detail(cap_bytes))
        chunks.append(chunk)
    return b"".join(chunks)
