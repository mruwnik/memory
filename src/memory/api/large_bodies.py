"""One process-wide budget for requests that hold a large body in memory.

Uploads are written to disk as they arrive, but multipart ones are first spooled
whole to tmpfs, of up to MAX_INGEST_BYTES each, and the api is a single process
with a 1G limit, so a few at once would OOM it. Upload routes take a slot before their body is
read or parsed and are refused with 503 when none is free; add_content's URL
fetches share the same slots. So that a few slow clients can't keep the slots
from everyone, a signed-in user holds at most one, and a body that hasn't
arrived by the time a slow but honest client would have sent it is cut off.
"""

import asyncio
import contextlib
from collections import defaultdict

from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from memory.api.body_limit import body_cap_for
from memory.common import settings
from memory.common.downloads import download_seconds

LARGE_BODY_PATHS = frozenset({"/ingest/upload", "/books/upload", "/photos/upload", "/reports/upload"})
LARGE_BODIES = asyncio.Semaphore(settings.API_LARGE_BODY_SLOTS)
USER_UPLOADS: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


def body_seconds(path: str) -> float:
    return download_seconds(body_cap_for(path))


def deadline_receive(receive: Receive, seconds: float) -> Receive:
    """``receive``, answering a disconnect once the body is overdue."""
    deadline = asyncio.get_running_loop().time() + seconds

    async def receive_by_deadline() -> Message:
        try:
            async with asyncio.timeout_at(deadline):
                return await receive()
        except TimeoutError:
            return {"type": "http.disconnect"}

    return receive_by_deadline


class LargeBodySlotMiddleware:
    """Hold a LARGE_BODIES slot, and the user's own, for the whole of each upload request."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] not in LARGE_BODY_PATHS:
            await self.app(scope, receive, send)
            return
        slots = LARGE_BODIES
        # Upload-token requests aren't signed in here; the deadline still bounds them.
        user_id = scope.get("state", {}).get("authenticated_user_id")
        own = USER_UPLOADS[user_id] if user_id is not None else contextlib.nullcontext()
        # Queued uploads would hold their connections and spooled bodies while waiting.
        if slots.locked() or (isinstance(own, asyncio.Lock) and own.locked()):
            await busy_response()(scope, receive, send)
            return
        async with slots, own:
            await self.app(scope, deadline_receive(receive, body_seconds(scope["path"])), send)


def busy_response() -> PlainTextResponse:
    # The client is still sending; closing tells it to stop.
    return PlainTextResponse(
        "Too many uploads in progress; retry shortly",
        status_code=503,
        headers={"Retry-After": "5", "Connection": "close"},
    )
