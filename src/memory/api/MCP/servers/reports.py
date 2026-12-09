"""
MCP subserver for report management.
"""

import hashlib
import logging

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from memory.api.MCP.access import get_mcp_current_user, get_project_roles_by_user_id
from memory.api.MCP.visibility import require_scopes, visible_when, writes
from memory.common import paths, settings
from memory.common.access_control import (
    has_admin_scope,
    user_can_access,
    user_can_delete,
    user_can_edit,
)
from memory.common.celery_app import SYNC_REPORT
from memory.common.celery_app import app as celery_app
from memory.common.content_processing import clear_item_chunks
from memory.common.csp import find_invalid_csp_sources
from memory.common.db.connection import make_session
from memory.common.db.models import Report
from memory.common.html_text import report_markup_error
from memory.common.scopes import SCOPE_REPORTS_WRITE

logger = logging.getLogger(__name__)


reports_mcp = FastMCP("memory-reports")


@reports_mcp.tool(annotations=writes(destructive=True, idempotent=False))
@visible_when(require_scopes(SCOPE_REPORTS_WRITE))
async def upsert(
    title: str,
    content: str,
    tags: list[str] | None = None,
    filename: str | None = None,
    allow_scripts: bool | None = None,
    allowed_connect_urls: list[str] | None = None,
) -> dict:
    """
    Create or update a report from HTML content.
    Use for rich formatted content with tables, graphs, or custom styling.
    PDF reports should be uploaded via the REST upload endpoint.
    Updating a report by filename keeps any of tags, allow_scripts and
    allowed_connect_urls the call leaves out; pass [] or false to clear one.
    A non-admin's write always turns scripts and connect URLs off.

    Args:
        title: Title of the report
        content: Report content (HTML string)
        tags: Organization tags for filtering and discovery (new reports: none)
        filename: Stable filename for upsert (e.g. "my_report.html").
                  If omitted, one is generated from the content hash + title.
                  A report already stored under this filename can be
                  overwritten only by its creator or an admin.
        allow_scripts: Whether to allow JavaScript in the report (new reports: false; admin only).
                  Scripts run sandboxed in an opaque origin: they can't call this app's API
                  or use cookies/localStorage, and must be inline or fetch from allowed_connect_urls.
        allowed_connect_urls: External URLs allowed in CSP connect-src (for calling external
                  APIs); admin only, ignored for anyone else
    """
    logger.info("MCP: upserting a report")

    # Require authenticated user
    user = get_mcp_current_user()
    user_id: int | None = getattr(user, "id", None) if user else None
    if not user or user_id is None:
        raise PermissionError("Authentication required to create reports")

    # Stored XSS guard: allow_scripts makes serve_report run the report's
    # inline scripts (in an opaque-origin sandbox) under our domain, which
    # is enough to phish other viewers. The flag is intended for
    # admin-curated / system-generated reports only — match the REST
    # /reports/upload endpoint's admin gate. (CWE-79 / OWASP A03:2021.)
    is_admin = has_admin_scope(user)
    if allow_scripts and not is_admin:
        raise PermissionError("allow_scripts=true requires admin scope")
    # Explicitly off rather than "unchanged": a non-admin overwriting a
    # report an admin enabled scripts on must not inherit that permission.
    # allowed_connect_urls widens the CSP connect-src, so it goes the same way.
    if not is_admin:
        allow_scripts, allowed_connect_urls = False, []

    # Validate allowed_connect_urls to prevent CSP directive injection.
    if allowed_connect_urls:
        bad = find_invalid_csp_sources(allowed_connect_urls)
        if bad:
            raise ValueError("Invalid CSP source values: " + ", ".join(repr(s) for s in bad))

    if error := report_markup_error(content):
        raise ValueError(error)

    # Use caller-supplied filename or generate from content hash + title
    if not filename:
        content_hash = hashlib.sha256(content.encode()).hexdigest()[:12]
        safe_title = "".join(c if c.isalnum() or c in "-_ " else "" for c in title).strip()[:50]
        filename = f"{content_hash}_{safe_title}.html"
    elif not filename.endswith(".html"):
        filename = f"{filename}.html"

    # Validate filename to prevent path traversal outside REPORT_STORAGE_DIR,
    # then convert to FILE_STORAGE_DIR-relative form for DB storage (matches
    # every other SourceItem subtype).
    try:
        db_filename = paths.to_db_filename(filename, base_dir=settings.REPORT_STORAGE_DIR)
    except ValueError as e:
        raise ValueError(f"Invalid filename: {e}") from e
    file_path = settings.FILE_STORAGE_DIR / db_filename

    # Access check and metadata update for existing reports
    existing_report_id: int | None = None
    with make_session() as session:
        existing = (
            session.query(Report).filter(Report.filename == db_filename).one_or_none()
        )
        if existing:
            project_roles = get_project_roles_by_user_id(user_id)
            if not user_can_access(user, existing, project_roles):
                raise PermissionError("Cannot overwrite this report - access denied")
            if not user_can_edit(user, existing):
                raise PermissionError("Only the report's creator or an admin can overwrite it")
            existing_report_id = existing.id

            # Update metadata directly for existing reports (only if provided)
            if title is not None:
                existing.report_title = title
            if allow_scripts is not None:
                existing.allow_scripts = allow_scripts
            if allowed_connect_urls is not None:
                existing.allowed_connect_urls = allowed_connect_urls
            if tags is not None:
                existing.tags = tags
            session.commit()

    # Dispatch to worker for content processing
    task = celery_app.send_task(
        SYNC_REPORT,
        queue=f"{settings.CELERY_QUEUE_PREFIX}-reports",
        kwargs={
            "file_path": str(file_path),
            "title": title,
            "content": content,
            "report_format": "html",
            "tags": tags,
            "creator_id": user_id,
            "existing_report_id": existing_report_id,
            "allow_scripts": allow_scripts,
            "allowed_connect_urls": allowed_connect_urls,
        },
    )

    return {
        "task_id": task.id,
        "status": "queued",
    }


@reports_mcp.tool(annotations=writes(destructive=True, idempotent=True))
@visible_when(require_scopes(SCOPE_REPORTS_WRITE))
async def delete(report_id: int) -> dict:
    """
    Delete a report and its associated data (chunks, vectors, file).
    Only the report's creator or an admin can delete it.

    Args:
        report_id: ID of the report to delete
    """
    user = get_mcp_current_user()
    user_id: int | None = getattr(user, "id", None) if user else None
    if not user or user_id is None:
        raise PermissionError("Authentication required")

    with make_session() as session:
        report = session.get(Report, report_id)
        if not report:
            raise LookupError("Report not found")

        project_roles = (
            get_project_roles_by_user_id(user_id)
            if not has_admin_scope(user)
            else {}
        )
        if not user_can_access(user, report, project_roles):
            raise LookupError("Report not found")
        if not user_can_delete(user, report):
            raise PermissionError("Only the report's creator or an admin can delete it")

        try:
            clear_item_chunks(report, session)
        except IOError as e:
            logger.exception("Error clearing chunks for report %d", report_id)
            raise ToolError("vector store unavailable, try again") from e

        if report.filename:
            # Report.filename is FILE_STORAGE_DIR-relative.
            file_path = settings.FILE_STORAGE_DIR / report.filename
            if file_path.exists():
                try:
                    file_path.unlink()
                    logger.info("Deleted a report file")
                except OSError:
                    logger.exception("Error deleting the file of report %d", report_id)

        session.delete(report)
        session.commit()

    return {"status": "deleted", "report_id": report_id}
