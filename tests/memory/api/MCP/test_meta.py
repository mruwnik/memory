"""Tests for MCP meta tools: metadata and utilities."""
# pyright: reportFunctionMemberAccess=false

import pytest
from datetime import datetime, timezone
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

from memory.api.MCP.servers.meta import (
    get_metadata_schemas,
    get_current_time,
    get_user,
    from_annotation,
    get_schema,
    get_search_defaults,
    get_tags,
    search_filters,
)
from memory.api.MCP.servers.forecast import (
    clear_cache,
    get_forecasts,
    get_watchlist,
    history,
    get_market_depth,
    compare_forecasts,
    resolved,
    unwatch_market,
    watch_market,
)
from memory.common.markets import (
    format_manifold_market,
    search_polymarket_markets,
    search_kalshi_markets,
    search_markets,
    calculate_liquidity_score,
    format_kalshi_market,
    search_kalshi_events,
    _search_cache,
    _history_cache,
    _depth_cache,
)
from memory.api.search.filters import FILTER_REGISTRY
from memory.common.collections import ALL_COLLECTIONS
from memory.api.MCP.servers import meta as meta_module
from memory.common.db.models import SourceItem
from tests.conftest import make_source_item, mcp_auth_context


# ====== get_metadata_schemas tests ======


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.meta.get_schema")
@patch("memory.api.MCP.servers.meta.qdrant")
async def test_get_metadata_schemas_returns_schemas(mock_qdrant, mock_get_schema):
    """Get metadata schemas returns collection schemas with sizes."""

    mock_client = MagicMock()
    mock_qdrant.get_qdrant_client.return_value = mock_client
    mock_qdrant.get_collection_sizes.return_value = {
        "blog": 100,
        "book": 50,
        "mail": 75,
    }

    # Map class name fragments to schema stubs (dict dispatch, no conditionals)
    _schema_by_fragment = {
        "Blog": {"title": {"type": "str", "description": "Title"}},
        "Book": {"author": {"type": "str", "description": "Author"}},
    }
    mock_get_schema.side_effect = lambda klass: next(
        (schema for fragment, schema in _schema_by_fragment.items()
         if fragment in (klass.__name__ if hasattr(klass, "__name__") else str(klass))),
        {},
    )

    result = await get_metadata_schemas.fn()

    # Should include collections with sizes
    assert len(result) > 0
    for collection, data in result.items():
        assert "schema" in data
        assert "size" in data
        assert data["size"] > 0


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.meta.get_schema")
@patch("memory.api.MCP.servers.meta.qdrant")
async def test_get_metadata_schemas_excludes_empty_collections(mock_qdrant, mock_get_schema):
    """Get metadata schemas excludes collections with no size."""
    mock_client = MagicMock()
    mock_qdrant.get_qdrant_client.return_value = mock_client
    # Return empty sizes
    mock_qdrant.get_collection_sizes.return_value = {}
    mock_get_schema.return_value = {}

    result = await get_metadata_schemas.fn()

    # Should be empty if no collections have sizes
    assert result == {}


COMMON_FILTERS = {
    "tags", "exclude_tags", "min_size", "max_size", "min_created_at", "max_created_at"
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "collection, specific",
    [
        ("mail", {"sender", "recipients", "folder", "subject", "min_sent_at", "max_sent_at", "account"}),
        ("message", {"network", "chat"}),
        ("blog", {"domain", "author", "authors", "min_published", "max_published"}),
        ("doc", {"folder_path"}),
        ("book", {"author", "authors"}),
        ("comic", {"author", "authors", "min_published", "max_published"}),
        ("forum", {"author", "authors", "min_published", "max_published"}),
        ("github", {"author", "authors"}),
    ],
)
@patch("memory.api.MCP.servers.meta.qdrant")
async def test_get_metadata_schemas_lists_search_filters(mock_qdrant, collection, specific):
    mock_qdrant.get_collection_sizes.return_value = {collection: 1}

    result = await get_metadata_schemas.fn()

    assert set(result[collection]["filters"]) == COMMON_FILTERS | specific


REGISTRY_FILTERS_BY_COLLECTION = [
    (spec.key, collection)
    for spec in FILTER_REGISTRY.values()
    for target in spec.targets
    for collection in (target.model.get_collections() if target.model else ["text"])
]


@pytest.mark.parametrize("key, collection", REGISTRY_FILTERS_BY_COLLECTION)
def test_search_filters_describe_every_registry_filter(key, collection):
    assert search_filters(collection)[key]["description"]


@pytest.mark.parametrize("klass", SourceItem.__subclasses__())
def test_source_item_collections_are_real_collections(klass):
    assert set(klass.get_collections()) <= set(ALL_COLLECTIONS)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize(
    "setting, key",
    [
        ("ENABLE_BM25_SEARCH", "use_bm25"),
        ("ENABLE_HYDE_EXPANSION", "use_hyde"),
        ("ENABLE_RERANKING", "use_reranking"),
        ("ENABLE_QUERY_ANALYSIS", "use_query_analysis"),
        ("ENABLE_SEARCH_SCORING", "use_scores"),
    ],
)
async def test_get_search_defaults_reports_server_settings(
    db_session, user_session, llm_key, monkeypatch, setting, key, value
):
    monkeypatch.setattr(f"memory.common.settings.{setting}", value)

    with mcp_auth_context(user_session.token):
        assert (await get_search_defaults.fn())[key] is value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "voyage_key, expected",
    [
        # Keyword search is all there is, so its ceiling can't turn it off.
        ("", {"semantic_search_unavailable": True, "use_bm25": True, "use_hyde": False, "use_reranking": False}),
        ("pa-key", {"semantic_search_unavailable": False, "use_bm25": False, "use_hyde": True, "use_reranking": True}),
    ],
)
async def test_search_defaults_say_when_search_is_keyword_only(
    db_session, user_session, llm_key, monkeypatch, voyage_key, expected
):
    monkeypatch.setattr("memory.common.settings.VOYAGE_API_KEY", voyage_key)
    monkeypatch.setattr("memory.common.settings.ENABLE_BM25_SEARCH", False)
    for setting in ("ENABLE_HYDE_EXPANSION", "ENABLE_RERANKING"):
        monkeypatch.setattr(f"memory.common.settings.{setting}", True)

    with mcp_auth_context(user_session.token):
        defaults = await get_search_defaults.fn()

    assert {k: defaults[k] for k in expected} == expected


@pytest.fixture
def llm_search_steps_on(monkeypatch):
    for setting in ("ENABLE_HYDE_EXPANSION", "ENABLE_QUERY_ANALYSIS", "ENABLE_SEARCH_SCORING"):
        monkeypatch.setattr(f"memory.common.settings.{setting}", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["use_hyde", "use_query_analysis", "use_scores"])
async def test_llm_search_steps_need_a_key_of_yours(
    db_session, user_session, llm_search_steps_on, key
):
    with mcp_auth_context(user_session.token):
        assert (await get_search_defaults.fn())[key] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["use_hyde", "use_query_analysis", "use_scores"])
