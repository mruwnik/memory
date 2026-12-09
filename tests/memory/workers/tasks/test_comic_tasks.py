import pytest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from memory.common import instance_settings, settings
from memory.common.db.models import Comic, InstanceSetting
from memory.parsers.comics import ComicInfo
from memory.workers.tasks import comic


@pytest.fixture
def mock_comic_info():
    """Mock comic info data for testing."""
    return {
        "title": "Test Comic",
        "image_url": "https://example.com/comic.png",
        "url": "https://example.com/comic/1",
        "published_date": "2024-01-01T12:00:00Z",
    }


@pytest.fixture
def mock_feed_data():
    """Mock RSS feed data."""
    return {
        "entries": [
            {"link": "https://example.com/comic/1", "id": None},
            {"link": "https://example.com/comic/2", "id": None},
            {"link": None, "id": "https://example.com/comic/3"},
        ]
    }


@pytest.fixture(autouse=True)
def mock_rss_request():
    """find_new_urls calls safe_get(rss_url) before handing to feedparser.
    Stub it so the tests don't hit the network or run SSRF DNS lookups."""
    response = Mock()
    response.status_code = 200
    response.content = b"<rss/>"
    response.raise_for_status = Mock()
    with patch("memory.workers.tasks.comic.safe_get", return_value=response):
        yield


@pytest.fixture
def mock_image_response():
    """Mock the streaming download for comic images.

    The image fetch is now ``stream_download_to_bytes`` (validates URL +
    caps body size). Patch it in the comic-tasks module namespace.
    """
    # 1x1 PNG image (smallest valid PNG)
    png_data = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\tpHYs\x00\x00\x0b\x13"
        b"\x00\x00\x0b\x13\x01\x00\x9a\x9c\x18\x00\x00\x00\nIDATx\x9cc```"
        b"\x00\x00\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    with patch(
        "memory.workers.tasks.comic.stream_download_to_bytes",
        return_value=png_data,
    ) as mock:
        yield mock


@patch("memory.workers.tasks.comic.feedparser.parse")
def test_find_new_urls_success(mock_parse, mock_feed_data, db_session):
    """Test successful URL discovery from RSS feed."""
    mock_parse.return_value = Mock(entries=mock_feed_data["entries"])

    result = comic.find_new_urls("https://example.com", "https://example.com/rss")

    assert result == {
        "https://example.com/comic/1",
        "https://example.com/comic/2",
        "https://example.com/comic/3",
    }
    mock_parse.assert_called_once()


@patch("memory.workers.tasks.comic.feedparser.parse")
def test_find_new_urls_with_existing_comics(mock_parse, mock_feed_data, db_session):
    """Test URL discovery when some comics already exist."""
    mock_parse.return_value = Mock(entries=mock_feed_data["entries"])

    # Add existing comic to database
    existing_comic = Comic(
        title="Existing Comic",
        url="https://example.com/comic/1",
        author="https://example.com",
        filename="comics/test/path.png",
        sha256=b"test_hash",
        modality="comic",
        tags=["comic"],
    )
    db_session.add(existing_comic)
    db_session.commit()

    result = comic.find_new_urls("https://example.com", "https://example.com/rss")

    # Should only return URLs not in database
    assert result == {
        "https://example.com/comic/2",
        "https://example.com/comic/3",
    }


def test_find_new_urls_never_opens_a_body_naming_a_file(tmp_path, db_session):
    """feedparser opens bytes that name a path, so an attacker-controlled RSS
    body could make the worker read a local file or /dev/zero."""
    local_feed = tmp_path / "feed.xml"
    local_feed.write_text(
        "<rss version=\"2.0\"><channel><item><link>https://example.com/leaked</link></item></channel></rss>"
    )
    response = Mock(content=str(local_feed).encode())
    with patch("memory.workers.tasks.comic.safe_get", return_value=response):
        assert comic.find_new_urls("https://example.com", "https://example.com/rss") == set()


@patch("memory.workers.tasks.comic.feedparser.parse")
def test_find_new_urls_parse_error(mock_parse):
    """Test handling of RSS feed parsing errors."""
    mock_parse.side_effect = Exception("Parse error")

    assert (
        comic.find_new_urls("https://example.com", "https://example.com/rss") == set()
    )


