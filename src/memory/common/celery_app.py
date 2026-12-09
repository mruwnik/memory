import json
import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any, Protocol, TypeVar, overload

import redis
from celery import Celery, Task
from celery.app import trace
from celery.exceptions import Reject
from celery.result import EagerResult
from celery.schedules import crontab
from kombu.utils.url import safequote

from memory.common import settings
from memory.common.db.models.events import CAUSING_RUN
from memory.common.one_line_logs import keep_records_on_one_line
from memory.common.redis_pool import get_redis

logger = logging.getLogger(__name__)

# Task results carry titles, subjects and error text; the success line keeps
# to the task, its id and runtime.
trace.LOG_SUCCESS = "Task %(name)s[%(id)s] succeeded in %(runtime)ss"

# A line per HTTP request (qdrant, LLM and sync APIs) and per task receipt would
# fill the size-capped container logs in hours; "succeeded"/failure lines
# already name each task.
for noisy in ("httpx", "httpcore", "celery.worker.strategy"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

REDIS_BEAT_SCHEDULE_KEY = "memory:custom-beat-schedule"

EMAIL_ROOT = "memory.workers.tasks.email"
FORUMS_ROOT = "memory.workers.tasks.forums"
BLOGS_ROOT = "memory.workers.tasks.blogs"
PHOTO_ROOT = "memory.workers.tasks.photo"
COMIC_ROOT = "memory.workers.tasks.comic"
EBOOK_ROOT = "memory.workers.tasks.ebook"
MAINTENANCE_ROOT = "memory.workers.tasks.maintenance"
NOTES_ROOT = "memory.workers.tasks.notes"
OBSERVATIONS_ROOT = "memory.workers.tasks.observations"
NOTIFICATIONS_ROOT = "memory.workers.tasks.notifications"
DISCORD_ROOT = "memory.workers.tasks.discord"
DISCORD_BACKFILL_ROOT = "memory.workers.tasks.discord_backfill"
SLACK_ROOT = "memory.workers.tasks.slack"
BEEPER_ROOT = "memory.workers.tasks.beeper"
BACKUP_ROOT = "memory.workers.tasks.backup"
GITHUB_ROOT = "memory.workers.tasks.github"
PEOPLE_ROOT = "memory.workers.tasks.people"
GOOGLE_ROOT = "memory.workers.tasks.google_drive"
CALENDAR_ROOT = "memory.workers.tasks.calendar"
MEETINGS_ROOT = "memory.workers.tasks.meetings"
TRANSCRIPTS_ROOT = "memory.workers.tasks.transcripts"
REPORTS_ROOT = "memory.workers.tasks.reports"
METRICS_ROOT = "memory.workers.tasks.metrics"
MISC_ROOT = "memory.workers.tasks.misc"
VERIFICATION_ROOT = "memory.workers.tasks.verification"
AGENTS_ROOT = "memory.workers.tasks.agents"
SYNC_SCHEDULE_ROOT = "memory.workers.tasks.sync_schedule"
ADD_DISCORD_MESSAGE = f"{DISCORD_ROOT}.add_discord_message"
EDIT_DISCORD_MESSAGE = f"{DISCORD_ROOT}.edit_discord_message"
UPDATE_REACTIONS = f"{DISCORD_ROOT}.update_reactions"
DELETE_DISCORD_MESSAGES = f"{DISCORD_ROOT}.delete_discord_messages"
HANDLE_DISCORD_EVENT = f"{DISCORD_ROOT}.handle_discord_event"
REFRESH_DISCORD_REACTIONS = f"{DISCORD_ROOT}.refresh_discord_reactions"
VERIFY_DISCORD_MESSAGES = f"{DISCORD_ROOT}.verify_discord_messages"
BACKFILL_DISCORD_CHANNEL = f"{DISCORD_BACKFILL_ROOT}.backfill_channel"
DISCOVER_DISCORD_THREADS = f"{DISCORD_BACKFILL_ROOT}.discover_threads"
DISCOVER_DISCORD_SERVERS = f"{DISCORD_BACKFILL_ROOT}.discover_bot"
SCHEDULE_DISCORD_BACKFILLS = f"{DISCORD_BACKFILL_ROOT}.schedule_discord_backfills"
SYNC_ALL_BEEPER_ACCOUNTS = f"{BEEPER_ROOT}.sync_all_beeper_accounts"
SYNC_BEEPER_ACCOUNT = f"{BEEPER_ROOT}.sync_beeper_account"
SYNC_BEEPER_CHAT = f"{BEEPER_ROOT}.sync_beeper_chat"
HANDLE_BEEPER_EVENT = f"{BEEPER_ROOT}.handle_beeper_event"

# Slack tasks
SYNC_ALL_SLACK_WORKSPACES = f"{SLACK_ROOT}.sync_all_slack_workspaces"
SYNC_SLACK_WORKSPACE = f"{SLACK_ROOT}.sync_slack_workspace"
SYNC_SLACK_CHANNEL = f"{SLACK_ROOT}.sync_slack_channel"
ADD_SLACK_MESSAGE = f"{SLACK_ROOT}.add_slack_message"
MARK_SLACK_MESSAGE_DELETED = f"{SLACK_ROOT}.mark_slack_message_deleted"
UPDATE_SLACK_REACTIONS = f"{SLACK_ROOT}.update_slack_reactions"
UPDATE_SLACK_CHANNEL = f"{SLACK_ROOT}.update_slack_channel"
REWIND_SLACK_CURSORS = f"{SLACK_ROOT}.rewind_slack_cursors"
REFRESH_EDITED_SLACK_TEXT = f"{SLACK_ROOT}.refresh_edited_slack_text"
REFRESH_SLACK_TOKENS = f"{SLACK_ROOT}.refresh_slack_tokens"

SYNC_NOTE = f"{NOTES_ROOT}.sync_note"
WRITE_NOTE_FILE = f"{NOTES_ROOT}.write_note_file_when_free"
REINDEX_NOTE = f"{NOTES_ROOT}.reindex_note"
SETUP_GIT_NOTES = f"{NOTES_ROOT}.setup_git_notes"
TRACK_GIT_CHANGES = f"{NOTES_ROOT}.track_git_changes"
SYNC_NOTES_WHEN_DUE = f"{NOTES_ROOT}.sync_notes_when_due"
CLEANUP_JUNK_NOTES = f"{NOTES_ROOT}.cleanup_junk_notes"
SYNC_OBSERVATION = f"{OBSERVATIONS_ROOT}.sync_observation"
SYNC_ALL_COMICS = f"{COMIC_ROOT}.sync_all_comics"
SYNC_SMBC = f"{COMIC_ROOT}.sync_smbc"
SYNC_XKCD = f"{COMIC_ROOT}.sync_xkcd"
SYNC_COMIC = f"{COMIC_ROOT}.sync_comic"
SYNC_BOOK = f"{EBOOK_ROOT}.sync_book"
REPROCESS_BOOK = f"{EBOOK_ROOT}.reprocess_book"
SYNC_PHOTO = f"{PHOTO_ROOT}.sync_photo"
REPROCESS_PHOTO = f"{PHOTO_ROOT}.reprocess_photo"
PROCESS_EMAIL = f"{EMAIL_ROOT}.process_message"
SYNC_ACCOUNT = f"{EMAIL_ROOT}.sync_account"
SYNC_LESSWRONG = f"{FORUMS_ROOT}.sync_lesswrong"
SYNC_LESSWRONG_POST = f"{FORUMS_ROOT}.sync_lesswrong_post"
SYNC_LESSWRONG_COMMENTS = f"{FORUMS_ROOT}.sync_lesswrong_comments"
CLEAN_ALL_COLLECTIONS = f"{MAINTENANCE_ROOT}.clean_all_collections"
CLEAN_COLLECTION = f"{MAINTENANCE_ROOT}.clean_collection"
REINGEST_MISSING_CHUNKS = f"{MAINTENANCE_ROOT}.reingest_missing_chunks"
CLEAN_CHUNK_IMAGES = f"{MAINTENANCE_ROOT}.clean_chunk_images"
REINGEST_CHUNK = f"{MAINTENANCE_ROOT}.reingest_chunk"
REINGEST_ITEM = f"{MAINTENANCE_ROOT}.reingest_item"
REINGEST_EMPTY_SOURCE_ITEMS = f"{MAINTENANCE_ROOT}.reingest_empty_source_items"
REINGEST_ALL_EMPTY_SOURCE_ITEMS = f"{MAINTENANCE_ROOT}.reingest_all_empty_source_items"
PROCESS_RAW_ITEMS = f"{MAINTENANCE_ROOT}.process_raw_items"
LINK_USER_PEOPLE = f"{MAINTENANCE_ROOT}.link_user_people"
UPDATE_METADATA_FOR_SOURCE_ITEMS = (
    f"{MAINTENANCE_ROOT}.update_metadata_for_source_items"
)
UPDATE_METADATA_FOR_ITEM = f"{MAINTENANCE_ROOT}.update_metadata_for_item"
CLEANUP_EXPIRED_SESSIONS = f"{MAINTENANCE_ROOT}.cleanup_expired_sessions"
SWEEP_AGENT_RUNS = f"{MAINTENANCE_ROOT}.sweep_agent_runs"
PURGE_AGENT_RUNS = f"{MAINTENANCE_ROOT}.purge_agent_runs"
ROUTE_EVENTS = f"{MAINTENANCE_ROOT}.route_events"
SWEEP_DELIVERIES = f"{MAINTENANCE_ROOT}.sweep_deliveries"
RUN_CLOCK = f"{MAINTENANCE_ROOT}.run_clock"
NOTIFY_FINISHED_RUNS = f"{MAINTENANCE_ROOT}.notify_finished_runs"
CLEANUP_OLD_CLAUDE_SESSIONS = f"{MAINTENANCE_ROOT}.cleanup_old_claude_sessions"
CLEANUP_OLD_TASK_RESULTS = f"{MAINTENANCE_ROOT}.cleanup_old_task_results"
CLEAN_INCOMING_UPLOADS = f"{MAINTENANCE_ROOT}.clean_incoming_uploads"
CLEANUP_OLD_PENDING_JOBS = f"{MAINTENANCE_ROOT}.cleanup_old_pending_jobs"
PURGE_OLD_USAGE = f"{MAINTENANCE_ROOT}.purge_old_usage"
SYNC_WEBPAGE = f"{BLOGS_ROOT}.sync_webpage"
SYNC_ARTICLE_FEED = f"{BLOGS_ROOT}.sync_article_feed"
ADD_ARTICLE_FEED = f"{BLOGS_ROOT}.add_article_feed"
SYNC_WEBSITE_ARCHIVE = f"{BLOGS_ROOT}.sync_website_archive"

SEND_NOTIFICATION = f"{NOTIFICATIONS_ROOT}.send_notification"
SEND_TIME_NOTIFY = f"{NOTIFICATIONS_ROOT}.send_time_notify"

# Backup tasks
BACKUP_PATH = f"{BACKUP_ROOT}.backup_path"
BACKUP_ALL = f"{BACKUP_ROOT}.backup_all"

# GitHub tasks
SYNC_GITHUB_REPO = f"{GITHUB_ROOT}.sync_github_repo"
SYNC_GITHUB_ITEM = f"{GITHUB_ROOT}.sync_github_item"
SYNC_GITHUB_PROJECTS = f"{GITHUB_ROOT}.sync_github_projects"
REFETCH_GITHUB_ITEM = f"{GITHUB_ROOT}.refetch_github_item"
ENSURE_GITHUB_WEBHOOKS = f"{GITHUB_ROOT}.ensure_github_webhooks"
ENSURE_ALL_GITHUB_WEBHOOKS = f"{GITHUB_ROOT}.ensure_all_github_webhooks"
REMOVE_GITHUB_WEBHOOKS = f"{GITHUB_ROOT}.remove_github_webhooks"

# People tasks
SYNC_PERSON_TIDBIT = f"{PEOPLE_ROOT}.sync_person_tidbit"

# Google Drive tasks
SYNC_GOOGLE_FOLDER = f"{GOOGLE_ROOT}.sync_google_folder"
SYNC_GOOGLE_DOC = f"{GOOGLE_ROOT}.sync_google_doc"

# Calendar tasks
SYNC_CALENDAR_ACCOUNT = f"{CALENDAR_ROOT}.sync_calendar_account"
SYNC_CALENDAR_EVENT = f"{CALENDAR_ROOT}.sync_calendar_event"

# Meeting tasks
PROCESS_MEETING = f"{MEETINGS_ROOT}.process_meeting"
REPROCESS_MEETING = f"{MEETINGS_ROOT}.reprocess_meeting"
CLEANUP_STUCK_MEETINGS = f"{MEETINGS_ROOT}.cleanup_stuck_meetings"
DEDUPE_MEETINGS = f"{MEETINGS_ROOT}.dedupe_meetings"

# Transcript provider sync tasks (Fireflies, Granola, ...)
SYNC_ALL_TRANSCRIPT_ACCOUNTS = f"{TRANSCRIPTS_ROOT}.sync_all_transcript_accounts"
SYNC_TRANSCRIPT_ACCOUNT = f"{TRANSCRIPTS_ROOT}.sync_transcript_account"
RESCAN_TRANSCRIPT_ACCOUNT = f"{TRANSCRIPTS_ROOT}.rescan_transcript_account"
INGEST_TRANSCRIPT_MEETING = f"{TRANSCRIPTS_ROOT}.ingest_transcript_meeting"

# Report tasks
SYNC_REPORT = f"{REPORTS_ROOT}.sync_report"

# Misc doc tasks
SYNC_MISC_DOC = f"{MISC_ROOT}.sync_misc_doc"

# Metrics tasks
COLLECT_SYSTEM_METRICS = f"{METRICS_ROOT}.collect_system_metrics"
CLEANUP_OLD_METRICS = f"{METRICS_ROOT}.cleanup_old_metrics"

# Verification tasks
VERIFY_ORPHANS = f"{VERIFICATION_ROOT}.verify_orphans"
VERIFY_SOURCE_BATCH = f"{VERIFICATION_ROOT}.verify_source_batch"

SYNC_DUE_SOURCES = f"{SYNC_SCHEDULE_ROOT}.sync_due_sources"

RUN_AGENT = f"{AGENTS_ROOT}.run_agent"
START_TIME_RUN = f"{AGENTS_ROOT}.start_time_run"
FIRE_SUBSCRIPTION = f"{AGENTS_ROOT}.fire_subscription"
SWEEP_WORKER_RUNS = f"{AGENTS_ROOT}.sweep_worker_runs"

# Access control tasks
UPDATE_SOURCE_ACCESS_CONTROL = f"{MAINTENANCE_ROOT}.update_source_access_control"
RECONCILE_ACCESS_CONTROL = f"{MAINTENANCE_ROOT}.reconcile_access_control"
CLEAN_MAIL_HEADERS = f"{MAINTENANCE_ROOT}.clean_mail_headers"
REPARSE_MAIL_BODIES = f"{MAINTENANCE_ROOT}.reparse_mail_bodies"
LINK_MAIL_SENDERS = f"{MAINTENANCE_ROOT}.link_mail_senders"
BACKFILL_SEARCH_VECTORS = f"{MAINTENANCE_ROOT}.backfill_search_vectors"
DELETE_ORPHANED_SOURCE_ITEMS = f"{MAINTENANCE_ROOT}.delete_orphaned_source_items"

# Batched ingestion summaries
SUBMIT_SUMMARY_BATCH = f"{MAINTENANCE_ROOT}.submit_summary_batch"
COLLECT_SUMMARY_BATCHES = f"{MAINTENANCE_ROOT}.collect_summary_batches"

# Session tasks
SESSIONS_ROOT = "memory.workers.tasks.sessions"
SUMMARIZE_SESSION = f"{SESSIONS_ROOT}.summarize_session"
SUMMARIZE_STALE_SESSIONS = f"{SESSIONS_ROOT}.summarize_stale_sessions"
INDEX_SESSION = f"{SESSIONS_ROOT}.index_session"
INDEX_STALE_SESSIONS = f"{SESSIONS_ROOT}.index_stale_sessions"

# Custom tasks (deployment-specific, loaded from CUSTOM_TASKS_DIR)
CUSTOM_TASKS_PREFIX = "custom_tasks"


def custom_task_name(filename_stem: str, func_name: str = "run") -> str:
    """Build a canonical Celery task name for a custom task file.

    >>> custom_task_name("deadline_check")
    'custom_tasks.deadline_check.run'
    """
    return f"{CUSTOM_TASKS_PREFIX}.{filename_stem}.{func_name}"


def register_custom_beat(
    filename_stem: str,
    schedule: float | crontab,
    func_name: str = "run",
) -> str:
    """Register a custom task in the Celery beat schedule.

    Returns the task name for use with @app.task(name=...).

    >>> name = register_custom_beat("deadline_check", crontab(hour=9, minute=0))
    """
    task_name = custom_task_name(filename_stem, func_name)
    beat_key = f"custom-tasks-{filename_stem.replace('_', '-')}"
    app.conf.beat_schedule[beat_key] = {
        "task": task_name,
        "schedule": schedule,
    }
    return task_name


def format_schedule(schedule) -> str:
    """Convert a Celery schedule object to a human-readable string."""
    if isinstance(schedule, crontab):
        try:
            minute = str(schedule._orig_minute)
            hour = str(schedule._orig_hour)
            dow = str(schedule._orig_day_of_week)
        except AttributeError:
            return str(schedule)

        if hour == "*" and minute == "*":
            return "Every minute"
        if hour == "*":
            return f"Every hour at :{minute.zfill(2)}"
        if dow != "*":
            return f"{dow} at {hour}:{minute.zfill(2)}"
        if minute == "0":
            return f"Daily at {hour}:00"
        return f"Daily at {hour}:{minute.zfill(2)}"

    if isinstance(schedule, (int, float)):
        seconds = int(schedule)
        if seconds < 60:
            return f"Every {seconds}s"
        if seconds < 3600:
            return f"Every {seconds // 60}m"
        hours = seconds / 3600
        if hours == int(hours):
            return f"Every {int(hours)}h"
        return f"Every {hours:.1f}h"

    if hasattr(schedule, "total_seconds"):
        return format_schedule(int(schedule.total_seconds()))

    return str(schedule)


def publish_custom_schedule_to_redis() -> None:
    """Write custom beat schedule entries to Redis for the API to read.

    Called after load_custom_tasks(). Stores pre-formatted schedule display
    strings so the API doesn't need to import custom task files.
    """
    custom_entries = {}
    for key, entry in (app.conf.beat_schedule or {}).items():
        custom_entries[key] = {
            "task": entry.get("task", ""),
            "schedule_display": format_schedule(entry.get("schedule")),
        }

    if not custom_entries:
        return

    try:
        get_redis().set(REDIS_BEAT_SCHEDULE_KEY, json.dumps(custom_entries))
        logger.info("Published %d custom beat entries to Redis", len(custom_entries))
    except Exception:
        logger.exception("Failed to publish custom beat schedule to Redis")


def get_broker_url() -> str:
    protocol = settings.CELERY_BROKER_TYPE
    user = safequote(settings.CELERY_BROKER_USER)
    password = safequote(settings.CELERY_BROKER_PASSWORD or "")
    host = settings.CELERY_BROKER_HOST

    if password:
        url = f"{protocol}://{user}:{password}@{host}"
    else:
        url = f"{protocol}://{host}"

    if protocol == "redis":
        url += f"/{settings.REDIS_DB}"
    return url


TASK_TIME_LIMIT = 3600
# Rotating Slack user tokens last 12 hours and are refreshed within the last hour.
SLACK_TOKEN_REFRESH_INTERVAL = timedelta(minutes=30)

R = TypeVar("R")
R_co = TypeVar("R_co", covariant=True)


class Dispatched(Protocol):
    """The handle ``delay`` and ``apply_async`` return for a queued task."""

    id: str


class TaskFn(Protocol[R_co]):
    """What a function decorated with ``app.task`` exposes."""

    name: str

    def __call__(self, *args: Any, **kwargs: Any) -> R_co: ...
    def delay(self, *args: Any, **kwargs: Any) -> Dispatched: ...
    def apply_async(
        self, args: Any = None, kwargs: dict[str, Any] | None = None, **options: Any
    ) -> Dispatched: ...
    def apply(
        self, args: Any = None, kwargs: dict[str, Any] | None = None, **options: Any
    ) -> EagerResult: ...
    def run(self, *args: Any, **kwargs: Any) -> R_co: ...


# acks_late + reject_on_worker_lost redeliver a message whose task kills its worker
# (OOM, segfault, hard time limit) or is cut off by a cold shutdown. Without a cap
# such a message crash-loops the worker that serves every ingest queue. One more than
# jobs.MAX_TASK_STARTS, so a tracked task's own guard, which fails its job and notifies,
# goes first; this catches untracked tasks, and tracked ones whose job tracking failed.
MAX_DELIVERIES = 4
DELIVERIES_KEY = "celery-deliveries:{}"
# Redelivery follows a lost worker within minutes, so a day only spans unrelated restarts.
DELIVERIES_TTL_SECONDS = 24 * 3600


def record_delivery(task_id: str) -> int:
    """Counts a start of `task_id`; how many starts its message has had."""
    key = DELIVERIES_KEY.format(task_id)
    pipe = get_redis().pipeline()
    pipe.incr(key)
    pipe.expire(key, DELIVERIES_TTL_SECONDS)
    count, _ = pipe.execute()
    return int(count)


class DeliveryLimitedTask(Task):
    """Drops a message once its task has started MAX_DELIVERIES times without the
    worker surviving it. A finished run (success, failure or retry) clears the count
    in task_postrun, so only starts the worker died in add up. A dropped task's
    result stays PENDING. Without Redis the count is skipped and the task runs."""

    def before_start(self, task_id: str, args: Any, kwargs: Any) -> None:
        if self.request.is_eager:
            return
        try:
            starts = record_delivery(task_id)
        except redis.RedisError:
            logger.exception("Could not count the starts of task %s; running it", task_id)
            return
        if starts <= MAX_DELIVERIES:
            return
        logger.error(
            "Dropping task %s (%s): its worker died or was stopped in each of its last %d starts",
            task_id, self.name, MAX_DELIVERIES,
        )
        raise Reject("worker died in every start", requeue=False)


class MemoryCelery(Celery):
    """Celery whose ``task`` decorator is typed, as Celery ships no type hints."""

    @overload
    def task(self, fun: Callable[..., R], /) -> TaskFn[R]: ...
    @overload
    def task(self, **opts: Any) -> Callable[[Callable[..., R]], TaskFn[R]]: ...
    def task(self, *args: Any, **opts: Any) -> Any:
        return super().task(*args, **opts)


app = MemoryCelery(
    settings.APP_NAME,
    task_cls=DeliveryLimitedTask,
    broker=get_broker_url(),
    backend=settings.CELERY_RESULT_BACKEND,
)

app.autodiscover_tasks(["memory.workers.tasks"])


app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    # No global autoretry: blanket retry on Exception silently retries programming
    # errors (ValueError, KeyError, etc.) and causes side effects — e.g. spawning
    # duplicate agent runs or sending duplicate notifications.
    # Tasks that need retry should declare autoretry_for per-task for transient
    # errors only (e.g. requests.Timeout, ConnectionError).
    # Celery's built-in celery.backend_cleanup is scheduled by beat whenever
    # result_expires is set, but it is routed to the default "celery" queue that
    # no worker consumes. None disables it; cleanup_old_task_results replaces it.
    result_expires=None,
    task_time_limit=TASK_TIME_LIMIT,
    task_soft_time_limit=TASK_TIME_LIMIT - 600,
    # Redis redelivers any message unacked for this long, including one still running
    # (acks_late) or waiting on its countdown, so it must comfortably outlast the
    # longest task and the longest countdown (the Discord backfill jitter).
    broker_transport_options={
        "visibility_timeout": 2 * max(TASK_TIME_LIMIT, settings.AGENT_MAX_TIMEOUT_SEC + 600)
        + settings.DISCORD_BACKFILL_JITTER_SECONDS
        + 3600
    },
    task_routes={
        f"{EBOOK_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-ebooks"},
        f"{BLOGS_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-blogs"},
        f"{COMIC_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-comic"},
        f"{DISCORD_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-discord"},
        f"{DISCORD_BACKFILL_ROOT}.*": {
            "queue": f"{settings.CELERY_QUEUE_PREFIX}-backfill"
        },
        # Live events go with the other chat messages; crawls with the other backfills.
        HANDLE_BEEPER_EVENT: {"queue": f"{settings.CELERY_QUEUE_PREFIX}-discord"},
        f"{BEEPER_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-backfill"},
        SYNC_ALL_SLACK_WORKSPACES: {"queue": f"{settings.CELERY_QUEUE_PREFIX}-slack-sync"},
        SYNC_SLACK_WORKSPACE: {"queue": f"{settings.CELERY_QUEUE_PREFIX}-slack-sync"},
        SYNC_SLACK_CHANNEL: {"queue": f"{settings.CELERY_QUEUE_PREFIX}-slack-sync"},
        f"{SLACK_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-slack"},
        f"{EMAIL_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-email"},
        f"{FORUMS_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-forums"},
        # The scheduler queue has its own worker, so long ingest tasks can't delay routing.
        ROUTE_EVENTS: {"queue": f"{settings.CELERY_QUEUE_PREFIX}-scheduler"},
        SWEEP_DELIVERIES: {"queue": f"{settings.CELERY_QUEUE_PREFIX}-scheduler"},
        RUN_CLOCK: {"queue": f"{settings.CELERY_QUEUE_PREFIX}-scheduler"},
        NOTIFY_FINISHED_RUNS: {"queue": f"{settings.CELERY_QUEUE_PREFIX}-scheduler"},
        f"{MAINTENANCE_ROOT}.*": {
            "queue": f"{settings.CELERY_QUEUE_PREFIX}-maintenance"
        },
        CLEANUP_JUNK_NOTES: {"queue": f"{settings.CELERY_QUEUE_PREFIX}-maintenance"},
        DEDUPE_MEETINGS: {"queue": f"{settings.CELERY_QUEUE_PREFIX}-maintenance"},
        f"{NOTES_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-notes"},
        f"{OBSERVATIONS_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-notes"},
        f"{PHOTO_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-photos"},
        f"{NOTIFICATIONS_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-scheduler"},
        f"{SYNC_SCHEDULE_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-scheduler"},
        f"{BACKUP_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-backup"},
        f"{GITHUB_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-github"},
        f"{PEOPLE_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-people"},
        f"{GOOGLE_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-google"},
        f"{CALENDAR_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-calendar"},
        f"{MEETINGS_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-meetings"},
        f"{TRANSCRIPTS_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-meetings"},
        f"{REPORTS_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-reports"},
        f"{MISC_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-custom"},
        f"{METRICS_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-maintenance"},
        # Verification scans (orphan detection, batch source verification) can
        # be slow; route them to their own queue so they can be scaled
        # independently of the maintenance worker. Without this, verification
        # was routed to ``maintenance`` while the ``verification`` queue was
        # listed in QUEUES with no producer — workers consumed an empty
        # queue and verification tasks blocked the maintenance pool.
        f"{VERIFICATION_ROOT}.*": {
            "queue": f"{settings.CELERY_QUEUE_PREFIX}-verification"
        },
        f"{SESSIONS_ROOT}.*": {
            "queue": f"{settings.CELERY_QUEUE_PREFIX}-maintenance"
        },
        f"{CUSTOM_TASKS_PREFIX}.*": {
            "queue": f"{settings.CELERY_QUEUE_PREFIX}-custom"
        },
        # Consumed only by agents-worker: the runner needs the API package.
        f"{AGENTS_ROOT}.*": {"queue": f"{settings.CELERY_QUEUE_PREFIX}-agents"},
    },
)


