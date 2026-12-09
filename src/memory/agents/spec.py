"""What an agent is: the validated, provider-neutral spec shared by definitions,
ad-hoc runs and frozen run snapshots."""

import json
import pathlib
import re
import subprocess
import sys
from collections import Counter
from decimal import Decimal
from fnmatch import fnmatchcase
from typing import Annotated, Any, Literal

import jsonschema
import referencing
import referencing.exceptions
import referencing.jsonschema
from pydantic import BaseModel, ConfigDict, Field, model_validator

from memory.agents.builtins import search_backend
from memory.agents.call import SUBMIT_RESULT
from memory.agents.caps import per_run_cap
from memory.common import settings
from memory.common.db.models.agents import MAX_RETENTION_DAYS
from memory.common.llms.neutral import (
    BUILTIN_TOOLS,
    MTOK,
    GenerationParams,
    ModelInfo,
    ReasoningLevel,
    validate_generation,
)
from memory.common.llms.registry import provider_class, split_model

DEFAULT_AGENT_MODEL = "anthropic/claude-sonnet-5-5"
DEFAULT_MAX_OUTPUT_TOKENS = 16_000
MAX_TEXT_CHARS = 200_000
MAX_NAME_CHARS = 100
# A run must not manage agents, runs or subscriptions, which would escape its
# caps and let content it read plant lasting work.
DENIED_TOOL_PREFIXES = ("agent_", "subscription_")
# Nor change team or project membership, or merge or delete people (taking
# one Person's teams and items into another, or dropping them), which would
# let that content grant or revoke someone's lasting access.
# Each also refuses itself in a run (mcp_client.refuse_in_run), and
# people_upsert refuses identity changes in runs.
DENIED_TOOLS = frozenset({
    "teams_upsert",
    "teams_team_add_member",
    "teams_team_remove_member",
    "projects_upsert",
    "projects_delete",
    "people_merge",
    "people_delete",
})
# 64: the strictest provider limit on tool names (OpenAI function names).
TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
MAX_RESULT_SCHEMA_BYTES = 64 * 1024
RESULT_CHECK_TIMEOUT_SEC = 2.0
SCHEMA_CHECK_CHILD = pathlib.Path(__file__).with_name("schema_check_child.py")
Money = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=6)]


class FinishSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["answer", "tool"] = "answer"
    tools: list[str] = []

    @model_validator(mode="after")
    def tools_match_mode(self) -> "FinishSpec":
        if self.mode == "tool" and not self.tools:
            raise ValueError("finish mode 'tool' needs at least one finish tool")
        if self.mode == "answer" and self.tools:
            raise ValueError("finish mode 'answer' takes no finish tools")
        return self


class ExternalMCP(BaseModel):
    model_config = ConfigDict(extra="forbid")

    server_id: int
    tools: list[str] = Field(min_length=1)


MAX_GLOB_CHARS = 200
MAX_REQUIRED = 50
# A full MCP client lists hundreds of tools by name, so a worker may declare far more
# than a spec may require.
MAX_DECLARED = 1000
Glob = Annotated[str, Field(min_length=1, max_length=MAX_GLOB_CHARS)]
GlobList = Annotated[list[Glob], Field(max_length=MAX_REQUIRED)]
DeclaredList = Annotated[list[Glob], Field(max_length=MAX_DECLARED)]
Placement = Literal["server_only", "runner_only", "server_first", "runner_first"]
# Well inside the 24h the daily pools look back over, so a run that falls back to the
# server still counts against the pools its budget was taken from.
MAX_FALLBACK_MINUTES = 12 * 60


class Requirements(BaseModel):
    """What a worker needs to take a run, as globs; a worker declares what it has in the
    same shape. Tools are "server:tool" globs, so a worker can declare whole servers."""

    model_config = ConfigDict(extra="forbid")

    models: GlobList = []
    tools: GlobList = []
    flags: GlobList = []


