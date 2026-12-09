"""Content-based routing for the add_content tool.

The destination bucket is decided by inspecting the actual bytes, not by
trusting the caller's declared MIME type — a file mislabelled as an ebook (or
a PDF mislabelled as epub) would otherwise be ingested as the wrong kind of
item. Routing therefore happens once the upload is on disk (in
``land_and_dispatch``); the upload-URL mint path, which has no bytes yet, just
uses ``max_ingest_bytes()`` as the read cap and routes when the bytes arrive.

Rules, in order:
  1. image (PIL can decode it, or declared image/*)      -> Photo
  2. EPUB or MOBI/AZW header                              -> Book
  3. anything else, PDFs included                         -> MiscDoc
"""

import pathlib
from dataclasses import dataclass
from typing import IO

from PIL import Image

from memory.common import settings
from memory.common.images import open_image
from memory.common.celery_app import SYNC_BOOK, SYNC_MISC_DOC, SYNC_PHOTO
from memory.common.file_magic import MOBI_SIGNATURE, palmdb_signature


@dataclass(frozen=True)
class BucketSpec:
    name: str  # "book" | "image" | "misc"
    task_name: str
    storage_dir: pathlib.Path
    max_bytes: int
    dedupe_field: str  # "file_path" | "sha256"


def book_spec() -> BucketSpec:
    return BucketSpec(
        "book", SYNC_BOOK, settings.EBOOK_STORAGE_DIR, settings.MAX_BOOK_UPLOAD_BYTES, "file_path"
    )


def image_spec() -> BucketSpec:
    return BucketSpec(
        "image", SYNC_PHOTO, settings.PHOTO_STORAGE_DIR, settings.MAX_PHOTO_UPLOAD_BYTES, "sha256"
    )


def misc_spec() -> BucketSpec:
    return BucketSpec(
        "misc", SYNC_MISC_DOC, settings.MISC_STORAGE_DIR, settings.MAX_MISC_UPLOAD_BYTES, "sha256"
    )


def normalize_mime(mime: str) -> str:
    """Lowercase and strip any ``; charset=...`` parameter."""
    return (mime or "").split(";", 1)[0].strip().lower()


def is_image_file(source: pathlib.Path | IO[bytes]) -> bool:
    """True if PIL can decode the file as an image.

    An oversized image (decompression bomb) is still an image: report it as
    one so it routes to the Photo task rather than falling through to the book
    parser. The decode itself is guarded downstream (it fails the item instead
    of OOM-ing the worker).
    """
    try:
        with open_image(source) as im:
            im.verify()
        return True
    except Image.DecompressionBombError:
        return True
    except Exception:
        return False


EPUB_MIMETYPE = b"application/epub+zip"


def is_epub(content: bytes) -> bool:
    """An EPUB is a zip whose first entry is an uncompressed ``mimetype`` file
    holding ``application/epub+zip`` (EPUB OCF), so its local header says so."""
    return (
        content.startswith(b"PK\x03\x04")
        and content[30:38] == b"mimetype"
        and content[38:38 + len(EPUB_MIMETYPE)] == EPUB_MIMETYPE
    )


def is_ebook_bytes(content: bytes) -> bool:
    """True if the bytes start like an EPUB or a MOBI/AZW book.

    Decided from the header alone: opening the document with PyMuPDF lays out
    every chapter, unbounded in time and memory, and this runs in the API.
    The book worker does the parsing.
    """
    return is_epub(content) or palmdb_signature(content) == MOBI_SIGNATURE


# Enough for an EPUB's mimetype entry and a PalmDB type field.
HEADER_BYTES = 128


def detect_bucket(declared_type: str, path: pathlib.Path) -> BucketSpec:
    """Pick the ingestion bucket by inspecting the file at ``path``.

    ``declared_type`` only fast-paths the image case (and is later stored as
    the MiscDoc mime); it never forces book/misc routing.
    """
    if normalize_mime(declared_type).startswith("image/") or is_image_file(path):
        return image_spec()
    with path.open("rb") as f:
        head = f.read(HEADER_BYTES)
    if is_ebook_bytes(head):
        return book_spec()
    return misc_spec()


def max_ingest_bytes() -> int:
    """Upper bound for reading bytes before the bucket (and its specific cap)
    is known — the largest of the per-bucket caps."""
    return max(
        settings.MAX_BOOK_UPLOAD_BYTES,
        settings.MAX_PHOTO_UPLOAD_BYTES,
        settings.MAX_MISC_UPLOAD_BYTES,
    )