def build_beat_schedule() -> dict:
    """Build the beat schedule dict. Used by the ingest worker to register
    with celery, and by the API to expose schedule metadata."""
    # Anything slower than hourly runs on the clock: beat's schedule file is
    # lost when the container is recreated, and an interval entry first fires
    # a whole interval after beat starts, so it would slip with every deploy.
    schedule = {
        "collect-system-metrics": {
            "task": COLLECT_SYSTEM_METRICS,
            "schedule": settings.METRICS_COLLECTION_INTERVAL,
        },
        "cleanup-old-metrics": {
            "task": CLEANUP_OLD_METRICS,
            "schedule": crontab(hour=str(settings.METRICS_CLEANUP_HOUR), minute="0"),
        },
        "clean-all-collections": {
            "task": CLEAN_ALL_COLLECTIONS,
            "schedule": crontab(hour="5", minute="50"),
        },
        "reconcile-access-control-recent": {
            # Frequent, cheap backstop for the event-driven dispatch:
            # re-resolve only sources touched in the last hour.
            "task": RECONCILE_ACCESS_CONTROL,
            "schedule": settings.ACCESS_CONTROL_RECONCILE_INTERVAL,
            "kwargs": {"updated_within_seconds": 60 * 60},
        },
        "reconcile-access-control-full": {
            # Daily full sweep: catches inherited content ingested under a
            # source whose own row never changes.
            "task": RECONCILE_ACCESS_CONTROL,
            "schedule": crontab(hour="5", minute="30"),
        },
        "reingest-missing-chunks": {
            "task": REINGEST_MISSING_CHUNKS,
            "schedule": settings.CHUNK_REINGEST_INTERVAL,
        },
        "submit-summary-batch": {
            "task": SUBMIT_SUMMARY_BATCH,
            "schedule": settings.SUMMARIZER_BATCH_SUBMIT_INTERVAL,
        },
        "collect-summary-batches": {
            "task": COLLECT_SUMMARY_BATCHES,
            "schedule": settings.SUMMARIZER_BATCH_POLL_INTERVAL,
        },
        # Each source's cadence is its own check_interval, so beat only asks what is due.
        "sync-due-sources": {"task": SYNC_DUE_SOURCES, "schedule": 60},
        "sync-all-comics": {
            "task": SYNC_ALL_COMICS,
            "schedule": crontab(hour="6", minute="15"),
        },
        # The interval is a server setting, so the task checks it: beat's own intervals are fixed.
        "sync-notes-when-due": {"task": SYNC_NOTES_WHEN_DUE, "schedule": 60},
        "link-user-people": {
            "task": LINK_USER_PEOPLE,
            "schedule": crontab(hour="4", minute="40"),
        },
        "backup-all": {
            "task": BACKUP_ALL,
            "schedule": crontab(hour="2", minute="0"),
        },
        "sync-slack-workspaces": {
            "task": SYNC_ALL_SLACK_WORKSPACES,
            "schedule": settings.SLACK_SYNC_INTERVAL,
        },
        "refresh-slack-tokens": {
            "task": REFRESH_SLACK_TOKENS,
            "schedule": SLACK_TOKEN_REFRESH_INTERVAL.total_seconds(),
        },
        "schedule-discord-backfills": {
            "task": SCHEDULE_DISCORD_BACKFILLS,
            "schedule": crontab(hour="2", minute="30"),
        },
        "sync-beeper-accounts": {
            "task": SYNC_ALL_BEEPER_ACCOUNTS,
            "schedule": crontab(hour="*/6", minute="20"),
        },
        # Re-installs hooks someone deleted or edited on GitHub.
        "ensure-github-webhooks": {
            "task": ENSURE_ALL_GITHUB_WEBHOOKS,
            "schedule": crontab(hour="3", minute="15"),
        },
        "verify-orphans": {
            "task": VERIFY_ORPHANS,
            "schedule": crontab(hour="1-23/6", minute="40"),
        },
        "cleanup-old-claude-sessions": {
            "task": CLEANUP_OLD_CLAUDE_SESSIONS,
            "schedule": crontab(hour="3", minute="30"),
        },
        "cleanup-old-task-results": {
            "task": CLEANUP_OLD_TASK_RESULTS,
            "schedule": crontab(hour="4", minute="50"),
        },
        "clean-incoming-uploads": {
            "task": CLEAN_INCOMING_UPLOADS,
            "schedule": crontab(hour="4", minute="55"),
        },
        "clean-chunk-images": {
            "task": CLEAN_CHUNK_IMAGES,
            "schedule": crontab(hour="4", minute="35"),
        },
        "cleanup-expired-sessions": {
            "task": CLEANUP_EXPIRED_SESSIONS,
            "schedule": crontab(hour="4", minute="15"),
        },
        "cleanup-old-pending-jobs": {
            "task": CLEANUP_OLD_PENDING_JOBS,
            "schedule": crontab(hour="4", minute="55"),
        },
        "purge-old-usage": {
            "task": PURGE_OLD_USAGE,
            "schedule": crontab(hour="4", minute="5"),
        },
        "process-raw-items": {
            "task": PROCESS_RAW_ITEMS,
            "schedule": crontab(minute="25"),
        },
        "sweep-agent-runs": {"task": SWEEP_AGENT_RUNS, "schedule": 300},
        "sweep-worker-runs": {"task": SWEEP_WORKER_RUNS, "schedule": 60},
        "sweep-deliveries": {
            "task": SWEEP_DELIVERIES,
            "schedule": 30,
            "options": {"expires": 30},
        },
        # Expiring, so runs queued behind a busy worker don't pile up: the next one routes it all.
        "route-events": {"task": ROUTE_EVENTS, "schedule": 5, "options": {"expires": 5}},
        "run-clock": {"task": RUN_CLOCK, "schedule": 10, "options": {"expires": 10}},
        "notify-finished-runs": {
            "task": NOTIFY_FINISHED_RUNS,
            "schedule": 30,
            "options": {"expires": 30},
        },
        "purge-agent-runs": {
            "task": PURGE_AGENT_RUNS,
            "schedule": crontab(hour="4", minute="40"),
        },
        "cleanup-stuck-meetings": {
            "task": CLEANUP_STUCK_MEETINGS,
            "schedule": crontab(minute="45"),
        },
        "sync-all-transcript-accounts": {
            "task": SYNC_ALL_TRANSCRIPT_ACCOUNTS,
            "schedule": crontab(hour="5", minute="10"),
        },
        "summarize-stale-sessions": {
            "task": SUMMARIZE_STALE_SESSIONS,
            "schedule": crontab(minute="30"),
        },
        "index-stale-sessions": {
            "task": INDEX_STALE_SESSIONS,
            "schedule": crontab(minute="50"),
        },
    }
    return schedule


