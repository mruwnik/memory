"""MCP subserver for ebook access."""

import logging

from fastmcp import FastMCP
from sqlalchemy import Text, func
from sqlalchemy import cast as sql_cast
from sqlalchemy.dialects.postgresql import ARRAY

from memory.api.MCP.access import get_current_user_access_filter, get_mcp_current_user
from memory.api.MCP.visibility import READ_ONLY, has_items, require_scopes, visible_when
from memory.api.search.filters import escape_like
from memory.common.access_control import apply_access_filter_to_query
from memory.common.db.connection import make_session
from memory.common.scopes import SCOPE_READ
from memory.common.db.models import Book, BookSection, BookSectionPayload
from memory.common.db.models.journal import JournalEntry, build_journal_access_filter

logger = logging.getLogger(__name__)


books_mcp = FastMCP("memory-books")


def accessible_sections(session):
    """Sections the caller may read. A Book has no access columns of its own, so
    it is visible exactly when at least one of its sections is."""
    return apply_access_filter_to_query(
        session.query(BookSection), get_current_user_access_filter()
    )


@books_mcp.tool(annotations=READ_ONLY)
@visible_when(require_scopes(SCOPE_READ), has_items(Book))
async def list_books(
    sections: bool = False,
    title: str | None = None,
    author: str | None = None,
    tags: list[str] | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    """
    List books in the database with optional filters.

    Args:
        sections: Whether to include sections in the response. Defaults to False.
        title: Filter by title (case-insensitive substring match).
        author: Filter by author (case-insensitive substring match).
        tags: Filter by tags (books matching any of the provided tags).
        limit: Maximum number of books to return (default 50, max 200).
        offset: Number of books to skip for pagination (default 0).

    Returns:
        List of books matching the filters.
    """
    limit = min(limit, 200)

    with make_session() as session:
        visible = accessible_sections(session)
        query = session.query(Book).filter(
            Book.id.in_(visible.with_entities(BookSection.book_id))
        )

        if title:
            query = query.filter(Book.title.ilike(f"%{escape_like(title)}%"))

        if author:
            query = query.filter(Book.author.ilike(f"%{escape_like(author)}%"))

        if tags:
            query = query.filter(Book.tags.op("&&")(sql_cast(tags, ARRAY(Text))))

        query = query.order_by(Book.title, Book.id).offset(offset).limit(limit)
        books = query.all()
        counts = dict(
            visible.filter(BookSection.book_id.in_([b.id for b in books]))
            .with_entities(BookSection.book_id, func.count(BookSection.id))
            .group_by(BookSection.book_id)
            .all()
        )
        payloads = [book.as_payload() | {"section_count": counts.get(book.id, 0)} for book in books]
        if not sections:
            return payloads

        by_book = {book.id: [] for book in books}
        ordered = visible.filter(BookSection.book_id.in_(by_book)).order_by(
            BookSection.section_level, BookSection.section_number, BookSection.id
        )
        for section in ordered:
            by_book[section.book_id].append(section.as_payload())
        return [p | {"sections": by_book[p["id"]]} for p in payloads]


@books_mcp.tool(annotations=READ_ONLY)
@visible_when(require_scopes(SCOPE_READ), has_items(Book))
def fetch(
    book_id: int,
    sections: list[int] = [],
    include_journal: bool = False,
) -> list[BookSectionPayload] | dict:
    """
    Read a book from the database.

    If sections is provided, only the sections with the given IDs will be returned.

    Args:
        book_id: The ID of the book to read.
        sections: The IDs of the sections to read. Defaults to all sections.
        include_journal: Whether to include journal entries (default False)

    Returns:
        List of sections in the book, with contents. Of nested sections only the innermost are returned: a section whose child is also returned is left out.
        If include_journal is True, returns a dict with "sections" and "journal_entries".
    """
    with make_session() as session:
        book_sections = accessible_sections(session).filter(
            BookSection.book_id == book_id
        )
        if sections:
            book_sections = book_sections.filter(BookSection.id.in_(sections))

        all_sections = book_sections.all()
        parents = [section.parent_section_id for section in all_sections]
        section_payloads = [
            section.as_payload()
            for section in all_sections
            if section.id not in parents
        ]

        if not include_journal:
            return section_payloads

        # Include journal entries for all sections in the book
        # Journal entries attach to SourceItems (sections), not Books
        section_ids = [section.id for section in all_sections]
        if not section_ids:
            return {
                "sections": section_payloads,
                "journal_entries": [],
            }

        user = get_mcp_current_user()
        user_id = getattr(user, "id", None) if user else None
        journal_query = (
            session.query(JournalEntry)
            .filter(
                JournalEntry.target_type == "source_item",
                JournalEntry.target_id.in_(section_ids),
            )
        )
        journal_filter = build_journal_access_filter(user, user_id)
        if journal_filter is not True:
            journal_query = journal_query.filter(journal_filter)
        journal_entries = journal_query.order_by(JournalEntry.created_at.asc()).all()

        return {
            "sections": section_payloads,
            "journal_entries": [e.as_payload() for e in journal_entries],
        }
