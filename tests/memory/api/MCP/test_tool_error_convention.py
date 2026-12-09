"""MCP tools refuse by raising, not by returning {"error": ...}.

A returned error dict reaches the client as a successful result, so a client
that checks only isError takes the refusal for success.
"""

import ast
import pathlib

import memory.api.MCP.servers as servers

# Results that carry an error next to data that did succeed.
PARTIAL_RESULTS = {
    # The server row is saved; only its OAuth/credential setup failed.
    ("agent.py", "server_upsert"),
    # Unknown recipient: the result carries matching people as suggestions.
    ("discord.py", "send_dm"),
    # The SMTP server's refusal, reported with the addresses it was for.
    ("email.py", "send"),
    # meta_get_user describes the caller, and "not authenticated" is a state.
    ("meta.py", "_get_current_user"),
    # A subscription match's or run's own recorded error.
    ("subscription.py", "delivery"),
    ("subscription.py", "raw_delivery"),
    ("subscription.py", "run_summary"),
}


def returned_dicts(node: ast.Return) -> list[ast.Dict]:
    value = node.value
    items = value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]
    return [item for item in items if isinstance(item, ast.Dict)]


def has_error_key(d: ast.Dict) -> bool:
    return any(
        isinstance(key, ast.Constant)
        and key.value == "error"
        and not (isinstance(value, ast.Constant) and value.value is None)
        for key, value in zip(d.keys, d.values)
    )


def error_dict_returns() -> set[tuple[str, str]]:
    found = set()
    for path in pathlib.Path(servers.__file__).parent.glob("*.py"):
        for fn in ast.walk(ast.parse(path.read_text())):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.Return) and any(map(has_error_key, returned_dicts(node))):
                    found.add((path.name, fn.name))
    return found


def test_no_mcp_tool_returns_an_error_dict():
    assert error_dict_returns() == PARTIAL_RESULTS
