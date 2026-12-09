#!/usr/bin/env python3
"""Send one Celery task to the workers and optionally wait for its result.

    python run_celery_task.py [--wait] [--timeout SECONDS] CATEGORY COMMAND [--option VALUE | --flag]...

Options are the task's own parameters in kebab case. Each value is converted to
the parameter's type: list parameters take a comma-separated list, and a bare
``--flag`` is True. The arguments are checked against the task's signature
before anything is sent. ``--help`` lists the commands and their parameters.

    python run_celery_task.py email sync-account --account-id 1 --since-date 2026-01-01
    python run_celery_task.py ebook sync-book --file-path /app/memory_files/ebooks/b.epub --tags fiction,scifi
    python run_celery_task.py forums sync-lesswrong --since 2025-01-01 --min-karma 10 --max-items 1000
    python run_celery_task.py github sync-repo --repo-id 1 --force-full
    python run_celery_task.py --wait slack rewind-cursors --dry-run

Runs inside a worker container (``docker compose exec -T worker python - ... <
tools/run_celery_task.py``), so it imports the task modules to read their
signatures and keeps to this one file.
"""

import inspect
import json
import sys
import types
import typing
from collections.abc import Callable, Iterable
from typing import Any

import memory.workers.tasks  # noqa: F401  (registers every task with the app)
from memory.common import celery_app as names
from memory.common.celery_app import app
from memory.parsers.email import parse_email_message
from memory.workers.tasks.email import spool_raw_email

COMMANDS: dict[str, dict[str, str]] = {
    "backup": {"all": names.BACKUP_ALL, "path": names.BACKUP_PATH},
    "email": {"sync-account": names.SYNC_ACCOUNT, "process-message": names.PROCESS_EMAIL},
    "ebook": {"sync-book": names.SYNC_BOOK},
    "notes": {"track-git-changes": names.TRACK_GIT_CHANGES},
    "maintenance": {
        "clean-all-collections": names.CLEAN_ALL_COLLECTIONS,
        "link-user-people": names.LINK_USER_PEOPLE,
        "clean-collection": names.CLEAN_COLLECTION,
        "clean-chunk-images": names.CLEAN_CHUNK_IMAGES,
        "reingest-missing-chunks": names.REINGEST_MISSING_CHUNKS,
        "reingest-item": names.REINGEST_ITEM,
        "reingest-chunk": names.REINGEST_CHUNK,
        "update-metadata-for-item": names.UPDATE_METADATA_FOR_ITEM,
        "update-metadata-for-source-items": names.UPDATE_METADATA_FOR_SOURCE_ITEMS,
        "reingest-empty-source-items": names.REINGEST_EMPTY_SOURCE_ITEMS,
        "reingest-all-empty-source-items": names.REINGEST_ALL_EMPTY_SOURCE_ITEMS,
        "clean-mail-headers": names.CLEAN_MAIL_HEADERS,
        "reparse-mail-bodies": names.REPARSE_MAIL_BODIES,
        "link-mail-senders": names.LINK_MAIL_SENDERS,
        "delete-orphaned-source-items": names.DELETE_ORPHANED_SOURCE_ITEMS,
        "backfill-search-vectors": names.BACKFILL_SEARCH_VECTORS,
        "reconcile-access-control": names.RECONCILE_ACCESS_CONTROL,
        "cleanup-junk-notes": names.CLEANUP_JUNK_NOTES,
        "dedupe-meetings": names.DEDUPE_MEETINGS,
    },
    "blogs": {
        "sync-webpage": names.SYNC_WEBPAGE,
        "sync-article-feed": names.SYNC_ARTICLE_FEED,
        "sync-website-archive": names.SYNC_WEBSITE_ARCHIVE,
        "add-article-feed": names.ADD_ARTICLE_FEED,
    },
    "comic": {
        "sync-all-comics": names.SYNC_ALL_COMICS,
        "sync-smbc": names.SYNC_SMBC,
        "sync-xkcd": names.SYNC_XKCD,
        "sync-comic": names.SYNC_COMIC,
        "full-sync-comics": "memory.workers.tasks.comic.full_sync_comic",
    },
    "forums": {"sync-lesswrong": names.SYNC_LESSWRONG},
    "github": {"sync-repo": names.SYNC_GITHUB_REPO},
    "slack": {
        "rewind-cursors": names.REWIND_SLACK_CURSORS,
        "refresh-edited-text": names.REFRESH_EDITED_SLACK_TEXT,
    },
}