@patch("memory.workers.tasks.comic.feedparser.parse")
def test_find_new_urls_empty_feed(mock_parse, db_session):
    """Test handling of empty RSS feed."""
    mock_parse.return_value = Mock(entries=[])

    result = comic.find_new_urls("https://example.com", "https://example.com/rss")

    assert result == set()


@patch("memory.workers.tasks.comic.feedparser.parse")
def test_find_new_urls_malformed_entries(mock_parse, db_session):
    """Test handling of malformed RSS entries."""
    mock_parse.return_value = Mock(
        entries=[
            {"link": None, "id": None},  # Both None
            {},  # Missing keys
        ]
    )

    result = comic.find_new_urls("https://example.com", "https://example.com/rss")

    assert result == set()


@patch("memory.workers.tasks.comic.sync_comic.delay")
@patch("memory.workers.tasks.comic.find_new_urls")
def test_fetch_new_comics_success(mock_find_urls, mock_sync_delay, mock_comic_info):
    """Test successful comic fetching."""
    mock_find_urls.return_value = {"https://example.com/comic/1"}
    mock_parser = Mock(return_value=mock_comic_info)

    result = comic.fetch_new_comics(
        "https://example.com", "https://example.com/rss", mock_parser
    )

    assert result == {"https://example.com/comic/1"}
    mock_parser.assert_called_once_with("https://example.com/comic/1")
    expected_call_args = {
        **mock_comic_info,
        "author": "https://example.com",
        "url": "https://example.com/comic/1",
    }
    mock_sync_delay.assert_called_once_with(**expected_call_args)


@patch("memory.workers.tasks.comic.sync_comic.delay")
@patch("memory.workers.tasks.comic.find_new_urls")
def test_fetch_new_comics_no_new_urls(mock_find_urls, mock_sync_delay):
    """Test when no new URLs are found."""
    mock_find_urls.return_value = set()
    mock_parser = Mock()

    result = comic.fetch_new_comics(
        "https://example.com", "https://example.com/rss", mock_parser
    )

    assert result == set()
    mock_parser.assert_not_called()
    mock_sync_delay.assert_not_called()


@patch("memory.workers.tasks.comic.sync_comic.delay")
@patch("memory.workers.tasks.comic.find_new_urls")
def test_fetch_new_comics_multiple_urls(
    mock_find_urls, mock_sync_delay, mock_comic_info
):
    """Test fetching multiple new comics."""
    urls = {"https://example.com/comic/1", "https://example.com/comic/2"}
    mock_find_urls.return_value = urls
    mock_parser = Mock(return_value=mock_comic_info)

    result = comic.fetch_new_comics(
        "https://example.com", "https://example.com/rss", mock_parser
    )

    assert result == urls
    assert mock_parser.call_count == 2
    assert mock_sync_delay.call_count == 2


def parse_page(url: str) -> ComicInfo:
    if url.endswith("broken"):
        raise ValueError("page 500")
    image = "https://example.com/interactive/" if url.endswith("interactive") else "https://example.com/c.png"
    return {"title": "T", "image_url": image, "url": url}


@patch("memory.workers.tasks.comic.sync_comic.delay")
@patch("memory.workers.tasks.comic.find_new_urls")
def test_fetch_new_comics_queues_every_storable_comic(mock_find_urls, mock_sync_delay):
    # A page that fails to parse or has no image must not cost the rest of the batch.
    urls = [f"https://example.com/{name}" for name in ("a", "broken", "interactive", "b")]
    mock_find_urls.return_value = set(urls)

    queued = comic.fetch_new_comics("https://example.com", "https://example.com/rss", parse_page)

    dispatched = {call.kwargs["url"] for call in mock_sync_delay.call_args_list}
    assert (queued, dispatched) == ({urls[0], urls[3]}, {urls[0], urls[3]})


