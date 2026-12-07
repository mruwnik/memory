"""Bounded streaming downloads with public-only, dial-time address checks."""

import logging
import pathlib
import time
import uuid
from typing import Any, Iterator, Literal, Mapping, overload
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import requests
from requests.structures import CaseInsensitiveDict
import httpx

from memory.common.safe_http import public_sync_http_client

from memory.common.ssrf import UnsafeURLError, validate_public_url

logger = logging.getLogger(__name__)

# HTTP status codes that indicate a redirect with a Location header. We
# follow these manually so we can re-run SSRF validation on each hop.
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})

# Cap manual redirects to match requests' default. Five is enough for
# legitimate redirect chains (e.g. http→https→canonical) and short
# enough to bound work.
DEFAULT_MAX_REDIRECTS = 5

# Default chunk size for streaming. 64 KiB is a reasonable trade-off
# between syscall overhead and burst RAM. 8 KiB (the previous helpers'
# default) is fine too; bigger chunks just mean fewer syscalls.
_CHUNK_SIZE = 64 * 1024

# Header names that must be stripped on cross-host redirects to mirror
# the credential-leak defence built into ``requests.Session.rebuild_auth``
# (and also drop ``Cookie``, which the bare ``requests.get`` path does
# not auto-protect because the cookie jar lives on ``Session``). Stored
# lowercase for case-insensitive matching.
_SENSITIVE_REDIRECT_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "cookie"}
)


def _content_length_exceeds_cap(
    headers: Mapping[str, str], max_bytes: int, url: str
) -> bool:
    """Return True if the server-supplied Content-Length exceeds ``max_bytes``.

    Returning True is a fast-fail before we read any body bytes. Returning
    False does NOT mean the body is small — many servers omit
    Content-Length entirely or lie about it. The streaming loop is the
    real enforcement.
    """
    cl = headers.get("Content-Length") or headers.get("content-length")
    if cl is None:
        return False
    try:
        size = int(cl)
    except ValueError:
        return False
    if size > max_bytes:
        logger.warning(
            "Download from %s aborted: Content-Length %d exceeds cap %d",
            url,
            size,
            max_bytes,
        )
        return True
    return False


def _is_cross_host_redirect(old_url: str, new_url: str) -> bool:
    """Return True if a hop should be treated as cross-origin for header purposes.

    Comparison is on ``(scheme, hostname, port)`` — we strip on any of
    the three changing. This is stricter than ``requests``'s
    ``Session.should_strip_auth`` (which keeps headers across the common
    ``http`` → ``https`` upgrade on default ports) but the conservative
    side is the safe side: we'd rather force a caller to re-supply a
    header than silently leak it through a same-host scheme/port flip
    that an attacker controls. Hostname comparison is case-insensitive.
    """
    old = urlparse(old_url)
    new = urlparse(new_url)
    old_host = (old.hostname or "").lower()
    new_host = (new.hostname or "").lower()
    return (
        old.scheme != new.scheme
        or old_host != new_host
        or old.port != new.port
    )


def canonicalize_url_for_loop_detection(url: str) -> str:
    """Return a canonical form of ``url`` for redirect-loop equality checks.

    Two URLs that the wire-level dial would treat as the same target should
    compare equal here, even if the textual forms differ. This closes
    classes of "redirect chain that escapes the visited-set membership
    check but is functionally a loop":

    * **Scheme / host case** — ``HTTPS://Host.Example/x`` and
      ``https://host.example/x`` both end up at the same host. Lowercased.
    * **Fragments** — ``#anchor`` is never sent on the wire, so two URLs
      that differ only in fragment dial the same target. Stripped.
    * **Query-parameter ordering** — ``?a=1&b=2`` and ``?b=2&a=1`` are
      semantically equivalent on most servers and the standard library's
      own ``parse_qsl``/``urlencode`` round-trip. Sorted by ``(key, value)``
      so equivalent orderings collapse.

    NOT collapsed:
    * Trailing-slash differences — ``/foo`` vs ``/foo/`` route to
      different resources on a strict server. Treating them as equal
      would create false-positive loop detections. The
      ``DEFAULT_MAX_REDIRECTS`` cap is the real defence; loop detection
      is a courtesy that kicks in earlier when the chain genuinely loops.
    * Percent-encoding — ``%2f`` vs ``/`` is intentionally significant on
      some servers; we don't second-guess.

    The function is exported so tests can pin the canonicalization
    invariants directly.
    """
    parsed = urlparse(url)
    # Sort (key, value) pairs so the order doesn't matter; keep_blank_values
    # so ``?x=`` round-trips faithfully.
    sorted_query = urlencode(
        sorted(parse_qsl(parsed.query, keep_blank_values=True))
    )
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path,
            parsed.params,
            sorted_query,
            "",  # drop fragment
        )
    )


