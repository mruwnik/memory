import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from memory.api import usage
from memory.api.usage import session_label
from memory.common import settings
from memory.common.db.models import (
    AgentRun,
    APIKey,
    CodingProject,
    HumanUser,
    LLMProviderKey,
    LLMSpend,
    Session,
    TelemetryEvent,
)
from memory.common.llms.anthropic_provider import ANTHROPIC_MODELS
from memory.common.llms.neutral import AgentUsage
from memory.common.telemetry import ParsedTelemetryEvent, parse_otlp_payload, write_events_to_db
from memory.workers.tasks import maintenance

NOW = datetime.now(timezone.utc)


@pytest.fixture
def other_user(db_session):
    other = HumanUser(
        name="Other User",
        email="other-telemetry@example.com",
        password_hash="bcrypt_hash_placeholder",
    )
    db_session.add(other)
    db_session.commit()
    return other


def add_key(db_session, user_id: int, name: str) -> APIKey:
    key = APIKey.create(user_id=user_id, name=name)
    db_session.add(key)
    db_session.commit()
    return key


def add_event(db_session, user_id: int, name: str, value: float, session_id: str = "s", api_key_id: int | None = None, minutes_ago: int = 5):
    db_session.add(
        TelemetryEvent(
            timestamp=NOW - timedelta(minutes=minutes_ago),
            user_id=user_id,
            event_type="metric",
            name=name,
            value=value,
            session_id=session_id,
            api_key_id=api_key_id,
        )
    )
    db_session.commit()


def window() -> dict:
    return {"from": (NOW - timedelta(hours=1)).isoformat(), "to": (NOW + timedelta(minutes=1)).isoformat()}


@pytest.mark.parametrize(
    "summary, project_dir, started_at, expected",
    [
        ("Fixed the login redirect bug. Then added tests.", None, None, "Fixed the login redirect bug"),
        ("Refactored the scheduler; moved retries into Celery.", None, None, "Refactored the scheduler"),
        (
            "Investigated why the nightly backup job silently skipped every other table without logging",
            None,
            None,
            "Investigated why the nightly backup job…",
        ),
        ("   ", "/Users/dan/code/memory", datetime(2026, 10, 24, 9, tzinfo=timezone.utc), "memory · 2026-10-24"),
        (None, "/Users/dan/code/memory/", None, "memory"),
        (None, None, None, "ec2a0d98"),
        ("? What now. More", None, None, "What now"),
        ("...", "/Users/dan/code/memory", None, "memory"),
        ("?!", None, None, "ec2a0d98"),
        (". ; hmm", None, None, "hmm"),
        ("# Fix the parser\nThen more text", None, None, "Fix the parser"),
        ("- bullet one\n- bullet two", None, None, "bullet one"),
        ("* item one. two", None, None, "item one"),
        ("First line without stop\nSecond line.", None, None, "First line without stop"),
        ("\n\n  \n", None, None, "ec2a0d98"),
    ],
)
def test_session_label(summary, project_dir, started_at, expected):
    assert session_label("ec2a0d98-dbca-4399-92fc-516ad323da36", summary, project_dir, started_at) == expected


def test_session_stats_aggregates_per_session_with_names(client, db_session, user):
    project = CodingProject(user_id=user.id, directory="/home/u/memory", name="memory", source="host")
    db_session.add(project)
    db_session.commit()
    named = Session(id=uuid4(), user_id=user.id, coding_project_id=project.id, summary="Added API key grouping. More.")
    db_session.add(named)
    db_session.commit()
    add_event(db_session, user.id, "token.usage", 100, str(named.id), minutes_ago=30)
    add_event(db_session, user.id, "token.usage", 50, str(named.id), minutes_ago=10)
    add_event(db_session, user.id, "cost.usage", 0.25, str(named.id))
    add_event(db_session, user.id, "token.usage", 10, "not-a-uuid")
    add_event(db_session, user.id, "cost.usage", 0.5, "cost-only")

    response = client.get("/api/usage/sessions", params=window())

    assert response.status_code == 200, response.text
    sessions = response.json()["sessions"]
    assert [
        (s["session_id"], s["label"], s["summary"], s["project"], s["total_tokens"], s["total_cost"], s["event_count"])
        for s in sessions
    ] == [
        (str(named.id), "Added API key grouping", "Added API key grouping. More.", "/home/u/memory", 150, 0.25, 2),
        ("not-a-uuid", "not-a-uu", None, None, 10, 0, 1),
        ("cost-only", "cost-onl", None, None, 0, 0.5, 0),
    ]
    assert sessions[0]["first_seen"] < sessions[0]["last_seen"]


def test_session_stats_hides_names_of_other_users_sessions(client, db_session, other_user):
    theirs = Session(id=uuid4(), user_id=other_user.id, summary="Secret work on payroll.")
    db_session.add(theirs)
    db_session.commit()
    add_event(db_session, other_user.id, "token.usage", 100, str(theirs.id))

    response = client.get("/api/usage/sessions", params=window())

    assert [(s["label"], s["summary"]) for s in response.json()["sessions"]] == [(str(theirs.id)[:8], None)]


def test_session_stats_filters_by_api_key(client, db_session, user):
    key = add_key(db_session, user.id, "laptop")
    add_event(db_session, user.id, "token.usage", 100, "with-key", api_key_id=key.id)
    add_event(db_session, user.id, "token.usage", 100, "no-key")

    response = client.get("/api/usage/sessions", params={**window(), "api_key_id": key.id})

    assert [s["session_id"] for s in response.json()["sessions"]] == ["with-key"]