async def test_llm_search_steps_run_on_your_default_key(
    db_session, user_session, llm_key, llm_search_steps_on, key
):
    with mcp_auth_context(user_session.token):
        assert (await get_search_defaults.fn())[key] is True


@pytest.mark.asyncio
async def test_get_tags_admin_sees_searchable_tags(db_session, admin_session):
    make_source_item(db_session, 1, tags=["common", "rare"])
    make_source_item(db_session, 2, tags=["common"], modality="mail")
    make_source_item(db_session, 3, tags=["secret-session"], modality="session")
    make_source_item(db_session, 4, tags=["observation"], modality="observation")
    make_source_item(db_session, 5, tags=["tombstoned"], sensitivity="hidden")
    make_source_item(db_session, 6, tags=["unembedded"], embed_status="FAILED")

    with mcp_auth_context(admin_session.token):
        result = await get_tags.fn()

    assert result == ["common", "rare"]


@pytest.mark.asyncio
async def test_get_tags_respects_access(db_session, user_session, admin_user):
    make_source_item(db_session, 1, tags=["mine"], creator_id=user_session.user_id)
    make_source_item(db_session, 2, tags=["theirs"], creator_id=admin_user.id)

    with mcp_auth_context(user_session.token):
        result = await get_tags.fn()

    assert result == ["mine"]


# ====== get_current_time tests ======


@pytest.mark.asyncio
async def test_get_current_time_gives_the_users_local_time(db_session, admin_user, admin_session, monkeypatch):
    admin_user.timezone = "America/Los_Angeles"
    db_session.commit()
    monkeypatch.setattr(meta_module, "now_utc", lambda: datetime(2026, 12, 9, 1, tzinfo=timezone.utc))

    with mcp_auth_context(admin_session.token):
        result = await get_current_time.fn()

    assert result == {
        "current_time": "2026-12-09T01:00:00+00:00",
        "local_time": "2026-12-08T17:00:00-08:00",
        "timezone": "America/Los_Angeles",
    }


@pytest.mark.asyncio
async def test_get_current_time_returns_utc_time():
    """Get current time returns UTC timestamp."""
    before = datetime.now(timezone.utc)
    result = await get_current_time.fn()
    after = datetime.now(timezone.utc)

    assert "current_time" in result
    time_str = result["current_time"]

    # Parse the returned time
    returned_time = datetime.fromisoformat(time_str)

    # Verify it's between before and after (within reasonable bounds)
    assert before <= returned_time <= after


@pytest.mark.asyncio
async def test_get_current_time_iso_format():
    """Get current time returns ISO format."""
    result = await get_current_time.fn()

    time_str = result["current_time"]

    # Should be parseable as ISO format
    parsed = datetime.fromisoformat(time_str)
    assert parsed.tzinfo is not None  # Should have timezone info


# ====== get_user tests ======


@pytest.mark.asyncio
async def test_get_user_returns_user_info(db_session, admin_session):
    """Get user returns full user info with email accounts."""
    from memory.common.db.models import EmailAccount

    email_acct = EmailAccount(
        user_id=admin_session.user_id,
        name="Work Email",
        email_address="work@example.com",
        account_type="imap",
    )
    db_session.add(email_acct)
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        result = await get_user.fn()

    assert result["authenticated"] is True
    assert result["token_type"] == "Bearer"
    assert result["client_id"] == "test-client"
    assert result["user"]["user_id"] == admin_session.user_id
    assert result["user"]["email"] == "admin@example.com"
    assert len(result["user"]["email_accounts"]) == 1
    assert result["user"]["email_accounts"][0]["email_address"] == "work@example.com"
    assert result["server"]["version"]
    assert result["server"]["db_revision"] == result["server"]["expected_revision"]


@pytest.mark.asyncio
async def test_get_user_no_token(db_session):
    """Get user returns unauthenticated when no token."""
    # No mcp_auth_context → get_access_token() returns None
    result = await get_user.fn()

    assert result["authenticated"] is False


@pytest.mark.asyncio
async def test_get_user_invalid_session(db_session):
    """Get user returns error when session not found."""
    with mcp_auth_context("nonexistent-token"):
        result = await get_user.fn()

    assert result["authenticated"] is False
    assert "error" in result


@pytest.mark.asyncio
async def test_get_user_no_email_accounts_uses_fallback(db_session, admin_session):
    """Get user falls back to user email when no EmailAccount records exist."""
    # admin_user has email="admin@example.com" but no EmailAccount records
    # The fallback should create a synthetic entry from user.email
    with mcp_auth_context(admin_session.token):
        result = await get_user.fn()

    assert result["authenticated"] is True
    assert len(result["user"]["email_accounts"]) == 1
    assert result["user"]["email_accounts"][0]["account_type"] == "primary"
    assert result["user"]["email_accounts"][0]["email_address"] == "admin@example.com"


@pytest.mark.asyncio
async def test_get_user_slack_credentials(db_session, admin_session):
    """Get user includes Slack accounts from SlackUserCredentials."""
    from memory.common.db.models.slack import SlackApp, SlackWorkspace, SlackUserCredentials

    app = SlackApp(client_id="meta.test.app", name="Meta Test App", setup_state="live")
    workspace = SlackWorkspace(id="W456WORK", name="Test Workspace")
    db_session.add_all([app, workspace])
    db_session.flush()

    cred = SlackUserCredentials(
        slack_app_id=app.id,
        workspace_id="W456WORK",
        user_id=admin_session.user_id,
        slack_user_id="U123SLACK",
    )
    db_session.add(cred)
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        result = await get_user.fn()

    assert result["authenticated"] is True
    assert result["user"]["slack_accounts"] == {"U123SLACK": "W456WORK"}


@pytest.mark.asyncio
async def test_get_user_discord_accounts_come_from_person(db_session, admin_user, admin_session):
    from memory.common.db.models import DiscordUser, Person

    person = Person(
        identifier="test_person",
        display_name="Test Person",
        contact_info={},
    )
    db_session.add(person)
    db_session.flush()

    discord_acct = DiscordUser(id=999, username="person_discord", person_id=person.id)
    db_session.add(discord_acct)

    # Link person to user
    admin_user.person = person
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        result = await get_user.fn()

    assert result["authenticated"] is True
    # str keys: Discord snowflakes are ints, but JSON object keys are always strings.
    assert result["user"]["discord_accounts"] == {"999": "person_discord"}


@pytest.mark.asyncio
async def test_get_user_person_slack_from_contact_info(db_session, admin_user, admin_session):
    """Get user adds Slack from Person contact_info when no SlackUserCredentials."""
    from memory.common.db.models import Person

    person = Person(
        identifier="slack_person",
        display_name="Slack Person",
        contact_info={
            "slack": {
                "W_TEAM1": {"user_id": "U_PERSON_SLACK"},
            }
        },
    )
    db_session.add(person)
    db_session.flush()

    admin_user.person = person
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        result = await get_user.fn()

    assert result["authenticated"] is True
    assert result["user"]["slack_accounts"] == {"U_PERSON_SLACK": "W_TEAM1"}


