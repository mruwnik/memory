import hashlib
import logging
import pathlib
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import format_datetime
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup, Tag
from PIL import Image as PILImage

from memory.common import paths, settings
from memory.common.downloads import safe_stream, stream_download_to_path
from memory.common.images import open_image
from memory.common.one_line_logs import log_url
from memory.common.html_text import drop_raw_text_elements, html_to_markdown, split_point
from memory.common.ssrf import UnsafeURLError, validate_public_url

logger = logging.getLogger(__name__)

# Maximum size for downloaded images (10 MB)
MAX_IMAGE_SIZE = 10 * 1024 * 1024

# Allowed image extensions (sanitize to prevent path traversal)
ALLOWED_IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg"})


def is_safe_url(url: str) -> bool:
    """Return True iff ``url`` is safe to fetch (no internal/private targets).

    Thin wrapper around :func:`memory.common.ssrf.validate_public_url`; that
    function is the canonical SSRF check (resolves all A/AAAA records via
    ``getaddrinfo``, rejects the multicast/unspecified categories, supports
    IPv6). The previous local implementation used ``socket.gethostbyname``
    (single IPv4 record only) and missed multicast / unspecified / IPv6 —
    bypassable via split-horizon DNS or AAAA-only hosts.
    """
    try:
        validate_public_url(url)
    except UnsafeURLError as e:
        logger.warning("Blocked unsafe URL %s: %s", log_url(url), e)
        return False
    except Exception as e:  # pragma: no cover — defensive
        logger.warning("Error validating URL %s: %s", log_url(url), type(e).__name__)
        return False
    return True


MAX_HTML_SIZE = 10 * 1024 * 1024  # 10 MB limit for HTML/feed downloads
# The timeout bounds each read, so a server sending a byte every few seconds
# would otherwise hold a shared ingest worker until the task's hour runs out.
HTML_FETCH_SECONDS = 60
# Across all of a page's images, for the same reason.
PAGE_IMAGES_SECONDS = 60


def fetch_html(
    url: str,
    as_bytes: bool = False,
    validate_url: bool = True,
    modified: datetime | None = None,
) -> str | bytes:
    """Fetch HTML content from a URL.

    Args:
        url: The URL to fetch
        as_bytes: If True, return raw bytes instead of decoded string
        validate_url: If True, check URL against SSRF protection (default True)
        modified: If set, send a conditional ``If-Modified-Since`` request
            and short-circuit to empty content on a ``304 Not Modified``.
            This is how SSRF-gated feed callers keep feedparser's
            incremental-fetch optimisation: feedparser's own ``modified=``
            shortcut only fires when feedparser does the fetch itself, so
            once the fetch is routed through ``safe_stream`` the conditional
            request has to be made here instead.

    Raises:
        ValueError: If URL fails SSRF validation, or the body is over
            MAX_HTML_SIZE or takes longer than HTML_FETCH_SECONDS
        httpx.HTTPError: On network errors and error statuses
    """
    deadline = time.monotonic() + HTML_FETCH_SECONDS
    if validate_url and not is_safe_url(url):
        raise ValueError(f"URL failed SSRF validation: {url}")

    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:137.0) Gecko/20100101 Firefox/137.0"
    }
    if modified is not None:
        # RFC 7231 HTTP-date. Naive datetimes are assumed UTC so that
        # ``format_datetime(usegmt=True)`` has a well-defined offset.
        as_utc = modified if modified.tzinfo else modified.replace(tzinfo=timezone.utc)
        headers["If-Modified-Since"] = format_datetime(
            as_utc.astimezone(timezone.utc), usegmt=True
        )

    try:
        with safe_stream(url, headers=headers, timeout=30) as response:
            return read_html(response, as_bytes, deadline)
    except UnsafeURLError as e:
        raise ValueError(f"URL failed SSRF validation during redirect: {e}") from e


def read_html(response: httpx.Response, as_bytes: bool, deadline: float) -> str | bytes:
    # 304 Not Modified carries no body: nothing changed since ``modified``.
    if response.status_code == 304:
        return b"" if as_bytes else ""

    response.raise_for_status()

    content_length = response.headers.get("Content-Length")
    if content_length and int(content_length) > MAX_HTML_SIZE:
        raise ValueError(f"Response too large: {content_length} bytes")

    chunks = []
    size = 0
    # No chunk size: httpx would hold a trickle back until a full chunk, past the deadline.
    for chunk in response.iter_bytes():
        size += len(chunk)
        if size > MAX_HTML_SIZE:
            raise ValueError("Response exceeded size limit during download")
        if time.monotonic() > deadline:
            raise ValueError(f"Response took longer than {HTML_FETCH_SECONDS}s to download")
        chunks.append(chunk)
    content = b"".join(chunks)

    if as_bytes:
        return content
    return content.decode("utf-8", errors="replace")


