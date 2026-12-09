# pyright: reportAttributeAccessIssue=false
# typeshed's re._constants lacks most opcodes.
"""How much a pattern costs the `regex` engine to compile, before compiling it.

`regex` unrolls each counted repeat's minimum while compiling, outside any timeout,
so nested counts multiply: (?:(?:a{1000}){1000}){1000} needs gigabytes.
"""

import math
import re
import re._constants as ops
import re._parser as re_parser
from typing import Any

# About 3 MB compiled: each unrolled node costs `regex` some 300 bytes, kept in its cache.
MAX_UNROLLED_REGEX = 10_000
COUNTED_REPEAT = re.compile(r"\{(\d+)")
REPEATS = {ops.MAX_REPEAT, ops.MIN_REPEAT, ops.POSSESSIVE_REPEAT}


def parsed_size(pattern: re_parser.SubPattern) -> int:
    return sum(node_size(op, arg) for op, arg in pattern.data)


def node_size(op: Any, arg: Any) -> int:
    if op in REPEATS:
        low, _, pattern = arg
        return max(low, 1) * parsed_size(pattern)
    if op is ops.SUBPATTERN:
        return parsed_size(arg[-1])
    if op is ops.BRANCH:
        return sum(parsed_size(p) for p in arg[1])
    if op in (ops.ASSERT, ops.ASSERT_NOT):
        return parsed_size(arg[1])
    if op is ops.ATOMIC_GROUP:
        return parsed_size(arg)
    if op is ops.GROUPREF_EXISTS:
        return sum(parsed_size(p) for p in arg[1:] if p is not None)
    return 1


def unrolled_size(pattern: str) -> int:
    """About how many nodes `regex` compiles the pattern into."""
    try:
        return parsed_size(re_parser.parse(pattern))
    # Syntax only `regex` reads (\p{L}, V1 sets), or counts past what `re` takes:
    # bound it as if every count nested.
    except (re.error, OverflowError):
        return len(pattern) * math.prod(int(n) for n in COUNTED_REPEAT.findall(pattern))