@pytest.mark.stores_items("comic")
def test_sync_comic_success(mock_image_response, db_session, qdrant):
    """Test successful comic synchronization."""

    comic.sync_comic(
        url="https://example.com/comic/1",
        image_url="https://example.com/image.png",
        title="Test Comic",
        author="https://example.com",
        published_date=datetime(2024, 1, 1, 12, 0, 0, tzinfo=timezone.utc),
    )

    # Verify comic was created in database
    saved_comic = (
        db_session.query(Comic)
        .filter(Comic.url == "https://example.com/comic/1")
        .first()
    )
    assert saved_comic is not None
    assert saved_comic.title == "Test Comic"
    assert saved_comic.author == "https://example.com"
    assert saved_comic.mime_type == "image/png"
    assert saved_comic.size == 90  # length of the mocked PNG body
    assert "comic" in saved_comic.tags
    assert "https://example.com" in saved_comic.tags

    # Verify vectors were added to Qdrant
    vectors, _ = qdrant.scroll(collection_name="comic")
    expected_payload = {
        "author": "https://example.com",
        "published": "2024-01-01T12:00:00+00:00",
        "tags": ["comic", "https://example.com"],
        "title": "Test Comic",
        "url": "https://example.com/comic/1",
        "size": 90,
        "issue": None,
        "volume": None,
        "page": None,
    }
    assert len(vectors) == 1
    actual = vectors[0]
    actual_payload = {**actual.payload, "tags": sorted(actual.payload["tags"])}
    # Allow extra access-control fields (people, project_id, sensitivity, source_id)
    # without breaking on schema additions.
    for key, value in expected_payload.items():
        assert actual_payload[key] == value, f"{key}: {actual_payload.get(key)} != {value}"


def test_sync_comic_already_exists(db_session):
    """Test that duplicate comics are not processed."""
    # Add existing comic
    existing_comic = Comic(
        title="Existing Comic",
        url="https://example.com/comic/1",
        author="https://example.com",
        filename="comics/test/path.png",
        sha256=b"test_hash",
        modality="comic",
        tags=["comic"],
    )
    db_session.add(existing_comic)
    db_session.commit()

    with patch("memory.workers.tasks.comic.stream_download_to_bytes") as mock_dl:
        result = comic.sync_comic(
            url="https://example.com/comic/1",
            image_url="https://example.com/image.png",
            title="Test Comic",
            author="https://example.com",
        )

        # Should return early without downloading anything
        mock_dl.assert_not_called()
        assert result == {"comic_id": existing_comic.id, "status": "already_exists"}


@patch("memory.workers.tasks.comic.stream_download_to_bytes")
def test_sync_comic_http_error(mock_dl, db_session, qdrant):
    """Test handling of HTTP errors when downloading image."""
    # ``stream_download_to_bytes`` returns ``None`` on any failure
    # (HTTP error, SSRF rejection, size cap, transport error).
    mock_dl.return_value = None

    comic.sync_comic(
        url="https://example.com/comic/1",
        image_url="https://example.com/image.png",
        title="Test Comic",
        author="https://example.com",
    )

    assert not (
        db_session.query(Comic)
        .filter(Comic.url == "https://example.com/comic/1")
        .first()
    )


def test_sync_comic_no_published_date(
    mock_image_response, db_session, qdrant
):
    """Test comic sync without published date."""

    comic.sync_comic(
        url="https://example.com/comic/1",
        image_url="https://example.com/image.png",
        title="Test Comic",
        author="https://example.com",
        published_date=None,
    )

    saved_comic = (
        db_session.query(Comic)
        .filter(Comic.url == "https://example.com/comic/1")
        .first()
    )
    assert saved_comic is not None
    assert saved_comic.published is None


@pytest.mark.parametrize(
    "date_input, expected_year",
    [
        ("2024-01-15T12:00:00Z", 2024),
        ("2024-01-15", 2024),
        ("January 15, 2024", 2024),
    ],
)
def test_sync_comic_string_published_date(
    mock_image_response, db_session, qdrant, date_input, expected_year
):
    """Test comic sync with published_date as string (as returned by parsers)."""

    comic.sync_comic(
        url=f"https://example.com/comic/{date_input}",
        image_url="https://example.com/image.png",
        title="Test Comic",
        author="https://example.com",
        published_date=date_input,
    )

    saved_comic = (
        db_session.query(Comic)
        .filter(Comic.url == f"https://example.com/comic/{date_input}")
        .first()
    )
    assert saved_comic is not None
    assert saved_comic.published is not None
    assert isinstance(saved_comic.published, datetime)
    assert saved_comic.published.year == expected_year


