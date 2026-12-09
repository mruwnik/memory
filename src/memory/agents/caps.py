"""Cost caps.

Runs pay with their owner's provider key, so only the caps the user set (the
agent's, the API key's, the provider key's) and the default per-run and daily
caps apply.

A live root run's tree counts against a daily pool with at least the root's cap, which
it and the runs it starts may still spend, so runs queued back to back can't each take
the same remainder. Its children's caps are carved out of that reservation, so their
spend counts once, inside it, and a pool the live root already holds doesn't limit
them again.
Runs whose enqueues race the check can still overshoot a pool by at most
(concurrency - 1) x the per-run cap; that's accepted rather than locking.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import ColumnElement, Select, func, select
from sqlalchemy.dialects.postgresql import insert

from memory.common import settings
from memory.common.db.connection import DBSession
from memory.common.db.models import (
    AgentDefinition,
    AgentRun,
    Subscription,
    APIKey,
    LLMProviderKey,
    LLMSpend,
)
from memory.common.db.models.agents import TERMINAL_STATUSES
from memory.common.llms.neutral import AgentUsage


class CapExceeded(ValueError):
    pass


class RateExceeded(CapExceeded):
    pass


def effective_cap(ceiling: Decimal, *values: Decimal | None) -> Decimal:
    """Strictest wins; unset values don't participate."""
    return min([ceiling, *(v for v in values if v is not None)])


def per_run_cap(*values: Decimal | None) -> Decimal:
    """The strictest of `values` (the agent's cap first); an agent without one is held
    to AGENT_DEFAULT_USER_KEY_RUN_COST_USD."""
    spec_cap, *others = values
    return effective_cap(spec_cap or settings.AGENT_DEFAULT_USER_KEY_RUN_COST_USD, *others)


@dataclass(frozen=True)
class Pool:
    label: str
    cap: Decimal
    spent: Decimal

    @property
    def remaining(self) -> Decimal:
        return max(self.cap - self.spent, Decimal(0))


def committed_cost(db: DBSession, runs: Select) -> Decimal:
    """What the runs whose ids `runs` selects take from a pool: what each spent, plus,
    for each live root among them, whatever of its cap its tree hasn't spent yet, which
    it and the runs it starts may still spend."""
    spent = db.query(func.coalesce(func.sum(AgentRun.cost_usd), 0)).filter(AgentRun.id.in_(runs))
    tree = (
        select(AgentRun.id.label("root_id"), AgentRun.id)
        .where(
            AgentRun.id.in_(runs),
            AgentRun.parent_run_id.is_(None),
            AgentRun.status.not_in(TERMINAL_STATUSES),
        )
        .cte("live_tree", recursive=True)
    )
    tree = tree.union_all(
        select(tree.c.root_id, AgentRun.id).where(AgentRun.parent_run_id == tree.c.id)
    )
    tree_spent = (
        select(tree.c.root_id, func.sum(AgentRun.cost_usd).label("spent"))
        .join(AgentRun, AgentRun.id == tree.c.id)
        .group_by(tree.c.root_id)
        .subquery()
    )
    unspent = (
        db.query(
            func.coalesce(func.sum(func.greatest(AgentRun.max_cost_usd - tree_spent.c.spent, 0)), 0)
        )
        .join(tree_spent, tree_spent.c.root_id == AgentRun.id)
    )
    return Decimal(spent.scalar()) + Decimal(unspent.scalar())


def spent_last_24h(db: DBSession, *conditions) -> Decimal:
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    return committed_cost(db, select(AgentRun.id).where(AgentRun.created_at > since, *conditions))


def tree_spent_last_24h(db: DBSession, *conditions) -> Decimal:
    """`spent_last_24h` of the matching runs plus every run they started, at any depth."""
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    roots = select(AgentRun.id).where(AgentRun.created_at > since, *conditions)
    tree = roots.cte("tree", recursive=True)
    # UNION, not UNION ALL: a descendant that also matches is counted once.
    tree = tree.union(select(AgentRun.id).where(AgentRun.parent_run_id == tree.c.id))
    return committed_cost(db, select(tree.c.id))


