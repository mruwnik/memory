import io
import hashlib
import logging
import mimetypes
import pathlib
from datetime import datetime
from typing import Callable, cast
from urllib.parse import urlparse

from dateutil import parser as dateutil_parser

import feedparser
import httpx

from memory.common import instance_settings, paths, settings
from memory.common.db.connection import make_session
from memory.common.db.models import Comic, clean_filename
from memory.common.one_line_logs import log_url
from memory.common.downloads import safe_get, stream_download_to_bytes
from memory.common.ssrf import UnsafeURLError
from memory.parsers import comics
from memory.common.celery_app import (
    app,
    SYNC_ALL_COMICS,
    SYNC_COMIC,
    SYNC_SMBC,
    SYNC_XKCD,
)
from memory.common.content_processing import (
    check_content_exists,
    create_content_hash,
    process_content_item,
)
from memory.common.jobs import tracked_task

logger = logging.getLogger(__name__)

BASE_SMBC_URL = "https://www.smbc-comics.com/"
SMBC_RSS_URL = "https://www.smbc-comics.com/comic/rss"

BASE_XKCD_URL = "https://xkcd.com/"
XKCD_RSS_URL = "https://xkcd.com/atom.xml"

# Hard cap on comic image size (10 MB). XKCD/SMBC comics are typically
# well under 1 MB; this is a DoS guard for attacker-controlled image URLs.
MAX_COMIC_IMAGE_SIZE = 10 * 1024 * 1024

COMIC_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})


def comic_image_path(image_url: str, author: str, title: str) -> pathlib.Path | None:
    """Where a comic's image is stored: ``<author>/<title>_<url hash><ext>`` under
    COMIC_STORAGE_DIR, or None when the URL's path has no image extension. Cleaned
    titles collide (a shared prefix, a non-Latin title), so the image URL keeps
    each comic's file its own."""
    extension = pathlib.PurePosixPath(urlparse(image_url).path).suffix.lower()
    if extension not in COMIC_IMAGE_EXTENSIONS:
        return None
    url_hash = hashlib.sha256(image_url.encode()).hexdigest()[:12]
    name = f"{clean_filename(author) or 'unknown'}/{clean_filename(title) or 'untitled'}_{url_hash}{extension}"
    return paths.validate_path_within_directory(settings.COMIC_STORAGE_DIR, name)


def find_new_urls(base_url: str, rss_url: str) -> set[str]:
    try:
        # Pre-fetch RSS content to avoid feedparser making direct requests
        # This provides better control over timeouts and avoids potential XXE issues.
        # ``safe_get`` validates the URL against SSRF policy and revalidates
        # each redirect target.
        response = safe_get(rss_url, timeout=30)
        response.raise_for_status()
        # A stream, because feedparser opens bytes that name a file path.
        feed = feedparser.parse(io.BytesIO(response.content))
    except UnsafeURLError:
        logger.exception("Refusing to fetch an unsafe comic RSS URL")
        return set()
    except httpx.HTTPError:
        logger.exception("Failed to fetch a comic RSS feed")
        return set()
    except Exception:
        logger.exception("Failed to parse a comic RSS feed")
        return set()

    urls = {cast(str, item.get("link") or item.get("id")) for item in feed.entries}
    urls = {url for url in urls if url}

    with make_session() as session:
        known = {
            c.url
            for c in session.query(Comic.url).filter(
                Comic.author == base_url,
                Comic.url.in_(urls),
            )
        }

    return cast(set[str], urls - known)


def fetch_new_comics(
    base_url: str, rss_url: str, parser: Callable[[str], comics.ComicInfo]
) -> set[str]:
    """Queue each new comic the feed lists; returns the URLs queued. A page that
    fails to parse, or has no image to store, is skipped: the feed offers it
    again until it drops off."""
    queued = set()
    for url in find_new_urls(base_url, rss_url):
        try:
            info = parser(url)
            data = info | {"author": base_url, "url": url}
            storable = comic_image_path(info["image_url"], base_url, info["title"]) is not None
        except Exception:
            logger.exception("Failed to parse a comic page")
            continue
        if not storable:
            logger.info("Comic page has no image to store")
            continue
        sync_comic.delay(**data)
        queued.add(url)
    return queued