class Declared(BaseModel):
    """What a worker has, as globs in the shape of Requirements but with room to list
    every tool by name."""

    model_config = ConfigDict(extra="forbid")

    models: DeclaredList = []
    tools: DeclaredList = []
    flags: DeclaredList = []


def covers(declared: str, required: str) -> bool:
    """Either side may be the glob: "claude-haiku-*" is met by "claude-haiku-4-5", and
    "memory:send_message" by a worker declaring "memory:*"."""
    return fnmatchcase(required, declared) or fnmatchcase(declared, required)


def satisfies(requires: Requirements, declared: Declared) -> bool:
    return all(
        any(covers(d, r) for d in getattr(declared, kind))
        for kind in ("models", "tools", "flags")
        for r in getattr(requires, kind)
    )


class AgentSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Who executes runs: the server, workers (agent_work_claim), or one first, moving
    # to the other once a run has waited fallback_after minutes (None: never).
    placement: Placement = "server_only"
    fallback_after: int | None = Field(default=None, ge=1, le=MAX_FALLBACK_MINUTES)
    requires: Requirements = Requirements()

    system_prompt: str = Field(min_length=1, max_length=MAX_TEXT_CHARS)
    model: str = DEFAULT_AGENT_MODEL
    # None: the most the run can afford, up to DEFAULT_MAX_OUTPUT_TOKENS (set at enqueue).
    max_output_tokens: int | None = Field(default=None, ge=1)
    reasoning: ReasoningLevel = "medium"
    temperature: float | None = Field(default=None, ge=0, le=2)
    provider_extras: dict[str, Any] = {}
    tools: list[str] = []
    mcp_servers: list[ExternalMCP] = []
    finish: FinishSpec = FinishSpec()
    result_schema: dict[str, Any] | None = None
    max_turns: int = Field(default=20, ge=1, le=200)
    max_cost_usd: Money | None = None
    max_cost_usd_per_day: Money | None = None
    # Runs this definition may start per rolling hour, whatever starts them.
    max_runs_per_hour: int | None = Field(default=None, ge=1)
    timeout_sec: int = Field(default=600, ge=1)
    # A key id of yours, or None for your default key for the model's provider.
    provider_key: Annotated[int, Field(ge=1)] | None = None
    # Days a finished, unstarred run is kept; None: AGENT_RUN_RETENTION_DAYS.
    retention_days: int | None = Field(default=None, ge=1, le=MAX_RETENTION_DAYS)

    @model_validator(mode="after")
    def fallback_needs_a_first_placement(self) -> "AgentSpec":
        if self.fallback_after is not None and self.placement.endswith("_only"):
            raise ValueError(f"placement {self.placement} has no side to fall back to")
        return self


def starts_on_server(spec: AgentSpec) -> bool:
    return spec.placement.startswith("server")


def uses_server(spec: AgentSpec) -> bool:
    """Whether the server may run it: where it starts, or where it falls back to."""
    return starts_on_server(spec) or spec.fallback_after is not None


def is_denied(tool: str) -> bool:
    """Tools a run may never call, whichever server exposes them."""
    return tool.startswith(DENIED_TOOL_PREFIXES) or tool in DENIED_TOOLS


# Memory's own child-run tools, which a spec may opt in to: they act only on the
# calling run's children, within its depth, budget, scopes and tools.
CHILD_RUN_TOOLS = frozenset({"agent_run", "agent_wait", "agent_cancel"})


def memory_tool_denied(tool: str) -> bool:
    return is_denied(tool) and tool not in CHILD_RUN_TOOLS


def external_tool_name(server_id: int, tool: str) -> str:
    """How an external MCP tool is exposed to the model (unique across servers)."""
    return f"mcp_{server_id}_{tool}"


def exposed_tools(spec: AgentSpec) -> list[str]:
    return spec.tools + [
        external_tool_name(s.server_id, t) for s in spec.mcp_servers for t in s.tools
    ]


def finish_tool_names(spec: AgentSpec) -> set[str]:
    return set(spec.finish.tools) | ({SUBMIT_RESULT} if spec.result_schema else set())