def children_cost(db: DBSession, run_id: str) -> Decimal:
    """What `run_id`'s children count against its cap: a finished child what it and its
    children spent, a live one at least its own cap, which it may still spend."""
    total = Decimal(0)
    for child in db.query(AgentRun).filter(AgentRun.parent_run_id == run_id):
        spent = child.cost_usd + children_cost(db, child.id)
        total += spent if child.status in TERMINAL_STATUSES else max(spent, child.max_cost_usd)
    return total


def hour_of(moment: datetime) -> datetime:
    return moment.replace(minute=0, second=0, microsecond=0)


def record_spend(
    db: DBSession,
    *,
    key_id: int,
    user_id: int | None,
    agent: str,
    model: str,
    cost: Decimal,
    usage: AgentUsage,
) -> None:
    """Add one call to its bucket for this hour; the caller commits. `user_id` is who the
    call was made for, which on a shared system key is not the key's owner."""
    tokens = {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_read_tokens": usage.cache_read_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
    }
    stmt = insert(LLMSpend).values(
        provider_key_id=key_id,
        user_id=user_id,
        agent=agent,
        model=model,
        hour=hour_of(datetime.now(timezone.utc)),
        cost_usd=cost,
        calls=1,
        **tokens,
    )
    added = {
        name: getattr(LLMSpend, name) + stmt.excluded[name]
        for name in ["cost_usd", "calls", *tokens]
    }
    db.execute(
        stmt.on_conflict_do_update(
            index_elements=["provider_key_id", "user_id", "agent", "model", "hour", "kind"],
            index_where=LLMSpend.provider_key_id.is_not(None),
            set_=added,
        )
    )


def spend_last_24h(db: DBSession, key_id: int) -> Decimal:
    """Spend outside runs; the bucket the window starts in counts whole. Purged runs
    folded into spend are left out: the run caps count runs from agent_runs."""
    since = hour_of(datetime.now(timezone.utc) - timedelta(hours=24))
    total = (
        db.query(func.coalesce(func.sum(LLMSpend.cost_usd), 0))
        .filter(
            LLMSpend.provider_key_id == key_id,
            LLMSpend.kind == "memory",
            LLMSpend.hour >= since,
        )
        .scalar()
    )
    return Decimal(total)


def daily_pools(
    db: DBSession,
    *,
    spec_daily_cap: Decimal | None,
    definition: AgentDefinition | None,
    api_key: APIKey | None,
    provider_key: LLMProviderKey,
    root: AgentRun | None = None,
) -> list[Pool]:
    """The pools a run charges: each daily cap the user set (definition, API key, provider
    key), counting all spend through it. A provider key with no daily cap, on an agent with
    none, gets AGENT_DEFAULT_USER_KEY_DAILY_COST_USD. Pools a live `root` run holds its
    cap in are left out: a run it started is paid from that cap."""
    held = root if root is not None and root.status not in TERMINAL_STATUSES else None
    pools = []
    if (
        api_key is not None
        and api_key.agent_max_daily_cost_usd is not None
        and not (held and held.api_key_id == api_key.id)
    ):
        pools.append(
            Pool(
                "API key pool",
                api_key.agent_max_daily_cost_usd,
                spent_last_24h(db, AgentRun.api_key_id == api_key.id),
            )
        )
    if (
        definition is not None
        and spec_daily_cap is not None
        and not (held and held.definition_id == definition.id)
    ):
        pools.append(
            Pool(
                "definition pool",
                spec_daily_cap,
                # Runs a definition's runs started are paid out of its pool too.
                tree_spent_last_24h(db, AgentRun.definition_id == definition.id),
            )
        )
    key_cap = provider_key.max_cost_usd_per_day
    if key_cap is None and (definition is None or spec_daily_cap is None):
        key_cap = settings.AGENT_DEFAULT_USER_KEY_DAILY_COST_USD
    if key_cap is not None and not (held and held.provider_key_id == provider_key.id):
        pools.append(
            Pool(
                "provider key pool",
                key_cap,
                spent_last_24h(db, AgentRun.provider_key_id == provider_key.id)
                + spend_last_24h(db, provider_key.id),
            )
        )
    return pools