def test_ingest_records_authenticating_api_key(client, db_session, user):
    key = add_key(db_session, user.id, "laptop")
    payload = {
        "resourceMetrics": [
            {
                "resource": {"attributes": []},
                "scopeMetrics": [
                    {"metrics": [{"name": "token.usage", "sum": {"dataPoints": [{"asDouble": 42.0, "attributes": []}]}}]}
                ],
            }
        ]
    }

    response = client.post(
        "/telemetry/v1/metrics",
        content=json.dumps(payload),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key.key}"},
    )

    assert response.status_code == 200, response.text
    db_session.expire_all()
    assert [(e.value, e.api_key_id) for e in db_session.query(TelemetryEvent).all()] == [(42.0, key.id)]


def test_metrics_group_by_api_key(client, db_session, user):
    laptop = add_key(db_session, user.id, "laptop")
    server = add_key(db_session, user.id, "server")
    add_event(db_session, user.id, "token.usage", 100, api_key_id=laptop.id)
    add_event(db_session, user.id, "token.usage", 30, api_key_id=laptop.id)
    add_event(db_session, user.id, "token.usage", 7, api_key_id=server.id)

    response = client.get(
        "/api/usage/metrics",
        params={**window(), "metric": "token.usage", "granularity": 1440, "group_by": "api_key_id"},
    )

    assert sorted((d["api_key_id"], d["sum"]) for d in response.json()["data"]) == [(laptop.id, 130), (server.id, 7)]


@pytest.mark.parametrize(
    "granularity, buckets",
    [
        (360, [("2026-03-01T00:00:00+00:00", 2), ("2026-03-01T06:00:00+00:00", 1)]),
        (15, [("2026-03-01T00:30:00+00:00", 1), ("2026-03-01T03:00:00+00:00", 1), ("2026-03-01T07:00:00+00:00", 1)]),
        (1440, [("2026-03-01T00:00:00+00:00", 3)]),
    ],
)
def test_metrics_buckets_by_the_requested_width(client, db_session, user, granularity, buckets):
    day = datetime(2026, 3, 1, tzinfo=timezone.utc)
    for at in (timedelta(minutes=30), timedelta(hours=3), timedelta(hours=7, minutes=10)):
        db_session.add(TelemetryEvent(timestamp=day + at, user_id=user.id, event_type="metric", name="token.usage", value=1))
    db_session.commit()

    response = client.get(
        "/api/usage/metrics",
        params={
            "from": day.isoformat(),
            "to": (day + timedelta(days=1)).isoformat(),
            "metric": "token.usage",
            "granularity": granularity,
            "group_by": [],
        },
    )

    body = response.json()
    assert ([(d["timestamp"], d["count"]) for d in body["data"]], body["granularity_minutes"]) == (buckets, granularity)


def test_metrics_filter_by_api_key(client, db_session, user):
    laptop = add_key(db_session, user.id, "laptop")
    add_event(db_session, user.id, "token.usage", 100, api_key_id=laptop.id)
    add_event(db_session, user.id, "token.usage", 7)

    response = client.get(
        "/api/usage/metrics",
        params={**window(), "metric": "token.usage", "granularity": 1440, "group_by": [], "api_key_id": laptop.id},
    )

    assert [d["sum"] for d in response.json()["data"]] == [100]


def test_raw_filter_by_api_key(client, db_session, user):
    laptop = add_key(db_session, user.id, "laptop")
    add_event(db_session, user.id, "token.usage", 100, api_key_id=laptop.id)
    add_event(db_session, user.id, "token.usage", 7)

    response = client.get("/api/usage/raw", params={**window(), "api_key_id": laptop.id})

    assert [(e["value"], e["api_key_id"]) for e in response.json()["events"]] == [(100, laptop.id)]


def test_api_keys_lists_only_keys_with_telemetry(client, db_session, user, other_user):
    used = add_key(db_session, user.id, "laptop")
    add_key(db_session, user.id, "unused")
    theirs = add_key(db_session, other_user.id, "their-server")
    add_event(db_session, user.id, "token.usage", 1, api_key_id=used.id)
    add_event(db_session, other_user.id, "token.usage", 1, api_key_id=theirs.id)

    response = client.get("/api/usage/api-keys")

    assert sorted((k["id"], k["name"], k["user_id"]) for k in response.json()) == [
        (used.id, "laptop", user.id),
        (theirs.id, "their-server", other_user.id),
    ]
    assert all("key" not in k for k in response.json())


def test_api_keys_non_admin_sees_only_own_keys(regular_client, db_session, user, other_user):
    used = add_key(db_session, user.id, "laptop")
    theirs = add_key(db_session, other_user.id, "their-server")
    add_event(db_session, user.id, "token.usage", 1, api_key_id=used.id)
    add_event(db_session, other_user.id, "token.usage", 1, api_key_id=theirs.id)

    response = regular_client.get("/api/usage/api-keys")

    assert [k["id"] for k in response.json()] == [used.id]


def test_session_stats_caps_number_of_sessions(client, db_session, user, monkeypatch):
    monkeypatch.setattr(usage, "MAX_SESSIONS", 2)
    for name, value in [("small", 1), ("big", 30), ("mid", 20)]:
        add_event(db_session, user.id, "token.usage", value, name)

    response = client.get("/api/usage/sessions", params=window())

    assert [s["session_id"] for s in response.json()["sessions"]] == ["big", "mid"]


def test_write_events_survives_deleted_api_key(db_session, user):
    key = add_key(db_session, user.id, "gone")
    key_id = key.id
    db_session.delete(key)
    db_session.commit()
    event = ParsedTelemetryEvent(event_type="metric", name="token.usage", value=1.0, timestamp=NOW)

    stored = write_events_to_db([event], user.id, key_id)

    assert stored == 1
    db_session.expire_all()
    assert [e.api_key_id for e in db_session.query(TelemetryEvent).all()] == [None]


