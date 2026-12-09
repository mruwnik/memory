import logging
import pathlib
from datetime import datetime
from typing import Any, Iterable, TypedDict, cast

import memory.common.settings as settings
from memory.common import jobs as job_utils
from memory.common.access_control import apply_access_filter_to_query, uploader_access_filter
from memory.common import paths
from memory.common.celery_app import REPROCESS_BOOK, SYNC_BOOK, app
from memory.common.content_processing import (
    clear_item_chunks,
    create_content_hash,
    embed_source_item,
    push_to_qdrant,
    safe_task_execution,
)
from memory.common.db.connection import DBSession, make_session
from memory.common.db.models import Book, BookSection, item_event
from memory.parsers.ebook import Ebook, Section, parse_ebook

logger = logging.getLogger(__name__)


class BookProcessingResult(TypedDict, total=False):
    """Result of book processing operations."""

    status: str
    book_id: int
    title: str
    author: str | None
    total_sections: int
    sections_embedded: int
    sections_processed: int
    error: str


# Minimum section length to embed (avoid noise from very short sections)
MIN_SECTION_LENGTH = 100


def create_book_from_ebook(ebook, tags: Iterable[str] | None = None) -> Book:
    """Create a Book model from parsed ebook data."""
    tags = tags or []
    return Book(
        title=ebook.title,
        author=ebook.author,
        publisher=ebook.metadata.get("creator"),
        language=ebook.metadata.get("language"),
        total_pages=ebook.n_pages,
        file_path=paths.to_db_filename(ebook.file_path),
        book_metadata=ebook.metadata,
        tags=tags,
    )


# Each TOC entry's number and those of its ancestors, outermost first.
SectionPath = tuple[int | None, ...]


def section_processor(
    book: Book,
    all_sections: list[BookSection],
    section_map: dict[SectionPath, tuple[BookSection, SectionPath | None]],
    creator_id: int | None = None,
    project_id: int | None = None,
):
    def process_section(
        section: Section,
        level: int = 1,
        parent_key: SectionPath | None = None,
    ):
        # Numbers restart under each parent, so only the whole path names one entry.
        section_key = (*(parent_key or ()), section.number)
        content = "\n\n".join(section.pages).strip()
        if len(content) >= MIN_SECTION_LENGTH:
            book_section = BookSection(
                book_id=book.id,
                book=book,
                section_title=section.title,
                section_number=section.number,
                section_level=level,
                start_page=section.start_page,
                end_page=section.end_page,
                parent_section_id=None,  # Will be set after flush
                content=content,
                filename=book.file_path,
                size=len(content),
                mime_type="text/plain",
                sha256=create_content_hash(f"{book.id}:{section_key}:{section.title}:{section.start_page}"),
                modality="book",
                tags=book.tags,
                pages=section.pages,
                creator_id=creator_id,
                project_id=project_id,
            )

            all_sections.append(book_section)
            section_map[section_key] = (book_section, parent_key)

            # Process children
            for child in section.children:
                process_section(child, level + 1, section_key)

    return process_section


def create_all_sections(
    ebook_sections: list[Section],
    book: Book,
    creator_id: int | None = None,
    project_id: int | None = None,
) -> tuple[list[BookSection], dict]:
    """Create all sections iteratively to handle parent-child relationships properly."""
    all_sections = []
    section_map = {}  # Maps each section's path to it, for parent lookup

    process_section = section_processor(
        book, all_sections, section_map, creator_id=creator_id, project_id=project_id
    )
    for section in ebook_sections:
        process_section(section)

    return all_sections, section_map


def validate_and_parse_book(file_path: str) -> Ebook:
    """Validate file exists and parse the ebook."""
    logger.info("Validating and parsing a book")
    path = pathlib.Path(file_path)
    if not path.is_absolute():
        path = settings.EBOOK_STORAGE_DIR / path

    if not path.exists():
        raise FileNotFoundError(f"Book file not found: {path}")

    try:
        return parse_ebook(path)
    except Exception:
        logger.exception("Failed to parse ebook")
        raise


def parse_upload(file_path: str, job_id: int | None) -> Ebook:
    """Parse the book at ``file_path``. An upload (it has a job; an operator's
    sync-book call doesn't) that can't be parsed is deleted when no book points
    at its file. Errors of the machine rather than the file keep it."""
    try:
        return validate_and_parse_book(file_path)
    except (OSError, MemoryError):
        raise
    except Exception:
        if job_id is not None:
            discard_unreadable_upload(file_path)
        raise


