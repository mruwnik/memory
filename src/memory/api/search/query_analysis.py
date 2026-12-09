"""
LLM-based query analysis for intelligent search preprocessing.

Uses a fast LLM (Haiku) to analyze natural language queries and extract:
- Cleaned query: the actual search terms with meta-language removed
- Query variants: alternative phrasings to search
- Recalled content: specific titles/essays the LLM recalls that match the query
- Date range: absolute dates for relative time references ("since Monday")

This runs in parallel with HyDE for maximum efficiency.
"""

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from memory.agents.call import run_agent
from memory.agents.provider_keys import Credential
from memory.agents.system import QUERY_ANALYSIS
from memory.common.metrics import record_metric

logger = logging.getLogger(__name__)


@dataclass
class QueryAnalysis:
    """Result of LLM-based query analysis."""

    cleaned_query: str = ""
    query_variants: list[str] = field(default_factory=list)
    recalled_content: list[str] = field(default_factory=list)  # Titles/essays LLM recalls
    start_date: date | None = None
    end_date: date | None = None
    success: bool = False


# "May" and "fall" are left out bare, being far more common as verbs; so is "mar"
# before a hyphen (Mar-a-Lago).
SEASONS = r"spring|summer|autumn|winter"
DATE_WORDS = re.compile(
    r"\b(19|20)\d\d\b|\b(19|20)?\d0s\b|'\d0s\b"
    r"|\b(yesterday|today|tonight|tomorrow|upcoming|ago|since|last\s+night)\b"
    r"|\b(last|this|past|previous|recent|next)\s+(\d+\s+)?"
    rf"(weeks?|months?|years?|days?|weekend|decade|quarter|fall|{SEASONS})\b"
    r"|\b(january|february|march|april|june|july|august|september|october|november|december)\b"
    r"|\b(jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\b\.?(?!-)"
    r"|\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"
    rf"|\bq[1-4]\b|\b({SEASONS})\b",
    re.IGNORECASE,
)


def mentions_date(query: str) -> bool:
    """Whether `query` names a date or time window, the only queries analysis helps:
    on the rest its variants and recalled titles, searched as extra queries, pull
    the results away from what was asked."""
    return DATE_WORDS.search(query) is not None


def parse_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def date_range(start: str | None, end: str | None) -> tuple[date | None, date | None]:
    start_date, end_date = parse_date(start), parse_date(end)
    if start_date and end_date and start_date > end_date:
        return end_date, start_date
    return start_date, end_date


def format_now(now: datetime) -> str:
    return f"{now.astimezone(timezone.utc):%A %Y-%m-%d %H:%M} UTC"


def analysis_prompt(query: str, now: datetime) -> str:
    """The per-call half of the analysis: the clock and the query."""
    return f"Current date/time: {format_now(now)}\nQuery: {query}"


# Cache for recent analyses (LRU-style: accessed entries move to end)
_analysis_cache: dict[str, QueryAnalysis] = {}
_analysis_cache_lock: asyncio.Lock | None = None
_CACHE_MAX_SIZE = 100


def _get_cache_lock() -> asyncio.Lock:
    """Lazily initialize the cache lock to avoid event loop issues."""
    global _analysis_cache_lock
    if _analysis_cache_lock is None:
        _analysis_cache_lock = asyncio.Lock()
    return _analysis_cache_lock


async def analyze_query(
    query: str, now: datetime, key: Credential | None, timeout: float = 3.0
) -> QueryAnalysis:
    """A cleaned query, variants, recalled titles and a date range for `query`,
    with relative dates resolved against `now`. Without a key, or when the call
    fails or times out, the query is searched as typed."""
    if key is None:
        return QueryAnalysis(cleaned_query=query)

    # Relative dates resolve differently each day
    cache_key = f"{now.astimezone(timezone.utc):%Y-%m-%d} {query.lower().strip()}"
    async with _get_cache_lock():
        if cache_key in _analysis_cache:
            # Move to end for LRU behavior (Python 3.7+ dicts maintain insertion order)
            result = _analysis_cache.pop(cache_key)
            _analysis_cache[cache_key] = result
            return result

    result = QueryAnalysis(cleaned_query=query)
    try:
        answer = await asyncio.wait_for(
            run_agent(QUERY_ANALYSIS.slug, analysis_prompt(query, now), key=key),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        logger.warning("Query analysis timed out")
        record_metric("search", "query_analysis", status="timeout", labels={"query_length": len(query)})
        return result
    except Exception as e:
        # LLMError (mostly the searcher's own key spent or refused) or a provider's
        # transient error: search goes on unanalysed. Its text can carry the key's label.
        logger.warning(f"Query analysis failed: {type(e).__name__}")
        record_metric("search", "query_analysis", status="error", labels={"error": type(e).__name__})
        return result

    data = answer.data
    assert data is not None  # an agent with a result schema returns data or raises
    result.cleaned_query = data["cleaned_query"]
    result.query_variants = data["query_variants"]
    result.recalled_content = data["recalled_content"]
    result.start_date, result.end_date = date_range(data["start_date"], data["end_date"])
    result.success = True
    logger.debug(f"Query analysis: dates={result.start_date}..{result.end_date}")

    # Cache the result (evicts oldest entries first - LRU since we move on access)
    async with _get_cache_lock():
        if len(_analysis_cache) >= _CACHE_MAX_SIZE:
            # Remove oldest half (front of dict = least recently used)
            for stale in list(_analysis_cache)[: _CACHE_MAX_SIZE // 2]:
                del _analysis_cache[stale]
        _analysis_cache[cache_key] = result
    return result