@pytest.mark.parametrize(
    "name",
    [
        "mcp.call",
        "settings.update",
        "settings.restart",
        "team.external_membership_snapshot",
        "hook_execution_start",
        "hook_execution_complete",
        "hook_registered",
        "plugin_loaded",
        "hook_plugin_metrics",
    ],
)
def test_ingest_drops_audit_lookalikes_and_unread_events(db_session, user, name):
    events = [
        ParsedTelemetryEvent(event_type="log", name=name, timestamp=NOW),
        ParsedTelemetryEvent(event_type="metric", name="token.usage", value=1.0, timestamp=NOW),
    ]

    stored = write_events_to_db(events, user.id)

    assert stored == 1
    db_session.expire_all()
    assert [e.name for e in db_session.query(TelemetryEvent).all()] == ["token.usage"]


def add_tool_call(db_session, user_id: int, tool: str, input_tokens: int, output_tokens: int, session_id: str = "s", minutes_ago: int = 5):
    db_session.add(
        TelemetryEvent(
            timestamp=NOW - timedelta(minutes=minutes_ago),
            user_id=user_id,
            event_type="metric",
            name="tool.token.usage",
            value=input_tokens + output_tokens,
            session_id=session_id,
            tool_name=tool,
            attributes={"input_tokens": input_tokens, "output_tokens": output_tokens, "cache_read_input_tokens": 1},
        )
    )
    db_session.commit()


def test_tool_usage_aggregates_tool_calls(client, db_session, user, other_user):
    for tokens in (10, 20, 30, 40):
        add_tool_call(db_session, user.id, "Bash", tokens, 1, session_id="a")
    add_tool_call(db_session, user.id, "Read", 5, 0, session_id="b")
    add_tool_call(db_session, user.id, "Bash", 1000, 0, minutes_ago=120)
    add_tool_call(db_session, other_user.id, "Bash", 1000, 0)

    response = client.get("/api/usage/tools", params={**window(), "user_id": user.id})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["session_count"] == 2
    assert [
        (t["tool_name"], t["call_count"], t["input_tokens"], t["output_tokens"], t["cache_read_tokens"], t["total_tokens"])
        for t in body["tools"]
    ] == [("Bash", 4, 100, 4, 4, 108), ("Read", 1, 5, 0, 1, 6)]
    assert body["tools"][0]["per_call"] == pytest.approx({"median": 26, "p75": 33.5, "p90": 38, "p99": 40.7, "min": 11, "max": 41})


def test_tool_usage_does_not_read_transcripts(client, db_session, user, tmp_path, monkeypatch):
    """The page's other panels read telemetry_events only; tool usage must agree with them."""
    monkeypatch.setattr(settings, "SESSIONS_STORAGE_DIR", tmp_path)
    session = Session(id=uuid4(), user_id=user.id, transcript_path="t.jsonl")
    db_session.add(session)
    db_session.commit()
    event = {
        "type": "assistant",
        "timestamp": (NOW - timedelta(minutes=5)).isoformat(),
        "message": {"content": [{"type": "tool_use", "name": "Bash"}], "usage": {"input_tokens": 100}},
    }
    (tmp_path / "t.jsonl").write_text(json.dumps(event) + "\n")

    response = client.get("/api/usage/tools", params=window())

    assert response.status_code == 200, response.text
    assert response.json()["tools"] == []


def add_provider_key(db_session, user_id: int, label: str) -> LLMProviderKey:
    key = LLMProviderKey(user_id=user_id, provider="anthropic", label=label)
    key.key = f"sk-{label}"
    db_session.add(key)
    db_session.commit()
    return key


def add_spend(db_session, key_id: int | None, user_id: int | None, cost: str, agent: str = "system:summarize", model: str = "claude-haiku", at: datetime = NOW, kind: str = "memory"):
    db_session.add(
        LLMSpend(
            kind=kind,
            provider_key_id=key_id,
            user_id=user_id,
            agent=agent,
            model=model,
            hour=at.replace(minute=0, second=0, microsecond=0),
            cost_usd=Decimal(cost),
            calls=1,
            input_tokens=10,
            output_tokens=2,
            cache_read_tokens=3,
            cache_write_tokens=1,
        )
    )
    db_session.commit()


