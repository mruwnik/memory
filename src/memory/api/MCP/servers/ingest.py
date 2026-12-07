"""MCP subserver: add arbitrary content (file/page/image) by URL or upload."""

import asyncio
import base64
import binascii
import contextlib
import logging
from collections import defaultdict

import httpx
from fastmcp import FastMCP

from memory.api import ingest_tokens
from memory.api.MCP.access import get_mcp_current_user, require_project_membership
from memory.api.MCP.visibility import require_scopes, visible_when
from memory.api.ingest import land_and_dispatch
from memory.common import ingest_routing, settings
from memory.common.db.connection import make_session
from memory.common.downloads import (
    DEFAULT_MAX_REDIRECTS,
    MIN_DOWNLOAD_RATE,
    download_seconds,
)
from memory.common.safe_http import (
    ResponseTooLarge,
    public_http_client,
    public_only_backend,
    stream_following_redirects,
)
from memory.common.scopes import SCOPE_INGEST
from memory.common.ssrf import UnsafeURLError

logger = logging.getLogger(__name__)

ingest_mcp = FastMCP("memory-ingest")

# Each URL ingest holds up to max_ingest_bytes in memory until it has landed,
# so only a few may run at once; the rest wait their turn. One per user at a
# time, so one caller's slow servers can't take every slot. Waits are short:
# slow servers can hold a slot for minutes, and queued callers would only
# pile up as open requests their clients have given up on.
URL_INGESTS = asyncio.Semaphore(2)
USER_URL_INGESTS: defaultdict[int | None, asyncio.Lock] = defaultdict(asyncio.Lock)
URL_SLOT_WAIT_SECONDS = 20.0
# After this, a fetch falling behind MIN_DOWNLOAD_RATE gives up its slot, so a
# slow server holds one for seconds rather than the whole deadline.
URL_RATE_GRACE_SECONDS = 10.0


@contextlib.asynccontextmanager
async def url_ingest_slot(user_id: int | None):
    async with contextlib.AsyncExitStack() as held:
        try:
            async with asyncio.timeout(URL_SLOT_WAIT_SECONDS):
                await held.enter_async_context(USER_URL_INGESTS[user_id])
                await held.enter_async_context(URL_INGESTS)
        except TimeoutError:
            raise ValueError(
                "URL ingest is busy; retry shortly, or download the file and call "
                "add_content without url or data for an upload URL."
            ) from None
        yield


