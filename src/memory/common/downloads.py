"""Bounded streaming downloads with public-only, dial-time address checks."""

import logging
import pathlib
import time
import uuid
from contextlib import contextmanager
from typing import Iterator, Literal, Mapping, overload

import httpx

from memory.common.one_line_logs import log_url
from memory.common.safe_http import public_sync_http_client
from memory.common.ssrf import UnsafeURLError

logger = logging.getLogger(__name__)

# Enough for legitimate chains (http -> https -> canonical) and short enough to bound work.
DEFAULT_MAX_REDIRECTS = 5

# Dropped when a redirect changes scheme, host or port. Stricter than httpx,
# which keeps Authorization across an http -> https upgrade and never drops
# Proxy-Authorization: an attacker-controlled hop should never see a credential.
SENSITIVE_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})


def _content_length_exceeds_cap(
    headers: Mapping[str, str], max_bytes: int, url: str
) -> bool:
    """Return True if the server-supplied Content-Length exceeds ``max_bytes``.

    Returning True is a fast-fail before we read any body bytes. Returning
    False does NOT mean the body is small — many servers omit
    Content-Length entirely or lie about it. The streaming loop is the
    real enforcement.
    """
    cl = headers.get("Content-Length")
    if cl is None:
        return False
    try:
        size = int(cl)
    except ValueError:
        return False
    if size > max_bytes:
        logger.warning(
            "Download from %s aborted: Content-Length %d exceeds cap %d",
            log_url(url),
            size,
            max_bytes,
        )
        return True
    return False


def origin(url: httpx.URL) -> tuple[str, str, int | None]:
    return url.scheme, url.host, url.port


def send_get(client: httpx.Client, url: str, headers: Mapping[str, str]) -> httpx.Response:
    # httpx parses the URL, and a redirect's Location, only when it sends
    try:
        return client.send(client.build_request("GET", url, headers=headers), stream=True)
    except (httpx.InvalidURL, UnicodeError) as e:
        raise UnsafeURLError(f"invalid URL ({type(e).__name__})") from e


@contextmanager
def safe_stream(
    url: str, *, headers: Mapping[str, str] | None = None, timeout: float = 30.0
) -> Iterator[httpx.Response]:
    """GET ``url`` as a stream, following up to DEFAULT_MAX_REDIRECTS redirects.

    Every hop dials through the public-only transport, which checks the
    address it connects to, and credentials don't follow a hop to another origin.

    Raises:
        UnsafeURLError: a hop's URL can't be encoded or its address is refused, or too many redirects.
        httpx.HTTPError: the request failed, including a redirect whose Location doesn't parse.
    """
    sent = dict(headers or {})
    with public_sync_http_client(timeout=timeout) as client:
        for _ in range(DEFAULT_MAX_REDIRECTS + 1):
            response = send_get(client, url, sent)
            try:
                if not (response.is_redirect and "location" in response.headers):
                    yield response
                    return
                next_url = response.url.join(response.headers["location"])
                if origin(next_url) != origin(response.url):
                    sent = {k: v for k, v in sent.items() if k.lower() not in SENSITIVE_HEADERS}
                url = str(next_url)
            finally:
                response.close()
    raise UnsafeURLError(f"more than {DEFAULT_MAX_REDIRECTS} redirects")


# A web page or feed: far more than any real one, little enough to hold in memory.
MAX_PAGE_BYTES = 10 * 1024 * 1024
MAX_PAGE_SECONDS = 60.0


class ResponseTooLarge(httpx.HTTPError):
    pass


class ResponseTooSlow(httpx.HTTPError):
    pass


def safe_get(
    url: str,
    *,
    timeout: float = 30.0,
    max_bytes: int = MAX_PAGE_BYTES,
    max_seconds: float = MAX_PAGE_SECONDS,
) -> httpx.Response:
    """``safe_stream`` read to the end, returned with its body readable.

    Raises ``ResponseTooLarge`` past ``max_bytes`` and ``ResponseTooSlow`` past
    ``max_seconds`` in all, both ``httpx.HTTPError``s, so a huge or trickling
    page can't hold a worker.
    """
    deadline = time.monotonic() + max_seconds
    with safe_stream(url, timeout=min(timeout, max_seconds)) as response:
        if _content_length_exceeds_cap(response.headers, max_bytes, url):
            raise ResponseTooLarge(f"over {max_bytes} bytes")
        chunks: list[bytes] = []
        size = 0
        # No chunk size: httpx would hold a trickle back until a full chunk, past the deadline.
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > max_bytes:
                raise ResponseTooLarge(f"over {max_bytes} bytes")
            if time.monotonic() > deadline:
                raise ResponseTooSlow(f"took over {max_seconds:g}s")
            chunks.append(chunk)
        # The body is decoded already, so the copy mustn't claim an encoding or length.
        headers = [
            (k, v) for k, v in response.headers.multi_items()
            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
        ]
        return httpx.Response(
            response.status_code, headers=headers, content=b"".join(chunks), request=response.request
        )


@overload
def stream_download_to_bytes(
    url: str,
    max_bytes: int,
    *,
    headers: Mapping[str, str] | None = ...,
    timeout: float = ...,
    return_content_type: Literal[False] = False,
) -> bytes | None: ...