def make_soup(html: str) -> BeautifulSoup:
    """A tree of the first MAX_HTML_PARSE_CHARS characters of `html`, without
    its scripts and styles."""
    html = drop_raw_text_elements(html)
    limit = settings.MAX_HTML_PARSE_CHARS
    if len(html) > limit:
        html = html[: split_point(html, limit)]
    return BeautifulSoup(html, "html.parser")


@dataclass
class Article:
    """Structured representation of a web article."""

    title: str
    content: str  # Markdown content
    author: str | None = None
    published_date: datetime | None = None
    url: str = ""
    images: dict[str, PILImage.Image] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


def get_base_url(url: str) -> str:
    """Extract base URL from full URL."""
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def to_absolute_url(url: str, base_url: str) -> str:
    """Convert relative URL to absolute URL."""
    parsed = urlparse(url)
    if parsed.scheme:
        return url
    return urljoin(base_url, url)


def remove_unwanted_elements(soup: BeautifulSoup, remove_selectors: list[str]) -> None:
    """Remove unwanted elements from the soup."""
    for selector in remove_selectors:
        for element in soup.select(selector):
            element.decompose()


def extract_title(soup: BeautifulSoup, title_selector: str) -> str:
    """Extract article title."""
    for selector in title_selector.split(","):
        element = soup.select_one(selector.strip())
        if element and element.get_text(strip=True):
            return element.get_text(strip=True)

    # Fallback to page title
    title_tag = soup.find("title")
    return title_tag.get_text(strip=True) if title_tag else "Untitled"


def extract_author(soup: BeautifulSoup, author_selector: str) -> str | None:
    """Extract article author."""
    for selector in author_selector.split(","):
        element = soup.select_one(selector.strip())
        if element:
            text = element.get_text(strip=True)
            # Clean up common author prefixes
            text = re.sub(r"^(by|written by|author:)\s*", "", text, flags=re.IGNORECASE)
            if text:
                return text
    return None


def parse_date(text: str, date_format: str = "%Y-%m-%d") -> datetime | None:
    """Parse date from text."""
    try:
        text = re.sub(r"(\d+)(st|nd|rd|th)", r"\1", text)
        return datetime.strptime(text, date_format)
    except ValueError:
        return None


def extract_date(
    soup: BeautifulSoup, date_selector: str, date_format: str = "%Y-%m-%d"
) -> datetime | None:
    """Extract publication date."""
    for selector in date_selector.split(","):
        element = soup.select_one(selector.strip())
        if not element:
            continue

        datetime_attr = element.get("datetime")
        if datetime_attr:
            for format in [
                "%Y-%m-%dT%H:%M:%S.%fZ",
                "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%dT%H:%M:%S.%f",
                "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d",
                date_format,
            ]:
                if date := parse_date(str(datetime_attr), format):
                    return date

        for text in element.find_all(string=True):
            if text and (date := parse_date(str(text).strip(), date_format)):
                return date

    return None


def extract_content_element(
    soup: BeautifulSoup, content_selector: str, article_selector: str
) -> Tag | None:
    """Extract main content element."""
    # Try content selectors first
    for selector in content_selector.split(","):
        element = soup.select_one(selector.strip())
        if element:
            return element

    # Fallback to article selector
    for selector in article_selector.split(","):
        element = soup.select_one(selector.strip())
        if element:
            return element

    # Last resort - use body
    return soup.body


def process_image(
    url: str, image_dir: pathlib.Path, max_seconds: float | None = None
) -> PILImage.Image | None:
    # SSRF protection: validate URL before fetching
    if not is_safe_url(url):
        logger.warning(f"Blocked potentially unsafe image URL: {log_url(url)}")
        return None

    # Use SHA256 instead of MD5 for filename hashing
    url_hash = hashlib.sha256(url.encode()).hexdigest()[:32]

    # Sanitize extension to prevent path traversal
    raw_ext = pathlib.Path(urlparse(url).path).suffix.lower()
    ext = raw_ext if raw_ext in ALLOWED_IMAGE_EXTENSIONS else ".jpg"

    filename = f"{url_hash}{ext}"
    local_path = image_dir / filename
    local_path.parent.mkdir(parents=True, exist_ok=True)

    # Download if not already cached
    if not local_path.exists():
        ok = stream_download_to_path(
            url,
            local_path,
            MAX_IMAGE_SIZE,
            headers={"User-Agent": "Mozilla/5.0"},
            max_seconds=max_seconds,
        )
        if not ok:
            return None

    try:
        return open_image(local_path)
    except IOError as e:
        logger.warning(f"Failed to open a downloaded image: {type(e).__name__}")
        return None