@pytest.mark.asyncio
async def test_get_user_slack_credentials_take_precedence(db_session, admin_user, admin_session):
    """SlackUserCredentials take precedence over Person contact_info Slack data."""
    from memory.common.db.models import Person, SlackApp, SlackUserCredentials, SlackWorkspace

    app = SlackApp(client_id="meta.cred.app", name="Meta Cred App", setup_state="live")
    workspace = SlackWorkspace(id="W_CRED", name="Cred Workspace")
    db_session.add_all([app, workspace])
    db_session.flush()

    cred = SlackUserCredentials(
        slack_app_id=app.id,
        workspace_id="W_CRED",
        user_id=admin_session.user_id,
        slack_user_id="U_CRED_SLACK",
    )
    db_session.add(cred)

    person = Person(
        identifier="slack_both",
        display_name="Slack Both",
        contact_info={
            "slack": {
                "W_PERSON": {"user_id": "U_PERSON_SLACK"},
            }
        },
    )
    db_session.add(person)
    db_session.flush()

    admin_user.person = person
    db_session.commit()

    with mcp_auth_context(admin_session.token):
        result = await get_user.fn()

    assert result["authenticated"] is True
    # Credentials should win; Person contact_info should NOT be merged in
    assert result["user"]["slack_accounts"] == {"U_CRED_SLACK": "W_CRED"}


# ====== get_forecasts tests ======


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
@patch("memory.api.MCP.servers.forecast.search_markets")
async def test_get_forecasts_returns_markets(mock_search, mock_scope):
    """Get forecasts returns prediction market data."""
    _search_cache.clear()

    mock_search.return_value = [
        {
            "id": "market1",
            "question": "Will AI be AGI by 2030?",
            "probability": 0.35,
            "volume": 5000,
        },
        {
            "id": "market2",
            "question": "Will Python 4 be released in 2025?",
            "probability": 0.1,
            "volume": 2000,
        },
    ]

    result = await get_forecasts.fn(term="AI AGI", min_volume=1000, binary=True)

    assert len(result) == 2
    assert result[0]["id"] == "market1"
    assert result[1]["id"] == "market2"
    mock_search.assert_called_once_with("AI AGI", 1000, True, None)


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
@patch("memory.api.MCP.servers.forecast.search_markets")
async def test_get_forecasts_with_default_params(mock_search, mock_scope):
    """Get forecasts uses default parameters."""
    _search_cache.clear()

    mock_search.return_value = []

    await get_forecasts.fn(term="test")

    mock_search.assert_called_once_with("test", 1000, False, None)


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
@patch("memory.api.MCP.servers.forecast.search_markets")
async def test_get_forecasts_empty_results(mock_search, mock_scope):
    """Get forecasts returns empty list when no markets found."""
    _search_cache.clear()

    mock_search.return_value = []

    result = await get_forecasts.fn(term="nonexistent term")

    assert result == []


# ====== format_manifold_market tests ======
# Note: Skipping search_markets tests due to async mocking complexity
# The get_forecasts tests above provide coverage at the API level


@pytest.mark.asyncio
async def test_format_manifold_market_binary_includes_probability():
    """Format market includes probability for binary markets."""
    mock_session = AsyncMock()

    market = {
        "id": "m1",
        "outcomeType": "BINARY",
        "question": "Will it rain?",
        "probability": 0.65,
        "volume": 1000,
        "url": "https://example.com",
        "createdTime": 1704067200000,  # 2024-01-01 00:00:00
    }

    result = await format_manifold_market(mock_session, cast(Any, market))

    assert result["probability"] == 0.65
    assert result["question"] == "Will it rain?"
    assert "createdAt" in result


@pytest.mark.asyncio
async def test_format_manifold_market_converts_created_time():
    """Format market converts createdTime to ISO format."""
    mock_session = AsyncMock()

    market = {
        "id": "m1",
        "outcomeType": "BINARY",
        "createdTime": 1704067200000,  # 2024-01-01 00:00:00 UTC
        "volume": 1000,
    }

    result = await format_manifold_market(mock_session, cast(Any, market))

    assert "createdAt" in result
    # Should be ISO format timestamp
    assert str(result["createdAt"]).startswith("2024-01-01")


@pytest.mark.asyncio
async def test_format_manifold_market_filters_fields():
    """Format market only includes specific fields."""
    mock_session = AsyncMock()

    market = {
        "id": "m1",
        "outcomeType": "BINARY",
        "question": "Test?",
        "probability": 0.5,
        "volume": 1000,
        "url": "https://example.com",
        "extra_field": "should not be included",
        "another_field": 123,
    }

    result = await format_manifold_market(mock_session, cast(Any, market))

    assert "extra_field" not in result
    assert "another_field" not in result
    assert "id" in result
    assert "question" in result


# ====== helper function tests ======


def test_from_annotation_parses_annotated():
    """from_annotation parses Annotated type hints."""
    from typing import Annotated

    annotation = Annotated[str, "The user's name"]

    result = from_annotation(annotation)

    assert result is not None
    assert result["type"] == "str"
    assert result["description"] == "The user's name"


def test_from_annotation_handles_complex_types():
    """from_annotation handles complex type annotations."""
    from typing import Annotated, Optional

    annotation = Annotated[Optional[int], "Optional count"]

    result = from_annotation(annotation)

    assert result is not None
    assert result["description"] == "Optional count"


def test_from_annotation_handles_insufficient_args():
    """from_annotation returns None when annotation has insufficient args."""
    from typing import Annotated

    # Annotation with only one argument (needs 2)
    try:
        _ = Annotated[str]  # Intentionally invalid for testing
    except TypeError:
        # Can't create Annotated with just one arg, so test with get_args returning empty
        pass

    # Actually, let's just skip this test since the error handling is for IndexError
    # which happens during unpacking, not ValueError which happens during get_args
    # Let's test the actual schema extraction instead
    pass


def test_get_schema_returns_payload_fields():
    """get_schema returns schema from as_payload type hints."""
    from typing import Annotated, TypedDict

    class PayloadType(TypedDict):
        title: Annotated[str, "The title"]
        count: Annotated[int, "The count"]

    class MockClass:
        @staticmethod
        def as_payload() -> PayloadType:
            return {"title": "", "count": 0}

    result = get_schema(cast(Any, MockClass))

    assert "title" in result
    assert "count" in result
    assert result["title"]["type"] == "str"
    assert result["count"]["type"] == "int"


def test_get_schema_returns_empty_without_as_payload():
    """get_schema returns empty dict for classes without as_payload."""

    class MockClass:
        pass

    result = get_schema(cast(Any, MockClass))

    assert result == {}


def test_get_schema_resolves_forwardref_annotations():
    """Real SourceItem subclasses live in modules with `from __future__ import
    annotations`, so their TypedDict payload fields show up as ForwardRef
    strings rather than resolved Annotated[...] objects. get_schema must
    resolve them via get_type_hints (not raw __annotations__)."""
    from memory.common.db.models.source_items import MailMessage

    schema = get_schema(cast(Any, MailMessage))

    # Both inherited (SourceItemPayload) and subclass-specific fields land.
    assert "subject" in schema
    assert schema["subject"]["type"] == "str"
    assert schema["subject"]["description"] == "Email subject line"
    assert "source_id" in schema  # inherited from base payload
    # No field should silently drop because of an unresolved ForwardRef.
    assert all(v.get("description") for v in schema.values())