def _strip_sensitive_headers(
    headers: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Return a copy of ``headers`` with auth-like names removed.

    Match is case-insensitive against
    :data:`_SENSITIVE_REDIRECT_HEADERS`. Returns ``None`` unchanged so
    callers can keep the ``headers=None`` no-op shape.
    """
    if headers is None:
        return None
    return {
        k: v
        for k, v in headers.items()
        if k.lower() not in _SENSITIVE_REDIRECT_HEADERS
    }


def _follow_redirect(
    response: requests.Response,
    current_url: str,
    visited: set[str],
    kwargs: dict[str, Any],
) -> str | None:
    """Process one redirect hop. Returns the next URL or ``None`` if the
    response is terminal (no ``Location`` header).

    Side effect: if the next-hop URL is cross-host (different scheme,
    hostname, or port), ``kwargs['headers']`` is overwritten with a
    sensitive-headers-stripped copy. We mutate ``kwargs`` rather than
    threading headers in and out separately because ``safe_get``
    already owns the dict and the alternative ("return both, caller
    writes back") would just relocate the same write.

    Raises:
        UnsafeURLError: redirect loop (canonicalised), or redirect
            target failed :func:`validate_public_url`.
    """
    location = response.headers.get("Location")
    if not location:
        return None

    # Drain/close the redirect response before issuing the next request
    # so the connection can be returned to the pool.
    response.close()

    next_url = urljoin(current_url, location)
    next_canonical = canonicalize_url_for_loop_detection(next_url)
    if next_canonical in visited:
        raise UnsafeURLError(f"Redirect loop detected at {next_url}")
    visited.add(next_canonical)

    # Always validate redirect targets — that is the entire purpose.
    # The attacker controls the Location header even when the initial
    # URL was clean.
    validate_public_url(next_url)

    # Drop credential-shaped headers before the cross-host next-hop.
    # We do this AFTER URL validation so a same-host 302 (the common
    # case) keeps every header untouched.
    if _is_cross_host_redirect(current_url, next_url):
        kwargs.pop("auth", None)
        kwargs.pop("cookies", None)
        stripped = _strip_sensitive_headers(kwargs.get("headers"))
        if stripped != kwargs.get("headers"):
            logger.info(
                "Stripping sensitive headers on cross-host redirect: %s -> %s",
                current_url,
                next_url,
            )
            kwargs["headers"] = stripped

    return next_url


class DownloadResponse(requests.Response):
    """Requests-compatible response owning the checked HTTP client's lifetime."""

    def __init__(self, response: httpx.Response, client: httpx.Client):
        super().__init__()
        self.response = response
        # requests.Response.content reads nothing while raw is None; raw is the
        # httpx.Response, so only iter_content below may read from it.
        self.raw = response
        self.client = client
        self.status_code = response.status_code
        self.headers = CaseInsensitiveDict(response.headers)
        self.url = str(response.url)
        self.encoding = response.encoding

    @overload
    def iter_content(
        self, chunk_size: int | None = 1, decode_unicode: Literal[False] = False
    ) -> Iterator[bytes]: ...
    @overload
    def iter_content(
        self, chunk_size: int | None = 1, *, decode_unicode: Literal[True]
    ) -> Iterator[str | bytes]: ...
    def iter_content(
        self, chunk_size: int | None = 1, decode_unicode: bool = False
    ) -> Iterator[str | bytes]:
        # The stream can be read once, so later reads replay .content like requests does.
        content = self._content
        if isinstance(content, bytes):
            size = chunk_size or max(len(content), 1)
            yield from (content[i : i + size] for i in range(0, len(content), size))
            return
        try:
            for chunk in self.response.iter_bytes(chunk_size):
                yield chunk.decode(self.encoding or "utf-8") if decode_unicode else chunk
        except httpx.HTTPError as exc:
            raise requests.RequestException(str(exc)) from exc
        finally:
            self.close()

    def close(self):
        self.response.close()
        self.client.close()


def checked_get(url: str, **kwargs: Any) -> requests.Response:
    """One checked hop; keep streaming until the response is closed."""
    stream = kwargs.pop("stream", False)
    kwargs.pop("allow_redirects", None)
    client = public_sync_http_client(timeout=kwargs.pop("timeout", 30.0))
    try:
        response = DownloadResponse(client.send(client.build_request("GET", url, **kwargs), stream=True), client)
        if not stream:
            # requests.Response.content consumes iter_content, including its cap.
            _ = response.content
        return response
    except UnsafeURLError:
        client.close()
        raise
    except httpx.HTTPError as exc:
        client.close()
        raise requests.RequestException(str(exc)) from exc
    except Exception:
        client.close()
        raise


def safe_get(
    url: str,
    *,
    validate_url: bool = True,
    follow_redirects: bool = True,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    **kwargs: Any,
) -> requests.Response:
    """GET with public-only dial-time checks and credential-safe redirects.

    validate_url=False skips only the preliminary check; every connection
    still resolves, checks, and dials the same numeric address.
    """
    if validate_url:
        validate_public_url(url)

    # Force-disable native redirects regardless of caller-supplied kwargs;
    # safety of redirect handling is the whole point of this wrapper.
    kwargs["allow_redirects"] = False

    current_url = url
    # ``visited`` stores canonicalized forms (case-folded scheme+host,
    # fragment dropped, query params sorted) so a redirect chain that
    # only flips case or reorders ``?a=1&b=2`` to ``?b=2&a=1`` is still
    # caught as a loop. See :func:`canonicalize_url_for_loop_detection`.
    visited: set[str] = {canonicalize_url_for_loop_detection(url)}

    for _ in range(max_redirects + 1):
        response = checked_get(current_url, **kwargs)

        if not follow_redirects or response.status_code not in _REDIRECT_STATUS_CODES:
            return response

        next_url = _follow_redirect(response, current_url, visited, kwargs)
        if next_url is None:
            # 3xx without Location — unusual but not a redirect to follow.
            return response
        current_url = next_url

    raise UnsafeURLError(
        f"Too many redirects (>{max_redirects}) starting from {url}"
    )


@overload
def stream_download_to_bytes(
    url: str,
    max_bytes: int,
    *,
    headers: Mapping[str, str] | None = ...,
    timeout: float = ...,
    max_seconds: float | None = ...,
    follow_redirects: bool = ...,
    validate_url: bool = ...,
    return_content_type: Literal[False] = False,
) -> bytes | None: ...


@overload
def stream_download_to_bytes(
    url: str,
    max_bytes: int,
    *,
    headers: Mapping[str, str] | None = ...,
    timeout: float = ...,
    max_seconds: float | None = ...,
    follow_redirects: bool = ...,
    validate_url: bool = ...,
    return_content_type: Literal[True],
) -> tuple[str | None, bytes | None]: ...


def stream_download_to_bytes(
    url: str,
    max_bytes: int,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = 30.0,
    max_seconds: float | None = None,
    follow_redirects: bool = True,
    validate_url: bool = True,
    return_content_type: bool = False,
) -> bytes | None | tuple[str | None, bytes | None]:
    """GET ``url`` and return the body, or None if it exceeds ``max_bytes``.

    Streams the response so peak RAM use is at most ``max_bytes`` plus
    one chunk. Pre-checks ``Content-Length`` so an obviously-too-big file
    is rejected before any body bytes are read. Redirects are followed
    manually with SSRF validation per hop — see :func:`safe_get`.

    When ``return_content_type=True``, returns ``(content_type, body)``
    where ``content_type`` is the value of the response ``Content-Type``
    header (or ``None`` if absent), and ``body`` is the bytes (or ``None``
    on failure). When ``return_content_type=False`` (default), returns
    the body bytes or ``None`` on failure — the existing behaviour.

    ``timeout`` bounds each read and ``max_seconds`` the whole download, as in
    :func:`stream_download_to_path`.
    """
    deadline = time.monotonic() + (max_seconds or download_seconds(max_bytes))
    try:
        with safe_get(
            url,
            validate_url=validate_url,
            follow_redirects=follow_redirects,
            timeout=timeout,
            headers=dict(headers) if headers else None,
            stream=True,
        ) as response:
            response.raise_for_status()

            content_type: str | None = response.headers.get("content-type")

            if _content_length_exceeds_cap(response.headers, max_bytes, url):
                return (content_type, None) if return_content_type else None

            chunks: list[bytes] = []
            size = 0
            for chunk in response.iter_content(chunk_size=_CHUNK_SIZE):
                if not chunk:
                    continue
                size += len(chunk)
                if size > max_bytes:
                    logger.warning(
                        "Download from %s aborted: streamed bytes exceeded cap %d",
                        url,
                        max_bytes,
                    )
                    return (content_type, None) if return_content_type else None
                if time.monotonic() > deadline:
                    logger.warning("Download from %s aborted: took longer than its time cap", url)
                    return (content_type, None) if return_content_type else None
                chunks.append(chunk)
            body = b"".join(chunks)
            return (content_type, body) if return_content_type else body
    except UnsafeURLError as e:
        logger.warning("Refusing to download %s: %s", url, e)
        return (None, None) if return_content_type else None
    except requests.RequestException as e:
        logger.warning("Failed to download %s: %s", url, e)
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
    follow_redirects: bool = True,
    validate_url: bool = True,
) -> bool:
    """Stream ``url`` to ``destination``. Returns True on success.

    ``timeout`` bounds each read; ``max_seconds`` the whole download (by
    default long enough for ``max_bytes`` at ``MIN_DOWNLOAD_RATE``), so a
    server trickling bytes can't hold a worker (or the caller's state) open.

    The body goes to a temporary file beside it, moved into place only once
    complete, so a failure leaves no partial file and never removes one a
    previous download wrote. The destination's parent directory is created
    if it doesn't exist. Redirects are followed manually with SSRF
    validation per hop — see :func:`safe_get`.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.part")
    deadline = time.monotonic() + (max_seconds or download_seconds(max_bytes))
    try:
        with safe_get(
            url,
            validate_url=validate_url,
            follow_redirects=follow_redirects,
            timeout=timeout,
            headers=dict(headers) if headers else None,
            stream=True,
        ) as response:
            response.raise_for_status()

            if _content_length_exceeds_cap(response.headers, max_bytes, url):
                return False

            if not _write_streaming(partial, response.iter_content(chunk_size=_CHUNK_SIZE), max_bytes, url, deadline):
                return False
        partial.replace(destination)
        return True
    except UnsafeURLError as e:
        logger.warning("Refusing to download %s: %s", url, e)
        return False
    except requests.RequestException as e:
        logger.warning("Failed to download %s: %s", url, e)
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
                    url,
                    max_bytes,
                )
                f.close()
                destination.unlink(missing_ok=True)
                return False
            if time.monotonic() > deadline:
                logger.warning("Download from %s aborted: took longer than its time cap", url)
                f.close()
                destination.unlink(missing_ok=True)
                return False
            f.write(chunk)
    return True
