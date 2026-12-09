import ast
from typing import TypeGuard
from importlib import metadata
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from memory.common import settings
from memory.common.celery_app import AGENTS_ROOT, RUN_AGENT, app
from memory.common.db.models import AgentDefinition, AgentRun, AgentRunStep, LLMProviderKey, LLMSpend
from memory.workers.tasks import agents as agent_tasks
from memory.workers.tasks import maintenance
from memory.workers.tasks.maintenance import purge_agent_runs, sweep_agent_runs


def test_agent_tasks_route_to_the_agents_queue():
    assert app.conf.task_routes[f"{AGENTS_ROOT}.*"] == {
        "queue": f"{settings.CELERY_QUEUE_PREFIX}-agents"
    }


REPO = Path(__file__).resolve().parents[3]
SRC = REPO / "src"
# Only the API and agents-worker images may load these.
API_ONLY_MODULES = (
    "memory.api",
    "memory.agents.runner",
    "memory.agents.enqueue",
    "memory.agents.spec",
    "memory.agents.fire",
    "memory.agents.cron",
    "memory.agents.toolhub",
    "memory.agents.mcp_client",
)
WORKER_REQUIREMENTS = ["requirements-common.txt", "requirements-parsers.txt", "requirements-workers.txt"]


def requirements(filename: str) -> list[Requirement]:
    lines = (line.split("#")[0].strip() for line in (REPO / "requirements" / filename).read_text().splitlines())
    return [Requirement(line) for line in lines if line and not line.startswith("-")]


def with_dependencies(reqs: list[Requirement]) -> set[str]:
    seen: set[str] = set()
    stack = list(reqs)
    while stack:
        req = stack.pop()
        name = canonicalize_name(req.name)
        if name in seen:
            continue
        seen.add(name)
        try:
            requires = metadata.distribution(name).requires or []
        except metadata.PackageNotFoundError:
            continue
        extras = ["", *req.extras]
        for dep in map(Requirement, requires):
            if dep.marker is None or any(dep.marker.evaluate({"extra": e}) for e in extras):
                stack.append(dep)
    return seen


def api_only_imports() -> tuple[str, ...]:
    """Import names of what only requirements-api.txt installs, dependencies included."""
    worker = with_dependencies([r for f in WORKER_REQUIREMENTS for r in requirements(f)])
    api_only = with_dependencies(requirements("requirements-api.txt")) - worker
    return tuple(
        module
        for module, dists in metadata.packages_distributions().items()
        if any(canonicalize_name(d) in api_only for d in dists)
    )


def module_file(name: str) -> Path | None:
    base = SRC.joinpath(*name.split("."))
    return next((p for p in (base.with_suffix(".py"), base / "__init__.py") if p.is_file()), None)


def is_type_checking(node: ast.AST) -> TypeGuard[ast.If]:
    return isinstance(node, ast.If) and ast.unparse(node.test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}