def model_info(model: str) -> ModelInfo:
    provider, name = split_model(model)
    return provider_class(model).model_info(name)


def output_rate(info: ModelInfo) -> Decimal:
    """USD per MTok of output at the dearest rate card."""
    return max(info.pricing.output, info.pricing.long_output or info.pricing.output)


def resolve_max_output_tokens(
    spec: AgentSpec, info: ModelInfo, run_cap: Decimal
) -> int:
    if spec.max_output_tokens is not None:
        return spec.max_output_tokens
    affordable = int(run_cap * MTOK / output_rate(info))
    return min(
        info.capabilities.max_output_tokens, DEFAULT_MAX_OUTPUT_TOKENS, affordable
    )


def generation_params(spec: AgentSpec) -> GenerationParams:
    """For a spec whose max_output_tokens has been resolved."""
    if spec.max_output_tokens is None:
        raise ValueError("max_output_tokens must be resolved before a run starts")
    return GenerationParams(
        max_output_tokens=spec.max_output_tokens,
        reasoning=spec.reasoning,
        temperature=spec.temperature,
        extras=spec.provider_extras,
    )


def result_errors(schema: dict[str, Any], data: Any) -> list[str]:
    """Why `data` doesn't match a result_schema; the only way to validate one.

    Checked in a child process killed at a deadline, as a schema's patterns and $refs
    can make the check take forever and a thread can't be stopped.
    """
    request = json.dumps({"schema": schema, "data": data}).encode()
    try:
        done = subprocess.run(
            [sys.executable, "-I", str(SCHEMA_CHECK_CHILD)],
            input=request,
            capture_output=True,
            env={},
            timeout=RESULT_CHECK_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        return [f"result could not be checked against result_schema within {RESULT_CHECK_TIMEOUT_SEC} s"]
    if done.returncode != 0:
        return [f"result could not be checked against result_schema (exit status {done.returncode})"]
    return json.loads(done.stdout)


def tool_errors(spec: AgentSpec) -> list[str]:
    exposed = exposed_tools(spec)
    errors = [
        f"tool '{t}' can never be used inside a run"
        for t in spec.tools
        if memory_tool_denied(t)
    ]
    errors += [
        f"tool '{t}' on MCP server {s.server_id} can never be used inside a run"
        for s in spec.mcp_servers
        for t in s.tools
        if is_denied(t)
    ]
    errors += [
        f"tool '{t}' is listed twice" for t, n in Counter(exposed).items() if n > 1
    ]
    errors += [
        f"tool name '{t}' is invalid (letters, digits, _ and - only, at most 64)"
        for t in exposed
        if not TOOL_NAME.match(t)
    ]
    if SUBMIT_RESULT in exposed:
        errors.append(f"'{SUBMIT_RESULT}' is reserved for result_schema runs")
    for t in spec.finish.tools:
        if t in BUILTIN_TOOLS:
            errors.append(f"builtin '{t}' cannot be a finish tool")
        elif t not in exposed:
            errors.append(
                f"finish tool '{t}' is not in tools "
                "(external tools are named mcp_<server_id>_<tool>)"
            )
    return errors


def reference_errors(node: Any) -> list[str]:
    """Non-local references would make validation fetch URLs; $id rebases local ones."""
    if isinstance(node, list):
        return [e for item in node for e in reference_errors(item)]
    if not isinstance(node, dict):
        return []
    errors = ["result_schema may not set $id"] if "$id" in node else []
    errors += [
        f"result_schema {key} {node[key]!r} must be local (start with '#')"
        for key in ("$ref", "$dynamicRef")
        if key in node and not str(node[key]).startswith("#")
    ]
    return errors + [e for value in node.values() for e in reference_errors(value)]


def local_refs(node: Any) -> list[str]:
    if isinstance(node, list):
        return [r for item in node for r in local_refs(item)]
    if not isinstance(node, dict):
        return []
    own = [str(node[k]) for k in ("$ref", "$dynamicRef") if k in node]
    return own + [r for value in node.values() for r in local_refs(value)]


def unresolvable_ref_errors(schema: dict[str, Any]) -> list[str]:
    """Resolve every ref now, offline, so a broken one fails at save, not mid-run."""
    resource = referencing.Resource.from_contents(
        schema, default_specification=referencing.jsonschema.DRAFT202012
    )
    resolver = referencing.Registry().with_resource("", resource).resolver(base_uri="")
    errors = []
    for ref in local_refs(schema):
        try:
            resolver.lookup(ref)
        except referencing.exceptions.Unresolvable:
            errors.append(f"result_schema $ref {ref!r} cannot be resolved")
    return errors


def checked_schema_errors(schema: dict[str, Any]) -> list[str]:
    if len(json.dumps(schema)) > MAX_RESULT_SCHEMA_BYTES:
        return ["result_schema is larger than 64 KB"]
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
    except jsonschema.SchemaError as e:
        return [f"result_schema is not a valid JSON schema: {e.message}"]
    if schema.get("type") != "object":
        return ["result_schema must describe an object (type: object)"]
    return reference_errors(schema) or unresolvable_ref_errors(schema)


def schema_errors(schema: dict[str, Any] | None) -> list[str]:
    if schema is None:
        return []
    try:
        return checked_schema_errors(schema)
    except RecursionError:
        return ["result_schema is nested too deeply"]


def budget_errors(spec: AgentSpec) -> list[str]:
    errors = []
    if (spec.max_runs_per_hour or 0) > settings.AGENT_MAX_RUNS_PER_HOUR:
        errors.append(
            f"max_runs_per_hour {spec.max_runs_per_hour} exceeds AGENT_MAX_RUNS_PER_HOUR "
            f"({settings.AGENT_MAX_RUNS_PER_HOUR})"
        )
    if spec.timeout_sec > settings.AGENT_MAX_TIMEOUT_SEC:
        errors.append(
            f"timeout_sec {spec.timeout_sec} exceeds AGENT_MAX_TIMEOUT_SEC "
            f"({settings.AGENT_MAX_TIMEOUT_SEC})"
        )
    return errors


def turn_cost_errors(spec: AgentSpec, info: ModelInfo) -> list[str]:
    """One turn's output alone must fit the run's cap, or the cap can't hold."""
    if spec.max_output_tokens is None:
        return []
    worst = Decimal(spec.max_output_tokens) * output_rate(info) / MTOK
    cap = per_run_cap(spec.max_cost_usd)
    if worst <= cap:
        return []
    return [
        f"max_output_tokens {spec.max_output_tokens} can cost ${worst} in one turn "
        f"on {spec.model}, above the per-run cap of ${cap}; lower max_output_tokens"
    ]


def model_errors(spec: AgentSpec) -> list[str]:
    try:
        provider, model = split_model(spec.model)
        cls = provider_class(spec.model)
        info = cls.model_info(model)
    except ValueError as e:
        return [str(e)]
    return turn_cost_errors(spec, info) + validate_generation(
        provider=provider,
        model=model,
        info=info,
        params=generation_params(
            spec.model_copy(
                update={
                    "max_output_tokens": spec.max_output_tokens
                    or min(
                        info.capabilities.max_output_tokens, DEFAULT_MAX_OUTPUT_TOKENS
                    )
                }
            )
        ),
        extras_model=cls.Extras,
        builtins=set(spec.tools) & BUILTIN_TOOLS,
        has_search_backend=search_backend() is not None,
    )


def spec_errors(spec: AgentSpec) -> list[str]:
    """Everything wrong with `spec` that can be known without the DB or MCP.

    Tool visibility to the owner and its provider key are checked separately
    (they need the owner). A spec the server never runs isn't held to its models.
    """
    errors = tool_errors(spec) + schema_errors(spec.result_schema) + budget_errors(spec)
    return errors + model_errors(spec) if uses_server(spec) else errors