def process_images(
    content: Tag | None, base_url: str, image_dir: pathlib.Path
) -> tuple[Tag | None, dict[str, PILImage.Image]]:
    """
    Process the images in content: download them, update URLs, and return PIL Images.

    Only the first MAX_DOCUMENT_IMAGES ``<img>`` tags are fetched, and none once
    MAX_DOCUMENT_IMAGE_BYTES have been stored or PAGE_IMAGES_SECONDS have passed;
    the rest keep their remote URLs.

    Returns:
        Tuple of (updated_content, dict_of_pil_images)
    """
    if not content:
        return content, {}

    images = {}
    tags = [
        tag for tag in content.find_all("img") if isinstance(tag, Tag) and tag.get("src")
    ]
    stored_bytes = 0
    deadline = time.monotonic() + PAGE_IMAGES_SECONDS

    for img_tag in tags[: settings.MAX_DOCUMENT_IMAGES]:
        remaining = deadline - time.monotonic()
        if stored_bytes >= settings.MAX_DOCUMENT_IMAGE_BYTES or remaining <= 0:
            break
        src = img_tag.get("src", "")
        try:
            url = to_absolute_url(str(src), base_url)
            image = process_image(url, image_dir, max_seconds=remaining)
            if not image:
                continue

            if not image.filename:  # pyright: ignore[reportAttributeAccessIssue]
                continue

            path = pathlib.Path(image.filename)  # pyright: ignore[reportAttributeAccessIssue]
            stored_bytes += path.stat().st_size
            img_tag["src"] = paths.to_db_filename(path)
            images[img_tag["src"]] = image
        except Exception as e:
            logger.warning(f"Failed to process an image: {type(e).__name__}")
            continue

    return content, images


def convert_to_markdown(content: Tag | None, base_url: str) -> str:
    """Convert HTML content to Markdown."""
    if not content:
        return ""

    # Update relative URLs to absolute (except for images which were already processed)
    for tag in content.find_all("a"):
        # Ensure we have a Tag object
        if not isinstance(tag, Tag):
            continue

        href = tag.get("href")
        if href:
            tag["href"] = to_absolute_url(str(href), base_url)

    # Convert to markdown
    markdown = html_to_markdown(str(content), heading_style="ATX", bullets="-")

    # Clean up excessive newlines
    markdown = re.sub(r"\n{3,}", "\n\n", markdown)

    return markdown.strip()


def extract_meta_by_pattern(
    soup: BeautifulSoup, selector: dict[str, Any], prefix: str = ""
) -> dict[str, str]:
    """Extract metadata using CSS selector pattern."""
    metadata = {}

    for tag in soup.find_all("meta", **selector):
        if not isinstance(tag, Tag):
            continue

        # Determine the key attribute (property for OG, name for others)
        key_attr = "property" if "property" in selector else "name"
        key = tag.get(key_attr, "")
        content = tag.get("content")

        if key and content:
            # Remove prefix from key and add custom prefix
            clean_key = str(key).replace(prefix.replace(":", ""), "").lstrip(":")
            final_key = (
                f"{prefix.replace(':', '_')}{clean_key}" if prefix else clean_key
            )
            metadata[final_key] = str(content)

    return metadata


def extract_metadata(soup: BeautifulSoup) -> dict[str, Any]:
    """Extract additional metadata from the page."""
    metadata = {}

    # Open Graph metadata
    og_meta = extract_meta_by_pattern(
        soup, {"attrs": {"property": re.compile("^og:")}}, "og:"
    )
    metadata.update(og_meta)

    # Twitter metadata
    twitter_meta = extract_meta_by_pattern(
        soup, {"attrs": {"name": re.compile("^twitter:")}}, "twitter:"
    )
    metadata.update(twitter_meta)

    # Standard meta tags
    standard_tags = ["description", "author", "keywords", "robots"]
    for tag_name in standard_tags:
        tag = soup.find("meta", attrs={"name": tag_name})
        if tag and isinstance(tag, Tag):
            content = tag.get("content")
            if content:
                metadata[tag_name] = str(content)

    return metadata


