"""Tests for query_analysis module."""

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone

import pytest

from memory.agents.call import LLMError
from memory.agents.provider_keys import credential
from memory.api.search import query_analysis
from tests.memory.agents.fakes import reply, submitted

NOW = datetime(2026, 10, 22, 3, 30, tzinfo=timezone.utc)

ANSWER = {
    "cleaned_query": "bottom line",
    "query_variants": ["v"], "recalled_content": ["The Bottom Line"],
    "start_date": None, "end_date": None,
}

@pytest.fixture(autouse=True)
def no_cached_analyses(monkeypatch):
    monkeypatch.setattr(query_analysis, "_analysis_cache", {})


async def slow():
    await asyncio.sleep(5)
    return submitted(ANSWER)


async def rate_limited():
    raise ConnectionError("429 rate limited")


async def model_refused():
    raise LLMError("answered without submitting a result")


@pytest.mark.asyncio
async def test_analysis_returns_the_cleaned_query_variants_and_recalled_titles(db_session, llm_key, scripted_llm):
    scripted_llm.script = [submitted(ANSWER)]

    result = await query_analysis.analyze_query("that thing about the bottom line", NOW, credential(llm_key, None))

    assert (result.success, result.cleaned_query, result.query_variants, result.recalled_content) == (
        True, "bottom line", ["v"], ["The Bottom Line"]
    )


def test_the_prompt_carries_the_clock_and_the_query():
    assert query_analysis.analysis_prompt("q", NOW) == "Current date/time: Thursday 2026-10-22 03:30 UTC\nQuery: q"


@pytest.mark.asyncio
async def test_without_a_key_analysis_is_skipped(scripted_llm):
    result = await query_analysis.analyze_query("q", NOW, None)

    assert (result.success, result.cleaned_query, scripted_llm.requests) == (False, "q", [])


@pytest.mark.parametrize("answer", [slow, rate_limited, model_refused, reply("not a submission")])
@pytest.mark.asyncio
async def test_a_failed_analysis_searches_the_query_as_typed(
    db_session, llm_key, scripted_llm, caplog, answer
):
    scripted_llm.script = [answer]

    with caplog.at_level(logging.DEBUG, logger=query_analysis.__name__):
        result = await query_analysis.analyze_query("secret q", NOW, credential(llm_key, None), timeout=0.05)

    assert (result.success, result.cleaned_query, query_analysis._analysis_cache) == (False, "secret q", {})
    # The searcher's own failures aren't the operator's, and stay out of their logs.
    records = [r for r in caplog.records if r.name == query_analysis.__name__]
    assert [(r.levelno, "secret" in r.getMessage()) for r in records] == [(logging.WARNING, False)]


@pytest.mark.parametrize(
    "now, expected",
    [
        (NOW, "Thursday 2026-10-22 03:30 UTC"),
        (datetime(2026, 1, 4, 23, 5, tzinfo=timezone.utc), "Sunday 2026-01-04 23:05 UTC"),
        # A non-UTC clock is converted, so the model always reasons in UTC
        (
            datetime(2026, 10, 22, 1, 0, tzinfo=timezone(timedelta(hours=2))),
            "Wednesday 2026-10-21 23:00 UTC",
        ),
    ],
)
@pytest.mark.asyncio
async def test_the_clock_goes_in_the_user_message(db_session, llm_key, scripted_llm, now, expected):
    scripted_llm.script = [submitted(ANSWER)]

    await query_analysis.analyze_query("what happened yesterday", now, credential(llm_key, None))

    request = scripted_llm.requests[0]
    assert expected in request["messages"][0].content[0].text
    assert expected not in request["system"]


@pytest.mark.parametrize(
    "start, end, expected_start, expected_end",
    [
        ("2026-10-19", "2026-10-22", date(2026, 10, 19), date(2026, 10, 22)),
        ("2026-10-19", None, date(2026, 10, 19), None),
        (None, "2026-01-31", None, date(2026, 1, 31)),
        (None, None, None, None),
        # Reversed bounds are swapped rather than matching nothing
        ("2026-10-22", "2026-10-19", date(2026, 10, 19), date(2026, 10, 22)),
        # An unparseable date is dropped rather than failing the whole analysis
        ("last monday", "2026-10-22", None, date(2026, 10, 22)),
    ],
)
@pytest.mark.asyncio
async def test_analysis_parses_the_date_range(
    db_session, llm_key, scripted_llm, start, end, expected_start, expected_end
):
    scripted_llm.script = [submitted(ANSWER | {"start_date": start, "end_date": end})]

    result = await query_analysis.analyze_query("q", NOW, credential(llm_key, None))

    assert (result.success, result.start_date, result.end_date) == (True, expected_start, expected_end)


@pytest.mark.asyncio
async def test_the_analysis_cache_is_per_day(db_session, llm_key, scripted_llm):
    scripted_llm.script = [submitted(ANSWER), submitted(ANSWER)]
    key = credential(llm_key, None)

    await query_analysis.analyze_query("what happened today", NOW, key)
    await query_analysis.analyze_query("what happened today", NOW + timedelta(hours=1), key)
    await query_analysis.analyze_query("what happened today", NOW + timedelta(days=1), key)

    assert len(scripted_llm.requests) == 2


@pytest.mark.parametrize(
    "query, expected",
    [
        ("Links For September 2014", True),
        ("posts from 2024", True),
        ("what happened yesterday", True),
        ("meetings today", True),
        ("emails since Monday", True),
        ("posts from the last 3 weeks", True),
        ("past month of notes", True),
        ("this weekend's plans", True),
        ("the essay I read in recent weeks", True),
        ("calls tomorrow", True),
        ("upcoming deadlines", True),
        ("next week's sync", True),
        ("three days ago", True),
        ("AI forecasts from the 2020s", True),
        ("music of the 90s", True),
        ("music of the '90s", True),
        ("notes from Sept", True),
        ("board meeting dec 3", True),
        ("Q3 planning", True),
        ("summer reading list", True),
        ("trip plans for next fall", True),
        ("what we talked about last night", True),
        ("tabooing your words", False),
        ("why rents fall when supply rises", False),
        ("the q-learning paper", False),
        ("mar-a-lago coverage", False),
        ("AI lying next-token predictor", False),
        ("why people may still be progressing", False),
        ("the 1000 genomes project", False),
        ("a recent essay on priors", False),
    ],
)
def test_mentions_date(query, expected):
    assert query_analysis.mentions_date(query) is expected