@pytest.mark.transactional_db
def test_sync_comic_empty_string_published_date(
    mock_image_response, db_session, qdrant
):
    """Test comic sync with empty string published_date (SMBC returns '' when missing)."""

    comic.sync_comic(
        url="https://example.com/comic/empty",
        image_url="https://example.com/image.png",
        title="Test Comic",
        author="https://example.com",
        published_date="",
    )

    saved_comic = (
        db_session.query(Comic)
        .filter(Comic.url == "https://example.com/comic/empty")
        .first()
    )
    assert saved_comic is not None
    assert saved_comic.published is None


def test_sync_comic_special_characters_in_title(
    mock_image_response, db_session, qdrant
):
    """Test comic sync with special characters in title."""

    comic.sync_comic(
        url="https://example.com/comic/1",
        image_url="https://example.com/image.png",
        title="Test/Comic: With*Special?Characters",
        author="https://example.com",
    )

    # Verify comic was created with cleaned title
    saved_comic = (
        db_session.query(Comic)
        .filter(Comic.url == "https://example.com/comic/1")
        .first()
    )
    assert saved_comic is not None
    assert saved_comic.title == "Test/Comic: With*Special?Characters"


@patch(
    "memory.common.embedding.embed_source_item",
    side_effect=Exception("Embedding failed"),
)
@pytest.mark.transactional_db
def test_sync_comic_embedding_failure(
    mock_embed_source_item, mock_image_response, db_session, qdrant
):
    """Test handling of embedding failures."""
    result = comic.sync_comic(
        url="https://example.com/comic/1",
        image_url="https://example.com/image.png",
        title="Test Comic",
        author="https://example.com",
    )
    # Sequences are not transactional in PostgreSQL — when other tests in the
    # same suite advance the comic id sequence, the new comic's id won't be 1.
    saved_comic = (
        db_session.query(Comic).filter(Comic.url == "https://example.com/comic/1").first()
    )
    assert saved_comic is not None
    assert result == {
        "comic_id": saved_comic.id,
        "title": "Test Comic",
        "status": "failed",
        "chunks_count": 0,
        "embed_status": "FAILED",
        "content_length": 90,
    }


@pytest.mark.parametrize("enabled, dispatched", [(None, 0), (False, 0), (True, 1)])
@patch("memory.workers.tasks.comic.sync_xkcd.delay")
@patch("memory.workers.tasks.comic.sync_smbc.delay")
def test_sync_all_comics_runs_only_once_an_admin_turns_it_on(
    mock_smbc_delay, mock_xkcd_delay, db_session, enabled, dispatched
):
    if enabled is not None:
        db_session.add(InstanceSetting(key="sync_comics", value=enabled))
        db_session.commit()
    instance_settings.invalidate_cache()

    comic.sync_all_comics()

    assert (mock_smbc_delay.call_count, mock_xkcd_delay.call_count) == (dispatched, dispatched)


@patch("memory.workers.tasks.comic.sync_comic.delay")
@patch("memory.workers.tasks.comic.comics.extract_xkcd")
@patch("memory.workers.tasks.comic.comics.extract_smbc")
@patch("memory.workers.tasks.comic.safe_get")
def test_trigger_comic_sync_smbc_navigation(
    mock_get, mock_extract_smbc, mock_extract_xkcd, mock_sync_delay, mock_comic_info
):
    """Test full SMBC comic sync with navigation."""
    # ``trigger_comic_sync.prev_smbc_comic`` now uses ``safe_get`` for the
    # SSRF-validated walk back through the smbc-comics archive.
    mock_responses = [
        Mock(text='<a class="cc-prev" href="https://smbc.com/comic/2"></a>'),
        Mock(text='<a class="cc-prev" href="https://smbc.com/comic/1"></a>'),
        Mock(text="<div>No prev link</div>"),  # End of navigation
    ]
    mock_get.side_effect = mock_responses
    mock_extract_smbc.return_value = mock_comic_info
    mock_extract_xkcd.return_value = mock_comic_info

    comic.trigger_comic_sync()

    # Should have called extract_smbc for each discovered URL
    assert mock_extract_smbc.call_count == 2
    mock_extract_smbc.assert_any_call("https://smbc.com/comic/2")
    mock_extract_smbc.assert_any_call("https://smbc.com/comic/1")

    # Should have called extract_xkcd for range 1-307
    assert mock_extract_xkcd.call_count == 307

    # Should have queued sync tasks
    assert mock_sync_delay.call_count == 2 + 307  # SMBC + XKCD