def discard_unreadable_upload(file_path: str) -> None:
    path = pathlib.Path(file_path)
    stored = path if path.is_absolute() else settings.EBOOK_STORAGE_DIR / path
    if not stored.resolve().is_relative_to(settings.EBOOK_STORAGE_DIR.resolve()):
        return
    with make_session() as session:
        if session.query(Book.id).filter(Book.file_path == paths.to_db_filename(stored)).first():
            return
    stored.unlink(missing_ok=True)


def prepare_book_for_reingest(session: DBSession, item_id: int) -> Book | None:
    """
    Fetch an existing book and clear its sections/chunks for reprocessing.

    Returns the book if found, None otherwise.
    """
    book = session.get(Book, item_id)
    if not book:
        return None

    # Clear existing sections (they'll be regenerated)
    sections = session.query(BookSection).filter(BookSection.book_id == item_id).all()
    for section in sections:
        clear_item_chunks(section, session)
        session.delete(section)

    session.flush()
    logger.info(f"Prepared book {item_id} for reingest: cleared {len(sections)} sections")
    return book


def execute_book_processing(
    session: DBSession,
    book: Book,
    ebook: Ebook,
    title: str = "",
    author: str = "",
    publisher: str = "",
    published: str = "",
    language: str = "",
    edition: str = "",
    series: str | dict[str, Any] = "",
    series_number: int | None = None,
    job_id: int | None = None,
    creator_id: int | None = None,
    project_id: int | None = None,
    reingest: bool = False,
) -> BookProcessingResult:
    """
    Run the full processing pipeline on a book.

    This is the shared processing step for both ingest and reingest:
    1. Create sections from parsed ebook
    2. Apply metadata overrides
    3. Generate embeddings
    4. Push to Qdrant

    Args:
        session: Database session
        book: Book record (new or existing with sections cleared)
        ebook: Parsed ebook data
        title/author/etc: Optional metadata overrides
        creator_id/project_id: Owner + project stamped on each BookSection
            (access control); reingest passes the book's existing values
        job_id: Optional job ID for status tracking
        reingest: The sections replace earlier ones, so they are no news for subscriptions

    Returns:
        Dict with processing results
    """
    # Capture ID before try block to avoid DetachedInstanceError after rollback
    book_id = book.id

    try:
        # Create all sections
        all_sections, section_map = create_all_sections(
            ebook.sections, book, creator_id=creator_id, project_id=project_id
        )
        # A Book is only visible through its sections, so one without any
        # would be unreachable by everyone.
        if not all_sections:
            raise ValueError(
                f"The book has no section with at least {MIN_SECTION_LENGTH} "
                "characters of text"
            )
        session.add_all(all_sections)
        session.flush()

        for book_section, parent_key in section_map.values():
            if parent_key and parent_key in section_map:
                parent_section = section_map[parent_key][0]
                book_section.parent_section_id = cast(int, parent_section.id)
        if not reingest:
            # Subscriptions match an event's item: each section is an item of its own.
            session.add_all(item_event(session, section, None) for section in all_sections)

        logger.debug(f"Created {len(all_sections)} sections")

        # Apply metadata overrides
        if title:
            book.title = title
        if author:
            book.author = author
        if publisher:
            book.publisher = publisher
        if published:
            book.published = datetime.fromisoformat(published)
        if isinstance(book.published, str):
            book.published = datetime.fromisoformat(book.published)
        if language:
            book.language = language
        if edition:
            book.edition = edition
        series_name = series.get("name") if isinstance(series, dict) else series
        if series_name:
            book.series = series_name
        if series_number:
            book.series_number = series_number

        # Embed sections
        logger.info("Embedding sections")
        embedded_count = sum(embed_source_item(section) for section in all_sections)
        session.flush()

        logger.info("Pushing to Qdrant")
        push_to_qdrant(all_sections)

        # Mark job complete
        if job_id:
            job_utils.complete_job(session, job_id, result_id=book.id, result_type="Book")

        session.commit()

        logger.info(
            f"Successfully processed book {book.id} "
            f"({embedded_count}/{len(all_sections)} sections embedded)"
        )

        return {
            "status": "processed",
            "book_id": book.id,
            "title": book.title,
            "author": book.author,
            "total_sections": len(all_sections),
            "sections_embedded": embedded_count,
        }

    except Exception as e:
        logger.exception(f"Failed to process book {book_id}")
        # Rollback partial work (sections, embeddings) to avoid persisting incomplete state
        session.rollback()
        # Now mark the job as failed in a clean transaction
        if job_id:
            job_utils.fail_job(session, job_id, str(e))
            session.commit()
        return {"status": "error", "error": str(e)}


def find_readable_book(
    session: DBSession, file_path: str, creator_id: int | None, creator_scopes: list[str] | None
) -> Book | None:
    """The Book at ``file_path`` with a section the uploader can read."""
    sections = session.query(BookSection).join(Book).filter(Book.file_path == file_path)
    access_filter = uploader_access_filter(session, creator_id, creator_scopes)
    section = apply_access_filter_to_query(sections, access_filter).first()
    return section.book if section else None


