from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from memory.agents.caps import CapExceeded
from memory.agents.enqueue import (
    SpecInvalid,
    TriggerInfo,
    enqueue_run,
    stored_spec_problems,
)
from memory.agents.spec import AgentSpec
from memory.common import settings
from memory.common.celery_app import RUN_AGENT
from memory.common.db.models import (
    AgentDefinition,
    AgentRun,
    Subscription,
    APIKey,
    InstanceSetting,
)
from memory.common.modules import TEAMS
from tests.memory.agents.test_provider_keys import MODEL, add_key

SPEC = {"system_prompt": "x", "model": "anthropic/m", "reasoning": "high"}
MANUAL = TriggerInfo(kind="manual")


@pytest.fixture(autouse=True)
def ceilings(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_DEFAULT_USER_KEY_RUN_COST_USD", Decimal("2.00"))
    monkeypatch.setattr(settings, "AGENT_DEFAULT_USER_KEY_DAILY_COST_USD", Decimal("6.00"))


def spec(**overrides):
    return AgentSpec.model_validate(SPEC | overrides)


def definition(db, user, **overrides):
    d = AgentDefinition(
        user_id=user.id, name="d", spec=spec(**overrides).model_dump(mode="json")
    )
    db.add(d)
    db.commit()
    return d


def key(db, user, run_cap=None, daily_cap=None):
    k = APIKey.create(user_id=user.id, name="k")
    k.agent_max_run_cost_usd, k.agent_max_daily_cost_usd = run_cap, daily_cap
    db.add(k)
    db.commit()
    return k


def spent(db, user, cost, **overrides):
    fields = {"max_cost_usd": Decimal("1"), "status": "done"} | overrides
    db.add(
        AgentRun(
            user_id=user.id,
            spec=SPEC,
            input="old",
            trigger_kind="manual",
            cost_usd=Decimal(cost),
            **fields,
        )
    )
    db.commit()


def test_enqueue_inserts_pending_and_dispatches(
    db_session, regular_user, fake_providers, no_celery_dispatch
):
    run = enqueue_run(
        db_session, user_id=regular_user.id, spec=spec(), input="hi", trigger=MANUAL
    )

    assert run.status == "pending"
    assert run.spec == spec().model_dump(mode="json")
    assert run.max_cost_usd == Decimal("2.00")
    assert run.provider_key_id == fake_providers.keys["anthropic"].id
    no_celery_dispatch.assert_called_once_with(RUN_AGENT, args=[run.id], task_id=run.id)


def test_a_failed_publish_leaves_the_run_pending_for_the_sweep(
    db_session, regular_user, fake_providers, no_celery_dispatch
):
    no_celery_dispatch.side_effect = ConnectionError("broker restarting")

    run = enqueue_run(
        db_session, user_id=regular_user.id, spec=spec(), input="hi", trigger=MANUAL
    )

    db_session.expire_all()
    assert db_session.get(AgentRun, run.id).status == "pending"


def test_invalid_spec_is_refused_before_insert(
    db_session, regular_user, fake_providers
):
    bad = spec(model="openai/m", reasoning="medium", max_output_tokens=10)

    with pytest.raises(SpecInvalid, match="reasoning 'medium' is not supported"):
        enqueue_run(
            db_session, user_id=regular_user.id, spec=bad, input="hi", trigger=MANUAL
        )

    assert db_session.query(AgentRun).count() == 0


def test_overlong_input_is_refused_before_insert(
    db_session, regular_user, fake_providers
):
    with pytest.raises(ValueError, match="input is longer than 200000 characters"):
        enqueue_run(
            db_session,
            user_id=regular_user.id,
            spec=spec(),
            input="x" * 200_001,
            trigger=MANUAL,
        )

    assert db_session.query(AgentRun).count() == 0


@pytest.mark.parametrize(
    "spec_cap,key_cap,expected",
    [
        (None, None, Decimal("2.00")),
        (Decimal("0.40"), None, Decimal("0.40")),
        (None, Decimal("0.30"), Decimal("0.30")),
        (Decimal("0.40"), Decimal("0.30"), Decimal("0.30")),
        (Decimal("0.20"), Decimal("0.30"), Decimal("0.20")),
    ],
)
def test_run_cap_is_the_strictest_set_value(
    db_session, regular_user, fake_providers, spec_cap, key_cap, expected
):
    k = key(db_session, regular_user, run_cap=key_cap)

    run = enqueue_run(
        db_session,
        user_id=regular_user.id,
        spec=spec(max_cost_usd=spec_cap),
        input="hi",
        trigger=MANUAL,
        api_key=k,
    )

    assert run.max_cost_usd == expected


@pytest.mark.parametrize(
    "status, cost, max_cost, expected",
    [
        ("done", "5.75", "6", "0.25"),
        ("done", "1", "5.75", "2.00"),
        # A live run may still spend its whole cap, so that much is already taken.
        ("pending", "0", "5.75", "0.25"),
        ("running", "1", "5.75", "0.25"),
        ("running", "5.75", "1", "0.25"),
    ],
)
def test_run_cap_shrinks_to_what_is_left_in_the_day(
    db_session, regular_user, fake_providers, status, cost, max_cost, expected
):
    spent(
        db_session,
        regular_user,
        cost,
        status=status,
        max_cost_usd=Decimal(max_cost),
        provider_key_id=fake_providers.keys["anthropic"].id,
    )

    run = enqueue_run(
        db_session, user_id=regular_user.id, spec=spec(), input="hi", trigger=MANUAL
    )

    assert run.max_cost_usd == Decimal(expected)


@pytest.mark.parametrize(
    "setup,expected",
    [
        ("key_pool", "provider key pool: spent $6.00 of $6.00 in the last 24h"),
        ("api_key_pool", "API key pool: spent $2.00 of $2.00 in the last 24h"),
        ("definition_pool", "definition pool: spent $3.00 of $3.00 in the last 24h"),
    ],
)
def test_spent_pools_refuse_with_the_pool_named(
    db_session, regular_user, fake_providers, setup, expected
):
    d = definition(db_session, regular_user, max_cost_usd_per_day="3")
    k = key(db_session, regular_user, daily_cap=Decimal("2"))
    spend = {
        "key_pool": ({"provider_key_id": fake_providers.keys["anthropic"].id}, "6"),
        "api_key_pool": ({"api_key_id": k.id}, "2"),
        "definition_pool": ({"definition_id": d.id}, "3"),
    }[setup]
    spent(db_session, regular_user, spend[1], **spend[0])
    target = {
        "key_pool": {},
        "api_key_pool": {"api_key": k},
        "definition_pool": {"definition": d},
    }[setup]

    with pytest.raises(CapExceeded, match=expected.replace("$", r"\$")):
        enqueue_run(
            db_session,
            user_id=regular_user.id,
            spec=spec(max_cost_usd_per_day="3"),
            input="hi",
            trigger=MANUAL,
            **target,
        )


@pytest.mark.parametrize(
    "pool,earlier",
    [
        # The key's daily cap equals its run cap, so the root's cap takes the whole pool.
        ("api_key_pool", "0"),
        ("key_pool", "4"),
        ("definition_pool", "0"),
    ],
)
def test_a_child_of_a_root_holding_a_pools_last_dollars_is_paid_from_the_root(
    db_session, regular_user, fake_providers, no_celery_dispatch, pool, earlier
):
    d = definition(db_session, regular_user, max_cost_usd_per_day="2")
    k = key(db_session, regular_user, run_cap=Decimal("2"), daily_cap=Decimal("2"))
    spent(db_session, regular_user, earlier, provider_key_id=fake_providers.keys["anthropic"].id)
    target = {
        "api_key_pool": {"api_key": k},
        "key_pool": {},
        "definition_pool": {"definition": d},
    }[pool]
    root = enqueue_run(
        db_session,
        user_id=regular_user.id,
        spec=spec(max_cost_usd_per_day="2"),
        input="hi",
        trigger=MANUAL,
        **target,
    )

    child = enqueue_run(
        db_session,
        user_id=regular_user.id,
        spec=spec(max_cost_usd_per_day="2"),
        input="hi",
        trigger=TriggerInfo(kind="agent"),
        parent=root,
        **target,
    )

    assert (root.max_cost_usd, child.max_cost_usd) == (Decimal("2"), Decimal("1"))


def test_extra_api_keys_do_not_multiply_the_provider_keys_daily_cap(
    db_session, regular_user, fake_providers
):
    first = key(db_session, regular_user)
    second = key(db_session, regular_user)
    pays = fake_providers.keys["anthropic"].id
    spent(db_session, regular_user, "4", api_key_id=first.id, provider_key_id=pays)
    spent(db_session, regular_user, "2", api_key_id=second.id, provider_key_id=pays)

    with pytest.raises(CapExceeded, match=r"provider key pool: spent \$6.00 of \$6.00"):
        enqueue_run(
            db_session,
            user_id=regular_user.id,
            spec=spec(),
            input="hi",
            trigger=MANUAL,
            api_key=second,
        )


def test_session_runs_snapshot_the_scopes_sessions_get_over_http(
    db_session, regular_user, fake_providers
):
    run = enqueue_run(
        db_session, user_id=regular_user.id, spec=spec(), input="hi", trigger=MANUAL
    )

    assert run.scopes == ["read", "teams", "write"]


@pytest.mark.parametrize(
    "key_scopes,expected",
    [
        (None, ["read", "teams", "write"]),  # a key without its own scopes acts as its user
        (["read"], ["read"]),
    ],
)
def test_key_runs_snapshot_the_keys_scopes(
    db_session, regular_user, fake_providers, key_scopes, expected
):
    k = APIKey.create(user_id=regular_user.id, name="k", scopes=key_scopes)
    db_session.add(k)
    db_session.commit()

    run = enqueue_run(
        db_session,
        user_id=regular_user.id,
        spec=spec(),
        input="hi",
        trigger=MANUAL,
        api_key=k,
    )

    assert run.scopes == expected


def test_spend_older_than_24h_does_not_count(db_session, regular_user, fake_providers):
    spent(
        db_session,
        regular_user,
        "10",
        provider_key_id=fake_providers.keys["anthropic"].id,
        created_at=datetime.now(timezone.utc) - timedelta(hours=25),
    )

    run = enqueue_run(
        db_session, user_id=regular_user.id, spec=spec(), input="hi", trigger=MANUAL
    )

    assert run.max_cost_usd == Decimal("2.00")


def test_dedupe_key_returns_the_existing_run(
    db_session, regular_user, fake_providers, no_celery_dispatch
):
    d = definition(db_session, regular_user)
    trigger = TriggerInfo(kind="cron", dedupe_key="exec-1")

    first = enqueue_run(
        db_session,
        user_id=regular_user.id,
        spec=spec(),
        input="hi",
        trigger=trigger,
        definition=d,
    )
    second = enqueue_run(
        db_session,
        user_id=regular_user.id,
        spec=spec(),
        input="hi",
        trigger=trigger,
        definition=d,
    )

    assert second.id == first.id
    assert no_celery_dispatch.call_count == 1


def subscription(db, user, handler, max_per_hour=None):
    """A subscription whose handler is a fresh definition ("definition") or a code agent's slug."""
    d = definition(db, user) if handler == "definition" else None
    t = Subscription(
        user_id=user.id,
        name=f"t-{handler}",
        definition_id=d.id if d else None,
        handler={"agent": d.id if d else handler},
        kind="ingest",
        config={},
        max_per_hour=max_per_hour,
    )
    db.add(t)
    db.commit()
    return t, d


def fire(db, user, t, d, dedupe_key=None):
    return enqueue_run(
        db,
        user_id=user.id,
        spec=spec(),
        input="hi",
        trigger=TriggerInfo(kind="ingest", subscription_id=t.id, dedupe_key=dedupe_key),
        definition=d,
        agent=None if d else t.handler["agent"],
    )


@pytest.mark.parametrize("handler", ["definition", "fact-check"])
def test_a_subscriptions_dedupe_key_returns_its_existing_run(
    db_session, regular_user, fake_providers, no_celery_dispatch, handler
):
    t, d = subscription(db_session, regular_user, handler)

    first = fire(db_session, regular_user, t, d, dedupe_key="k")
    second = fire(db_session, regular_user, t, d, dedupe_key="k")

    assert (second.id, second.subscription_id) == (first.id, t.id)
    assert no_celery_dispatch.call_count == 1


@pytest.mark.parametrize("handler", ["definition", "fact-check"])
@pytest.mark.parametrize("max_per_hour,ceiling", [(2, 60), (None, 2)])
def test_a_subscription_starts_at_most_its_hourly_limit_of_runs(
    db_session, regular_user, fake_providers, monkeypatch, handler, max_per_hour, ceiling
):
    monkeypatch.setattr(settings, "AGENT_MAX_RUNS_PER_HOUR", ceiling)
    t, d = subscription(db_session, regular_user, handler, max_per_hour)
    fire(db_session, regular_user, t, d)
    fire(db_session, regular_user, t, d)

    with pytest.raises(CapExceeded, match="subscription rate: 2 runs in the last hour, limit 2"):
        fire(db_session, regular_user, t, d)


@pytest.mark.parametrize("handler,what", [("definition", "definition"), ("fact-check", "agent")])
def test_an_agent_subscription_above_the_ceiling_is_held_to_its_agents_limit(
    db_session, regular_user, fake_providers, monkeypatch, handler, what
):
    monkeypatch.setattr(settings, "AGENT_MAX_RUNS_PER_HOUR", 2)
    t, d = subscription(db_session, regular_user, handler, max_per_hour=100)
    fire(db_session, regular_user, t, d)
    fire(db_session, regular_user, t, d)

    with pytest.raises(CapExceeded) as refused:
        fire(db_session, regular_user, t, d)

    assert str(refused.value) == (
        f"{what} rate: 2 runs in the last hour, limit 2 "
        "(AGENT_MAX_RUNS_PER_HOUR, the server's ceiling); try again later or raise it"
    )


def test_a_subscriptions_limit_counts_only_its_own_runs(db_session, regular_user, fake_providers):
    t, d = subscription(db_session, regular_user, "definition", max_per_hour=1)
    start_definition(db_session, regular_user, d)

    assert fire(db_session, regular_user, t, d).subscription_id == t.id


def rated_definition(db, user, monkeypatch, spec_rate, ceiling, earlier):
    monkeypatch.setattr(settings, "AGENT_MAX_RUNS_PER_HOUR", ceiling)
    d = AgentDefinition(
        user_id=user.id, name="d", spec=SPEC | {"max_runs_per_hour": spec_rate}
    )
    db.add(d)
    db.commit()
    for _ in range(earlier):
        spent(db, user, "0", definition_id=d.id)
    # Outside the window, so never counted.
    spent(
        db,
        user,
        "0",
        definition_id=d.id,
        created_at=datetime.now(timezone.utc) - timedelta(hours=2),
    )
    return d


def start_definition(db, user, d):
    return enqueue_run(
        db,
        user_id=user.id,
        spec=AgentSpec.model_validate(d.spec),
        input="hi",
        trigger=MANUAL,
        definition=d,
    )


@pytest.mark.parametrize(
    "spec_rate,ceiling,earlier", [(None, 3, 2), (2, 3, 1)]
)
def test_runs_within_the_hourly_limit_start(
    db_session, regular_user, fake_providers, monkeypatch, spec_rate, ceiling, earlier
):
    d = rated_definition(db_session, regular_user, monkeypatch, spec_rate, ceiling, earlier)

    assert start_definition(db_session, regular_user, d).status == "pending"


@pytest.mark.parametrize(
    "spec_rate,ceiling,earlier,limit", [(None, 3, 3, 3), (2, 3, 2, 2)]
)
def test_runs_beyond_the_hourly_limit_are_refused(
    db_session, regular_user, fake_providers, monkeypatch, spec_rate, ceiling, earlier, limit
):
    d = rated_definition(db_session, regular_user, monkeypatch, spec_rate, ceiling, earlier)

    with pytest.raises(CapExceeded, match=f"{earlier} runs in the last hour.*limit {limit}"):
        start_definition(db_session, regular_user, d)


@pytest.mark.parametrize(
    "spec_rate,ceiling,source",
    [
        (2, 3, "max_runs_per_hour"),
        (3, 3, "max_runs_per_hour"),
        (None, 3, "AGENT_MAX_RUNS_PER_HOUR, the server's ceiling"),
    ],
)
def test_an_hourly_refusal_credits_the_setting_that_set_the_limit(
    db_session, regular_user, fake_providers, monkeypatch, spec_rate, ceiling, source
):
    limit = spec_rate or ceiling
    d = rated_definition(db_session, regular_user, monkeypatch, spec_rate, ceiling, limit)

    with pytest.raises(CapExceeded) as refused:
        start_definition(db_session, regular_user, d)

    assert f"limit {limit} ({source})" in str(refused.value)


@pytest.mark.parametrize("placement", ["runner_first", "server_only", "runner_only"])
def test_inline_runs_beyond_the_hourly_limit_are_refused(
    db_session, regular_user, fake_providers, monkeypatch, placement
):
    monkeypatch.setattr(settings, "AGENT_MAX_RUNS_PER_HOUR", 2)
    d = definition(db_session, regular_user)
    start_definition(db_session, regular_user, d)
    for _ in range(2):
        enqueue_run(db_session, user_id=regular_user.id, spec=spec(placement=placement), input="hi", trigger=MANUAL)

    with pytest.raises(CapExceeded, match="inline agent rate: 2 runs in the last hour"):
        enqueue_run(db_session, user_id=regular_user.id, spec=spec(placement=placement), input="hi", trigger=MANUAL)


# --- user provider keys ---------------------------------------------------------


def own_key_spec(**overrides):
    return spec(model=MODEL, reasoning="medium", **overrides)


@pytest.mark.parametrize(
    "run_cap,expected",
    [
        (None, Decimal("2.00")),  # AGENT_DEFAULT_USER_KEY_RUN_COST_USD
        (Decimal("5"), Decimal("5")),  # an agent's own cap is not held to a ceiling
    ],
)
def test_runs_are_capped_by_the_agent_or_the_user_key_default(
    db_session, regular_user, run_cap, expected
):
    k = add_key(db_session, regular_user, is_default=True)

    run = enqueue_run(
        db_session,
        user_id=regular_user.id,
        spec=own_key_spec(max_cost_usd=run_cap),
        input="hi",
        trigger=MANUAL,
    )

    assert run.provider_key_id == k.id
    assert run.max_cost_usd == expected


def test_a_keys_daily_cap_limits_its_runs(db_session, regular_user):
    k = add_key(db_session, regular_user, "capped", max_cost_usd_per_day=Decimal("3"))
    spent(db_session, regular_user, "2.5", provider_key_id=k.id)
    pinned = own_key_spec(provider_key=k.id)

    run = enqueue_run(
        db_session, user_id=regular_user.id, spec=pinned, input="hi", trigger=MANUAL
    )

    # The pending run holds the last $0.50, so nothing is left for another.
    assert run.max_cost_usd == Decimal("0.5")
    with pytest.raises(CapExceeded, match=r"provider key pool: spent \$3.00 of \$3.00"):
        enqueue_run(
            db_session, user_id=regular_user.id, spec=pinned, input="hi", trigger=MANUAL
        )


@pytest.mark.parametrize(
    "key_cap,agent_cap,expected",
    [
        (None, None, Decimal("1.00")),  # AGENT_DEFAULT_USER_KEY_DAILY_COST_USD - spent
        (Decimal("10"), None, Decimal("2.00")),
        (None, "10", Decimal("2.00")),
    ],
)
def test_own_keys_get_a_default_daily_cap_the_key_or_agent_can_raise(
    db_session, regular_user, key_cap, agent_cap, expected
):
    k = add_key(db_session, regular_user, is_default=True, max_cost_usd_per_day=key_cap)
    d = definition(
        db_session,
        regular_user,
        model=MODEL,
        reasoning="medium",
        max_cost_usd_per_day=agent_cap,
    )
    spent(db_session, regular_user, "5", provider_key_id=k.id)

    run = enqueue_run(
        db_session,
        user_id=regular_user.id,
        spec=AgentSpec.model_validate(d.spec),
        input="hi",
        trigger=MANUAL,
        definition=d,
    )

    assert run.max_cost_usd == expected


def test_the_agents_own_daily_cap_counts_all_spend_through_the_definition(
    db_session, regular_user
):
    k = add_key(db_session, regular_user, is_default=True)
    d = definition(
        db_session,
        regular_user,
        model=MODEL,
        reasoning="medium",
        max_cost_usd_per_day="3",
    )
    spent(db_session, regular_user, "1.5", definition_id=d.id, provider_key_id=k.id)
    spent(db_session, regular_user, "1.5", definition_id=d.id)

    with pytest.raises(CapExceeded, match="definition pool"):
        enqueue_run(
            db_session,
            user_id=regular_user.id,
            spec=AgentSpec.model_validate(d.spec),
            input="hi",
            trigger=MANUAL,
            definition=d,
        )


def test_own_key_runs_keep_the_api_keys_run_cap(db_session, regular_user):
    add_key(db_session, regular_user, is_default=True)
    api_key = key(db_session, regular_user, run_cap=Decimal("0.30"))

    run = enqueue_run(
        db_session,
        user_id=regular_user.id,
        spec=own_key_spec(),
        input="hi",
        trigger=MANUAL,
        api_key=api_key,
    )

    assert run.max_cost_usd == Decimal("0.30")


def test_without_a_key_for_the_models_provider_no_run_starts(db_session, regular_user):
    with pytest.raises(ValueError, match="add an API key for anthropic"):
        enqueue_run(
            db_session,
            user_id=regular_user.id,
            spec=own_key_spec(),
            input="hi",
            trigger=MANUAL,
        )
    assert db_session.query(AgentRun).count() == 0


@pytest.mark.parametrize(
    "spec,expected",
    [
        (
            {"system_prompt": "x", "model": "anthropic/m", "provider_key": 99999},
            "is not yours or was deleted",
        ),
        (
            {
                "system_prompt": "x",
                "model": "anthropic/m",
                "mcp_servers": [{"server_id": 99999, "tools": ["t"]}],
            },
            "MCP server 99999 is not yours",
        ),
        (
            {"system_prompt": "x", "model": "anthropic/m", "bogus": "secret prompt"},
            "invalid spec: bogus: Extra inputs are not permitted",
        ),
    ],
)
def test_stored_spec_problems_name_what_stops_an_agent(
    db_session, regular_user, fake_providers, spec, expected
):
    problems = stored_spec_problems(db_session, regular_user.id, spec)

    assert any(expected in p for p in problems), problems


def test_runnable_agents_have_no_problems(db_session, regular_user, fake_providers):
    assert stored_spec_problems(db_session, regular_user.id, {"system_prompt": "x", "model": "anthropic/m"}) == []


def test_tools_a_server_stopped_offering_are_a_problem(
    db_session, regular_user, fake_providers, connected_server
):
    spec = {
        "system_prompt": "x",
        "model": "anthropic/m",
        "mcp_servers": [{"server_id": connected_server.id, "tools": ["gone"]}],
    }

    assert stored_spec_problems(db_session, regular_user.id, spec) == [
        f"tool 'gone' is no longer offered by MCP server '{connected_server.name}'"
    ]


def test_enqueue_refuses_what_stops_an_agent(db_session, regular_user, fake_providers):
    with pytest.raises(SpecInvalid, match="API key 99999 is not yours or was deleted"):
        enqueue_run(
            db_session,
            user_id=regular_user.id,
            spec=spec(provider_key=99999),
            input="hi",
            trigger=MANUAL,
        )

    assert db_session.query(AgentRun).count() == 0


@pytest.mark.parametrize(
    "tools, modules, disabled, expected",
    [
        (
            ["notes_upsert", "teams_fetch", "projects_fetch"],
            frozenset(),
            frozenset(),
            [
                "tools unavailable, module teams is off: teams_fetch",
                "tools unavailable, module teams is off: projects_fetch",
            ],
        ),
        (["notes_upsert", "teams_fetch", "projects_fetch"], frozenset({TEAMS}), frozenset(), []),
        (
            ["notes_upsert", "teams_fetch", "projects_fetch"],
            frozenset({TEAMS}),
            frozenset({"notes"}),
            ["tools unavailable, server notes is disabled: notes_upsert"],
        ),
        (["notes_upsert", "teams_fetch", "projects_fetch"], frozenset({TEAMS}), frozenset({"people"}), []),
        (["teams_upsert"], frozenset(), frozenset(), ["tool 'teams_upsert' can never be used inside a run"]),
    ],
    ids=["module-off", "module-on", "server-disabled", "other-server-disabled", "denied-and-module-off"],
)
def test_tools_of_a_disabled_server_are_a_problem(
    db_session, regular_user, fake_providers, set_modules, tools, modules, disabled, expected
):
    set_modules(modules)
    db_session.add(InstanceSetting(key="disabled_mcp_servers", value=sorted(disabled)))
    db_session.commit()
    stored = SPEC | {"tools": tools}
    problems = stored_spec_problems(db_session, regular_user.id, stored)

    assert sorted(problems) == sorted(expected)


def test_enqueue_refuses_tools_of_a_disabled_module(
    db_session, regular_user, fake_providers, set_modules
):
    set_modules([])

    with pytest.raises(SpecInvalid, match="module teams is off"):
        enqueue_run(
            db_session,
            user_id=regular_user.id,
            spec=spec(tools=["teams_fetch"]),
            input="hi",
            trigger=MANUAL,
        )

    assert db_session.query(AgentRun).count() == 0


@pytest.mark.parametrize(
    "placement,executor,dispatched,keyed",
    [
        ({"placement": "server_only"}, "server", True, True),
        ({"placement": "server_first", "fallback_after": 10}, "server", True, True),
        ({"placement": "runner_first", "fallback_after": 10}, "workers", False, True),
        # Without a fallback the server never runs it, so needs no key or cap.
        ({"placement": "runner_first"}, "workers", False, False),
        ({"placement": "runner_only"}, "workers", False, False),
    ],
)
def test_a_run_starts_on_the_side_its_placement_prefers(
    db_session, regular_user, fake_providers, no_celery_dispatch, placement, executor, dispatched, keyed
):
    run = enqueue_run(
        db_session, user_id=regular_user.id, spec=spec(**placement), input="hi", trigger=MANUAL
    )

    assert (run.status, run.executor) == ("pending", executor)
    assert no_celery_dispatch.called is dispatched
    assert (run.provider_key_id is not None) is keyed


@pytest.mark.parametrize(
    "placement",
    [
        {"placement": "server_only"},
        {"placement": "server_first", "fallback_after": 10},
        {"placement": "runner_first", "fallback_after": 10},
    ],
)
def test_placements_that_may_use_the_server_need_a_key(
    db_session, regular_user, no_celery_dispatch, placement
):
    with pytest.raises(SpecInvalid, match="key"):
        enqueue_run(
            db_session, user_id=regular_user.id, spec=spec(**placement), input="hi", trigger=MANUAL
        )


@pytest.mark.parametrize("placement", ["runner_first", "runner_only"])
def test_worker_runs_start_without_a_key_or_a_live_worker(
    db_session, regular_user, no_celery_dispatch, placement
):
    run = enqueue_run(
        db_session, user_id=regular_user.id, spec=spec(placement=placement), input="hi", trigger=MANUAL
    )

    assert (run.status, run.max_cost_usd, run.provider_key_id) == ("pending", Decimal(0), None)
    no_celery_dispatch.assert_not_called()


def running_parent(db, user, definition: AgentDefinition | None = None) -> AgentRun:
    parent = AgentRun(
        user_id=user.id,
        spec=SPEC,
        input="x",
        max_cost_usd=Decimal("1"),
        trigger_kind="manual",
        status="running",
        definition_id=definition and definition.id,
    )
    db.add(parent)
    db.commit()
    return parent


def starting_definition(db, user, may_start: list[int]) -> AgentDefinition:
    d = AgentDefinition(user_id=user.id, name="starter", spec=SPEC, may_start=may_start)
    db.add(d)
    db.commit()
    return d


def test_a_runs_child_from_a_worker_only_definition_waits_for_a_worker(
    db_session, regular_user, no_celery_dispatch
):
    escalation = definition(db_session, regular_user, placement="runner_only")
    parent = running_parent(
        db_session, regular_user, starting_definition(db_session, regular_user, [escalation.id])
    )

    child = enqueue_run(
        db_session,
        user_id=regular_user.id,
        spec=AgentSpec.model_validate(escalation.spec),
        input="hi",
        trigger=TriggerInfo(kind="agent"),
        definition=escalation,
        parent=parent,
    )

    assert (child.executor, child.parent_run_id, child.depth) == ("workers", parent.id, 1)
    assert (child.max_cost_usd, child.provider_key_id) == (Decimal(0), None)
    no_celery_dispatch.assert_not_called()


@pytest.mark.parametrize(
    "starter",
    [
        lambda db, user, child: None,
        lambda db, user, child: starting_definition(db, user, []),
        lambda db, user, child: starting_definition(db, user, [child.id + 1]),
    ],
    ids=["no definition", "empty list", "lists another"],
)
def test_a_runs_worker_only_child_must_be_on_its_definitions_may_start(
    db_session, regular_user, no_celery_dispatch, starter
):
    escalation = definition(db_session, regular_user, placement="runner_only")
    parent = running_parent(db_session, regular_user, starter(db_session, regular_user, escalation))

    with pytest.raises(SpecInvalid, match="may_start"):
        enqueue_run(
            db_session,
            user_id=regular_user.id,
            spec=AgentSpec.model_validate(escalation.spec),
            input="hi",
            trigger=TriggerInfo(kind="agent"),
            definition=escalation,
            parent=parent,
        )


@pytest.mark.parametrize(
    "placement,saved",
    [
        # An inline spec would let the run write the prompt a worker executes.
        ({"placement": "runner_only"}, False),
        ({"placement": "runner_first", "fallback_after": 10}, True),
        ({"placement": "server_first", "fallback_after": 10}, True),
    ],
)
def test_a_runs_child_runs_on_the_server_or_only_on_workers(
    db_session, regular_user, fake_providers, no_celery_dispatch, placement, saved
):
    parent = running_parent(db_session, regular_user)
    escalation = definition(db_session, regular_user, **placement) if saved else None

    with pytest.raises(SpecInvalid, match="runs started by runs"):
        enqueue_run(
            db_session,
            user_id=regular_user.id,
            spec=spec(**placement),
            input="hi",
            trigger=TriggerInfo(kind="agent"),
            definition=escalation,
            parent=parent,
        )
