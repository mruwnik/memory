"""Canonical ISO-8601 datetime parsing.

Many call sites in the codebase used to inline
``datetime.fromisoformat(s.replace("Z", "+00:00"))`` to handle the
trailing-``Z`` UTC form emitted by GitHub, Anthropic transcripts, web
APIs, etc. The replace-then-parse idiom was duplicated in 15+ places
and at least two competing helpers (``parse_github_date`` in
``common/github/types.py`` and ``parse_datetime`` in
``api/MCP/servers/polling.py``) implemented it with different
error-handling conventions.

This module is the single source of truth.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo


def parse_iso_datetime(s: str | None) -> datetime | None:
    """Parse an ISO-8601 datetime, accepting the trailing-Z UTC form.

    Returns ``None`` for missing / empty / unparseable input. Caller
    must decide whether to raise or default — we don't make that
    decision here so the helper is reusable across both
    "garbage-in-None-out" and "raise on bad input" call sites.
    """
    if not s or not isinstance(s, str):
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def parse_iso_datetime_utc(s: str | None) -> datetime | None:
    """Like ``parse_iso_datetime`` but normalises naive results to UTC.

    Useful at boundaries where downstream code compares timestamps with
    ``datetime.now(timezone.utc)`` and would crash on naive values.
    """
    dt = parse_iso_datetime(s)
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def parse_wall_clock_utc(s: str | None, tz: str) -> datetime | None:
    """Parse an ISO-8601 datetime to naive UTC, reading one without an offset as
    local time in the IANA zone ``tz``."""
    dt = parse_iso_datetime(s)
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz))
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def as_utc(dt: datetime, tz: str) -> datetime:
    """``dt`` as aware UTC, reading a naive one as wall-clock time in the IANA zone ``tz``."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz))
    return dt.astimezone(timezone.utc)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def local_today(tz: str) -> date:
    """Today's date on the wall clock of the IANA zone ``tz``."""
    return now_utc().astimezone(ZoneInfo(tz)).date()


def local_midnight(day: date, tz: str) -> datetime:
    """The instant ``day`` begins in the IANA zone ``tz``, in UTC."""
    return datetime.combine(day, time(), ZoneInfo(tz)).astimezone(timezone.utc)


def is_bare_date(s: str) -> bool:
    return len(s) == 10 and s[4] == "-" and s[7] == "-"


def parse_local(s: str | None, tz: str, whole_day: bool = False) -> datetime | None:
    """Parse an ISO-8601 date or datetime to aware UTC, on the wall clock of the
    IANA zone ``tz`` unless it carries an offset. A bare date is the start of
    that day there, or with ``whole_day`` the start of the next, so it ends a
    range that includes it."""
    dt = parse_iso_datetime(s)
    if s is None or dt is None:
        return None
    if is_bare_date(s.strip()):
        return local_midnight(dt.date() + timedelta(days=whole_day), tz)
    return as_utc(dt, tz)