def add_run(db_session, user_id: int, cost: str, key_id: int | None = None, at: datetime = NOW):
    db_session.add(
        AgentRun(
            user_id=user_id,
            agent="prebuilt:research",
            spec={"model": "claude-sonnet", "system_prompt": "x"},
            input="hi",
            status="done",
            usage={"input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 30, "cache_write_tokens": 10},
            cost_usd=Decimal(cost),
            max_cost_usd=Decimal(5),
            trigger_kind="manual",
            provider_key_id=key_id,
            created_at=at,
        )
    )
    db_session.commit()


def add_claude_code(db_session, user_id: int, cost: float):
    rows = [("cost.usage", cost, {})] + [
        ("token.usage", value, {"type": kind})
        for kind, value in [("input", 1000), ("output", 200), ("cacheRead", 300), ("cacheCreation", 100)]
    ]
    db_session.add_all(
        TelemetryEvent(timestamp=NOW, user_id=user_id, event_type="metric", name=name, value=value, source="claude-opus", attributes=attrs)
        for name, value, attrs in rows
    )
    db_session.commit()


def usage_params(days: int = 40, **params) -> dict:
    return {
        "from": (NOW - timedelta(days=days)).isoformat(),
        "to": (NOW + timedelta(minutes=1)).isoformat(),
        "interval": "month",
        **params,
    }


def totals(response) -> list[tuple]:
    assert response.status_code == 200, response.text
    return sorted(
        (
            tuple(row[g] for g in response.json()["group_by"]),
            round(row["cost_usd"], 6),
            row["input_tokens"],
            row["output_tokens"],
            row["cache_read_tokens"],
            row["cache_write_tokens"],
            row["tokens"],
        )
        for row in response.json()["data"]
    )


def costs(response) -> list[float]:
    return [t[1] for t in totals(response)]


def test_usage_combines_the_three_sources_by_kind(client, db_session, user):
    key = add_provider_key(db_session, user.id, "mine")
    add_spend(db_session, key.id, user.id, "0.5")
    add_run(db_session, user.id, "1.25", key.id)
    add_spend(db_session, key.id, user.id, "4", agent="prebuilt:research", kind="run")  # a purged run
    add_claude_code(db_session, user.id, 2.0)
    add_event(db_session, user.id, "tool.token.usage", 999)

    response = client.get("/api/usage", params=usage_params(group_by="kind"))

    assert totals(response) == [
        (("claude-code",), 2.0, 1000, 200, 300, 100, 1600),
        (("memory",), 0.5, 10, 2, 3, 1, 16),
        (("run",), 5.25, 110, 22, 33, 11, 176),
    ]


@pytest.mark.parametrize(
    "group_by, expected",
    [
        ("agent", lambda me, them: [("prebuilt:research",), ("system:search",), ("system:summarize",)]),
        ("model", lambda me, them: [("claude-haiku",), ("claude-sonnet",)]),
        ("user", lambda me, them: sorted([(me.id,), (them.id,)])),
        ("kind", lambda me, them: [("memory",), ("run",)]),
    ],
)
def test_usage_groups_by_dimension(client, db_session, user, other_user, group_by, expected):
    key = add_provider_key(db_session, user.id, "mine")
    add_spend(db_session, key.id, user.id, "0.5")
    add_spend(db_session, key.id, other_user.id, "0.5", agent="system:search")
    add_run(db_session, user.id, "1.25", key.id)

    response = client.get("/api/usage", params=usage_params(group_by=group_by))

    assert [t[0] for t in totals(response)] == expected(user, other_user)


def test_usage_groups_by_several_dimensions(client, db_session, user):
    key = add_provider_key(db_session, user.id, "mine")
    add_spend(db_session, key.id, user.id, "0.5")
    add_spend(db_session, key.id, user.id, "0.25", model="claude-sonnet")

    response = client.get("/api/usage", params=usage_params(group_by=["agent", "model"]))

    assert [(t[0], t[1]) for t in totals(response)] == [
        (("system:summarize", "claude-haiku"), 0.5),
        (("system:summarize", "claude-sonnet"), 0.25),
    ]


def test_usage_groups_by_key_and_labels_keys_and_users(client, db_session, user):
    mine = add_provider_key(db_session, user.id, "mine")
    spare = add_provider_key(db_session, user.id, "spare")
    add_spend(db_session, mine.id, user.id, "0.5")
    add_run(db_session, user.id, "1.25", spare.id)

    response = client.get("/api/usage", params=usage_params(group_by=["key", "user"]))

    assert [(t[0], t[1]) for t in totals(response)] == [((mine.id, user.id), 0.5), ((spare.id, user.id), 1.25)]
    assert response.json()["keys"] == {str(mine.id): "mine", str(spare.id): "spare"}
    assert response.json()["users"] == {str(user.id): "Test User"}


@pytest.mark.parametrize(
    "interval, expected",
    [
        ("hour", ["2026-03-10T12:00:00+00:00", "2026-03-10T13:00:00+00:00", "2026-03-12T09:00:00+00:00"]),
        ("day", ["2026-03-10T00:00:00+00:00", "2026-03-12T00:00:00+00:00"]),
        ("month", ["2026-03-01T00:00:00+00:00"]),
    ],
)
def test_usage_buckets_by_interval(client, db_session, user, interval, expected):
    for at in ("2026-03-10T12:05", "2026-03-10T13:30", "2026-03-12T09:00"):
        add_run(db_session, user.id, "1", at=datetime.fromisoformat(at).replace(tzinfo=timezone.utc))

    response = client.get(
        "/api/usage", params={"from": "2026-03-01T00:00:00Z", "to": "2026-03-31T00:00:00Z", "interval": interval}
    )

    assert response.status_code == 200, response.text
    assert [row["timestamp"] for row in response.json()["data"]] == expected


def test_usage_keeps_to_the_time_window(client, db_session, user):
    add_run(db_session, user.id, "1")
    add_run(db_session, user.id, "7", at=NOW - timedelta(days=10))

    assert costs(client.get("/api/usage", params=usage_params(days=5))) == [1.0]


@pytest.mark.parametrize("params", [{"group_by": "secret"}, {"interval": "minute"}])
def test_usage_rejects_unknown_parameters(client, params):
    assert client.get("/api/usage", params=params).status_code == 422


def seed_mixed_ownership(db_session, user, other_user) -> None:
    """Costs are powers of two, so each total names the rows it includes."""
    mine = add_provider_key(db_session, user.id, "mine")
    theirs = add_provider_key(db_session, other_user.id, "theirs")
    add_spend(db_session, theirs.id, user.id, "1")  # spent for me on someone else's key, e.g. the system key
    add_spend(db_session, mine.id, other_user.id, "2")
    add_spend(db_session, theirs.id, other_user.id, "4")
    add_spend(db_session, None, None, "128")  # a deleted key's history
    add_run(db_session, user.id, "8", mine.id)
    add_run(db_session, other_user.id, "16", theirs.id)
    add_claude_code(db_session, user.id, 32)
    add_claude_code(db_session, other_user.id, 64)


@pytest.mark.parametrize("client_fixture, expected", [("client", [255.0]), ("member_client", [43.0])])
def test_usage_access(request, db_session, user, other_user, client_fixture, expected):
    seed_mixed_ownership(db_session, user, other_user)
    api = request.getfixturevalue(client_fixture)

    assert costs(api.get("/api/usage", params=usage_params())) == expected


@pytest.mark.parametrize("client_fixture, expected", [("client", [86.0]), ("member_client", [2.0])])
def test_usage_user_filter_narrows_within_access(request, db_session, user, other_user, client_fixture, expected):
    seed_mixed_ownership(db_session, user, other_user)
    api = request.getfixturevalue(client_fixture)

    response = api.get("/api/usage", params=usage_params(user_id=other_user.id))

    assert costs(response) == expected


@pytest.mark.parametrize(
    "client_fixture, expected",
    [("client", {"mine": "mine", "theirs": "theirs"}), ("member_client", {"mine": "mine", "theirs": "shared key"})],
)
def test_usage_labels_only_your_own_keys(request, db_session, user, other_user, client_fixture, expected):
    seed_mixed_ownership(db_session, user, other_user)
    ids = {k.label: str(k.id) for k in db_session.query(LLMProviderKey)}
    api = request.getfixturevalue(client_fixture)

    response = api.get("/api/usage", params=usage_params(group_by="key"))

    assert response.json()["keys"] == {ids[label]: shown for label, shown in expected.items()}


def test_usage_includes_the_spend_bucket_that_from_falls_in(client, db_session, user):
    hour = NOW.replace(minute=0, second=0, microsecond=0)
    add_spend(db_session, None, user.id, "1", at=hour)

    response = client.get(
        "/api/usage",
        params={"from": (hour + timedelta(minutes=30)).isoformat(), "to": (hour + timedelta(hours=2)).isoformat()},
    )

    assert costs(response) == [1.0]


@pytest.mark.parametrize(
    "path, params, event, rows",
    [
        ("/api/usage/raw", {}, "token.usage", lambda body: body["events"]),
        ("/api/usage/metrics", {"metric": "token.usage", "group_by": []}, "token.usage", lambda body: body["data"]),
        ("/api/usage/sessions", {}, "token.usage", lambda body: body["sessions"]),
        ("/api/usage/tools", {}, "tool.token.usage", lambda body: body["tools"]),
        ("/api/usage", {}, "token.usage", lambda body: body["data"]),
    ],
)
def test_to_is_exclusive(client, db_session, user, path, params, event, rows):
    add_event(db_session, user.id, event, 5, minutes_ago=0)

    response = client.get(path, params={**params, "from": (NOW - timedelta(hours=1)).isoformat(), "to": NOW.isoformat()})

    assert response.status_code == 200, response.text
    assert rows(response.json()) == []


def otlp_span(
    name: str,
    span_id: str,
    parent: str | None = None,
    *,
    trace: str = "aa" * 16,
    kind: int = 1,
    error: bool = False,
    ms: float = 100,
    minutes_ago: int = 5,
    **attrs,
) -> dict:
    """An OTLP JSON span; ints are strings, as OTLP JSON and protobuf→dict give them."""
    start = int((NOW - timedelta(minutes=minutes_ago)).timestamp() * 1e9)

    def value(v):
        if isinstance(v, int):
            return {"intValue": str(v)}
        if isinstance(v, float):
            return {"doubleValue": v}
        return {"stringValue": v}

    return {
        "traceId": trace,
        "spanId": span_id.rjust(16, "0"),
        "parentSpanId": parent.rjust(16, "0") if parent else "",
        "name": name,
        "kind": kind,
        "startTimeUnixNano": str(start),
        "endTimeUnixNano": str(start + int(ms * 1e6)),
        "status": {"code": 2 if error else 1},
        "attributes": [{"key": k.replace("__", "."), "value": value(v)} for k, v in attrs.items()],
    }


def ingest_spans(user_id: int, spans: list[dict], api_key_id: int | None = None) -> None:
    payload = {
        "resourceSpans": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "claude-platform"}}]},
                "scopeSpans": [{"scope": {"name": "com.anthropic.claude-platform"}, "spans": spans}],
            }
        ]
    }
    write_events_to_db(parse_otlp_payload(payload), user_id, api_key_id)