@app.task(name=SYNC_COMIC)
@tracked_task
def sync_comic(
    url: str,
    image_url: str,
    title: str,
    author: str,
    published_date: datetime | str | None = None,
):
    """Synchronize a comic from a URL."""
    logger.info(f"syncing comic {log_url(url)}")
    if isinstance(published_date, str):
        # Treat blank/whitespace strings as missing — Postgres rejects "" on
        # a DateTime column. Only parse non-empty values.
        stripped = published_date.strip()
        published_date = dateutil_parser.parse(stripped) if stripped else None
    with make_session() as session:
        existing_comic = check_content_exists(session, Comic, url=url)
        if existing_comic:
            return {"status": "already_exists", "comic_id": existing_comic.id}

    filename = comic_image_path(image_url, author, title)
    if filename is None:
        return {"status": "failed", "error": f"Not an image URL: {image_url}"}
    mime_type = mimetypes.guess_type(filename.name)[0]

    # ``stream_download_to_bytes`` validates the URL against SSRF, caps body
    # size, and revalidates each redirect hop. ``image_url`` is parsed from
    # third-party comic pages — attacker-influenceable.
    image_bytes = stream_download_to_bytes(
        image_url, max_bytes=MAX_COMIC_IMAGE_SIZE, timeout=30
    )
    if image_bytes is None:
        return {
            "status": "failed",
            "error": f"Failed to download image: {image_url}",
        }

    filename.parent.mkdir(parents=True, exist_ok=True)
    filename.write_bytes(image_bytes)

    comic = Comic(
        title=title,
        url=url,
        published=published_date,
        author=author,
        filename=paths.to_db_filename(filename),
        mime_type=mime_type,
        size=len(image_bytes),
        sha256=create_content_hash(f"{image_url}{published_date}"),
        tags={"comic", author},
        modality="comic",
    )

    with make_session() as session:
        return process_content_item(comic, session)


@app.task(name=SYNC_SMBC)
@tracked_task
def sync_smbc() -> set[str]:
    """Synchronize SMBC comics from RSS feed."""
    return fetch_new_comics(BASE_SMBC_URL, SMBC_RSS_URL, comics.extract_smbc)


@app.task(name=SYNC_XKCD)
@tracked_task
def sync_xkcd() -> set[str]:
    """Synchronize XKCD comics from RSS feed."""
    return fetch_new_comics(BASE_XKCD_URL, XKCD_RSS_URL, comics.extract_xkcd)


@app.task(name=SYNC_ALL_COMICS)
@tracked_task
def sync_all_comics():
    """Synchronize all comics, once an admin has turned comics on."""
    if not instance_settings.value(instance_settings.SYNC_COMICS):
        return {"status": "disabled"}
    sync_smbc.delay()
    sync_xkcd.delay()
    return {"status": "dispatched", "sources": ["smbc", "xkcd"]}


@app.task(name="memory.workers.tasks.comic.full_sync_comic")
@tracked_task
def trigger_comic_sync():
    def prev_smbc_comic(url: str) -> str | None:
        from bs4 import BeautifulSoup

        # SSRF-safe fetch — `url` walks the smbc-comics.com chain but the
        # parsed `cc-prev` link can in principle redirect anywhere.
        response = safe_get(url, timeout=30)
        soup = BeautifulSoup(response.text, "html.parser")
        if link := soup.find("a", attrs={"class": "cc-prev"}):
            return link.attrs["href"]  # pyright: ignore[reportReturnType]
        return None

    next_url = "https://www.smbc-comics.com"
    urls = []
    max_iterations = 10000  # Prevent infinite loop on malformed links
    logger.info(f"syncing {log_url(next_url)}")
    while (next_url := prev_smbc_comic(next_url)) and len(urls) < max_iterations:
        if len(urls) % 10 == 0:
            logger.info(f"got {len(urls)}")
        try:
            data = comics.extract_smbc(next_url) | {
                "author": "https://www.smbc-comics.com/"
            }
            sync_comic.delay(**data)
        except Exception:
            logger.exception(f"failed to sync SMBC comic {len(urls)}")
        urls.append(next_url)

    logger.info(f"syncing {log_url(BASE_XKCD_URL)}")
    for i in range(1, 308):
        if i % 10 == 0:
            logger.info(f"got {i}")
        url = f"{BASE_XKCD_URL}/{i}"
        try:
            data = comics.extract_xkcd(url) | {"author": "https://xkcd.com/"}
            sync_comic.delay(**data)
        except Exception:
            logger.exception(f"failed to sync xkcd comic {i}")