@app.on_after_configure.connect  # pyright: ignore[reportOptionalMemberAccess]
def setup_on_configure(sender, **_):
    from memory.common import qdrant

    qdrant.setup_qdrant()


# Custom-task loading is deferred to worker / beat startup signals so
# that importing this module from the API process (via jobs.py and
# friends) doesn't execute arbitrary user code from CUSTOM_TASKS_DIR.
# Custom task files can have import-time side effects (DB connections,
# network calls, signal-handler registration); running those in the
# API container at uvicorn startup violated the "imports should be free
# of side effects" principle and made the API/worker boundary leaky.
from celery.signals import (  # noqa: E402
    after_setup_logger,
    after_setup_task_logger,
    beat_init,
    before_task_publish,
    task_postrun,
    task_prerun,
    worker_init,
)

_CUSTOM_TASKS_LOADED = False


# A run's writes reach the routing through the tasks they send, so the run goes with them.
CAUSING_RUN_HEADER = "caused_by_run"
CAUSING_RUN_TOKEN = "causing_run_token"


@before_task_publish.connect
def carry_causing_run(headers: dict | None = None, **_):
    if headers is not None and (run := CAUSING_RUN.get()):
        headers[CAUSING_RUN_HEADER] = run


@task_prerun.connect
def take_causing_run(task: Any = None, **_):
    # An eagerly applied task carries no header and keeps its caller's run.
    if task is None or not (run := getattr(task.request, CAUSING_RUN_HEADER, None)):
        return
    setattr(task.request, CAUSING_RUN_TOKEN, CAUSING_RUN.set(run))