def span_usage(input: int, output: int, cache_read: int = 0, cache_write: int = 0, model: str = "claude-opus-5-5") -> dict:
    return {
        "gen_ai__request__model": model,
        "gen_ai__response__model": model,
        "anthropic__workspace__id": "wrkspc_main",
        "gen_ai__usage__input_tokens": input,
        "gen_ai__usage__output_tokens": output,
        "gen_ai__usage__cache_read__input_tokens": cache_read,
        "gen_ai__usage__cache_write__input_tokens": cache_write,
    }


def realistic_trace() -> list[dict]:
    """A Messages request with a server tool between two model runs, a failed request,
    a Managed Agents turn, and a destination test span."""
    return [
        # The API request span repeats its model requests' totals.
        otlp_span("anthropic.messages.create", "01", kind=2, ms=4000, **span_usage(3000, 300, 1000, 500),
                  gen_ai__response__time_to_first_chunk=0.8123457431793213),
        otlp_span("anthropic.model_request", "02", "01", ms=1500, **span_usage(1000, 100, cache_read=1000)),
        otlp_span("anthropic.tool_use web_search", "03", "01", ms=900, gen_ai__tool__name="web_search"),
        otlp_span("anthropic.model_request", "04", "01", ms=1500, **span_usage(2000, 200, cache_write=500)),
        otlp_span("anthropic.messages.create", "05", kind=2, ms=50, error=True, trace="bb" * 16,
                  gen_ai__request__model="claude-opus-5-5", anthropic__workspace__id="wrkspc_main",
                  error__type="rate_limit_error", http__response__status_code=429),
        otlp_span("anthropic.session.turn", "06", trace="cc" * 16, ms=9000,
                  gen_ai__request__model="claude-haiku-5-5", anthropic__session__id="sesn_1",
                  anthropic__workspace__id="wrkspc_agents"),
        otlp_span("anthropic.model_request", "07", "06", trace="cc" * 16, ms=2000,
                  **{**span_usage(400, 40, model="claude-haiku-5-5"), "anthropic__workspace__id": "wrkspc_agents"}),
        otlp_span("anthropic.tool_use bash", "08", "06", trace="cc" * 16, ms=300, error=True,
                  gen_ai__tool__name="bash", error__type="tool_error"),
        otlp_span("anthropic.test", "09", trace="dd" * 16, kind=2, **span_usage(999_999, 999_999)),
    ]


