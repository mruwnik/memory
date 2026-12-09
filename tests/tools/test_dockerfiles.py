"""Images that run as a non-root user can read the code COPYed into them.

Appliance checkouts are written with umask 077, so every file in the build
context may be mode 600 root:root, and COPY keeps those modes."""

import itertools
import pathlib
import re
import shlex

import pytest

DOCKER = pathlib.Path(__file__).parents[2] / "docker"
SEPARATORS = {"&&", ";", "||", "|"}
DOCKERFILES = sorted([*DOCKER.glob("*/Dockerfile"), *DOCKER.glob("*.Dockerfile")])


def instructions(dockerfile: pathlib.Path) -> list[tuple[str, str]]:
    # Docker drops comment lines, even inside a continued instruction, before joining lines.
    lines = [line for line in dockerfile.read_text().splitlines() if not line.lstrip().startswith("#")]
    joined = re.sub(r"\\\n", " ", "\n".join(lines))
    return [tuple(line.strip().split(None, 1)) for line in joined.splitlines() if line.strip()]


def final_stage(dockerfile: pathlib.Path) -> list[tuple[str, str]]:
    """The last stage's instructions, preceded by those of the stages it builds FROM."""
    stages: dict[str, list] = {}
    current: list = []
    for op, args in instructions(dockerfile):
        if op.upper() == "FROM":
            base, *alias = args.split(" AS ")
            current = list(stages.get(base.strip(), []))
            stages[alias[0].strip() if alias else ""] = current
        current.append((op.upper(), args))
    return current


def runtime_user(stage: list[tuple[str, str]]) -> str:
    return next((args.split(":")[0] for op, args in reversed(stage) if op == "USER"), "root")


def before_user(stage: list[tuple[str, str]]) -> list[tuple[str, str]]:
    last = max(i for i, (op, _) in enumerate(stage) if op == "USER")
    return stage[:last]


def copied_paths(stage: list[tuple[str, str]]) -> list[str]:
    """Destinations of COPYs that keep the source's mode, resolved against WORKDIR."""
    workdir, paths = "/", []
    for op, args in stage:
        workdir = str(pathlib.PurePosixPath(workdir) / args) if op == "WORKDIR" else workdir
        tokens = shlex.split(args)
        if op != "COPY" or any(t.startswith("--chmod") for t in tokens):
            continue
        paths.append(str(pathlib.PurePosixPath(workdir) / tokens[-1]))
    return paths


def commands(script: str) -> list[list[str]]:
    lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
    lexer.wordchars += "$:+/.-=*,"
    groups = itertools.groupby(lexer, lambda token: token in SEPARATORS)
    return [list(tokens) for is_separator, tokens in groups if not is_separator]


def readable_roots(stage: list[tuple[str, str]], user: str) -> list[str]:
    """Paths a RUN makes readable to `user`: `chmod -R a+rX` or `chown -R user`."""
    roots = []
    for op, args in stage:
        for tokens in commands(args) if op == "RUN" else []:
            targets = [t for t in tokens[2:] if not t.startswith("-")]
            if tokens[:1] == ["chmod"] and "-R" in tokens and "a+rX" in targets:
                roots += [t for t in targets if t != "a+rX"]
            if tokens[:1] == ["chown"] and "-R" in tokens and targets[0].split(":")[0] == user:
                roots += targets[1:]
    return roots


def unreadable_copies(dockerfile: pathlib.Path) -> list[str]:
    stage = before_user(final_stage(dockerfile))
    roots = readable_roots(stage, runtime_user(final_stage(dockerfile)))
    return [
        path
        for path in copied_paths(stage)
        if not any(path == root.rstrip("/") or path.startswith(root.rstrip("/") + "/") for root in roots)
    ]


NON_ROOT = [d for d in DOCKERFILES if runtime_user(final_stage(d)) not in ("root", "0")]


@pytest.mark.parametrize("dockerfile", NON_ROOT, ids=lambda d: str(d.relative_to(DOCKER)))
def test_code_copied_into_a_non_root_image_is_readable_by_its_user(dockerfile):
    assert unreadable_copies(dockerfile) == []


def test_every_app_image_runs_as_a_non_root_user():
    names = {str(d.relative_to(DOCKER)) for d in NON_ROOT}

    assert {"api/Dockerfile", "agents/Dockerfile", "workers/Dockerfile", "ingest_hub/Dockerfile"} <= names