@overload
def stream_download_to_bytes(
    url: str,
    max_bytes: int,
    *,
    headers: Mapping[str, str] | None = ...,
    timeout: float = ...,
    return_content_type: Literal[True],
) -> tuple[str | None, bytes | None]: ...


def stream_download_to_bytes(
    url: str,
    max_bytes: int,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 30.0,
    return_content_type: bool = False,
) -> bytes | None | tuple[str | None, bytes | None]:
    """GET ``url`` and return the body, or None if it exceeds ``max_bytes``.

    Streams the response so peak RAM use is at most ``max_bytes`` plus
    one chunk. Pre-checks ``Content-Length`` so an obviously-too-big file
    is rejected before any body bytes are read. Redirects are followed as
    :func:`safe_stream` does.

    When ``return_content_type=True``, returns ``(content_type, body)``
    where ``content_type`` is the value of the response ``Content-Type``
    header (or ``None`` if absent), and ``body`` is the bytes (or ``None``
    on failure). When ``return_content_type=False`` (default), returns
    the body bytes or ``None`` on failure — the existing behaviour.

    ``timeout`` bounds each read and :func:`download_seconds` the whole download.
    """
    deadline = time.monotonic() + download_seconds(max_bytes)
    try:
        with safe_stream(url, headers=headers, timeout=timeout) as response:
            response.raise_for_status()

            content_type: str | None = response.headers.get("content-type")

            if _content_length_exceeds_cap(response.headers, max_bytes, url):
                return (content_type, None) if return_content_type else None

            chunks: list[bytes] = []
            size = 0
            # No chunk size: httpx would hold a trickle back until a full chunk, past the deadline.
            for chunk in response.iter_bytes():
                if not chunk:
                    continue
                size += len(chunk)
                if size > max_bytes:
                    logger.warning(
                        "Download from %s aborted: streamed bytes exceeded cap %d",
                        log_url(url),
                        max_bytes,
                    )
                    return (content_type, None) if return_content_type else None
                if time.monotonic() > deadline:
                    logger.warning("Download from %s aborted: took longer than its time cap", log_url(url))
                    return (content_type, None) if return_content_type else None
                chunks.append(chunk)
            body = b"".join(chunks)
            return (content_type, body) if return_content_type else body
    except UnsafeURLError as e:
        logger.warning("Refusing to download %s: %s", log_url(url), e)
        return (None, None) if return_content_type else None
    except httpx.HTTPError as e:
        logger.warning("Failed to download %s: %s", log_url(url), type(e).__name__)
        return (None, None) if return_content_type else None


# Bytes per second (1 Mbit/s): the slowest link a full-size download must still finish on.
MIN_DOWNLOAD_RATE = 125_000


def download_seconds(max_bytes: int) -> float:
    """How long a download of up to ``max_bytes`` may take in all."""
    return max(300.0, max_bytes / MIN_DOWNLOAD_RATE)


def stream_download_to_path(
    url: str,
    destination: pathlib.Path,
    max_bytes: int,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 30.0,
    max_seconds: float | None = None,
) -> bool:
    """Stream ``url`` to ``destination``. Returns True on success.

    ``timeout`` bounds each read; ``max_seconds`` the whole download (by
    default long enough for ``max_bytes`` at ``MIN_DOWNLOAD_RATE``), so a
    server trickling bytes can't hold a worker (or the caller's state) open.

    The body goes to a temporary file beside it, moved into place only once
    complete, so a failure leaves no partial file and never removes one a
    previous download wrote. The destination's parent directory is created
    if it doesn't exist. Redirects are followed as :func:`safe_stream` does.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.part")
    seconds = max_seconds or download_seconds(max_bytes)
    deadline = time.monotonic() + seconds
    try:
        # One stalled read can't outlast the whole download's budget.
        with safe_stream(url, headers=headers, timeout=min(timeout, seconds)) as response:
            response.raise_for_status()

            if _content_length_exceeds_cap(response.headers, max_bytes, url):
                return False

            if not _write_streaming(partial, response.iter_bytes(), max_bytes, url, deadline):
                return False
        partial.replace(destination)
        return True
    except UnsafeURLError as e:
        logger.warning("Refusing to download %s: %s", log_url(url), e)
        return False
    except httpx.HTTPError as e:
        logger.warning("Failed to download %s: %s", log_url(url), type(e).__name__)
        return False
    finally:
        partial.unlink(missing_ok=True)


def _write_streaming(
    destination: pathlib.Path,
    chunks,
    max_bytes: int,
    url: str,
    deadline: float,
) -> bool:
    """Write a chunk iterator to ``destination`` with a hard size cap, until
    the ``time.monotonic`` deadline.

    Cleans up the partial file if a cap is exceeded so callers always
    see either a complete file (returns True) or no file at all (returns
    False). Internal helper — not part of the public API.
    """
    downloaded = 0
    with destination.open("wb") as f:
        for chunk in chunks:
            if not chunk:
                continue
            downloaded += len(chunk)
            if downloaded > max_bytes:
                logger.warning(
                    "Download from %s aborted: streamed bytes exceeded cap %d",
                    log_url(url),
                    max_bytes,
                )
                f.close()
                destination.unlink(missing_ok=True)
                return False
            if time.monotonic() > deadline:
                logger.warning("Download from %s aborted: took longer than its time cap", log_url(url))
                f.close()
                destination.unlink(missing_ok=True)
                return False
            f.write(chunk)
    return True