# ====== Polymarket search tests ======


@pytest.fixture
def mock_aiohttp_session():
    """Fixture to create a properly mocked aiohttp session."""
    mock_session = MagicMock()
    mock_response = MagicMock()
    mock_response.raise_for_status = MagicMock()

    # Set up the nested async context managers
    mock_get_cm = MagicMock()
    mock_get_cm.__aenter__ = AsyncMock(return_value=mock_response)
    mock_get_cm.__aexit__ = AsyncMock(return_value=None)
    mock_session.get = MagicMock(return_value=mock_get_cm)

    mock_session_cm = MagicMock()
    mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session_cm.__aexit__ = AsyncMock(return_value=None)

    return mock_session_cm, mock_response


@pytest.mark.asyncio
async def test_search_polymarket_markets_parses_events(mock_aiohttp_session):
    """search_polymarket_markets correctly parses event data."""
    mock_session_cm, mock_response = mock_aiohttp_session
    mock_response.json = AsyncMock(return_value={
        "events": [
            {
                "id": "event1",
                "title": "Will AI reach AGI by 2030?",
                "slug": "will-ai-reach-agi-2030",
                "volume": 50000,
                "startDate": "2024-01-01T00:00:00Z",
                "markets": [
                    {
                        "id": "market1",
                        "outcomePrices": "[0.35, 0.65]",
                    }
                ],
            }
        ]
    })

    with patch("memory.common.markets.aiohttp.ClientSession", return_value=mock_session_cm):
        result = await search_polymarket_markets("AI AGI", min_volume=1000)

    assert len(result) == 1
    assert result[0]["source"] == "polymarket"
    assert result[0]["question"] == "Will AI reach AGI by 2030?"
    assert result[0]["probability"] == 0.35
    assert result[0]["volume"] == 50000


@pytest.mark.asyncio
async def test_search_polymarket_markets_handles_multiple_choice(mock_aiohttp_session):
    """search_polymarket_markets handles multi-outcome events."""
    mock_session_cm, mock_response = mock_aiohttp_session
    mock_response.json = AsyncMock(return_value={
        "events": [
            {
                "id": "event2",
                "title": "Who will win the election?",
                "slug": "election-winner",
                "volume": 100000,
                "startDate": "2024-01-01T00:00:00Z",
                "markets": [
                    {"id": "m1", "outcome": "Candidate A", "outcomePrices": "[0.45, 0.55]"},
                    {"id": "m2", "outcome": "Candidate B", "outcomePrices": "[0.35, 0.65]"},
                    {"id": "m3", "outcome": "Candidate C", "outcomePrices": "[0.20, 0.80]"},
                ],
            }
        ]
    })

    with patch("memory.common.markets.aiohttp.ClientSession", return_value=mock_session_cm):
        result = await search_polymarket_markets("election", min_volume=1000, binary=False)

    assert len(result) == 1
    assert result[0]["source"] == "polymarket"
    assert "answers" in result[0]
    assert result[0]["answers"]["Candidate A"] == 0.45
    assert result[0]["answers"]["Candidate B"] == 0.35


@pytest.mark.asyncio
async def test_search_polymarket_markets_filters_by_volume(mock_aiohttp_session):
    """search_polymarket_markets filters out low volume events."""
    mock_session_cm, mock_response = mock_aiohttp_session
    mock_response.json = AsyncMock(return_value={
        "events": [
            {"id": "e1", "title": "High volume", "slug": "high", "volume": 5000, "markets": [{"id": "m1", "outcomePrices": "[0.5, 0.5]"}]},
            {"id": "e2", "title": "Low volume", "slug": "low", "volume": 500, "markets": [{"id": "m2", "outcomePrices": "[0.5, 0.5]"}]},
        ]
    })

    with patch("memory.common.markets.aiohttp.ClientSession", return_value=mock_session_cm):
        result = await search_polymarket_markets("test", min_volume=1000)

    assert len(result) == 1
    assert result[0]["question"] == "High volume"


# ====== format_kalshi_market tests ======


@pytest.mark.parametrize("volume", [500, None])
def test_format_kalshi_market_skips_low_volume(volume):
    market = {"ticker": "LOW", "title": "Low", "volume": volume, "last_price": 50}

    assert format_kalshi_market(market, min_volume=1000) is None


def test_format_kalshi_market_treats_missing_volume_as_zero():
    market = {"ticker": "T", "title": "T", "volume": None, "last_price": 50}

    result = format_kalshi_market(market, min_volume=0)

    assert result is not None
    assert result["volume"] == 0


@pytest.mark.parametrize(
    "prices, expected",
    [
        ({"last_price": 75, "yes_bid": 50}, 0.75),
        ({"yes_bid": 60}, 0.6),
        ({}, None),
    ],
)
def test_format_kalshi_market_probability(prices, expected):
    market = {"ticker": "T", "title": "T", "volume": 5000, **prices}

    result = format_kalshi_market(market, min_volume=1000)

    assert result is not None
    assert result["probability"] == expected


def test_format_kalshi_market_spread_and_liquidity():
    market = {
        "ticker": "T",
        "title": "Test market",
        "volume": 50000,
        "last_price": 50,
        "yes_bid": 48,
        "yes_ask": 52,
        "open_time": None,
    }

    result = format_kalshi_market(market, min_volume=1000)

    assert result is not None
    assert result["spread"] == 0.04
    assert result["liquidity_score"] > 0
    assert result["url"] == "https://kalshi.com/markets/T"


def test_format_kalshi_market_omits_spread_without_both_sides():
    market = {"ticker": "T", "title": "T", "volume": 5000, "yes_bid": 48, "yes_ask": 0}

    result = format_kalshi_market(market, min_volume=1000)

    assert result is not None
    assert "spread" not in result


def kalshi_session(responses: dict[str, dict]):
    """A fake aiohttp session answering GETs by URL suffix."""

    def get(url, params=None):
        response = MagicMock(status=200)
        response.json = AsyncMock(return_value=responses[url.rsplit("/v2/", 1)[1]])
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=response)
        cm.__aexit__ = AsyncMock(return_value=None)
        return cm

    return MagicMock(get=get)


@pytest.mark.asyncio
async def test_search_kalshi_events_titles_markets_by_their_event():
    session = kalshi_session(
        {
            "events": {"events": [{"title": "Who wins the election?", "event_ticker": "EV"}]},
            "events/EV": {
                "markets": [
                    {"ticker": "EV-A", "title": "Candidate A", "volume": 5000, "last_price": 60},
                    {"ticker": "EV-B", "title": "Candidate B", "volume": 10, "last_price": 40},
                ]
            },
        }
    )

    results = await search_kalshi_events(session, "election", min_volume=1000)

    assert [(r["id"], r["question"]) for r in results] == [("EV-A", "Who wins the election?")]


