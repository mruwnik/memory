"""Runner-level builtin tools: served natively by the model when it can, else locally."""

import asyncio
from dataclasses import dataclass, field
from typing import Protocol

from memory.common.downloads import DEFAULT_MAX_REDIRECTS as MAX_REDIRECTS
from memory.common.html_text import html_to_markdown
from memory.common.llms.tools import ToolDefinition
from memory.common.safe_http import (
    ResponseTooLarge,
    public_http_client,
    public_only_backend,
    stream_following_redirects,
)

WEB_SEARCH = ToolDefinition(
    name="web_search",
    description="Search the web. Returns result titles, URLs and snippets.",
    input_schema={
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "max_results": {"type": "integer", "minimum": 1, "maximum": 20},
        },
        "required": ["query"],
        "additionalProperties": False,
    },
)
WEB_FETCH = ToolDefinition(
    name="web_fetch",
    description="Fetch a public web page and return its content as markdown.",
    input_schema={
        "type": "object",
        "properties": {"url": {"type": "string"}},
        "required": ["url"],
        "additionalProperties": False,
    },
)
BUILTIN_DEFS = {t.name: t for t in (WEB_SEARCH, WEB_FETCH)}
MAX_FETCH_BYTES = 5 * 1024 * 1024
FETCH_DEADLINE_SEC = 30


class SearchBackend(Protocol):
    def search(self, query: str, max_results: int) -> list[dict[str, str]]: ...


def search_backend() -> SearchBackend | None:
    # No local backend ships until a provider without native search is added;
    # spec validation rejects web_search on such models meanwhile.
    return None


@dataclass
class Page:
    content_type: str = ""
    encoding: str | None = None
    body: bytearray = field(default_factory=bytearray)
    cut: str | None = None


async def read_page(url: str, page: Page) -> None:
    """Fill `page` from `url`. Every hop, redirects included, dials only the
    address the policy checked."""
    async with public_http_client(
        timeout=FETCH_DEADLINE_SEC,
        backend=public_only_backend(),
        max_response_bytes=MAX_FETCH_BYTES,
    ) as client:
        async with stream_following_redirects(client, url, MAX_REDIRECTS) as response:
            response.raise_for_status()
            page.content_type = response.headers.get("content-type", "")
            page.encoding = response.charset_encoding
            if not readable(page.content_type):
                return
            try:
                async for chunk in response.aiter_bytes():
                    page.body += chunk
            except ResponseTooLarge:
                page.cut = f"page larger than {MAX_FETCH_BYTES} bytes"


def readable(content_type: str) -> bool:
    return (
        "html" in content_type
        or content_type.startswith("text/")
        or "json" in content_type
    )


async def web_fetch(url: str) -> str:
    """Fetch a public page; private, loopback and metadata targets are refused, redirects included.

    One deadline covers connecting, headers, redirects and the body, so a
    server dripping bytes can't hold a run past it.
    """
    page = Page()
    try:
        async with asyncio.timeout(FETCH_DEADLINE_SEC):
            await read_page(url, page)
    except TimeoutError:
        page.cut = f"page took longer than {FETCH_DEADLINE_SEC}s"
    if page.content_type and not readable(page.content_type):
        return f"[unsupported content type: {page.content_type}]"
    text = bytes(page.body).decode(page.encoding or "utf-8", errors="replace")
    if "html" in page.content_type:
        text = await asyncio.to_thread(html_to_markdown, text)
    return text + (f"\n[truncated: {page.cut}]" if page.cut else "")