@app.task(name=SYNC_BOOK)
@safe_task_execution
def sync_book(
    file_path: str,
    tags: Iterable[str] | None = None,
    title: str = "",
    author: str = "",
    publisher: str = "",
    published: str = "",
    language: str = "",
    edition: str = "",
    series: str | dict[str, Any] = "",
    series_number: int | None = None,
    creator_id: int | None = None,
    project_id: int | None = None,
    job_id: int | None = None,
    creator_scopes: list[str] | None = None,
) -> BookProcessingResult:
    """
    Synchronize a new book from a file path.

    Creates book record, parses ebook, creates sections, and generates embeddings.

    Args:
        file_path: Path to the ebook file
        tags: Optional tags for the book
        title/author/etc: Optional metadata overrides
        creator_id/project_id: Owner + project stamped on each section
        creator_scopes: Scopes of the credential that uploaded, for deduping
        job_id: Optional job ID for status tracking

    Returns:
        dict: Summary of what was processed
    """
    tags = tags or []
    logger.info(f"Processing new book (job_id={job_id})")

    with job_utils.fail_job_on_error(job_id):
        ebook = parse_upload(file_path, job_id)
        logger.info(f"Ebook parsed: {len(ebook.sections)} sections")

        with make_session() as session:
            if job_id:
                job_utils.start_job(session, job_id)
                session.commit()

            logger.info("Checking for an existing book")
            existing_book = find_readable_book(session, ebook.relative_path, creator_id, creator_scopes)
            if existing_book:
                logger.info(f"Book already exists: {existing_book.id}")
                if job_id:
                    job_utils.complete_job(
                        session, job_id, result_id=existing_book.id, result_type="Book"
                    )
                    session.commit()
                return BookProcessingResult(
                    status="already_exists",
                    book_id=existing_book.id,
                    title=existing_book.title or "",
                    author=existing_book.author or "",
                    sections_processed=0,
                )

            # Create new book record
            logger.info("Creating book record")
            book = create_book_from_ebook(ebook, tags)
            session.add(book)
            session.flush()

            return execute_book_processing(
                session,
                book,
                ebook,
                title=title,
                author=author,
                publisher=publisher,
                published=published,
                language=language,
                edition=edition,
                series=series,
                series_number=series_number,
                creator_id=creator_id,
                project_id=project_id,
                job_id=job_id,
            )


@app.task(name=REPROCESS_BOOK)
@safe_task_execution
def reprocess_book(
    item_id: int,
    title: str = "",
    author: str = "",
    publisher: str = "",
    published: str = "",
    language: str = "",
    edition: str = "",
    series: str | dict[str, Any] = "",
    series_number: int | None = None,
    job_id: int | None = None,
) -> BookProcessingResult:
    """
    Reprocess an existing book.

    Fetches the book, clears existing sections, re-parses the file,
    and re-runs the full processing pipeline.

    Args:
        item_id: ID of the book to reprocess
        title/author/etc: Optional metadata overrides
        job_id: Optional job ID for status tracking
    """
    logger.info(f"Reprocessing book {item_id} (job_id={job_id})")

    with make_session() as session:
        if job_id:
            job_utils.start_job(session, job_id)
            session.commit()

        # Preserve the owner/project across reingest: prepare_book_for_reingest
        # deletes the existing sections (which hold the access columns), so read
        # them first or reingest would silently reset the book to unowned.
        existing_section = (
            session.query(BookSection)
            .filter(BookSection.book_id == item_id)
            .first()
        )
        preserved_creator = existing_section.creator_id if existing_section else None
        preserved_project = existing_section.project_id if existing_section else None

        book = prepare_book_for_reingest(session, item_id)
        if not book:
            error = f"Book {item_id} not found"
            if job_id:
                job_utils.fail_job(session, job_id, error)
                session.commit()
            return {"status": "error", "error": error}

        # Re-parse the ebook from the original file
        if not book.file_path:
            error = f"Book {item_id} has no file_path"
            if job_id:
                job_utils.fail_job(session, job_id, error)
                session.commit()
            return {"status": "error", "error": error}
        # Stored relative to FILE_STORAGE_DIR, like every item's file.
        ebook = validate_and_parse_book(str(settings.FILE_STORAGE_DIR / book.file_path))

        return execute_book_processing(
            session,
            book,
            ebook,
            title=title,
            author=author,
            publisher=publisher,
            published=published,
            language=language,
            edition=edition,
            series=series,
            series_number=series_number,
            creator_id=preserved_creator,
            project_id=preserved_project,
            job_id=job_id,
            reingest=True,
        )