def import_nodes(tree: ast.Module, lazy: bool) -> list[ast.AST]:
    """The nodes whose imports can run: never a TYPE_CHECKING block, and function
    bodies only when ``lazy``."""
    functions = () if lazy else (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
    nodes: list[ast.AST] = []
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        nodes.append(node)
        children = node.orelse if is_type_checking(node) else ast.iter_child_nodes(node)
        stack.extend(child for child in children if not isinstance(child, functions))
    return nodes


def imported_names(name: str, path: Path, lazy: bool = True) -> set[str]:
    package = name if path.name == "__init__.py" else name.rpartition(".")[0]
    names = set()
    for node in import_nodes(ast.parse(path.read_text()), lazy):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        if isinstance(node, ast.ImportFrom):
            parent = package.rsplit(".", node.level - 1)[0] if node.level else ""
            base = ".".join(filter(None, [parent, node.module]))
            names |= {base} | {f"{base}.{alias.name}" for alias in node.names}
    # Importing a.b.c runs a/__init__ and a/b/__init__ too.
    return {".".join(n.split(".")[:i]) for n in names for i in range(1, n.count(".") + 2)}


def import_paths(roots: list[str], eager_only: str) -> dict[str, list[str]]:
    """Every module reachable from roots, with the chain that reaches it. Function-level
    imports count, except in ``eager_only``."""
    paths = {root: [root] for root in roots}
    queue = list(roots)
    while queue:
        name = queue.pop()
        path = module_file(name)
        if path is None:
            continue
        for found in imported_names(name, path, lazy=name != eager_only) - paths.keys():
            paths[found] = [*paths[name], found]
            queue.append(found)
    return paths


@pytest.mark.parametrize("lazy, expected", [(True, {"a", "b", "d"}), (False, {"a", "d"})])
def test_imports_that_can_run_are_counted(tmp_path, lazy, expected):
    path = tmp_path / "m.py"
    path.write_text(
        "import a\nif TYPE_CHECKING:\n    import c\nelse:\n    import d\n\ndef f():\n    import b\n"
    )

    assert imported_names("m", path, lazy=lazy) == expected


def test_worker_tasks_never_reach_api_only_code():
    # Every worker autodiscovers the task modules, and CI installs everything, so a
    # lazy import of API-only code would pass tests and fail only in the workers image.
    tasks = SRC / "memory" / "workers" / "tasks"
    roots = ["memory.workers.tasks", *(f"memory.workers.tasks.{p.stem}" for p in tasks.glob("[!_]*.py"))]
    # Every worker loads the agents tasks module, but only agents-worker runs its tasks.
    paths = import_paths(roots, eager_only="memory.workers.tasks.agents")
    forbidden = API_ONLY_MODULES + api_only_imports()
    hits = {
        name: " -> ".join(chain)
        for name, chain in paths.items()
        if any(name == m or name.startswith(f"{m}.") for m in forbidden)
    }

    assert hits == {}


def test_run_agent_executes_the_run(monkeypatch):
    seen = []

    async def fake_execute(run_id):
        seen.append(run_id)

    monkeypatch.setattr("memory.agents.runner.execute_run", fake_execute)

    agent_tasks.run_agent("run-1")

    assert seen == ["run-1"]


def run(db, user, **overrides):
    r = AgentRun(
        user_id=user.id,
        spec=overrides.pop("spec", {}),
        input="x",
        max_cost_usd=Decimal("1"),
        trigger_kind="manual",
        **overrides,
    )
    db.add(r)
    db.commit()
    return r


def ago(**delta) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


@pytest.mark.parametrize(
    "overrides,expected_status,expected_error",
    [
        # Without a timeout in the spec, the longest allowed (30 min) plus 10 min.
        ({"status": "running", "started_at": timedelta(hours=3)}, "failed", "worker lost"),
        ({"status": "running", "started_at": timedelta(minutes=15)}, "running", ""),
        # A run's own timeout_sec (60s) plus 10 min.
        (
            {
                "status": "running",
                "started_at": timedelta(minutes=15),
                "spec": {"timeout_sec": 60},
            },
            "failed",
            "worker lost",
        ),
        ({"status": "running", "started_at": timedelta(seconds=30)}, "running", ""),
        (
            {"status": "pending", "placed_at": timedelta(hours=1)},
            "failed",
            "queue is backed up",
        ),
        # A busy queue can hold runs for the longest run's duration.
        ({"status": "pending", "placed_at": timedelta(minutes=30)}, "pending", ""),
        ({"status": "pending"}, "pending", ""),
        # Worker runs wait for a worker, however long; their leases govern running ones.
        ({"status": "pending", "executor": "workers", "created_at": timedelta(days=3)}, "pending", ""),
        ({"status": "running", "executor": "workers", "started_at": timedelta(hours=3)}, "running", ""),
        # Moved to workers by the placement sweep instead.
        (
            {
                "status": "pending",
                "placed_at": timedelta(hours=1),
                "spec": {"placement": "server_first", "fallback_after": 120},
            },
            "pending",
            "",
        ),
    ],
)
def test_sweep_fails_only_stuck_runs(
    db_session, regular_user, overrides, expected_status, expected_error
):
    now = datetime.now(timezone.utc)
    overrides = {key: now - value if isinstance(value, timedelta) else value for key, value in overrides.items()}
    r = run(db_session, regular_user, **overrides)
    child = run(db_session, regular_user, status="running", started_at=now, parent_run_id=r.id, depth=1)

    sweep_agent_runs()

    db_session.expire_all()
    swept = db_session.get(AgentRun, r.id)
    assert swept is not None
    assert swept.status == expected_status
    assert expected_error in (swept.error or "")
    # A swept run's children are told to stop, as when a run ends normally.
    assert (db_session.get(AgentRun, child.id).cancel_requested_at is not None) is (expected_status == "failed")


@pytest.mark.parametrize(
    "overrides, resent",
    [
        # Its publish may have failed after the run was committed.
        ({"placed_at": timedelta(minutes=10)}, True),
        ({"placed_at": timedelta(minutes=10), "spec": {"placement": "server_first", "fallback_after": 120}}, True),
        ({"placed_at": timedelta(minutes=2)}, False),
        # Past the orphan window it is failed instead.
        ({"placed_at": timedelta(hours=1)}, False),
        ({"placed_at": timedelta(minutes=10), "executor": "workers"}, False),
        ({"placed_at": timedelta(minutes=10), "status": "running"}, False),
    ],
)
def test_sweep_resends_server_runs_still_pending(
    db_session, regular_user, no_celery_dispatch, overrides, resent
):
    now = datetime.now(timezone.utc)
    fields = {"status": "pending"} | {
        key: now - value if isinstance(value, timedelta) else value for key, value in overrides.items()
    }
    r = run(db_session, regular_user, **fields)

    sweep_agent_runs()

    sends = [c for c in no_celery_dispatch.call_args_list if c.args == (RUN_AGENT,)]
    assert [c.kwargs for c in sends] == ([{"args": [r.id], "task_id": r.id}] if resent else [])


@pytest.mark.parametrize(
    "age_days,starred,spec,purged",
    [
        (15, False, {}, True),
        (15, True, {}, False),
        (10, False, {}, False),
        # An agent's own retention_days beats the default either way.
        (10, False, {"retention_days": 7}, True),
        (15, False, {"retention_days": 30}, False),
        # A snapshot from before the spec bounded it is held to 3650 days, not an SQL error.
        (15, False, {"retention_days": 10**9}, False),
    ],
)
def test_purge_deletes_unstarred_runs_past_their_retention(
    db_session, regular_user, age_days, starred, spec, purged
):
    r = run(
        db_session,
        regular_user,
        status="done",
        starred=starred,
        spec=spec,
        finished_at=ago(days=age_days),
    )
    db_session.add(AgentRunStep(run_id=r.id, seq=0, kind="user", content=[]))
    db_session.commit()
    run_id = r.id

    purge_agent_runs()

    db_session.expire_all()
    assert (db_session.get(AgentRun, run_id) is None) is purged
    assert (db_session.query(AgentRunStep).filter_by(run_id=run_id).count() == 0) is purged


def test_purge_keeps_the_runs_a_starred_run_started(db_session, regular_user):
    starred = run(db_session, regular_user, status="done", starred=True, finished_at=ago(days=30))
    child = run(db_session, regular_user, status="done", finished_at=ago(days=30), parent_run_id=starred.id, depth=1)
    grandchild = run(db_session, regular_user, status="done", finished_at=ago(days=30), parent_run_id=child.id, depth=2)
    run(db_session, regular_user, status="done", finished_at=ago(days=30))
    kept = {starred.id, child.id, grandchild.id}

    purge_agent_runs()

    db_session.expire_all()
    assert {r.id for r in db_session.query(AgentRun)} == kept


def test_purge_keeps_unfinished_runs(db_session, regular_user):
    r = run(db_session, regular_user, status="running", created_at=ago(days=30))

    purge_agent_runs()

    db_session.expire_all()
    assert db_session.get(AgentRun, r.id) is not None


def test_purge_works_through_every_batch(db_session, regular_user, monkeypatch):
    monkeypatch.setattr(maintenance, "PURGE_BATCH_SIZE", 1)
    for _ in range(3):
        run(db_session, regular_user, status="done", finished_at=ago(days=15))

    purge_agent_runs()

    assert db_session.query(AgentRun).count() == 0


def test_purge_folds_runs_into_spend_by_key_user_agent_model_and_hour(db_session, regular_user, monkeypatch):
    monkeypatch.setattr(maintenance, "PURGE_BATCH_SIZE", 1)
    key = LLMProviderKey(user_id=regular_user.id, provider="anthropic", label="k")
    key.key = "sk-k"
    definition = AgentDefinition(user_id=regular_user.id, name="digest", spec={})
    db_session.add_all([key, definition])
    db_session.commit()
    hour = datetime(2026, 3, 10, 12, tzinfo=timezone.utc)
    usage = {"input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 3, "cache_write_tokens": 1}

    def old_run(cost: str, created_at: datetime, **overrides):
        run(
            db_session,
            regular_user,
            status="done",
            finished_at=created_at + timedelta(minutes=5),
            created_at=created_at,
            cost_usd=Decimal(cost),
            usage=usage,
            **overrides,
        )

    old_run("1", hour + timedelta(minutes=5), agent="prebuilt:research", provider_key_id=key.id, spec={"model": "anthropic/m"})
    old_run("2", hour + timedelta(minutes=50), agent="prebuilt:research", provider_key_id=key.id, spec={"model": "anthropic/m"})
    old_run("4", hour + timedelta(hours=1), definition_id=definition.id, spec={"model": "anthropic/m"})
    old_run("8", hour, spec={})
    run(db_session, regular_user, status="done", finished_at=ago(hours=1), cost_usd=Decimal("16"))
    # Memory's own spend in the same bucket stays apart
    db_session.add(LLMSpend(provider_key_id=key.id, user_id=regular_user.id, agent="prebuilt:research", model="anthropic/m", hour=hour, cost_usd=Decimal("32"), calls=1))
    db_session.commit()

    purge_agent_runs()

    db_session.expire_all()
    assert sorted((
        (s.kind, s.provider_key_id, s.user_id, s.agent, s.model, s.hour, s.cost_usd, s.calls, s.input_tokens, s.cache_write_tokens)
        for s in db_session.query(LLMSpend)
    ), key=str) == sorted(
        [
            ("memory", key.id, regular_user.id, "prebuilt:research", "anthropic/m", hour, Decimal("32"), 1, 0, 0),
            ("run", key.id, regular_user.id, "prebuilt:research", "anthropic/m", hour, Decimal("3"), 2, 200, 2),
            ("run", None, regular_user.id, "digest", "anthropic/m", hour + timedelta(hours=1), Decimal("4"), 1, 100, 1),
            ("run", None, regular_user.id, "inline", None, hour, Decimal("8"), 1, 100, 1),
        ],
        key=str,
    )
    assert [r.cost_usd for r in db_session.query(AgentRun)] == [Decimal("16")]
