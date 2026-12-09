"""Tests for report serving endpoint and upload endpoint."""

from io import BytesIO
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from memory.common import settings
from memory.common.db.models import Photo, Report


# === Serving endpoint tests ===


@pytest.mark.parametrize(
    "allow_scripts, connect_urls, sandbox, connect_src",
    [
        (False, None, [], None),
        (True, None, ["allow-scripts"], ["'none'"]),
        (True, ["https://api.example.com"], ["allow-scripts"], ["https://api.example.com"]),
    ],
)
def test_serve_html_report_has_csp_headers(
    client: TestClient, user, db_session, allow_scripts, connect_urls, sandbox, connect_src
):
    """HTML reports are sandboxed into an opaque origin, even when scripted, so 'self' would buy nothing."""
    html_file = settings.REPORT_STORAGE_DIR / "test.html"
    html_file.write_text("<h1>Test</h1>")

    report = Report(
        modality="doc",
        mime_type="text/html",
        report_title="Test",
        report_format="html",
        filename="reports/test.html",
        sha256=b"\x00" * 32,
        allow_scripts=allow_scripts,
        allowed_connect_urls=connect_urls,
    )
    db_session.add(report)
    db_session.commit()

    response = client.get("/reports/test.html")

    assert response.status_code == 200, response.text
    csp = response.headers.get("content-security-policy", "")
    directives = {words[0]: words[1:] for words in (d.split() for d in csp.split(";"))}
    assert (directives["sandbox"], directives.get("connect-src")) == (sandbox, connect_src)
    assert response.headers.get("x-content-type-options") == "nosniff"


def test_serve_pdf_report_has_no_sandbox_csp(client: TestClient, user, db_session):
    """PDF reports carry no sandbox CSP (Chrome's viewer refuses one), only the framing rule."""
    pdf_file = settings.REPORT_STORAGE_DIR / "test.pdf"
    pdf_file.write_bytes(b"%PDF-1.4 fake pdf")

    report = Report(
        modality="doc",
        mime_type="application/pdf",
        report_title="PDF",
        report_format="pdf",
        filename="reports/test.pdf",
        sha256=b"\x01" * 32,
    )
    db_session.add(report)
    db_session.commit()

    response = client.get("/reports/test.pdf")

    assert response.status_code == 200
    assert response.headers["content-security-policy"] == "frame-ancestors 'self'"


def test_serve_report_404_not_found(client: TestClient, user):
    """Nonexistent report file returns 404."""
    response = client.get("/reports/nonexistent.html")

    assert response.status_code == 404


@pytest.mark.parametrize("path", ["..%2Fsecret.html", "%2E%2E%2Fsecret.html"])
def test_serve_report_rejects_paths_outside_reports_dir(
    client: TestClient, user, db_session, path
):
    """A file outside the reports dir is not served, even with a matching DB row."""
    (settings.FILE_STORAGE_DIR / "secret.html").write_text("<h1>Secret</h1>")
    db_session.add(
        Report(
            modality="doc",
            mime_type="text/html",
            report_title="Secret",
            report_format="html",
            filename="secret.html",
            sha256=b"\x03" * 32,
        )
    )
    db_session.commit()

    response = client.get(f"/reports/{path}")

    assert response.status_code == 403


def test_serve_report_access_denied(client: TestClient, db_session):
    """A report the caller can't read answers like a missing one, so names can't be probed."""
    html_file = settings.REPORT_STORAGE_DIR / "restricted.html"
    html_file.write_text("<h1>Secret</h1>")

    report = Report(
        modality="doc",
        mime_type="text/html",
        report_title="Restricted",
        report_format="html",
        filename="reports/restricted.html",
        sha256=b"\x02" * 32,
        sensitivity="confidential",
    )
    db_session.add(report)
    db_session.commit()

    with (
        patch("memory.api.app.has_admin_scope", return_value=False),
        patch("memory.api.app.user_can_access", return_value=False),
        patch("memory.api.app.get_user_project_roles", return_value={}),
    ):
        response = client.get("/reports/restricted.html")
    missing = client.get("/reports/no-such-report.html")

    assert (response.status_code, response.json()) == (missing.status_code, missing.json()) == (
        404, {"detail": "File not found"}
    )


def add_report_file(db_session, name: str, body: bytes):
    (settings.REPORT_STORAGE_DIR / name).write_bytes(body)
    db_session.add(
        Report(
            modality="doc",
            mime_type="application/octet-stream",
            report_title=name,
            report_format="other",
            filename=f"reports/{name}",
            sha256=name.encode().ljust(32, b"\0")[:32],
        )
    )
    db_session.commit()


