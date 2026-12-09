"""Tests for the report sync task."""

import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from memory.common import settings
from memory.common.content_processing import create_content_hash
from memory.common.db.models import Report
from memory.common.db.models.source_item import Chunk
from memory.workers.tasks import reports


def _make_mock_chunk(source_id: int) -> Chunk:
    return Chunk(
        id=str(uuid.uuid4()),
        content="test chunk content",
        embedding_model="test-model",
        vector=[0.1] * 1024,
        item_metadata={"source_id": source_id, "tags": ["test"]},
        collection_name="doc",
    )


@pytest.fixture
def mock_make_session(db_session):
    @contextmanager
    def _mock_session():
        yield db_session

    with patch("memory.workers.tasks.reports.make_session", _mock_session):
        with patch(
            "memory.common.embedding.embed_source_item",
            side_effect=lambda item, *_: [_make_mock_chunk(item.id or 1)],
        ):
            with patch("memory.common.content_processing.push_chunks_to_qdrant"):
                yield db_session


@pytest.mark.stores_items("report")
def test_sync_report_html_content(mock_make_session):
    """Test sync_report with inline HTML content (MCP path)."""
    result = reports.sync_report(
        file_path=str(settings.REPORT_STORAGE_DIR / "test_report.html"),
        title="Test Report",
        content="<h1>Hello</h1><p>World</p>",
        report_format="html",
        tags=["test"],
    )

    mock_make_session.commit()

    report = mock_make_session.query(Report).filter_by(report_title="Test Report").first()
    assert report is not None
    assert report.report_format == "html"
    assert report.mime_type == "text/html"
    assert report.tags == ["test"]
    assert isinstance(result, dict)
    assert result["status"] == "processed"


@pytest.mark.parametrize("cap, expected", [(1000, "# Hello\n\nWorld"), (10, "Hello World")])
def test_a_report_over_the_markup_cap_is_indexed_as_plain_text(tmp_path, cap, expected):
    """Reports stored before the upload cap still sync, without a tree."""
    report = tmp_path / "old.html"
    report.write_text("<h1>Hello</h1><script>var big = 1;</script><p>World</p>")

    with patch.object(settings, "MAX_REPORT_MARKUP_CHARS", cap):
        assert reports.convert_html_report(report) == (expected, [])


def test_sync_report_file_upload(mock_make_session):
    """Test sync_report with a pre-existing file on disk (upload path)."""
    report_file = settings.REPORT_STORAGE_DIR / "uploaded.html"
    report_file.write_text("<h1>Uploaded</h1>")

    result = reports.sync_report(
        file_path=str(report_file),
        title="Uploaded Report",
        report_format="html",
    )

    mock_make_session.commit()

    report = mock_make_session.query(Report).filter_by(report_title="Uploaded Report").first()
    assert report is not None
    assert report.filename == "reports/uploaded.html"
    assert isinstance(result, dict)
    assert result["status"] == "processed"


def test_sync_report_pdf(mock_make_session):
    """Test sync_report with PDF format."""
    pdf_file = settings.REPORT_STORAGE_DIR / "report.pdf"
    pdf_file.write_bytes(b"fake pdf content")

    reports.sync_report(
        file_path=str(pdf_file),
        title="PDF Report",
        report_format="pdf",
    )

    mock_make_session.commit()

    report = mock_make_session.query(Report).filter_by(report_title="PDF Report").first()
    assert report is not None
    assert report.report_format == "pdf"
    assert report.mime_type == "application/pdf"


