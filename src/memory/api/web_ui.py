"""Serves the built web UI at the root, behind every backend route."""

import pathlib
from collections.abc import Sequence

from starlette.datastructures import Headers, URL
from starlette.responses import FileResponse, RedirectResponse
from starlette.routing import BaseRoute, Match, Mount
from starlette.types import ASGIApp, Receive, Scope, Send

from memory.common import paths, settings

LEGACY_PREFIX = "/ui"
# The UI renders text from mail, chats, agents and web pages, and its tokens are
# readable from script, so the page may run only its own bundle and talk only to
# its own server. Images may be remote: Markdown loads them on a click.
UI_CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data: blob: https:",
        "connect-src 'self'",
        "frame-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
    ]
)
# Left at the start of a redirect target, these make it protocol-relative: another host.
UNSAFE_LEADING = "/\\" + "".join(map(chr, range(33)))


def is_backend_path(router: ASGIApp, scope: Scope) -> bool:
    """Whether any route answers ``scope``'s path, for any method."""
    return matches_any(getattr(router, "routes", []), scope)


def matches_any(routes: Sequence[BaseRoute], scope: Scope) -> bool:
    for route in routes:
        match, child = route.matches(scope)
        if match == Match.NONE:
            continue
        # The MCP app is mounted at the root, so a mount only counts if one of its routes matches.
        if isinstance(route, Mount) and route.routes:
            if matches_any(route.routes, {**scope, **child}):
                return True
            continue
        return True
    return False


def static_file(path: str) -> pathlib.Path | None:
    try:
        found = paths.validate_path_within_directory(settings.STATIC_DIR, path, require_exists=True)
    except ValueError:
        return None
    return found if found.is_file() else None


class WebUIMiddleware:
    """Gives unrouted GETs the UI's static files, and browser navigations its index.html.

    Runs outside authentication so logged-out visitors get the UI, which sends them
    to its login page. Anything a backend route answers, and every other request,
    passes through untouched, so API 401s and 404s stay as they are.
    """

    def __init__(self, app: ASGIApp, router: ASGIApp) -> None:
        self.app = app
        self.router = router

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in ("GET", "HEAD"):
            return await self.app(scope, receive, send)

        path = scope["path"]
        if path == LEGACY_PREFIX or path.startswith(LEGACY_PREFIX + "/"):
            # Temporary, so a rollback to a release that serves /ui isn't stuck behind cached redirects.
            rest = path.removeprefix(LEGACY_PREFIX).lstrip(UNSAFE_LEADING)
            target = URL(path="/" + rest, query=URL(scope=scope).query)
            return await RedirectResponse(str(target), status_code=307)(scope, receive, send)

        # Walking the route table is the costly check, so most API calls skip it.
        found = static_file(path)
        wants_page = "text/html" in Headers(scope=scope).get("accept", "")
        if not (found or wants_page) or is_backend_path(self.router, scope):
            return await self.app(scope, receive, send)
        page = found or settings.STATIC_DIR / "index.html"
        headers = {"Content-Security-Policy": UI_CSP} if page.suffix == ".html" else None
        await FileResponse(page, headers=headers)(scope, receive, send)