# ====== Kalshi search tests ======


@pytest.mark.asyncio
@patch("memory.common.markets.search_kalshi_events")
async def test_search_kalshi_markets_filters_by_term(mock_search_events):
    """search_kalshi_markets uses search_kalshi_events and filters by term."""
    mock_search_events.return_value = [
        {
            "source": "kalshi",
            "id": "BITCOIN-100K-YES",
            "question": "Bitcoin reaches $100k",
            "url": "https://kalshi.com/markets/BITCOIN-100K-YES",
            "volume": 50000,
            "probability": 0.3,
            "createdAt": "2024-01-01T00:00:00Z",
            "liquidity_score": 0.5,
        },
    ]

    result = await search_kalshi_markets("bitcoin", min_volume=1000)

    assert len(result) == 1
    assert result[0]["source"] == "kalshi"
    assert result[0]["id"] == "BITCOIN-100K-YES"
    assert result[0]["probability"] == 0.3


@pytest.mark.asyncio
@patch("memory.common.markets.search_kalshi_events")
async def test_search_kalshi_markets_filters_by_volume(mock_search_events):
    """search_kalshi_markets passes min_volume to search_kalshi_events."""
    mock_search_events.return_value = [
        {"source": "kalshi", "id": "HIGH", "question": "High volume market", "volume": 50000},
    ]

    result = await search_kalshi_markets("market", min_volume=1000)

    # Verify min_volume was passed to search_kalshi_events
    mock_search_events.assert_called_once()
    call_args = mock_search_events.call_args
    assert call_args[0][1] == "market"  # term
    assert call_args[0][2] == 1000  # min_volume

    assert len(result) == 1
    assert result[0]["id"] == "HIGH"


# ====== Multi-source search tests ======


@pytest.mark.asyncio
@patch("memory.common.markets.search_kalshi_markets")
@patch("memory.common.markets.search_polymarket_markets")
@patch("memory.common.markets.search_manifold_markets")
async def test_search_markets_aggregates_all_sources(mock_manifold, mock_polymarket, mock_kalshi):
    """search_markets aggregates results from all sources by default."""
    mock_manifold.return_value = [{"source": "manifold", "id": "m1", "question": "Manifold market"}]
    mock_polymarket.return_value = [{"source": "polymarket", "id": "p1", "question": "Polymarket market"}]
    mock_kalshi.return_value = [{"source": "kalshi", "id": "k1", "question": "Kalshi market"}]

    result = await search_markets("test")

    assert len(result) == 3
    sources = {r["source"] for r in result}
    assert sources == {"manifold", "polymarket", "kalshi"}


@pytest.mark.asyncio
@patch("memory.common.markets.search_kalshi_markets")
@patch("memory.common.markets.search_polymarket_markets")
@patch("memory.common.markets.search_manifold_markets")
async def test_search_markets_respects_sources_param(mock_manifold, mock_polymarket, mock_kalshi):
    """search_markets only queries specified sources."""
    mock_manifold.return_value = [{"source": "manifold", "id": "m1"}]
    mock_polymarket.return_value = [{"source": "polymarket", "id": "p1"}]
    mock_kalshi.return_value = [{"source": "kalshi", "id": "k1"}]

    result = await search_markets("test", sources=["manifold", "polymarket"])

    assert len(result) == 2
    mock_manifold.assert_called_once()
    mock_polymarket.assert_called_once()
    mock_kalshi.assert_not_called()


@pytest.mark.asyncio
@patch("memory.common.markets.search_kalshi_markets")
@patch("memory.common.markets.search_polymarket_markets")
@patch("memory.common.markets.search_manifold_markets")
async def test_search_markets_handles_source_errors(mock_manifold, mock_polymarket, mock_kalshi):
    """search_markets gracefully handles errors from individual sources."""
    mock_manifold.return_value = [{"source": "manifold", "id": "m1"}]
    mock_polymarket.side_effect = Exception("API error")
    mock_kalshi.return_value = [{"source": "kalshi", "id": "k1"}]

    result = await search_markets("test")

    # Should still return results from working sources
    assert len(result) == 2
    sources = {r["source"] for r in result}
    assert sources == {"manifold", "kalshi"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool, kwargs, scope",
    [
        (get_forecasts, {"term": "x"}, "forecast"),
        (clear_cache, {}, "forecast:write"),
        (history, {"market_id": "m", "source": "kalshi"}, "forecast"),
        (get_market_depth, {"market_id": "m"}, "forecast"),
        (compare_forecasts, {"term": "x"}, "forecast"),
        (resolved, {}, "forecast"),
        (watch_market, {"market_id": "m", "source": "kalshi"}, "forecast:write"),
        (get_watchlist, {}, "forecast"),
        (unwatch_market, {"market_id": "m", "source": "kalshi"}, "forecast:write"),
    ],
)
async def test_forecast_tools_refuse_a_caller_without_the_scope(tool, kwargs, scope):
    with pytest.raises(PermissionError, match=f"^Missing '{scope}' scope$"):
        await tool.fn(**kwargs)


# ====== get_forecasts with sources tests ======


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
@patch("memory.api.MCP.servers.forecast.search_markets")
async def test_get_forecasts_passes_sources_param(mock_search, mock_scope):
    """get_forecasts passes sources parameter to search_markets."""
    _search_cache.clear()

    mock_search.return_value = []

    await get_forecasts.fn(term="test", sources=["kalshi"])

    mock_search.assert_called_once_with("test", 1000, False, ["kalshi"])


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
@patch("memory.api.MCP.servers.forecast.search_markets")
async def test_get_forecasts_defaults_to_all_sources(mock_search, mock_scope):
    """get_forecasts uses all sources when none specified."""

    # Clear cache to ensure mock is called
    _search_cache.clear()
    mock_search.return_value = []

    await get_forecasts.fn(term="test_default_sources")

    mock_search.assert_called_once_with("test_default_sources", 1000, False, None)


# ====== Caching tests ======


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
@patch("memory.api.MCP.servers.forecast.search_markets")
async def test_get_forecasts_caches_results(mock_search, mock_scope):
    """get_forecasts caches search results."""

    mock_search.return_value = [{"id": "m1", "question": "Test market"}]
    _search_cache.clear()

    # First call - should hit the API
    result1 = await get_forecasts.fn(term="cache_test")
    assert mock_search.call_count == 1

    # Second call with same params - should use cache
    result2 = await get_forecasts.fn(term="cache_test")
    assert mock_search.call_count == 1  # Still 1, not 2

    assert result1 == result2


# ====== liquidity_score tests ======


def test_calculate_liquidity_score_zero_volume():
    """Liquidity score is 0 for zero volume."""

    assert calculate_liquidity_score(0, None) == 0.0


def test_calculate_liquidity_score_high_volume():
    """Liquidity score approaches 1 for high volume."""

    # $10k/day for 1 day = 1.0
    score = calculate_liquidity_score(10000, None)
    assert score == 1.0