def extract_url(soup: BeautifulSoup, selectors: str, base_url: str = "") -> str | None:
    for selector in selectors.split(","):
        next_link = soup.select_one(selector)
        if not (next_link and isinstance(next_link, Tag)):
            continue

        if not (href := next_link.get("href")):
            continue

        return to_absolute_url(str(href), base_url)

    return None


def is_substack(soup: BeautifulSoup | Tag) -> bool:
    return any(
        "https://substackcdn.com" == a.attrs.get("href")
        for a in soup.find_all("link", {"rel": "preconnect"})
        if hasattr(a, "attrs")
    )


def is_wordpress(soup: BeautifulSoup | Tag) -> bool:
    body_select = "body"
    # Check if this is an archived page
    if contents := soup.select_one("#CONTENT .html"):
        body_select = "#CONTENT .html"
        soup = contents
    return bool(soup.select_one(f"{body_select} .wp-singular"))


def is_bloomberg(soup: BeautifulSoup | Tag) -> bool:
    body_select = "body"
    # Check if this is an archived page
    if contents := soup.select_one("#CONTENT .html"):
        body_select = "#CONTENT .html"
        soup = contents
    urls = [a.attrs.get("href") for a in soup.select(f"{body_select} a")]
    return any(u.endswith("https://www.bloomberg.com/company/") for u in urls[:5] if u)  # pyright: ignore[reportAttributeAccessIssue]


class BaseHTMLParser:
    """Base class for parsing HTML content from websites."""

    # CSS selectors - override in subclasses
    article_selector: str = "article, main, [role='main']"
    title_selector: str = "h1, .title, .post-title"
    author_selector: str = ".author, .by-line, .byline"
    date_selector: str = "time, .date, .published"
    date_format: str = "%Y-%m-%d"
    content_selector: str = ".content, .post-content, .entry-content"
    author: str | None = None

    # Tags to remove from content
    remove_selectors: list[str] = [
        "script",
        "style",
        "nav",
        "aside",
        ".comments",
        ".social-share",
        ".related-posts",
        ".advertisement",
    ]

    def __init__(self, base_url: str | None = None):
        self.base_url = base_url
        self.image_dir = settings.WEBPAGE_STORAGE_DIR / str(urlparse(base_url).netloc)
        self.image_dir.mkdir(parents=True, exist_ok=True)

    def parse(self, html: str, url: str) -> Article:
        """Parse HTML content and return structured article data."""
        return self.parse_soup(make_soup(html), url)

    def parse_soup(self, soup: BeautifulSoup, url: str) -> Article:
        """Structured article data from an already parsed page; strips
        unwanted elements from `soup` in place."""
        self.base_url = self.base_url or get_base_url(url)

        metadata = self._extract_metadata(soup)
        title = self._extract_title(soup)
        author = self.author or self._extract_author(soup) or metadata.get("author")
        date = self._extract_date(soup)

        self._remove_unwanted_elements(soup)
        content_element = self._extract_content_element(soup)

        updated_content, images = self._process_images(content_element, url)
        content = self._convert_to_markdown(updated_content, url)

        return Article(
            title=title,
            content=content,
            author=author,
            published_date=date,
            url=url,
            images=images,
            metadata=metadata,
        )

    def _remove_unwanted_elements(self, soup: BeautifulSoup) -> None:
        """Remove unwanted elements from the soup."""
        return remove_unwanted_elements(soup, self.remove_selectors)

    def _extract_title(self, soup: BeautifulSoup) -> str:
        """Extract article title."""
        return extract_title(soup, self.title_selector)

    def _extract_author(self, soup: BeautifulSoup) -> str | None:
        """Extract article author."""
        return extract_author(soup, self.author_selector)

    def _extract_date(self, soup: BeautifulSoup) -> datetime | None:
        """Extract publication date."""
        return extract_date(soup, self.date_selector, self.date_format)

    def _extract_content_element(self, soup: BeautifulSoup) -> Tag | None:
        """Extract main content element."""
        return extract_content_element(
            soup, self.content_selector, self.article_selector
        )

    def _process_images(
        self, content: Tag | None, base_url: str
    ) -> tuple[Tag | None, dict[str, PILImage.Image]]:
        """Process all images: download, update URLs, return PIL Images."""
        return process_images(content, base_url, self.image_dir)

    def _convert_to_markdown(self, content: Tag | None, base_url: str) -> str:
        """Convert HTML content to Markdown."""
        return convert_to_markdown(content, base_url)

    def _extract_metadata(self, soup: BeautifulSoup) -> dict[str, Any]:
        """Extract additional metadata from the page."""
        return extract_metadata(soup)
