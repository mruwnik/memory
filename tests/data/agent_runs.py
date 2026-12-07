"""Calling memory's MCP tools the way a running agent does."""

from memory.agents.mcp_client import memory_tools


async def call_as_run(token: str, run_id: str, tool: str, arguments: dict) -> tuple[str, bool]:
    async with memory_tools(token, ["*"], run_id=run_id) as tools:
        return await tools.call(tool, arguments)
