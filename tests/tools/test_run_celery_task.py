import importlib.util
import pathlib

import pytest

from memory.common.celery_app import app

SCRIPT = pathlib.Path(__file__).parents[2] / "tools" / "run_celery_task.py"
spec = importlib.util.spec_from_file_location("run_celery_task", SCRIPT)
assert spec and spec.loader
run_celery_task = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run_celery_task)


@pytest.mark.parametrize(
    "task_name",
    [name for table in run_celery_task.COMMANDS.values() for name in table.values()],
)
def test_every_command_sends_a_registered_task(task_name):
    assert task_name in app.tasks


@pytest.mark.parametrize(
    "argv, kwargs",
    [
        # Command lines CHANGELOG.md and UPDATING.md publish.
        ("email sync-account --account-id 3 --since-date 2026-01-01", {"account_id": 3, "since_date": "2026-01-01"}),
        ("maintenance reingest-item --item-id 12 --item-type MailMessage", {"item_id": "12", "item_type": "MailMessage"}),
        ("maintenance reingest-empty-source-items --item-type discord_message", {"item_type": "discord_message"}),
        ("maintenance reconcile-access-control --rewrite-payloads", {"rewrite_payloads": True}),
        ("maintenance clean-chunk-images", {}),
        ("slack rewind-cursors --dry-run", {"dry_run": True}),
        ("slack rewind-cursors --since 2026-09-01 --dry-run", {"since": "2026-09-01", "dry_run": True}),
        # Lists split on commas; an unset flag keeps the task's default.
        ("ebook sync-book --file-path /b.epub --tags fiction,scifi", {"file_path": "/b.epub", "tags": ["fiction", "scifi"]}),
        ("blogs add-article-feed --url https://e.com/rss", {"url": "https://e.com/rss"}),
        ("blogs add-article-feed --url https://e.com/rss --active false", {"url": "https://e.com/rss", "active": False}),
        ("forums sync-lesswrong --since 2025-01-01 --cooldown 0.5", {"since": "2025-01-01", "cooldown": 0.5}),
        ("github sync-repo --repo-id 1 --force-full", {"repo_id": 1, "force_full": True}),
    ],
)
def test_command_lines_become_the_tasks_kwargs(argv, kwargs):
    category, command, *rest = argv.split()

    assert run_celery_task.task_call(category, command, rest)[1] == kwargs


@pytest.mark.parametrize(
    "argv, error",
    [
        ("comic sync-comic --image-url https://e.com/c.png", "missing a required argument: 'url'"),
        ("forums sync-lesswrong --since-date 2025-01-01", "takes no --since-date"),
        ("github sync-repo --repo-id one", "invalid literal for int"),
        ("email sync-all-accounts", "unknown command"),
        ("maintenance reingest-item 12", "expected an option"),
    ],
)
def test_command_lines_the_task_cannot_take_are_refused_before_sending(argv, error):
    category, command, *rest = argv.split()

    with pytest.raises(run_celery_task.UsageError, match=error):
        run_celery_task.task_call(category, command, rest)