def platform(client, **params) -> dict:
    response = client.get("/api/usage/platform", params={**window(), "granularity": 1440, **params})
    assert response.status_code == 200, response.text
    return response.json()


def tokens_of(stats: dict) -> tuple:
    return tuple(stats[c] for c in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "tokens"))


def test_platform_counts_tokens_once_per_model_request(client, db_session, user):
    ingest_spans(user.id, realistic_trace())

    body = platform(client)

    # Model requests only: input includes cache, so uncached input is 3400 - 1000 - 500.
    assert tokens_of(body["totals"]) == (1900, 340, 1000, 500, 3740)
    assert {m["name"]: tokens_of(m) for m in body["models"]} == {
        "claude-opus-5-5": (1500, 300, 1000, 500, 3300),
        "claude-haiku-5-5": (400, 40, 0, 0, 440),
    }
    assert {w["name"]: w["tokens"] for w in body["workspaces"]} == {"wrkspc_main": 3300, "wrkspc_agents": 440}
    assert [(p["model"], p["tokens"]) for p in sorted(body["series"], key=lambda p: p["tokens"])] == [
        ("claude-haiku-5-5", 440),
        ("claude-opus-5-5", 3300),
    ]


def test_platform_requests_errors_and_latency_come_from_api_request_spans(client, db_session, user):
    ingest_spans(user.id, realistic_trace())

    totals = platform(client)["totals"]

    assert (totals["requests"], totals["errors"]) == (2, 1)
    assert (totals["p50_ms"], totals["p95_ms"]) == pytest.approx((2025, 3802.5))
    assert (totals["ttft_p50_ms"], totals["ttft_p95_ms"]) == pytest.approx((812.3457431793213, 812.3457431793213))


def test_platform_tools(client, db_session, user):
    ingest_spans(user.id, realistic_trace())

    tools = platform(client)["tools"]

    assert sorted((t["name"], t["calls"], t["errors"], t["p50_ms"]) for t in tools) == [
        ("bash", 1, 1, pytest.approx(300)),
        ("web_search", 1, 0, pytest.approx(900)),
    ]


def test_platform_estimates_cost_from_the_model_price_table(client, db_session, user):
    ingest_spans(user.id, realistic_trace())

    body = platform(client)

    opus, haiku = (ANTHROPIC_MODELS[m].pricing for m in ("claude-opus-5-5", "claude-haiku-5-5"))
    expected_opus = opus.cost(AgentUsage(0, 100, cache_read_tokens=1000)) + opus.cost(
        AgentUsage(1500, 200, cache_write_tokens=500)
    )
    expected_haiku = haiku.cost(AgentUsage(400, 40))
    models = {m["name"]: m["estimated_cost_usd"] for m in body["models"]}
    assert models == pytest.approx({"claude-opus-5-5": float(expected_opus), "claude-haiku-5-5": float(expected_haiku)})
    assert body["totals"]["estimated_cost_usd"] == pytest.approx(float(expected_opus + expected_haiku))


def test_platform_prices_long_context_per_request(client, db_session, user):
    haiku = ANTHROPIC_MODELS["claude-haiku-5-5"].pricing
    assert haiku.long_context_threshold is not None
    short = haiku.long_context_threshold // 2 + 1
    ingest_spans(user.id, [
        otlp_span("anthropic.model_request", f"0{i}", trace=f"{i}" * 32, **span_usage(short, 10, model="claude-haiku-5-5"))
        for i in range(1, 3)
    ])

    cost = platform(client)["totals"]["estimated_cost_usd"]

    # Two requests under the threshold, though together they're over it.
    assert cost == pytest.approx(float(2 * haiku.cost(AgentUsage(short, 10))))


def test_platform_prices_long_requests_at_long_context_rates(client, db_session, user):
    haiku = ANTHROPIC_MODELS["claude-haiku-5-5"].pricing
    assert haiku.long_context_threshold is not None
    long = haiku.long_context_threshold + 1000
    ingest_spans(user.id, [otlp_span("anthropic.model_request", "01", **span_usage(long, 10, model="claude-haiku-5-5"))])

    cost = platform(client)["totals"]["estimated_cost_usd"]

    assert cost == pytest.approx(float(haiku.cost(AgentUsage(long, 10))))
    assert cost > float(replace(haiku, long_context_threshold=None).cost(AgentUsage(long, 10)))


def test_platform_leaves_unknown_models_unpriced(client, db_session, user):
    ingest_spans(user.id, [otlp_span("anthropic.model_request", "01", **span_usage(100, 10, model="claude-unreleased"))])

    body = platform(client)

    assert [(m["name"], m["tokens"], m["estimated_cost_usd"], m["unpriced_tokens"]) for m in body["models"]] == [
        ("claude-unreleased", 110, None, 110)
    ]
    assert (body["totals"]["estimated_cost_usd"], body["totals"]["unpriced_tokens"]) == (None, 110)


def test_platform_totals_price_what_they_can_and_count_the_rest(client, db_session, user):
    ingest_spans(user.id, [
        otlp_span("anthropic.model_request", "01", **span_usage(100, 10)),
        otlp_span("anthropic.model_request", "02", **span_usage(100, 10, model="claude-unreleased")),
    ])

    body = platform(client)

    priced = float(ANTHROPIC_MODELS["claude-opus-5-5"].pricing.cost(AgentUsage(100, 10)))
    for stats in (body["totals"], body["workspaces"][0]):
        assert (stats["estimated_cost_usd"], stats["unpriced_tokens"]) == (pytest.approx(priced), 110)


