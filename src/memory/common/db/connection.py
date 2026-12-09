"""
Database connection utilities.
"""

import json
from contextlib import contextmanager
from typing import Any, Generator, TypeAlias
from psycopg2.errors import LockNotAvailable
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker, scoped_session, Session

from memory.common import settings

# Type alias for functions that accept either a regular Session or a scoped_session
# This is useful because scoped_session proxies to Session but has a different type
DBSession: TypeAlias = Session | scoped_session[Session]

# Postgres-side safety net: any session that sits "idle in transaction" longer
# than this gets killed by the server, so a leaked Session can't permanently
# pin a pooled connection. Combined with pool_pre_ping below, the pool then
# transparently replaces the dead connection on next checkout.
IDLE_IN_TRANSACTION_TIMEOUT_MS = 60_000
# How long a request a person waits on, such as a cancel, waits for a row lock.
INTERACTIVE_LOCK_TIMEOUT = "3s"


def strip_nul(value: Any) -> Any:
    """``value`` with NUL characters removed from every string in it."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, list):
        return [strip_nul(v) for v in value]
    if isinstance(value, tuple):
        return tuple(strip_nul(v) for v in value)
    if isinstance(value, dict):
        return {strip_nul(k): strip_nul(v) for k, v in value.items()}
    return value


@event.listens_for(Engine, "before_cursor_execute", retval=True)
def strip_nul_from_parameters(conn, cursor, statement, parameters, context, executemany):
    # Postgres text can't hold NUL and psycopg2 rejects the whole statement over
    # one, while ingested text (mail, session transcripts, files) can carry them.
    return statement, strip_nul(parameters)


# Cached engine and session factory for connection pooling
_engine = None
_session_factory = None


def get_engine():
    """Get or create SQLAlchemy engine with connection pooling.

    The engine is cached to ensure connection pooling works correctly.
    Creating a new engine for each request would bypass the pool.
    """
    global _engine
    if _engine is None:
        connect_args: dict = {}
        if settings.DB_URL.startswith(("postgresql://", "postgresql+psycopg2://")):
            # -c options=... is psycopg2's way to set GUCs at connect time
            connect_args["options"] = (
                f"-c idle_in_transaction_session_timeout={IDLE_IN_TRANSACTION_TIMEOUT_MS}"
            )
        _engine = create_engine(
            settings.DB_URL,
            pool_pre_ping=True,  # Verify connections before use
            pool_recycle=3600,   # Recycle connections after 1 hour
            # Error text reaches logs, task results and run errors; bound values are user data.
            hide_parameters=True,
            connect_args=connect_args,
            # JSON is serialised before before_cursor_execute sees it, and jsonb
            # rejects the \u0000 escapes that NULs become.
            json_serializer=lambda value: json.dumps(strip_nul(value)),
        )
    return _engine


def get_session_factory():
    """Get or create a cached session factory for SQLAlchemy sessions.

    expire_on_commit=False: keep loaded attributes valid after commit().
    The default (True) causes a subsequent attribute read to issue a fresh
    SELECT which auto-begins a new transaction. If the surrounding code
    then returns/raises before the session's own commit/close, that
    transaction can leak as `idle in transaction` and pin the connection.
    """
    global _session_factory
    if _session_factory is None:
        engine = get_engine()
        _session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    return _session_factory


def get_session() -> Generator[Session, None, None]:
    """FastAPI dependency for database sessions"""
    session_factory = get_session_factory()
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


@contextmanager
def make_session() -> Generator[Session, None, None]:
    """
    Context manager for database sessions.

    Creates a plain session, commits on success, rolls back on exception,
    and always closes to return the connection to the pool.

    Yields:
        SQLAlchemy session that will be automatically committed/rolled back
    """
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@contextmanager
def released(session: DBSession) -> Generator[None, None, None]:
    """Commit, then refuse any use of `session` until the block ends.

    For slow network I/O: a transaction left idle across it outlives
    IDLE_IN_TRANSACTION_TIMEOUT_MS and Postgres kills the connection. A stray
    query, lazy load or expired-attribute read inside the block would quietly
    open one; here it raises InvalidRequestError instead, so tests catch it.
    What is loaded stays readable, whatever the session's expire_on_commit.
    """
    target = session() if isinstance(session, scoped_session) else session
    expire, target.expire_on_commit = target.expire_on_commit, False
    try:
        target.commit()
    finally:
        target.expire_on_commit = expire
    target.autobegin = False
    try:
        yield
    finally:
        target.autobegin = True


def limit_statement_time(db: DBSession, seconds: float) -> None:
    """Postgres cancels this transaction's statements after ``seconds``. A thread
    whose caller stopped waiting can't be cancelled, so its query must stop itself."""
    db.execute(text(f"SET LOCAL statement_timeout = {max(1, round(seconds * 1000))}"))


@contextmanager
def busy_after_lock_timeout(db: DBSession, what: str) -> Generator[None, None, None]:
    """Row locks taken inside wait at most INTERACTIVE_LOCK_TIMEOUT for the rest of the
    transaction, then fail as a ValueError saying `what` is busy. Pending writes are
    flushed before leaving, so a lock their statements wait on is reported the same way."""
    db.execute(text(f"SET LOCAL lock_timeout = '{INTERACTIVE_LOCK_TIMEOUT}'"))
    try:
        yield
        db.flush()
    except OperationalError as e:
        if not isinstance(e.orig, LockNotAvailable):
            raise
        raise ValueError(f"{what} is busy; try again in a moment") from e
