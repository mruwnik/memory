# pyright: reportPrivateImportUsage=false
"""Call memory's own MCP tools in-process, as a specific user.

Calls go through the mounted server so the visibility and metrics middleware
apply exactly as they do for remote MCP clients.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastmcp import Client
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.dependencies import get_access_token
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser

from memory.api.auth import lookup_principal, system_scopes
from memory.common.db.connection import make_session
from memory.common.db.models.events import CAUSING_RUN
from memory.common.access_control import narrow_scopes


# Only tokens built here carry claims: the ones verified for remote clients have
# none, so a remote caller can't pose as a run.
RUN_CLAIM = "run_id"


def calling_run(access: AccessToken | None) -> str | None:
    """The run calling a tool through `memory_tools`, if any."""
    return (access.claims or {}).get(RUN_CLAIM) if access is not None else None


def in_run() -> bool:
    """Whether the current tool call comes from a run memory hosts. A worker
    calls tools with its own credentials, which carry no run claim, so this and
    the run deny lists restrict memory-hosted runs only."""
    return calling_run(get_access_token()) is not None


def refuse_in_run() -> None:
    """Refuse a tool that changes who can see what (spec.DENIED_TOOLS); the spec
    deny list keeps runs from being given it, this refuses it if one is anyway."""
    if in_run():
        raise PermissionError("this tool can't be called inside an agent run")


@dataclass(frozen=True)
class ToolInfo:
    name: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool


def granted_scopes(token: str) -> list[str]:
    with make_session() as db:
        principal = lookup_principal(token, db, record_use=False)
        if principal is None:
            raise ValueError("unknown or expired token")
        return system_scopes(principal)


def render_content(content: list[Any]) -> str:
    return "\n".join(
        block.text
        if getattr(block, "type", None) == "text"
        else f"[{block.type} omitted]"
        for block in content
    )


class MemoryTools:
    def __init__(self, client: Client):
        self.client = client

    async def list(self) -> list[ToolInfo]:
        return [
            ToolInfo(
                name=t.name,
                description=t.description or "",
                input_schema=t.inputSchema,
                read_only=bool(t.annotations and t.annotations.readOnlyHint),
            )
            for t in await self.client.list_tools()
        ]

    async def call(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        result = await self.client.call_tool(name, arguments, raise_on_error=False)
        return render_content(result.content), result.is_error


@asynccontextmanager
async def memory_tools(
    token: str, scopes: list[str], run_id: str | None = None
) -> AsyncIterator[MemoryTools]:
    """Memory's tools as the token's principal, limited to `scopes`.

    `scopes` can only narrow what the principal is granted, never widen it.
    `run_id` names the run calling them (see `calling_run`).
    """
    # Imported here, not at module top: base mounts every subserver, including
    # the agents subserver that imports this module, so a top-level import is a cycle.
    from memory.api.MCP.base import mcp

    access = AccessToken(
        token=token,
        client_id="agent-run",
        scopes=narrow_scopes(granted_scopes(token), scopes),
        claims={RUN_CLAIM: run_id} if run_id else {},
    )
    # Set before the client spawns the in-memory server task, which copies the
    # current context, so each client's identity is fixed at creation.
    reset = auth_context_var.set(AuthenticatedUser(access))
    run = CAUSING_RUN.set(run_id)
    try:
        async with Client(mcp) as client:
            yield MemoryTools(client)
    finally:
        CAUSING_RUN.reset(run)
        auth_context_var.reset(reset)