def test_platform_survives_malformed_usage_values(client, db_session, user):
    bad = ["abc", "12.5x", "9" * 25, "1e400", True, None, {"n": 1}]
    db_session.add_all(
        TelemetryEvent(
            timestamp=NOW - timedelta(minutes=5),
            user_id=user.id,
            event_type="span",
            name=name,
            value=10,
            source="claude-opus-5-5",
            attributes={
                "trace_id": f"{i:032x}",
                "span_id": f"{i:015x}{j}",
                "kind": "server",
                "gen_ai.usage.input_tokens": value,
                "gen_ai.usage.output_tokens": value,
                "gen_ai.response.time_to_first_chunk": "fast" if i % 2 else value,
            },
        )
        for i, value in enumerate(bad)
        for j, name in enumerate(("anthropic.model_request", "anthropic.messages.create"))
    )
    db_session.commit()
    ingest_spans(user.id, [otlp_span("anthropic.model_request", "01", **span_usage(100, 10))])

    totals = platform(client)["totals"]

    assert (totals["tokens"], totals["requests"], totals["ttft_p50_ms"]) == (110, len(bad), None)


def compaction_trace() -> list[dict]:
    """A request that compacts twice: once in the current shape, where the compaction's model
    and usage are on its model_request child, and once as a bare compaction span with usage
    and no model; plus a Managed Agents outcome evaluation, which has usage but no model."""
    return [
        otlp_span("anthropic.messages.create", "01", kind=2, gen_ai__request__model="claude-opus-5-5",
                  gen_ai__response__model="claude-opus-5-5"),
        otlp_span("anthropic.compaction", "02", "01", **{**span_usage(500, 50), "gen_ai__request__model": "",
                                                          "gen_ai__response__model": ""}),
        otlp_span("anthropic.model_request", "03", "02", **span_usage(500, 50)),
        otlp_span("anthropic.compaction", "04", "01", gen_ai__usage__input_tokens=200, gen_ai__usage__output_tokens=20),
        otlp_span("anthropic.session.turn", "05", trace="cc" * 16, gen_ai__request__model="claude-haiku-5-5"),
        otlp_span("anthropic.session.outcome_evaluation", "06", "05", trace="cc" * 16,
                  gen_ai__usage__input_tokens=100, gen_ai__usage__output_tokens=10),
    ]


def test_platform_counts_compaction_once_and_takes_models_from_parents(client, db_session, user):
    ingest_spans(user.id, compaction_trace())

    body = platform(client)

    assert {m["name"]: m["tokens"] for m in body["models"]} == {"claude-opus-5-5": 550 + 220, "claude-haiku-5-5": 110}
    assert body["totals"]["unpriced_tokens"] == 0


def test_platform_parents_are_looked_up_per_user(client, db_session, user, other_user):
    ingest_spans(other_user.id, compaction_trace()[:1])
    ingest_spans(user.id, compaction_trace()[3:4])

    assert [m["name"] for m in platform(client, user_id=user.id)["models"]] == [None]


def test_platform_requests_include_chat_completions_and_batches(client, db_session, user):
    ingest_spans(user.id, [
        otlp_span("anthropic.messages.create", "01", kind=2, ms=100, gen_ai__request__model="claude-opus-5-5"),
        otlp_span("anthropic.chat.completions.create", "02", kind=2, ms=300, trace="bb" * 16,
                  gen_ai__request__model="claude-opus-5-5"),
        otlp_span("anthropic.messages.create", "03", kind=2, ms=3_600_000, trace="cc" * 16, error=True,
                  gen_ai__request__model="claude-opus-5-5", anthropic__message__batch__id="msgbatch_1"),
    ])

    body = platform(client)

    totals = body["totals"]
    assert (totals["requests"], totals["errors"], totals["p50_ms"], totals["p95_ms"]) == (3, 1, pytest.approx(200), pytest.approx(290))
    assert [(m["name"], m["requests"]) for m in body["models"]] == [("claude-opus-5-5", 3)]
    assert [(p["requests"], p["errors"]) for p in body["series"]] == [(3, 1)]


def test_platform_to_is_exclusive(client, db_session, user):
    ingest_spans(user.id, [otlp_span("anthropic.model_request", "01", minutes_ago=0, **span_usage(100, 10))])

    body = platform(client, to=NOW.isoformat())

    assert (body["series"], body["totals"]["tokens"]) == ([], 0)


def test_platform_ignores_destination_test_spans(client, db_session, user):
    ingest_spans(user.id, [otlp_span("anthropic.test", "01", kind=2, gen_ai__tool__name="x", **span_usage(5, 5))])

    body = platform(client)

    assert (body["totals"]["requests"], body["totals"]["tokens"], body["models"], body["tools"], body["series"]) == (0, 0, [], [], [])
    assert body["test_spans"] == 1


def test_platform_filters_by_api_key_user_and_time(client, db_session, user, other_user):
    laptop = add_key(db_session, user.id, "laptop")
    ingest_spans(user.id, [otlp_span("anthropic.model_request", "01", **span_usage(100, 1))], laptop.id)
    ingest_spans(user.id, [otlp_span("anthropic.model_request", "02", **span_usage(200, 2))])
    ingest_spans(user.id, [otlp_span("anthropic.model_request", "03", minutes_ago=120, **span_usage(400, 4))])
    ingest_spans(other_user.id, [otlp_span("anthropic.model_request", "04", **span_usage(800, 8))])

    assert platform(client)["totals"]["tokens"] == 101 + 202 + 808
    assert platform(client, api_key_id=laptop.id)["totals"]["tokens"] == 101
    assert platform(client, user_id=user.id)["totals"]["tokens"] == 101 + 202