@pytest.mark.parametrize(
    "name, body, disposition, sandboxed",
    [
        ("evil.html", b"<script>alert(1)</script>", "attachment", True),
        ("evil.htm", b"<script>alert(1)</script>", "attachment", True),
        ("evil.xhtml", b"<script>alert(1)</script>", "attachment", True),
        ("evil.svg", b"<svg onload='alert(1)'/>", "attachment", True),
        ("evil.xml", b"<x/>", "attachment", True),
        ("evil.js", b"alert(1)", "attachment", True),
        ("evil.unknownext", b"<script>alert(1)</script>", "attachment", True),
        ("doc.pdf", b"%PDF-1.4 fake", "inline", False),
        ("pic.png", b"\x89PNG fake", "inline", True),
        ("pic.jpg", b"fake", "inline", True),
        ("notes.txt", b"<script>alert(1)</script>", "inline", True),
        ("clip.mp3", b"fake", "inline", True),
        ("clip.mp4", b"fake", "inline", True),
    ],
)
def test_serve_file_never_renders_active_content_inline(
    client: TestClient, db_session, name, body, disposition, sandboxed
):
    add_report_file(db_session, name, body)

    response = client.get(f"/files/reports/{name}")

    assert response.status_code == 200, response.text
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-disposition"].split(";")[0] == disposition
    csp = response.headers.get("content-security-policy", "")
    assert ("sandbox" in csp) is sandboxed
    assert ("default-src 'none'" in csp) is sandboxed


@pytest.mark.parametrize("name", ["evil.svg", "evil.xml", "evil.js", "evil.unknownext"])
def test_serve_report_non_html_active_types_are_attachments(
    client: TestClient, db_session, name
):
    add_report_file(db_session, name, b"<svg onload='alert(1)'/>")

    response = client.get(f"/reports/{name}")

    assert response.status_code == 200, response.text
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-disposition"].startswith("attachment")
    assert "sandbox" in response.headers["content-security-policy"]


def test_serve_file_download_forces_attachment(client: TestClient, db_session):
    (settings.PHOTO_STORAGE_DIR / "pic.png").write_bytes(b"\x89PNG fake")
    db_session.add(Photo(modality="photo", filename="photos/pic.png", sha256=b"\x07" * 32))
    db_session.commit()

    response = client.get("/files/photos/pic.png?download=true")

    assert response.status_code == 200, response.text
    assert response.headers["content-disposition"].startswith("attachment")
    assert response.headers["x-content-type-options"] == "nosniff"


# === Upload endpoint tests ===


def test_upload_report_success(client: TestClient, user):
    """Upload a valid HTML report."""
    with patch("memory.api.content_sources.dispatch_job") as mock_dispatch:
        mock_job = type("MockJob", (), {
            "id": 100,
            "status": "pending",
            "celery_task_id": "celery-task-123",
        })()
        mock_dispatch.return_value = type("DispatchResult", (), {
            "job": mock_job,
            "is_new": True,
        })()

        response = client.post(
            "/reports/upload",
            files={"file": ("report.html", BytesIO(b"<h1>Test</h1>"), "text/html")},
            data={"title": "Test Report", "tags": "test,report"},
        )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "queued"
    assert data["job_id"] == 100

    mock_dispatch.assert_called_once()
    call_kwargs = mock_dispatch.call_args.kwargs
    assert call_kwargs["task_kwargs"]["report_format"] == "html"
    assert call_kwargs["task_kwargs"]["title"] == "Test Report"


def test_upload_report_pdf(client: TestClient, user):
    """Upload a valid PDF report."""
    with patch("memory.api.content_sources.dispatch_job") as mock_dispatch:
        mock_job = type("MockJob", (), {
            "id": 101,
            "status": "pending",
            "celery_task_id": "celery-task-456",
        })()
        mock_dispatch.return_value = type("DispatchResult", (), {
            "job": mock_job,
            "is_new": True,
        })()

        response = client.post(
            "/reports/upload",
            files={"file": ("report.pdf", BytesIO(b"%PDF-1.4"), "application/pdf")},
            data={"title": "PDF Report"},
        )

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "queued"

    call_kwargs = mock_dispatch.call_args.kwargs
    assert call_kwargs["task_kwargs"]["report_format"] == "pdf"


def test_upload_report_invalid_extension(client: TestClient, user):
    """Upload with invalid extension is rejected."""
    response = client.post(
        "/reports/upload",
        files={"file": ("report.docx", BytesIO(b"content"), "application/vnd.openxmlformats")},
        data={"title": "Bad Format"},
    )

    assert response.status_code == 400
    assert "Invalid file type" in response.json()["detail"]


def test_upload_report_existing_access_denied(client: TestClient, db_session, user):
    """Upload with existing filename and no access returns 403."""
    # Pre-create a report with a known filename
    content = b"<h1>Original</h1>"
    import hashlib
    content_hash = hashlib.sha256(content).hexdigest()[:12]
    filename = f"reports/{content_hash}_existing.html"

    report = Report(
        modality="doc",
        mime_type="text/html",
        report_title="Existing",
        report_format="html",
        filename=filename,
        sha256=b"\x03" * 32,
    )
    db_session.add(report)
    db_session.commit()

    with patch("memory.api.content_sources.user_can_access", return_value=False):
        response = client.post(
            "/reports/upload",
            files={"file": ("existing.html", BytesIO(content), "text/html")},
            data={"title": "Overwrite Attempt"},
        )

    assert response.status_code == 403
