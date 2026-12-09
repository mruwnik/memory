"""Check one result against a result_schema for ``memory.agents.spec.result_errors``.

Started as ``python -I schema_check_child.py`` with ``{"schema", "data"}`` as JSON on
stdin; writes the errors as a JSON list to stdout. It imports nothing from ``memory``,
so it starts quickly, and the parent kills it at a deadline: jsonschema matches
patterns with ``re``, which holds the GIL for the whole match, and a schema's $refs
can multiply the work exponentially, so a check in a thread could stall its process.
"""

import json
import resource
import sys
from typing import Any

import jsonschema
import referencing
import referencing.exceptions

MEMORY_BYTES = 512 * 2**20


def errors(schema: dict[str, Any], data: Any) -> list[str]:
    # The empty registry means a $ref can never be fetched over the network.
    validator = jsonschema.Draft202012Validator(schema, registry=referencing.Registry())
    try:
        return [
            f"{'/'.join(map(str, e.absolute_path)) or '(root)'}: {e.message}"
            for e in validator.iter_errors(data)
        ]
    except referencing.exceptions.Unresolvable as e:
        return [f"result_schema reference cannot be resolved: {e}"]
    except RecursionError:
        return ["result_schema recurses too deeply to check this result"]


def main() -> None:
    # macOS neither enforces an address space limit nor accepts one below what the
    # interpreter has already reserved; there the deadline is the only bound.
    if sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (MEMORY_BYTES, MEMORY_BYTES))
    request = json.loads(sys.stdin.buffer.read())
    sys.stdout.buffer.write(json.dumps(errors(request["schema"], request["data"])).encode())


if __name__ == "__main__":
    main()