def test_platform_non_admin_sees_only_own_spans(regular_client, db_session, user, other_user):
    ingest_spans(user.id, [otlp_span("anthropic.model_request", "01", **span_usage(100, 1))])
    ingest_spans(other_user.id, [otlp_span("anthropic.model_request", "02", **span_usage(800, 8))])

    assert platform(regular_client)["totals"]["tokens"] == 101


def test_raw_filters_by_several_event_types(client, db_session, user):
    add_event(db_session, user.id, "token.usage", 100)
    ingest_spans(user.id, [otlp_span("anthropic.model_request", "01", **span_usage(100, 1))])

    response = client.get("/api/usage/raw", params={**window(), "event_type": ["metric", "log"]})

    assert [e["name"] for e in response.json()["events"]] == ["token.usage"]


def test_raw_excludes_names(client, db_session, user):
    ingest_spans(user.id, [otlp_span("anthropic.test", "01"), otlp_span("anthropic.model_request", "02")])

    response = client.get("/api/usage/raw", params={**window(), "event_type": "span", "exclude_name": "anthropic.test"})

    body = response.json()
    assert ([e["name"] for e in body["events"]], body["total"]) == (["anthropic.model_request"], 1)


ROLLED_HOUR = NOW.replace(minute=0, second=0, microsecond=0) - timedelta(days=20)


def seed_rollup(db_session, user, other_user, key_id: int) -> None:
    """Raw metrics a few weeks old, spread over minutes of a few hours, plus a recent hour."""
    session_ids = [str(uuid4()), "not-a-uuid"]
    rows = []
    for hour in (ROLLED_HOUR, ROLLED_HOUR + timedelta(hours=1), ROLLED_HOUR + timedelta(days=1), NOW - timedelta(hours=2)):
        for minute in (3, 17, 41, 58):
            at = hour.replace(minute=minute, second=minute % 7)
            for owner, api_key_id, session_id in ((user.id, key_id, session_ids[0]), (other_user.id, None, session_ids[1])):
                for model in ("claude-opus", "claude-haiku"):
                    rows.append(("cost.usage", minute / 4, {}, model, None))
                    for kind in ("input", "output", "cacheRead", "cacheCreation"):
                        rows.append(("token.usage", minute * 10 + len(kind), {"type": kind}, model, None))
                rows.append(("active_time.total", minute / 3, {"type": "cli"}, None, None))
                rows.append(("tool.token.usage", minute * 5, {"input_tokens": minute, "output_tokens": 4}, None, "Bash"))
                rows.append(("session.count", 1, {}, None, None))
                db_session.add_all(
                    TelemetryEvent(
                        timestamp=at,
                        user_id=owner,
                        api_key_id=api_key_id,
                        event_type="metric",
                        name=name,
                        value=value,
                        session_id=session_id,
                        source=source,
                        tool_name=tool,
                        attributes=attrs,
                    )
                    for name, value, attrs, source, tool in rows
                )
                rows = []
    db_session.commit()


def usage_views(client) -> dict:
    """Every /usage response over an hour-aligned window, minus what rollup may change."""
    window = {
        "from": (ROLLED_HOUR - timedelta(days=1)).isoformat(),
        "to": (NOW.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)).isoformat(),
    }
    requests = [("/api/usage", {"interval": i, "group_by": ["user", "model"]}) for i in ("hour", "day")]
    requests += [
        ("/api/usage/metrics", {"metric": metric, "granularity": g, "group_by": group_by})
        for metric, group_by in [
            ("token.usage", ["api_key_id"]),
            ("token.usage", ["source", "attributes.type", "user_id"]),
            ("cost.usage", ["session_id"]),
            ("active_time.total", []),
            ("session.count", []),
        ]
        for g in (60, 360, 1440)
    ]
    requests += [("/api/usage/sessions", {}), ("/api/usage/tools", {})]
    views = {}
    for path, params in requests:
        response = client.get(path, params={**window, **params})
        assert response.status_code == 200, response.text
        body = response.json()
        for row in body.get("data", []):
            # A rolled row's value is its hour's sum, so per-row extremes aren't kept.
            row.pop("min", None)
            row.pop("max", None)
        for s in body.get("sessions", []):
            s["last_seen"] = datetime.fromisoformat(s["last_seen"]).replace(minute=0, second=0, microsecond=0).isoformat()
        views[json.dumps([path, params], sort_keys=True)] = body
    return views


def test_rollup_keeps_usage_views_identical(client, db_session, user, other_user, monkeypatch):
    monkeypatch.setattr(settings, "TELEMETRY_ROLLUP_AFTER_DAYS", 7)
    seed_rollup(db_session, user, other_user, add_key(db_session, user.id, "laptop").id)
    raw_rows = db_session.query(TelemetryEvent).count()
    before = usage_views(client)

    rolled = maintenance.rollup_telemetry_metrics()
    db_session.expire_all()
    after_rows = db_session.query(TelemetryEvent).count()

    assert rolled > 0
    assert after_rows < raw_rows
    assert usage_views(client) == before
    assert maintenance.rollup_telemetry_metrics() == 0
    assert db_session.query(TelemetryEvent).count() == after_rows
    # Per-call stats need every call, and recent hours stay raw.
    assert db_session.query(TelemetryEvent).filter(
        TelemetryEvent.name == "tool.token.usage", TelemetryEvent.samples.isnot(None)
    ).count() == 0
    assert db_session.query(TelemetryEvent).filter(
        TelemetryEvent.timestamp > NOW - timedelta(days=1), TelemetryEvent.samples.isnot(None)
    ).count() == 0
