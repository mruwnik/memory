"""Keeps unexpected tool exceptions' text from MCP callers.

A database error's text is its SQL with Postgres' DETAIL (the clashing value);
other internals carry storage paths and upstream hosts. Tools say what the
caller did wrong with the exceptions below; anything else reaches the caller as
a reference to the logged error.
"""

import logging
import uuid

import mcp.types as mt
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.tool import ToolResult

from memory.common.github.core import GithubQueryError
from memory.common.project.errors import ProjectError

logger = logging.getLogger(__name__)

EXPECTED_ERRORS: tuple[type[Exception], ...] = (
    ValueError,
    PermissionError,
    LookupError,
    ProjectError,
    # GitHub's refusal says which permission to grant.
    GithubQueryError,
)
# How fastmcp's tool manager wraps an exception a tool raised.
WRAPPED_PREFIX = "Error calling tool "


class ErrorMaskingMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        try:
            return await call_next(context)
        except ToolError as e:
            cause = e.__cause__
            if cause is None or isinstance(cause, EXPECTED_ERRORS) or not str(e).startswith(WRAPPED_PREFIX):
                raise
            ref = uuid.uuid4().hex[:12]
            logger.error("tool %s failed with %s (ref %s)", context.message.name, type(cause).__name__, ref)
            raise ToolError(f"{context.message.name} failed with an internal error (ref {ref})") from cause