def key_allowance(db: DBSession, key: LLMProviderKey) -> Decimal:
    """What `key` may still spend today on calls outside agent runs."""
    pools = daily_pools(db, spec_daily_cap=None, definition=None, api_key=None, provider_key=key)
    for pool in pools:
        if pool.remaining <= 0:
            raise CapExceeded(
                f"{pool.label}: spent ${pool.spent:.2f} of ${pool.cap:.2f} in the last 24h; "
                "try again later or raise the key's daily cap"
            )
    return min(p.remaining for p in pools)


def resolve_run_cap(
    db: DBSession,
    *,
    run_cap: Decimal | None,
    spec_daily_cap: Decimal | None,
    definition: AgentDefinition | None,
    api_key: APIKey | None,
    provider_key: LLMProviderKey,
    root: AgentRun | None = None,
) -> Decimal:
    """The effective per-run cap, or CapExceeded naming the first exhausted pool. A run
    started under `root` isn't held to the pools root's cap is reserved in."""
    pools = daily_pools(
        db,
        spec_daily_cap=spec_daily_cap,
        definition=definition,
        api_key=api_key,
        provider_key=provider_key,
        root=root,
    )
    for pool in pools:
        if pool.remaining <= 0:
            raise CapExceeded(
                f"{pool.label}: spent ${pool.spent:.2f} of ${pool.cap:.2f} in the last 24h; "
                "try again later or raise the cap"
            )
    per_run = per_run_cap(run_cap, api_key.agent_max_run_cost_usd if api_key else None)
    return min([per_run, *(p.remaining for p in pools)])


@dataclass(frozen=True)
class HourlyLimit:
    """Runs allowed per rolling hour, and which setting set that number."""

    runs: int
    source: str


def ceilinged_limit(rate: int | None, knob: str) -> HourlyLimit:
    """`rate` held to the AGENT_MAX_RUNS_PER_HOUR ceiling, which also applies when it is unset:
    the limit of runs an agent definition or a prebuilt agent starts."""
    ceiling = settings.AGENT_MAX_RUNS_PER_HOUR
    if rate and rate <= ceiling:
        return HourlyLimit(rate, knob)
    return HourlyLimit(ceiling, "AGENT_MAX_RUNS_PER_HOUR, the server's ceiling")


def subscription_limit(subscription: Subscription) -> HourlyLimit:
    """A subscription's own max_per_hour, else the AGENT_MAX_RUNS_PER_HOUR default, held to
    the AGENT_MAX_DELIVERIES_PER_HOUR ceiling. The agent a delivery starts is still held to
    its own ceilinged limit."""
    wanted = (
        HourlyLimit(subscription.max_per_hour, "max_per_hour")
        if subscription.max_per_hour
        else HourlyLimit(
            settings.AGENT_MAX_RUNS_PER_HOUR, "AGENT_MAX_RUNS_PER_HOUR, the default when max_per_hour is unset"
        )
    )
    ceiling = settings.AGENT_MAX_DELIVERIES_PER_HOUR
    if wanted.runs <= ceiling:
        return wanted
    return HourlyLimit(ceiling, "AGENT_MAX_DELIVERIES_PER_HOUR, the server's ceiling")


def check_hourly_rate(db: DBSession, of: ColumnElement[bool], limit: HourlyLimit, what: str) -> None:
    """RateExceeded once the runs matching `of` have reached `limit` this hour."""
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    started = (
        db.query(func.count(AgentRun.id)).filter(of, AgentRun.created_at > since).scalar()
    )
    if started >= limit.runs:
        raise RateExceeded(
            f"{what} rate: {started} runs in the last hour, limit {limit.runs} "
            f"({limit.source}); try again later or raise it"
        )


def check_run_rate(db: DBSession, definition: AgentDefinition, spec_rate: int | None) -> None:
    """CapExceeded once a definition has started its hourly allowance of runs."""
    check_hourly_rate(
        db,
        AgentRun.definition_id == definition.id,
        ceilinged_limit(spec_rate, "max_runs_per_hour"),
        "definition",
    )


def check_subscription_rate(db: DBSession, subscription: Subscription) -> None:
    """CapExceeded once a subscription has started its hourly allowance of runs."""
    check_hourly_rate(
        db, AgentRun.subscription_id == subscription.id, subscription_limit(subscription), "subscription"
    )