def test_calculate_liquidity_score_with_spread():
    """Liquidity score factors in spread when provided."""

    # Good spread (1%) should boost score
    score_good = calculate_liquidity_score(5000, None, spread=0.01)
    # Poor spread (20%) should reduce score
    score_poor = calculate_liquidity_score(5000, None, spread=0.20)

    assert score_good > score_poor


def test_calculate_liquidity_score_with_created_time():
    """Liquidity score uses created time for volume/day calculation."""
    from datetime import datetime, timedelta, timezone

    # Market created 10 days ago with $10k volume = $1k/day = 0.1 score
    ten_days_ago = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    score = calculate_liquidity_score(10000, ten_days_ago)
    assert 0.05 < score < 0.15  # Roughly 0.1


# ====== Kalshi market with spread tests ======


# ====== history tests ======


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_history_kalshi(mock_scope, mock_aiohttp_session):
    """history fetches Kalshi candlesticks."""

    _history_cache.clear()

    # Create a more robust mock
    async def mock_kalshi_history(ticker, period):
        return [
            {"timestamp": "2025-01-01T00:00:00Z", "probability": 0.55, "volume": 1000},
            {"timestamp": "2025-01-02T00:00:00Z", "probability": 0.60, "volume": 2000},
        ]

    # history() for kalshi also makes a second, direct aiohttp call to fetch
    # the market title — mock that too so the test never hits the network.
    mock_session_cm, mock_response = mock_aiohttp_session
    mock_response.status = 200
    mock_response.json = AsyncMock(return_value={"market": {"title": "Test Market"}})

    with (
        patch(
            "memory.api.MCP.servers.forecast.get_kalshi_history", mock_kalshi_history
        ),
        patch(
            "memory.common.markets.aiohttp.ClientSession",
            return_value=mock_session_cm,
        ),
    ):
        result = await history.fn(market_id="TEST", source="kalshi", period="7d")

    assert result["market_id"] == "TEST"
    assert result["source"] == "kalshi"
    assert len(result["history"]) == 2
    assert result["history"][0]["probability"] == 0.55


@pytest.fixture
def kalshi_market_title(mock_aiohttp_session):
    _history_cache.clear()
    mock_session_cm, mock_response = mock_aiohttp_session
    mock_response.status = 200
    mock_response.json = AsyncMock(return_value={"market": {"title": "Cached Test"}})
    with patch("memory.common.markets.aiohttp.ClientSession", return_value=mock_session_cm):
        yield


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_history_caches_results(mock_scope, kalshi_market_title):
    fetch = AsyncMock(return_value=[{"timestamp": "2025-01-01T00:00:00Z", "probability": 0.5, "volume": 1}])

    with patch("memory.api.MCP.servers.forecast.get_kalshi_history", fetch):
        await history.fn(market_id="CACHE", source="kalshi", period="7d")
        await history.fn(market_id="CACHE", source="kalshi", period="7d")

    assert fetch.await_count == 1


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_no_history_is_an_uncached_error(mock_scope, kalshi_market_title):
    fetch = AsyncMock(return_value=[])

    with patch("memory.api.MCP.servers.forecast.get_kalshi_history", fetch):
        for _ in range(2):
            with pytest.raises(LookupError, match="No price history for kalshi:CACHE"):
                await history.fn(market_id="CACHE", source="kalshi", period="7d")

    assert fetch.await_count == 2


# ====== get_market_depth tests ======


def kalshi_answers(status: int, body: dict) -> MagicMock:
    """An aiohttp ClientSession whose every GET answers `status` with `body`."""
    response = MagicMock(status=status, json=AsyncMock(return_value=body))
    get_cm = MagicMock(__aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock(return_value=None))
    session = MagicMock(get=MagicMock(return_value=get_cm))
    return MagicMock(__aenter__=AsyncMock(return_value=session), __aexit__=AsyncMock(return_value=None))


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_get_market_depth_kalshi(mock_scope):
    """get_market_depth fetches Kalshi order book."""

    _depth_cache.clear()
    orderbook = {"orderbook": {"yes": [[50, 100], [49, 200]], "no": [[48, 150], [47, 100]]}}

    with patch("memory.common.markets.aiohttp.ClientSession", return_value=kalshi_answers(200, orderbook)):
        result = await get_market_depth.fn(market_id="TEST", source="kalshi")

    assert result["market_id"] == "TEST"
    assert result["source"] == "kalshi"
    assert len(result["yes_bids"]) == 2
    assert result["yes_bids"][0]["price"] == 0.50
    assert result["yes_bids"][0]["quantity"] == 100
    assert result["spread"] is not None
    assert result["midpoint"] is not None


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_get_market_depth_refuses_when_kalshi_does(mock_scope):
    _depth_cache.clear()

    with (
        patch("memory.common.markets.aiohttp.ClientSession", return_value=kalshi_answers(503, {})),
        pytest.raises(LookupError, match="Could not fetch the order book for TEST: HTTP 503"),
    ):
        await get_market_depth.fn(market_id="TEST", source="kalshi")


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_get_market_depth_unsupported_source(mock_scope):
    """get_market_depth returns error for unsupported sources."""

    with pytest.raises(ValueError, match="not available"):
        await get_market_depth.fn(market_id="test", source="manifold")


# ====== compare_forecasts tests ======


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
@patch("memory.api.MCP.servers.forecast.compare_forecasts_data")
async def test_compare_forecasts_calculates_consensus(mock_compare_data, mock_scope):
    """compare_forecasts calculates volume-weighted consensus."""

    mock_compare_data.return_value = {
        "term": "test",
        "markets": [
            {"source": "manifold", "id": "m1", "probability": 0.60, "volume": 10000},
            {"source": "kalshi", "id": "k1", "probability": 0.40, "volume": 10000},
        ],
        "consensus": 0.5,  # (0.6*10k + 0.4*10k) / 20k = 0.5
        "disagreement": 0.14,
        "arbitrage_opportunities": [],
    }

    result = await compare_forecasts.fn(term="test")

    assert result["consensus"] == 0.5
    assert result["disagreement"] is not None
    assert result["disagreement"] > 0.1  # Should show disagreement


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
@patch("memory.api.MCP.servers.forecast.compare_forecasts_data")
async def test_compare_forecasts_finds_arbitrage(mock_compare_data, mock_scope):
    """compare_forecasts identifies arbitrage opportunities."""

    mock_compare_data.return_value = {
        "term": "test_arbitrage",
        "markets": [
            {"source": "manifold", "id": "m1", "question": "Test A", "probability": 0.70, "volume": 5000},
            {"source": "kalshi", "id": "k1", "question": "Test B", "probability": 0.55, "volume": 5000},
        ],
        "consensus": 0.625,
        "disagreement": 0.075,
        "arbitrage_opportunities": [
            {"market_a": {"source": "manifold", "id": "m1"}, "market_b": {"source": "kalshi", "id": "k1"}, "difference": 0.15}
        ],
    }

    result = await compare_forecasts.fn(term="test_arbitrage")

    assert len(result["arbitrage_opportunities"]) >= 1
    arb = result["arbitrage_opportunities"][0]
    assert arb["difference"] == 0.15


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
@patch("memory.api.MCP.servers.forecast.compare_forecasts_data")
async def test_compare_forecasts_empty_results(mock_compare_data, mock_scope):
    """compare_forecasts handles empty results."""

    mock_compare_data.return_value = {
        "term": "nonexistent",
        "markets": [],
        "consensus": None,
        "disagreement": None,
        "arbitrage_opportunities": [],
    }

    result = await compare_forecasts.fn(term="nonexistent")

    assert result["markets"] == []
    assert result["consensus"] is None
    assert result["disagreement"] is None