async def fetch_url(url: str, max_bytes: int) -> tuple[str, bytes]:
    """``(content_type, body)`` of a public URL. Async with one deadline over
    the whole fetch, so a slow server holds neither the API's event loop nor
    the call past it, and a floor on the average rate once past the grace period."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        async with asyncio.timeout(download_seconds(max_bytes)):
            async with asyncio.timeout_at(started + URL_RATE_GRACE_SECONDS) as behind:
                async with public_http_client(
                    backend=public_only_backend(), max_response_bytes=max_bytes
                ) as client:
                    async with stream_following_redirects(
                        client, url, DEFAULT_MAX_REDIRECTS
                    ) as response:
                        response.raise_for_status()
                        chunks = []
                        received = 0
                        async for chunk in response.aiter_bytes():
                            chunks.append(chunk)
                            received += len(chunk)
                            behind.reschedule(
                                started
                                + URL_RATE_GRACE_SECONDS
                                + received / MIN_DOWNLOAD_RATE
                            )
                        return response.headers.get("content-type", ""), b"".join(
                            chunks
                        )
    except ResponseTooLarge:
        raise ValueError("URL content exceeds the maximum ingest size.")
    # InvalidURL and UnicodeError (IDNA): malformed caller URLs or Location headers.
    except (
        TimeoutError,
        httpx.HTTPError,
        httpx.InvalidURL,
        UnicodeError,
        UnsafeURLError,
    ):
        raise ValueError(f"Could not fetch url: {url}")


def land(content: bytes, intent: ingest_tokens.IngestTokenPayload) -> dict:
    """Blocks on hashing, the disk write, the DB and the Celery dispatch."""
    with make_session() as db:
        return land_and_dispatch(db, content=content, intent=intent).model_dump()


def upload_url_response(intent: ingest_tokens.IngestTokenPayload) -> dict:
    token = ingest_tokens.mint_token(intent)
    return {
        "status": "awaiting_upload",
        "upload_url": f"{settings.SERVER_URL}/ingest/upload?token={token}",
        "expires_in": settings.INGEST_TOKEN_TTL_SECONDS,
    }


@ingest_mcp.tool()
@visible_when(require_scopes(SCOPE_INGEST))
async def add_content(
    type: str,
    name: str,
    url: str | None = None,
    data: str | None = None,
    tags: list[str] | None = None,
    metadata: dict[str, str | int | float] | None = None,
    project_id: int | None = None,
) -> dict:
    """Add a file, web page, or image to the knowledge base.

    `type` is the expected MIME type of the bytes (e.g. "application/pdf",
    "image/png", "application/epub+zip"). The destination is chosen by
    inspecting the actual bytes, not by trusting `type`: ebooks (epub/mobi/fb2)
    become books, images become photos, and everything else (PDF, office docs,
    text, ...) a generic document. Generic documents whose content has no text
    extractor are stored but produce no embeddings, so they won't appear in
    semantic search (they remain fetchable by listing).

    Provide the content one of three ways:
      - `url`: the server fetches it. The fetched Content-Type must match
        `type` or the call fails.
      - `data`: base64-encoded bytes, inlined (only up to a size limit).
      - neither, or data over the limit: you receive a short-lived
        `upload_url` to PUT the bytes to. It takes one upload; if that
        fails, call add_content again for a new one.

    Args:
        type: Expected MIME type of the content.
        name: File/display name.
        url: Optional source URL to fetch.
        data: Optional base64-encoded content.
        tags: Organization tags.
        metadata: Arbitrary string/number key-values. Stored and made
            searchable on generic documents; a "title"/"author" key is used
            for books.
        project_id: Optional project to scope visibility. Requires membership
            in that project. If omitted, content is visible to its creator
            (and admins).
    """
    tags = tags or []
    metadata = metadata or {}
    if "/" not in ingest_routing.normalize_mime(type):
        raise ValueError(
            f"`type` must be a MIME type (e.g. 'application/pdf'), got {type!r}"
        )

    if url and data:
        raise ValueError("Provide either `url` or `data`, not both.")

    user = get_mcp_current_user()
    user_id = user and user.id

    if project_id is not None:
        # Authorize the write: a non-admin must be a member of the project, or
        # they could plant content into any project they don't belong to.
        require_project_membership(user, project_id)

    intent = ingest_tokens.IngestTokenPayload(
        user_id=user_id,
        type=type,
        filename=name,
        tags=tags,
        doc_metadata=dict(metadata),
        project_id=project_id,
        scopes=list(user.scopes) if user else [],
    )

    if url:
        async with url_ingest_slot(user_id):
            fetched_type, raw = await fetch_url(url, ingest_routing.max_ingest_bytes())
            norm_fetched = ingest_routing.normalize_mime(fetched_type)
            norm_declared = ingest_routing.normalize_mime(type)
            if norm_fetched and norm_fetched != norm_declared:
                raise ValueError(
                    f"URL content-type {norm_fetched!r} does not match declared type "
                    f"{norm_declared!r}"
                )
            return await asyncio.to_thread(land, raw, intent)

    if data:
        try:
            raw = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("`data` is not valid base64.")
        if len(raw) > settings.INGEST_INLINE_MAX_BYTES:
            return upload_url_response(intent)
        return await asyncio.to_thread(land, raw, intent)

    return upload_url_response(intent)