Options = dict[str, str | bool]


class UsageError(Exception):
    pass


def spool_message(given: Options) -> Options:
    """process-message takes the raw email on the command line; the task reads a spooled copy."""
    raw = str(given.pop("raw_email", ""))
    spool = spool_raw_email(int(given["account_id"]), str(given["message_id"]), raw, parse_email_message(raw)["hash"].hex())
    return {"folder": "INBOX"} | given | {"spool_name": spool}


# Commands whose command line differs from their task's parameters.
PREPARE: dict[tuple[str, str], Callable[[Options], Options]] = {
    ("email", "process-message"): spool_message,
}


def signature(task_name: str) -> inspect.Signature:
    return inspect.signature(app.tasks[task_name].run)


def options(argv: list[str]) -> Options:
    """``--some-key value`` and bare ``--flag`` pairs, keyed by snake_case name."""
    found: Options = {}
    rest = list(argv)
    while rest:
        option = rest.pop(0)
        if not option.startswith("--"):
            raise UsageError(f"expected an option, got {option!r}")
        found[option[2:].replace("-", "_")] = True if not rest or rest[0].startswith("--") else rest.pop(0)
    return found


def converted(value: str | bool, annotation: Any) -> Any:
    """``value`` as the parameter's type; Optional[X] and X | None convert as X."""
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        kinds = [a for a in typing.get_args(annotation) if a is not type(None)]
        annotation = kinds[0] if len(kinds) == 1 else str
    if isinstance(value, bool):
        return value
    if annotation is bool:
        return value.lower() in ("1", "true", "yes")
    origin = typing.get_origin(annotation)
    if isinstance(origin, type) and issubclass(origin, Iterable) and origin is not dict:
        return [part.strip() for part in value.split(",") if part.strip()]
    if annotation in (int, float):
        return annotation(value)
    return value


def task_call(category: str, command: str, argv: list[str]) -> tuple[str, dict[str, Any]]:
    """The task name and kwargs a command line asks for, checked against the task's signature."""
    task_name = COMMANDS.get(category, {}).get(command)
    if task_name is None:
        raise UsageError(f"unknown command: {category} {command}")
    given = PREPARE.get((category, command), lambda g: g)(options(argv))
    params = signature(task_name).parameters
    unknown = sorted(set(given) - set(params))
    if unknown:
        raise UsageError(f"{category} {command} takes no {', '.join('--' + k.replace('_', '-') for k in unknown)}")
    try:
        kwargs = {key: converted(value, params[key].annotation) for key, value in given.items()}
        signature(task_name).bind(**kwargs)
    except (TypeError, ValueError) as e:
        raise UsageError(f"{category} {command}: {e}") from e
    return task_name, kwargs


def describe() -> str:
    commands = [
        f"  {category} {command} " + " ".join(f"--{p.replace('_', '-')}" for p in signature(task_name).parameters)
        for category, table in COMMANDS.items()
        for command, task_name in table.items()
    ]
    return "\n".join([__doc__ or "", "Commands:", *(c.rstrip() for c in commands)])


def main(argv: list[str]) -> int:
    wait, timeout = False, 300
    while argv[:1] in (["--wait"], ["--timeout"]):
        if argv.pop(0) == "--wait":
            wait = True
        else:
            timeout = int(argv.pop(0))
    if len(argv) < 2:
        print(describe())
        return 0 if argv[:1] in (["-h"], ["--help"]) else 2
    try:
        task_name, kwargs = task_call(argv[0], argv[1], argv[2:])
    except UsageError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    result = app.send_task(task_name, kwargs=kwargs)
    print(f"Task submitted: {result.id}")
    if wait:
        print(f"Waiting for task completion (timeout: {timeout}s)...")
        print(json.dumps(result.get(timeout=timeout, propagate=False), indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