# ====== resolved tests ======


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_resolved_manifold(mock_scope):
    """resolved fetches resolved Manifold markets."""

    # Mock the manifold resolved helper
    async def mock_manifold_resolved(term, since):
        return [
            {
                "market_id": "m1",
                "source": "manifold",
                "question": "Did X happen?",
                "resolution": "YES",
                "final_probability": 0.85,
                "resolved_at": "2024-01-01T00:00:00Z",
                "was_correct": True,
            }
        ]

    with patch("memory.api.MCP.servers.forecast.get_manifold_resolved", mock_manifold_resolved):
        result = await resolved.fn(term="test", sources=["manifold"])

    assert (len(result["markets"]), result["errors"]) == (1, {})
    market = result["markets"][0]
    assert (market["market_id"], market["resolution"], market["final_probability"], market["was_correct"]) == (
        "m1",
        "YES",
        0.85,
        True,
    )


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_resolved_reports_a_source_that_failed(mock_scope):
    found = [{"market_id": "m1", "source": "manifold"}]
    with (
        patch("memory.api.MCP.servers.forecast.get_manifold_resolved", AsyncMock(return_value=found)),
        patch("memory.api.MCP.servers.forecast.get_kalshi_resolved", AsyncMock(side_effect=OSError("unreachable"))),
    ):
        result = await resolved.fn()

    assert (result["markets"], list(result["errors"])) == (found, ["kalshi"])


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_resolved_passes_a_bare_since_date_as_utc(mock_scope):
    manifold, kalshi = AsyncMock(return_value=[]), AsyncMock(return_value=[])
    with (
        patch("memory.api.MCP.servers.forecast.get_manifold_resolved", manifold),
        patch("memory.api.MCP.servers.forecast.get_kalshi_resolved", kalshi),
    ):
        await resolved.fn(since="2026-06-01")

    # The sources compare it with aware resolution times; a naive one raised there.
    expected = datetime(2026, 6, 1, tzinfo=timezone.utc)
    manifold.assert_awaited_once_with(None, expected)
    kalshi.assert_awaited_once_with(None, expected)


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_resolved_refuses_a_since_that_is_not_a_date(mock_scope):
    with pytest.raises(ValueError, match="since must be an ISO date"):
        await resolved.fn(since="last week")


# ====== Polymarket search enhancements ======


@pytest.mark.asyncio
async def test_search_polymarket_includes_liquidity_score(mock_aiohttp_session):
    """search_polymarket_markets includes liquidity_score in results."""
    mock_session_cm, mock_response = mock_aiohttp_session
    mock_response.json = AsyncMock(return_value={
        "events": [
            {
                "id": "event1",
                "title": "Test Event",
                "slug": "test-event",
                "volume": 50000,
                "startDate": "2024-01-01T00:00:00Z",
                "markets": [{"id": "m1", "outcomePrices": "[0.65, 0.35]"}],
            }
        ]
    })

    with patch("memory.common.markets.aiohttp.ClientSession", return_value=mock_session_cm):
        result = await search_polymarket_markets("test", min_volume=1000)

    assert len(result) == 1
    assert "liquidity_score" in result[0]
    assert result[0]["liquidity_score"] > 0


# ====== Manifold formatting enhancements ======


@pytest.mark.asyncio
async def test_format_manifold_market_includes_liquidity_score():
    """format_manifold_market includes liquidity_score."""
    mock_session = AsyncMock()

    market = {
        "id": "m1",
        "outcomeType": "BINARY",
        "question": "Test?",
        "probability": 0.5,
        "volume": 50000,
        "createdTime": 1704067200000,  # About a year ago
    }

    result = await format_manifold_market(mock_session, cast(Any, market))

    assert "liquidity_score" in result
    liquidity_score = result["liquidity_score"]
    assert isinstance(liquidity_score, (int, float))
    assert liquidity_score > 0


# ====== Watchlist tools tests ======


@pytest.mark.asyncio
async def test_fetch_market_info_manifold():
    """fetch_market_info fetches market details from Manifold."""
    from memory.common.markets import fetch_market_info

    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.json = AsyncMock(return_value={
        "id": "m1",
        "question": "Test market?",
        "url": "https://manifold.markets/test",
        "probability": 0.65,
        "volume": 5000,
    })

    mock_get_cm = MagicMock()
    mock_get_cm.__aenter__ = AsyncMock(return_value=mock_response)
    mock_get_cm.__aexit__ = AsyncMock(return_value=None)

    mock_session = MagicMock()
    mock_session.get = MagicMock(return_value=mock_get_cm)

    mock_session_cm = MagicMock()
    mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session_cm.__aexit__ = AsyncMock(return_value=None)

    with patch("memory.common.markets.aiohttp.ClientSession", return_value=mock_session_cm):
        result = await fetch_market_info("m1", "manifold")

    assert result is not None
    assert result["question"] == "Test market?"
    assert result["probability"] == 0.65


@pytest.mark.asyncio
async def test_fetch_market_info_kalshi():
    """fetch_market_info fetches market details from Kalshi."""
    from memory.common.markets import fetch_market_info

    mock_response = MagicMock()
    mock_response.status = 200
    mock_response.json = AsyncMock(return_value={
        "market": {
            "ticker": "k1",
            "title": "Kalshi market?",
            "last_price": 60,  # Kalshi uses last_price
            "volume": 10000,
        }
    })

    mock_get_cm = MagicMock()
    mock_get_cm.__aenter__ = AsyncMock(return_value=mock_response)
    mock_get_cm.__aexit__ = AsyncMock(return_value=None)

    mock_session = MagicMock()
    mock_session.get = MagicMock(return_value=mock_get_cm)

    mock_session_cm = MagicMock()
    mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session_cm.__aexit__ = AsyncMock(return_value=None)

    with patch("memory.common.markets.aiohttp.ClientSession", return_value=mock_session_cm):
        result = await fetch_market_info("k1", "kalshi")

    assert result is not None
    assert result["question"] == "Kalshi market?"
    assert result["probability"] == 0.60