@task_postrun.connect
def drop_causing_run(task: Any = None, **_):
    if task is not None and (token := getattr(task.request, CAUSING_RUN_TOKEN, None)):
        CAUSING_RUN.reset(token)


@task_postrun.connect
def forget_deliveries(task_id: str | None = None, task: Any = None, **_):
    if task_id is None or task is None or task.request.is_eager:
        return
    try:
        get_redis().delete(DELIVERIES_KEY.format(task_id))
    except redis.RedisError:
        logger.exception("Could not clear the start count of task %s", task_id)


@after_setup_logger.connect
@after_setup_task_logger.connect
def keep_worker_records_on_one_line(logger: logging.Logger, **_):
    keep_records_on_one_line(logger)


@worker_init.connect
@beat_init.connect
def _load_custom_tasks_on_start(**_):
    """Load custom tasks once when a worker or beat process starts.

    Idempotent: in some Celery configurations the init signals can fire
    multiple times (e.g. worker prefork model). The module-level guard
    prevents re-loading and re-publishing the schedule.
    """
    global _CUSTOM_TASKS_LOADED
    if _CUSTOM_TASKS_LOADED:
        return
    _CUSTOM_TASKS_LOADED = True
    from memory.workers.custom_task_loader import load_custom_tasks

    if load_custom_tasks():
        publish_custom_schedule_to_redis()