@patch("memory.workers.tasks.comic.sync_comic.delay")
@patch("memory.workers.tasks.comic.comics.extract_xkcd")
@patch("memory.workers.tasks.comic.comics.extract_smbc")
@patch("memory.workers.tasks.comic.safe_get")
def test_trigger_comic_sync_smbc_extraction_error(
    mock_get, mock_extract_smbc, mock_extract_xkcd, mock_sync_delay
):
    """Test handling of extraction errors during full sync.

    Both extractors are mocked to raise, so the XKCD loop that runs
    after the SMBC loop also no-ops — without mocking ``extract_xkcd``
    the real parser hits the network and the assertion below depends on
    the runner having no DNS for xkcd.com (which is CI-fragile).
    """
    # Mock responses: first one has a prev link, second one doesn't
    mock_responses = [
        Mock(text='<a class="cc-prev" href="https://smbc.com/comic/1"></a>'),
        Mock(text="<div>No prev link</div>"),
    ]
    mock_get.side_effect = mock_responses
    mock_extract_smbc.side_effect = Exception("Extraction failed")
    mock_extract_xkcd.side_effect = Exception("XKCD extraction failed")

    # Should not raise exception, just log errors
    comic.trigger_comic_sync()

    mock_extract_smbc.assert_called_once_with("https://smbc.com/comic/1")
    # SMBC and XKCD both raised — nothing enqueued.
    mock_sync_delay.assert_not_called()


@patch("memory.workers.tasks.comic.sync_comic.delay")
@patch("memory.workers.tasks.comic.comics.extract_xkcd")
@patch("memory.workers.tasks.comic.safe_get")
def test_trigger_comic_sync_xkcd_extraction_error(
    mock_get, mock_extract_xkcd, mock_sync_delay
):
    """Test handling of XKCD extraction errors during full sync."""
    mock_get.return_value = Mock(text="<div>No prev link</div>")
    mock_extract_xkcd.side_effect = Exception("XKCD extraction failed")

    # Should not raise exception, just log errors
    comic.trigger_comic_sync()

    # Should attempt all 307 XKCD comics
    assert mock_extract_xkcd.call_count == 307
    mock_sync_delay.assert_not_called()


@pytest.mark.parametrize(
    "image_url",
    [
        "https://example.com/x.png/../../../../escape",
        "https://example.com/comic.php",
        "https://example.com/comic",
    ],
)
def test_sync_comic_refuses_url_without_image_extension(mock_image_response, db_session, image_url):
    result = comic.sync_comic(
        url="https://example.com/comic/1", image_url=image_url, title="T", author="https://example.com"
    )

    escaped = (settings.FILE_STORAGE_DIR.parent / "escape").exists()
    assert (result["status"], escaped, db_session.query(Comic).count()) == ("failed", False, 0)


@pytest.mark.parametrize(
    "image_url, title, stem, extension",
    [
        ("https://example.com/a/comic.PNG?v=1", "Hello World", "Hello_World_", ".png"),
        ("https://example.com/a.b/comic.jpeg#x", "", "untitled_", ".jpeg"),
        ("https://example.com/comic.webp", "../../up", "up_", ".webp"),
    ],
)
def test_comic_image_path_stays_in_comic_dir(image_url, title, stem, extension):
    path = comic.comic_image_path(image_url, "https://example.com", title)

    assert path is not None
    assert path.parent == settings.COMIC_STORAGE_DIR.resolve() / "https___example_com"
    assert (path.name.startswith(stem), path.suffix) == (True, extension)


@pytest.mark.parametrize("title", ["I'm not sure whether this joke works", "日本語のタイトル"])
def test_comics_whose_titles_clean_to_the_same_name_get_their_own_files(title):
    paths = {
        comic.comic_image_path(url, "https://example.com", title)
        for url in ("https://example.com/1.png", "https://example.com/2.png", "https://example.com/1.png")
    }

    assert len(paths) == 2