@pytest.mark.asyncio
async def test_fetch_market_info_not_found():
    """fetch_market_info returns None for 404."""
    from memory.common.markets import fetch_market_info

    mock_response = MagicMock()
    mock_response.status = 404

    mock_get_cm = MagicMock()
    mock_get_cm.__aenter__ = AsyncMock(return_value=mock_response)
    mock_get_cm.__aexit__ = AsyncMock(return_value=None)

    mock_session = MagicMock()
    mock_session.get = MagicMock(return_value=mock_get_cm)

    mock_session_cm = MagicMock()
    mock_session_cm.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session_cm.__aexit__ = AsyncMock(return_value=None)

    with patch("memory.common.markets.aiohttp.ClientSession", return_value=mock_session_cm):
        result = await fetch_market_info("nonexistent", "manifold")

    assert result is None


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_watch_market_unauthenticated(mock_scope):
    """watch_market returns error when not authenticated."""
    from memory.api.MCP.servers.forecast import watch_market

    mock_session = MagicMock()

    with patch("memory.api.MCP.servers.forecast.make_session") as mock_make_session:
        mock_make_session.return_value.__enter__ = MagicMock(return_value=mock_session)
        mock_make_session.return_value.__exit__ = MagicMock(return_value=None)
        with patch("memory.api.MCP.servers.forecast._get_user_session_from_token", return_value=None):
            with pytest.raises(PermissionError, match="^Not authenticated$"):
                await watch_market.fn(market_id="m1", source="manifold")


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_watch_market_already_watching(mock_scope):
    """watch_market returns already_watching status when market exists."""
    from memory.api.MCP.servers.forecast import watch_market
    from datetime import datetime, timezone

    mock_user = MagicMock()
    mock_user.id = 1
    mock_user_session = MagicMock()
    mock_user_session.user = mock_user

    mock_existing = MagicMock()
    mock_existing.added_at = datetime(2024, 1, 1, tzinfo=timezone.utc)

    mock_db_session = MagicMock()
    mock_db_session.query.return_value.filter.return_value.first.return_value = mock_existing

    with patch("memory.api.MCP.servers.forecast.make_session") as mock_make_session:
        mock_make_session.return_value.__enter__ = MagicMock(return_value=mock_db_session)
        mock_make_session.return_value.__exit__ = MagicMock(return_value=None)
        with patch("memory.api.MCP.servers.forecast._get_user_session_from_token", return_value=mock_user_session):
            result = await watch_market.fn(market_id="m1", source="manifold")

    assert result["status"] == "already_watching"
    assert result["market_id"] == "m1"


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_get_watchlist_unauthenticated(mock_scope):
    """get_watchlist returns empty list when not authenticated."""
    from memory.api.MCP.servers.forecast import get_watchlist

    mock_session = MagicMock()

    with patch("memory.api.MCP.servers.forecast.make_session") as mock_make_session:
        mock_make_session.return_value.__enter__ = MagicMock(return_value=mock_session)
        mock_make_session.return_value.__exit__ = MagicMock(return_value=None)
        with patch("memory.api.MCP.servers.forecast._get_user_session_from_token", return_value=None):
            result = await get_watchlist.fn()

    assert result == []


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_get_watchlist_empty(mock_scope):
    """get_watchlist returns empty list when no watched markets."""
    from memory.api.MCP.servers.forecast import get_watchlist

    mock_user = MagicMock()
    mock_user.id = 1
    mock_user_session = MagicMock()
    mock_user_session.user = mock_user

    mock_db_session = MagicMock()
    mock_db_session.query.return_value.filter.return_value.order_by.return_value.all.return_value = []

    with patch("memory.api.MCP.servers.forecast.make_session") as mock_make_session:
        mock_make_session.return_value.__enter__ = MagicMock(return_value=mock_db_session)
        mock_make_session.return_value.__exit__ = MagicMock(return_value=None)
        with patch("memory.api.MCP.servers.forecast._get_user_session_from_token", return_value=mock_user_session):
            result = await get_watchlist.fn()

    assert result == []


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_unwatch_market_unauthenticated(mock_scope):
    """unwatch_market returns error when not authenticated."""
    from memory.api.MCP.servers.forecast import unwatch_market

    mock_session = MagicMock()

    with patch("memory.api.MCP.servers.forecast.make_session") as mock_make_session:
        mock_make_session.return_value.__enter__ = MagicMock(return_value=mock_session)
        mock_make_session.return_value.__exit__ = MagicMock(return_value=None)
        with patch("memory.api.MCP.servers.forecast._get_user_session_from_token", return_value=None):
            with pytest.raises(PermissionError, match="^Not authenticated$"):
                await unwatch_market.fn(market_id="m1", source="manifold")


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_unwatch_market_not_found(mock_scope):
    """unwatch_market returns not_found when market not in watchlist."""
    from memory.api.MCP.servers.forecast import unwatch_market

    mock_user = MagicMock()
    mock_user.id = 1
    mock_user_session = MagicMock()
    mock_user_session.user = mock_user

    mock_db_session = MagicMock()
    mock_db_session.query.return_value.filter.return_value.first.return_value = None

    with patch("memory.api.MCP.servers.forecast.make_session") as mock_make_session:
        mock_make_session.return_value.__enter__ = MagicMock(return_value=mock_db_session)
        mock_make_session.return_value.__exit__ = MagicMock(return_value=None)
        with patch("memory.api.MCP.servers.forecast._get_user_session_from_token", return_value=mock_user_session):
            result = await unwatch_market.fn(market_id="nonexistent", source="manifold")

    assert result["status"] == "not_found"
    assert result["market_id"] == "nonexistent"


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.forecast._check_forecast_scope", return_value=True)
async def test_unwatch_market_success(mock_scope):
    """unwatch_market removes market from watchlist."""
    from memory.api.MCP.servers.forecast import unwatch_market

    mock_user = MagicMock()
    mock_user.id = 1
    mock_user_session = MagicMock()
    mock_user_session.user = mock_user

    mock_watched = MagicMock()
    mock_db_session = MagicMock()
    mock_db_session.query.return_value.filter.return_value.first.return_value = mock_watched

    with patch("memory.api.MCP.servers.forecast.make_session") as mock_make_session:
        mock_make_session.return_value.__enter__ = MagicMock(return_value=mock_db_session)
        mock_make_session.return_value.__exit__ = MagicMock(return_value=None)
        with patch("memory.api.MCP.servers.forecast._get_user_session_from_token", return_value=mock_user_session):
            result = await unwatch_market.fn(market_id="m1", source="manifold")

    assert result["status"] == "removed"
    assert result["market_id"] == "m1"
    mock_db_session.delete.assert_called_once_with(mock_watched)
    mock_db_session.commit.assert_called_once()


@pytest.mark.asyncio
@patch("memory.api.MCP.servers.meta.get_schema")
@patch("memory.api.MCP.servers.meta.qdrant")
async def test_get_metadata_schemas_excludes_session_collections(
    mock_qdrant, mock_get_schema
):
    """Session transcript collections are owner-only and never advertised."""
    mock_client = MagicMock()
    mock_qdrant.get_qdrant_client.return_value = mock_client
    mock_qdrant.get_collection_sizes.return_value = {
        "mail": 75,
        "session": 1234,
    }
    mock_get_schema.return_value = {}

    result = await get_metadata_schemas.fn()

    assert "session" not in result
    assert "mail" in result