@pytest.mark.parametrize(
    "second_creator, legacy, expected",
    [
        ("admin", False, "already_exists"),
        ("regular", False, "processed"),
        # Stored before the hash named its creator.
        ("admin", True, "already_exists"),
        ("regular", True, "processed"),
    ],
)
def test_identical_reports_are_one_only_for_one_creator(
    mock_make_session, admin_user, regular_user, second_creator, legacy, expected
):
    users = {"admin": admin_user, "regular": regular_user}
    html_content = "<h1>Same Content</h1>"
    reports.sync_report(
        file_path=str(settings.REPORT_STORAGE_DIR / "first.html"),
        title="First",
        content=html_content,
        creator_id=admin_user.id,
    )
    if legacy:
        first = mock_make_session.query(Report).filter_by(report_title="First").one()
        first.sha256 = create_content_hash(html_content.encode())
    mock_make_session.commit()

    second = reports.sync_report(
        file_path=str(settings.REPORT_STORAGE_DIR / "second.html"),
        title="Second",
        content=html_content,
        creator_id=users[second_creator].id,
    )

    assert second["status"] == expected


def test_sync_report_update_in_place(mock_make_session):
    """Test that a report with same filename gets updated."""
    first = reports.sync_report(
        file_path=str(settings.REPORT_STORAGE_DIR / "update_me.html"),
        title="Version 1",
        content="<h1>V1</h1>",
        report_format="html",
    )
    mock_make_session.commit()

    reports.sync_report(
        file_path=str(settings.REPORT_STORAGE_DIR / "update_me.html"),
        title="Version 2",
        content="<h1>V2</h1>",
        report_format="html",
        existing_report_id=first["report_id"],
    )
    mock_make_session.commit()

    all_reports = (
        mock_make_session.query(Report)
        .filter_by(filename="reports/update_me.html")
        .all()
    )
    assert len(all_reports) == 1
    assert all_reports[0].report_title == "Version 2"


def test_sync_report_sets_creator(mock_make_session, admin_user):
    """Test that creator_id is set when provided."""
    reports.sync_report(
        file_path=str(settings.REPORT_STORAGE_DIR / "owned.html"),
        title="Owned Report",
        content="<p>content</p>",
        report_format="html",
        creator_id=admin_user.id,
    )
    mock_make_session.commit()

    report = mock_make_session.query(Report).filter_by(report_title="Owned Report").first()
    assert report is not None
    assert report.creator_id == admin_user.id


def test_sync_report_update_keeps_first_creator(
    mock_make_session, admin_user, regular_user
):
    first = reports.sync_report(
        file_path=str(settings.REPORT_STORAGE_DIR / "shared.html"),
        title="Shared",
        content="<h1>V1</h1>",
        report_format="html",
        creator_id=admin_user.id,
    )
    mock_make_session.commit()
    reports.sync_report(
        file_path=str(settings.REPORT_STORAGE_DIR / "shared.html"),
        title="Shared",
        content="<h1>V2</h1>",
        report_format="html",
        creator_id=regular_user.id,
        existing_report_id=first["report_id"],
    )
    mock_make_session.commit()

    report = mock_make_session.query(Report).filter_by(filename="reports/shared.html").one()
    assert report.creator_id == admin_user.id


@pytest.mark.parametrize("checked_id_offset", [None, 1000])
def test_sync_report_refuses_a_report_it_was_not_cleared_for(
    mock_make_session, checked_id_offset
):
    """Only the report the dispatching door checked may be overwritten, and the
    file on disk is left alone when the overwrite is refused."""
    path = settings.REPORT_STORAGE_DIR / "guarded.html"
    first = reports.sync_report(
        file_path=str(path), title="Mine", content="<h1>Mine</h1>", report_format="html"
    )
    mock_make_session.commit()
    checked_id = checked_id_offset and first["report_id"] + checked_id_offset

    with pytest.raises(PermissionError):
        reports.sync_report(
            file_path=str(path),
            title="Theirs",
            content="<h1>Theirs</h1>",
            report_format="html",
            existing_report_id=checked_id,
        )

    assert path.read_text() == "<h1>Mine</h1>"
    report = mock_make_session.query(Report).filter_by(filename="reports/guarded.html").one()
    assert report.report_title == "Mine"


def test_sync_report_file_not_found(mock_make_session):
    """Test that missing file raises FileNotFoundError."""
    with pytest.raises(FileNotFoundError):
        reports.sync_report(
            file_path="/nonexistent/path/report.html",
            title="Missing",
            report_format="html",
        )
