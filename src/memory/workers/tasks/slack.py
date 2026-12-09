"""
Celery tasks for Slack message syncing and processing.

This module provides tasks for:
- Syncing all Slack workspaces (periodic task)
- Syncing individual workspaces (channels, users, messages)
- Processing individual messages

Note: User data is not stored in a separate SlackUser table. Instead:
- For mention resolution, we cache user info from the Slack API during sync
- For linking users to People, store Slack IDs in Person.contact_info["slack"]
"""

import contextlib
import hashlib
import json
import logging
import os
import pathlib
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import islice
from typing import Any, NamedTuple, TypedDict
from urllib.parse import urlparse

import httpx
import redis
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError

from memory.common import paths, settings
from memory.common.redis_lock import Lock, distributed_lock
from memory.common.redis_pool import get_redis
from memory.common.downloads import stream_download_to_path
from memory.common.celery_app import (
    ADD_SLACK_MESSAGE,
    MARK_SLACK_MESSAGE_DELETED,
    REFRESH_EDITED_SLACK_TEXT,
    REFRESH_SLACK_TOKENS,
    REWIND_SLACK_CURSORS,
    SLACK_TOKEN_REFRESH_INTERVAL,
    SYNC_ALL_SLACK_WORKSPACES,
    SYNC_SLACK_CHANNEL,
    SYNC_SLACK_WORKSPACE,
    UPDATE_SLACK_CHANNEL,
    UPDATE_SLACK_REACTIONS,
    app,
)
from memory.common.db.connection import make_session
from memory.common.db.upsert import add_or_find
from memory.common.db.models import SlackMessage, is_backfill
from memory.common.db.models.slack import (
    SlackApp,
    SlackChannel,
    SlackUserCredentials,
    SlackWorkspace,
    token_expiry,
)
from memory.common.rate_limit import cross_token_reads_allowed
from memory.common.safe_http import public_sync_http_client
from memory.common.slack import (
    MAX_RATE_LIMIT_RETRIES,
    SlackAPIError,
    SlackClient,
    get_channel_type,
    is_public_channel,
    iter_channels,
    iter_messages,
    iter_thread_replies,
    is_slack_ts,
    iter_users,
    record_channel_members,
    slack_api_base_url,
    slack_client_for,
    workspace_poll_plan,
    workspace_sync_interval,
)
from memory.common.content_processing import (
    clear_item_chunks,
    process_content_item,
)
from memory.common.jobs import tracked_task
from memory.common.push_health import push_overdue, record_push_miss
from memory.common.people import find_person_by_slack_id, sync_slack_users_to_people
from memory.common.reactions import Reactions, slack_reactions

logger = logging.getLogger(__name__)

# Cache TTL for Slack user mappings (5 minutes)
USER_CACHE_TTL_SECONDS = 300

# Lock TTL for channel sync (10 minutes) - safety timeout if task crashes
CHANNEL_SYNC_LOCK_TTL_SECONDS = 600

# A sync stops at its first step past the budget and queues its continuation,
# so a long backlog lets other channels' syncs take turns on the single
# slack-sync worker. Each message stored renews the lock's TTL.
CHANNEL_SYNC_BUDGET_SECONDS = 300
CHANNEL_SYNC_CONTINUE_AFTER_SECONDS = 5

# History is read in time windows of at most a page, each stored before the
# next is read: a window too full for one page is halved, one under a quarter
# full doubled.
HISTORY_PAGE_SIZE = 100
HISTORY_WINDOW_SECONDS = 24 * 3600
MIN_HISTORY_WINDOW_SECONDS = 1

# A message that fails to store this often is skipped, so it can't hold the
# channel's cursor back forever. Attempts are counted before they start, so a
# store that kills the worker counts too; lost connections say nothing about
# the message and don't count.
MESSAGE_FAILURE_LIMIT = 3
MESSAGE_FAILURE_TTL_SECONDS = 7 * 24 * 3600
CONNECTION_ERRORS = (OperationalError, InterfaceError, redis.ConnectionError)

SKIPPED_SUBTYPES = frozenset({"channel_join", "channel_leave", "bot_message"})

# Hard cap for downloaded Slack files. Slack itself allows up to 1 GB
# uploads which would OOM the worker if we buffered the body. 100 MiB is
# plenty for typical attachments (slides, PDFs, transcripts) and bounds
# memory + disk pressure regardless of what users upload. Override via
# SLACK_FILE_MAX_BYTES env var if you need to ingest larger files.
SLACK_FILE_MAX_BYTES = int(os.getenv("SLACK_FILE_MAX_BYTES", 100 * 1024 * 1024))


def channel_sync_lock_key(channel_id: str) -> str:
    return f"slack_channel_sync:{channel_id}"


@contextlib.contextmanager
def channel_sync_lock(channel_id: str):
    """Distributed lock for syncing a single Slack channel.

    Yields a Lock if acquired, or None if another sync is in progress.
    Atomic ownership-checked release is handled by the underlying
    ``distributed_lock`` helper — the previous bespoke
    ``release_channel_sync_lock`` deleted the key without checking
    the owner token, so a slow worker whose lock had already
    expired could clobber another worker's freshly-acquired lock.
    """
    with distributed_lock(
        channel_sync_lock_key(channel_id), CHANNEL_SYNC_LOCK_TTL_SECONDS
    ) as lock:
        yield lock


def is_channel_sync_locked(channel_id: str) -> bool:
    """Check if a channel sync is already in progress (probe only).

    Used to skip enqueueing redundant work; does NOT claim ownership.
    """
    client = get_redis()
    return client.exists(channel_sync_lock_key(channel_id)) > 0


def get_cached_user_mapping(workspace_id: str, token: str, base_url: str) -> dict[str, str]:
    """Get user ID -> name mapping with Redis caching.

    Caches the result for 5 minutes to avoid N API calls when processing
    multiple messages from the same workspace.
    """
    redis_client = get_redis()
    cache_key = f"slack_users:{workspace_id}"

    # Try cache first
    cached = redis_client.get(cache_key)
    if cached:
        return json.loads(cached)

    # Cache miss - fetch from API
    try:
        with SlackClient(token, base_url=base_url) as client:
            users_by_id = build_user_cache(client)
        # Cache the result
        redis_client.setex(cache_key, USER_CACHE_TTL_SECONDS, json.dumps(users_by_id))
        return users_by_id
    # Mentions stay unresolved rather than the message going unstored.
    except (SlackAPIError, httpx.HTTPError):
        logger.warning("could not fetch workspace %s's user list for mention resolution", workspace_id)
        return {}


def resolve_mentions(content: str, users_by_id: dict[str, str]) -> str:
    """Replace Slack mention format <@U123> with @display_name.

    Args:
        content: Raw message content with Slack-format mentions
        users_by_id: Mapping of Slack user IDs to display names
    """

    def replace_mention(match):
        user_id = match.group(1)
        name = users_by_id.get(user_id)
        if name:
            return f"@{name}"
        return match.group(0)

    # Replace user mentions: <@U123> or <@U123|name>
    # Slack IDs are typically uppercase but use case-insensitive match for safety
    content = re.sub(r"<@([A-Za-z0-9]+)(?:\|[^>]*)?>", replace_mention, content)

    # Replace channel mentions: <#C123|channel-name> -> #channel-name
    content = re.sub(r"<#[A-Za-z0-9]+\|([^>]+)>", r"#\1", content)

    # Replace URLs: <http://url|label> -> label (or just url if no label)
    content = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"\2", content)
    content = re.sub(r"<(https?://[^>]+)>", r"\1", content)

    return content


def download_slack_file(
    url: str, headers: dict, message_ts: str, workspace_id: str
) -> str | None:
    """Download a Slack file and save to disk. Returns relative path.

    Uses streaming with a hard size cap so a single large upload (Slack's
    1 GB max) can't OOM the worker. Pre-fix the call buffered the entire
    body in RAM and held a second copy via ``response.content``.
    """
    if not is_slack_ts(message_ts):
        return None
    file_dir = (
        settings.SLACK_STORAGE_DIR / workspace_id / message_ts.replace(".", "_")
    )

    url_hash = hashlib.sha256(url.encode()).hexdigest()[:16]
    ext = pathlib.Path(url).suffix or ".dat"
    ext = ext.split("?")[0][:10]
    filename = f"{url_hash}{ext}"
    local_path = file_dir / filename

    if not stream_download_to_path(
        url,
        local_path,
        SLACK_FILE_MAX_BYTES,
        headers=headers,
    ):
        return None

    return paths.to_db_filename(local_path)


def get_workspace_credentials(
    session, workspace_id: str, slack_app_id: int
) -> SlackUserCredentials | None:
    """Get a valid credential for a (SlackApp, workspace) pair.

    Returns the first non-expired credential, or None if none available.
    Collection is user-agnostic — any valid token for the pair will do,
    but the SlackApp scope is required so two SlackApps that legitimately
    share a workspace (design doc §7 decision 5) don't cross-contaminate.
    """
    query = session.query(SlackUserCredentials).filter(
        SlackUserCredentials.workspace_id == workspace_id,
        SlackUserCredentials.slack_app_id == slack_app_id,
    )
    return next((cred for cred in query.all() if cred.is_usable()), None)


@app.task(name=SYNC_ALL_SLACK_WORKSPACES)
@tracked_task
def sync_all_slack_workspaces() -> dict[str, Any]:
    """Periodic polling of every collecting workspace, once per (SlackApp, workspace) pair.

    Each app sees only its own messages, so a workspace served by several
    apps gets one sync task per app.
    """
    logger.info("Starting sync of all Slack workspaces")

    with make_session() as session:
        workspaces = (
            session.query(SlackWorkspace)
            .filter(SlackWorkspace.collect_messages.is_(True))
            .all()
        )

        triggered = 0
        for workspace in workspaces:
            app_ids, blocked = workspace_poll_plan(session, workspace.id)
            if not app_ids:
                logger.warning(
                    f"Not polling Slack workspace {workspace.id} ({workspace.name}): "
                    + "; ".join(blocked)
                )
                continue
            if blocked:
                logger.info(f"Slack workspace {workspace.id}: " + "; ".join(blocked))
            if workspace.last_sync_at:
                elapsed = (
                    datetime.now(timezone.utc) - workspace.last_sync_at
                ).total_seconds()
                if elapsed < workspace_sync_interval(session, workspace, app_ids):
                    continue

            for slack_app_id in app_ids:
                app.send_task(
                    SYNC_SLACK_WORKSPACE,
                    kwargs={
                        "workspace_id": workspace.id,
                        "slack_app_id": slack_app_id,
                    },
                )
                triggered += 1

        logger.info(f"Triggered sync for {triggered} (app, workspace) pairs")
        return {"status": "completed", "workspaces_triggered": triggered}


@app.task(name=SYNC_SLACK_WORKSPACE)
@tracked_task
def sync_slack_workspace(
    workspace_id: str, slack_app_id: int
) -> dict[str, Any]:
    """
    Sync a single Slack workspace under a specific SlackApp.

    - Get valid credentials for (slack_app_id, workspace_id)
    - Sync channels list
    - Build user cache for mention resolution
    - Trigger channel syncs for channels with collection enabled

    ``slack_app_id`` scopes the credential lookup and propagates to all
    enqueued downstream tasks. Two SlackApps can legitimately share a
    workspace (design doc §7 decision 5), so the pair is the unit of
    sync work.
    """
    logger.info(f"Syncing Slack workspace {workspace_id}")

    with make_session() as session:
        workspace = session.get(SlackWorkspace, workspace_id)
        if not workspace:
            return {"status": "error", "error": "Workspace not found"}

        # Get valid credentials for this workspace
        credentials = get_workspace_credentials(session, workspace_id, slack_app_id)
        if not credentials:
            workspace.record_sync("No valid credentials - users need to re-authorize")
            session.commit()
            return {"status": "error", "error": "No valid credentials"}

        access_token = credentials.access_token
        if not access_token:
            workspace.record_sync("No access token")
            session.commit()
            return {"status": "error", "error": "No access token"}

        try:
            with slack_client_for(credentials) as client:
                # Test token and get workspace info
                try:
                    auth_response = client.call("auth.test")
                    workspace.name = auth_response.get("team", workspace.name)
                except SlackAPIError as e:
                    if e.error in ("token_expired", "invalid_auth", "token_revoked"):
                        workspace.record_sync(f"Token invalid: {e.error}")
                        session.commit()
                        return {"status": "error", "error": e.error}
                    raise

                # Fetch users once for both channel resolution and person sync
                users_list = list(iter_users(client))
                users_by_id = {
                    u["id"]: (
                        u.get("profile", {}).get("display_name")
                        or u.get("profile", {}).get("real_name")
                        or u.get("name")
                        or u["id"]
                    )
                    for u in users_list
                    if u.get("id")
                }

                # Sync channels (pass pre-built user cache)
                channels_synced = sync_workspace_channels(
                    client, workspace, session, users_by_id, credentials.user_id
                )

                people_result = sync_slack_users_to_people(session, workspace_id, users_list)
                logger.info(
                    f"People sync: {people_result['matched']} matched, "
                    f"{people_result['skipped']} skipped"
                )

                # Update sync status
                workspace.last_sync_at = datetime.now(timezone.utc)
                workspace.record_sync(None)
                session.commit()

                # Trigger channel syncs for enabled channels (skip if already syncing)
                channels_triggered = 0
                channels_skipped = 0
                for channel in workspace.channels:
                    if channel.should_collect and not channel.is_archived:
                        if is_channel_sync_locked(channel.id):
                            channels_skipped += 1
                            continue
                        app.send_task(
                            SYNC_SLACK_CHANNEL,
                            kwargs={
                                "channel_id": channel.id,
                                "slack_app_id": slack_app_id,
                            },
                        )
                        channels_triggered += 1

                if channels_skipped:
                    logger.info(f"Skipped {channels_skipped} channels (already syncing)")

                return {
                    "status": "completed",
                    "workspace_id": workspace_id,
                    "channels_synced": channels_synced,
                    "channels_triggered": channels_triggered,
                    "people_matched": people_result["matched"],
                }

        except SlackAPIError as e:
            workspace.record_sync(e)
            session.commit()
            logger.exception(f"Slack API error syncing workspace {workspace_id}")
            return {"status": "error", "error": str(e)}
        except Exception as e:
            workspace.record_sync(e)
            session.commit()
            logger.exception(f"Unexpected error syncing workspace {workspace_id}")
            return {"status": "error", "error": str(e)}


def sync_workspace_channels(
    client: SlackClient,
    workspace: SlackWorkspace,
    session,
    users_by_id: dict[str, str],
    member_id: int,
) -> int:
    """Sync channels from Slack workspace to database.

    Args:
        client: SlackClient instance
        workspace: SlackWorkspace to sync channels for
        session: Database session
        users_by_id: Pre-built mapping of Slack user IDs to display names (for DM resolution)
        member_id: The user whose token `client` uses; the DMs and private channels
            it lists are recorded as theirs
    """
    synced = 0
    member_of: set[str] = set()

    for channel in iter_channels(client):
        channel_id = channel.get("id")
        if not channel_id:
            continue

        ch_type = get_channel_type(channel)

        # Get channel name - DMs need user name resolution
        name: str
        if channel.get("is_im"):
            user_id = channel.get("user")
            name = users_by_id.get(user_id, user_id) if user_id else channel_id  # pyright: ignore[reportAssignmentType]
        else:
            name = channel.get("name") or channel_id

        slack_channel = session.get(SlackChannel, channel_id)
        if not slack_channel:
            # Another app in the workspace may be adding the same channel.
            slack_channel, _ = add_or_find(
                session,
                SlackChannel(id=channel_id, workspace_id=workspace.id, name=name, channel_type=ch_type),
                lambda: session.get(SlackChannel, channel_id),
            )
        if slack_channel.workspace_id != workspace.id:
            logger.info(f"Slack channel {channel_id} belongs to another workspace; skipped")
            continue

        slack_channel.name = name
        slack_channel.channel_type = ch_type
        slack_channel.is_private = channel.get("is_private", False)
        slack_channel.is_archived = channel.get("is_archived", False)
        session.add(slack_channel)
        if not is_public_channel(slack_channel):
            member_of.add(channel_id)

        synced += 1

    session.flush()
    record_channel_members(session, workspace.id, member_id, member_of)
    session.commit()
    return synced


def build_user_cache(client: SlackClient) -> dict[str, str]:
    """Build user ID -> display name cache from Slack API.

    Returns a dict mapping Slack user IDs to their best display name.
    """
    users_by_id: dict[str, str] = {}

    for member in iter_users(client):
        user_id = member.get("id")
        if not user_id:
            continue

        profile = member.get("profile", {})
        # Prefer display_name, then real_name, then username
        name = (
            profile.get("display_name")
            or profile.get("real_name")
            or member.get("name")
            or user_id
        )
        users_by_id[user_id] = name

    return users_by_id


@app.task(name=SYNC_SLACK_CHANNEL)
@tracked_task
def sync_slack_channel(
    channel_id: str, slack_app_id: int
) -> dict[str, Any]:
    """
    Sync messages from a Slack channel under a specific SlackApp.

    Stores the channel's messages newer than its ``last_message_ts`` cursor,
    oldest first and each with its thread replies, moving the cursor past a
    message once it is stored or deliberately skipped, then the replies posted
    since under recent threads it had passed. A failed sync resumes
    from the last stored message; one out of time queues its continuation.
    A Redis lock keeps syncs of one channel apart.
    """
    # Try to acquire lock - skip if another sync is already running.
    # Release happens automatically on context-manager exit, with an
    # ownership-checked Lua script (no plain `client.delete()` race).
    with channel_sync_lock(channel_id) as lock:
        if lock is None:
            logger.info(
                f"Skipping channel {channel_id} - sync already in progress"
            )
            return {"status": "skipped", "reason": "sync_in_progress"}

        logger.info(f"Syncing Slack channel {channel_id}")
        return _sync_slack_channel_impl(channel_id, slack_app_id, lock)


def _sync_slack_channel_impl(channel_id: str, slack_app_id: int, lock: Lock) -> dict[str, Any]:
    """Implementation of channel sync (called with lock held)."""
    # Slack calls can outlast Postgres' idle_in_transaction_session_timeout,
    # so no session stays open across them.
    with make_session() as session:
        channel = session.get(SlackChannel, channel_id)
        if not channel:
            return {"status": "error", "error": "Channel not found"}
        workspace_id = channel.workspace_id
        cursor = channel.last_message_ts
        credentials = get_workspace_credentials(session, workspace_id, slack_app_id)
        if not credentials or not credentials.access_token:
            return {"status": "error", "error": "No valid workspace credentials"}
        try:
            client = slack_client_for(credentials)
        except SlackAPIError as e:
            return {"status": "error", "error": str(e)}

    sync = ChannelHistorySync(
        channel_id=channel_id,
        workspace_id=workspace_id,
        slack_app_id=slack_app_id,
        client=client,
        lock=lock,
        cursor=cursor,
        deadline=time.monotonic() + CHANNEL_SYNC_BUDGET_SECONDS,
    )
    try:
        with client:
            finished = sync.run()
    except SlackAPIError as e:
        return {"status": "error", "error": str(e), "messages_read": sync.read}
    except ChannelSyncInterrupted:
        logger.warning(f"Slack channel {channel_id}: sync stopped, its lock expired or another sync moved its cursor")
        return {"status": "error", "error": "sync_interrupted", "messages_read": sync.read}

    if not finished:
        app.send_task(
            SYNC_SLACK_CHANNEL,
            kwargs={"channel_id": channel_id, "slack_app_id": slack_app_id},
            countdown=CHANNEL_SYNC_CONTINUE_AFTER_SECONDS,
        )
        return {"status": "continuing", "channel_id": channel_id, "messages_read": sync.read}
    return {"status": "completed", "channel_id": channel_id, "messages_read": sync.read}


class ChannelSyncInterrupted(Exception):
    """The channel's sync lock expired, or another sync moved its cursor."""


@dataclass
class ChannelHistorySync:
    """One turn of storing a channel's history, oldest first, from its cursor on.

    The cursor moves past a message once it and its thread's replies are
    stored or deliberately skipped. History never lists replies posted later
    under a message the cursor has passed, so each sync's last step reads
    them from the threads started within ``SLACK_THREAD_LOOKBACK_DAYS``.
    """

    channel_id: str
    workspace_id: str
    slack_app_id: int
    client: SlackClient
    lock: Lock
    cursor: str | None
    deadline: float
    advanced: bool = False
    read: int = 0

    def out_of_time(self) -> bool:
        # Every turn moves the cursor at least once, so no window or thread
        # too slow for one budget can stall the channel.
        return self.advanced and time.monotonic() > self.deadline

    def run(self) -> bool:
        """Store the history up to now; False when out of time first."""
        # Without a cursor the whole history is one window, so an empty or
        # small channel costs a single call.
        started_at = self.cursor
        position = self.cursor or "0"
        span = float(HISTORY_WINDOW_SECONDS) if self.cursor else float("inf")
        while not self.out_of_time():
            now = time.time()
            latest = min(float(position) + span, now)
            page = self.window(position, latest)
            if page is None:
                span = (latest - float(position)) / 2
                continue
            for message in page:
                if self.out_of_time() or not self.store_with_replies(message):
                    return False
                self.advance(message["ts"])
            if latest >= now:
                return self.catch_up_threads(started_at)
            span = span * 2 if len(page) < HISTORY_PAGE_SIZE // 4 else span
            position = f"{latest:.6f}"
        return False

    def window(self, oldest: str, latest: float) -> list[dict] | None:
        """The messages after ``oldest`` up to ``latest``, oldest first; None
        when they overflow a page and the window can still shrink."""
        # One more than a page fits the overflow probe in a single call.
        listing = iter_messages(
            self.client, self.channel_id, oldest=oldest, latest=f"{latest:.6f}", inclusive=True, limit=HISTORY_PAGE_SIZE + 1
        )
        shrinkable = latest - float(oldest) > MIN_HISTORY_WINDOW_SECONDS
        messages = list(islice(listing, HISTORY_PAGE_SIZE + 1) if shrinkable else listing)
        if shrinkable and len(messages) > HISTORY_PAGE_SIZE:
            return None
        newer = [m for m in messages if m.get("ts") and float(m["ts"]) > float(oldest)]
        return sorted(newer, key=lambda m: float(m["ts"]))

    def catch_up_threads(self, until: str | None) -> bool:
        """Store the replies posted since they were last read under threads
        started within the lookback, up to ``until``; False when out of time first."""
        # Threads after ``until`` were just read whole by this turn.
        oldest = time.time() - settings.SLACK_THREAD_LOOKBACK_DAYS * 86400
        if until is None or float(until) < oldest:
            return True
        listing = iter_messages(
            self.client, self.channel_id, oldest=f"{oldest:.6f}", latest=until, inclusive=True, limit=HISTORY_PAGE_SIZE
        )
        latest_replies = {m["ts"]: m["latest_reply"] for m in listing if m.get("latest_reply")}
        newest_stored = newest_stored_replies(self.channel_id, list(latest_replies))
        for thread_ts, latest_reply in latest_replies.items():
            stored = newest_stored.get(thread_ts)
            if stored and float(stored) >= float(latest_reply):
                continue
            if self.out_of_time() or not self.store_replies(thread_ts, after=stored):
                return False
        return True

    def store_with_replies(self, message: dict) -> bool:
        """Store a message and its thread's replies; False when out of time among the replies."""
        self.store(message)
        return not message.get("reply_count") or self.store_replies(message["ts"])

    def store_replies(self, thread_ts: str, after: str | None = None) -> bool:
        """Store a thread's replies after ``after``; False when out of time among them."""
        try:
            for reply in iter_thread_replies(self.client, self.channel_id, thread_ts, oldest=after):
                if self.out_of_time():
                    return False
                if reply.get("ts"):
                    self.store(reply, thread_ts=thread_ts)
        except SlackAPIError as e:
            if e.error != "thread_not_found":
                raise
            logger.info(f"Slack thread {thread_ts} in {self.channel_id} is gone; no replies to store")
        return True

    def store(self, message: dict, thread_ts: str | None = None) -> None:
        # A first thread can take longer than the lock's TTL, so every
        # message renews it, not just each move of the cursor.
        if not self.lock.extend():
            raise ChannelSyncInterrupted(self.channel_id)
        self.read += 1
        redis_client = get_redis()
        key = message_failures_key(self.channel_id, message["ts"])
        pipe = redis_client.pipeline()
        pipe.incr(key)
        pipe.expire(key, MESSAGE_FAILURE_TTL_SECONDS)
        attempt, _ = pipe.execute()
        if int(attempt) > MESSAGE_FAILURE_LIMIT:
            redis_client.delete(key)
            error = f"Slack message {message['ts']} in channel {self.channel_id} failed {MESSAGE_FAILURE_LIMIT} times; skipped"
            logger.error(error)
            record_workspace_sync_error(self.workspace_id, error)
            return
        try:
            store_history_message(message, self.workspace_id, self.channel_id, self.slack_app_id, thread_ts)
        except CONNECTION_ERRORS:
            redis_client.decr(key)
            raise
        redis_client.delete(key)

    def advance(self, message_ts: str) -> None:
        if not set_channel_cursor(self.channel_id, self.cursor, message_ts):
            raise ChannelSyncInterrupted(self.channel_id)
        self.cursor, self.advanced = message_ts, True


def newest_stored_replies(channel_id: str, thread_timestamps: list[str]) -> dict[str, str]:
    """The newest stored reply of each of these threads that has one."""
    if not thread_timestamps:
        return {}
    with make_session() as session:
        rows = (
            session.query(SlackMessage.thread_ts, func.max(SlackMessage.message_ts))
            .filter(
                SlackMessage.channel_id == channel_id,
                SlackMessage.thread_ts.in_(thread_timestamps),
                SlackMessage.message_ts != SlackMessage.thread_ts,
            )
            .group_by(SlackMessage.thread_ts)
        )
        return {thread_ts: ts for thread_ts, ts in rows}


def message_failures_key(channel_id: str, message_ts: str) -> str:
    """Redis key counting the attempts to store a message that did not succeed."""
    return f"slack_message_failures:{channel_id}:{message_ts}"


def record_workspace_sync_error(workspace_id: str, error: str) -> None:
    with make_session() as session:
        if workspace := session.get(SlackWorkspace, workspace_id):
            workspace.record_sync(error)


def set_channel_cursor(channel_id: str, expected: str | None, message_ts: str | None) -> bool:
    """Move a channel's cursor from ``expected`` to ``message_ts``; False when it was elsewhere."""
    with make_session() as session:
        moved = (
            session.query(SlackChannel)
            .filter(SlackChannel.id == channel_id, SlackChannel.last_message_ts.is_not_distinct_from(expected))
            .update({SlackChannel.last_message_ts: message_ts}, synchronize_session=False)
        )
    return moved == 1


class MessageFields(TypedDict):
    """A message as Slack's API returns it, in store_slack_message's arguments."""

    message_ts: str
    author_id: str | None
    content: str
    thread_ts: str | None
    reply_count: int | None
    subtype: str | None
    edited_ts: str | None
    reactions: list[dict] | None
    files: list[dict] | None


class StoredMessage(TypedDict):
    """Everything store_slack_message hands its insert and merge helpers."""

    workspace_id: str
    channel_id: str
    message_ts: str
    author_id: str
    content: str
    thread_ts: str | None
    reply_count: int | None
    subtype: str | None
    edited_ts: str | None
    reactions: Reactions | None
    files: list[dict] | None
    slack_app_id: int
    polled: bool


def message_fields(msg: dict, thread_ts: str | None = None) -> MessageFields:
    """store_slack_message's message arguments for a message as Slack's API returns it."""
    return {
        "message_ts": msg["ts"],
        "author_id": msg.get("user"),
        "content": msg.get("text", ""),
        "thread_ts": thread_ts or msg.get("thread_ts"),
        "reply_count": msg.get("reply_count"),
        "subtype": msg.get("subtype"),
        "edited_ts": msg.get("edited", {}).get("ts"),
        "reactions": msg.get("reactions"),
        "files": msg.get("files"),
    }


def store_history_message(
    msg: dict, workspace_id: str, channel_id: str, slack_app_id: int, thread_ts: str | None = None
) -> dict[str, Any]:
    """Store a message read with the app's own token, unless it is of a kind not collected."""
    subtype = msg.get("subtype")
    if subtype in SKIPPED_SUBTYPES:
        return {"status": "skipped", "reason": subtype}
    result = store_slack_message(
        workspace_id=workspace_id,
        channel_id=channel_id,
        slack_app_id=slack_app_id,
        polled=True,
        **message_fields(msg, thread_ts),
    )
    if "slackmessage_id" in result and result["status"] not in ("already_exists", "updated"):
        check_push_missed(channel_id, slack_app_id, msg["ts"])
    return result


def slack_time(ts: str) -> datetime:
    return datetime.fromtimestamp(float(ts), timezone.utc)


def check_push_missed(channel_id: str, slack_app_id: int, message_ts: str) -> None:
    """A poll just stored this message: record a miss if the app's events should have brought it."""
    with make_session() as session:
        channel = session.get(SlackChannel, channel_id)
        app = session.get(SlackApp, slack_app_id)
        if not channel or not app or not app.last_event_at:
            return
        if not push_overdue(slack_time(message_ts), channel.push_since):
            return
        # Push isn't reaching this channel (bot removed, event unsubscribed), so
        # it stops counting as covered and can't re-flag the app every poll.
        # The next message push delivers here covers it again.
        owner_id, name = app.created_by_user_id, app.name
        channel.push_since = None
        session.commit()
    record_push_miss(SlackApp, slack_app_id, owner_id, f"Slack app {name}")


def mark_channel_pushed(channel_id: str) -> None:
    with make_session() as session:
        session.query(SlackChannel).filter(
            SlackChannel.id == channel_id, SlackChannel.push_since.is_(None)
        ).update({SlackChannel.push_since: datetime.now(timezone.utc)}, synchronize_session=False)


def ensure_slack_channel(workspace_id: str, channel_id: str) -> bool:
    """Ensure a SlackChannel row exists for ``(workspace_id, channel_id)``;
    False when the channel id belongs to another workspace.

    Commits in its own transaction so the channel row survives even if the
    caller's main transaction later rolls back (e.g. on an IntegrityError race
    when inserting a SlackMessage). Tolerates concurrent inserts by another
    worker.
    """
    with make_session() as session:
        if existing := session.get(SlackChannel, channel_id):
            return existing.workspace_id == workspace_id
        try:
            channel = SlackChannel(
                id=channel_id,
                workspace_id=workspace_id,
                name=channel_id,
                channel_type="channel",
            )
            session.add(channel)
            session.flush()
        except IntegrityError:
            # Another worker inserted the same channel row concurrently.
            session.rollback()
            logger.debug(
                f"SlackChannel {channel_id} concurrently created by another worker"
            )
    return True


def _maybe_update_content(existing: SlackMessage, content: str) -> bool:
    """Overwrite ``existing.content`` iff it differs. Returns True on change."""
    if existing.content == content:
        return False
    existing.content = content
    return True


def merge_slack_message_state(
    existing: SlackMessage,
    content: str,
    edited_ts: str | None,
    reactions: Reactions | None,
    files: list[dict] | None,
) -> bool:
    """Apply incoming Slack message data onto an existing row.

    Every copy is a read of Slack's current state (a poll or a push read-back),
    and reads can be stored out of order, so the latest edit wins:

    * Both ``edited_ts`` are None → incoming content is taken if it differs.
    * Incoming has no ``edited_ts`` and existing does → incoming was read before
      the edit: stale, no change.
    * Existing has no ``edited_ts`` and incoming does → overwrite both content
      and ``edited_ts``.
    * Both have ``edited_ts`` → newer wins; equal/older is a no-op for content.

    Reactions and files: message payloads carry the full current lists, so
    incoming replaces stored when provided.

    Returns True iff ``existing.content`` changed (caller may need to re-embed).
    """
    if reactions is not None:
        existing.reactions = reactions
    if files is not None:
        existing.files = files

    existing_edited_ts = existing.edited_ts

    if edited_ts is None:
        return existing_edited_ts is None and _maybe_update_content(existing, content)

    # Existing has no edited_ts but incoming does: normal "edit after original"
    # flow — adopt the new edited_ts and overwrite content.
    if existing_edited_ts is None:
        existing.edited_ts = edited_ts
        return _maybe_update_content(existing, content)

    # Both have edited_ts. Compare numerically — Slack timestamps are
    # decimal strings ("<seconds>.<microseconds>"); float() avoids the
    # lexicographic-vs-numeric pitfall if the integer-seconds part ever
    # gains a digit (year 2286). Newer wins; equal/older is a no-op.
    if float(edited_ts) > float(existing_edited_ts):
        existing.edited_ts = edited_ts
        return _maybe_update_content(existing, content)

    # Stale or duplicate edit — no change.
    return False


class MessageId(NamedTuple):
    workspace_id: str
    channel_id: str
    message_ts: str


def message_id(msg: StoredMessage) -> MessageId:
    return MessageId(msg["workspace_id"], msg["channel_id"], msg["message_ts"])


def _get_existing_slack_message(session, key: MessageId) -> SlackMessage | None:
    return (
        session.query(SlackMessage)
        .filter(
            SlackMessage.message_ts == key.message_ts,
            SlackMessage.workspace_id == key.workspace_id,
            SlackMessage.channel_id == key.channel_id,
        )
        .first()
    )


def polled_backfill(message: SlackMessage, polled: bool) -> bool:
    """Pushes are live however long they waited; a poll found history if the
    message's last edit, else its sending, is old."""
    return polled and is_backfill(slack_time(message.edited_ts or message.message_ts))


def _reembed_existing_message(session, message: SlackMessage, polled: bool) -> dict[str, Any]:
    """Re-embed an existing SlackMessage whose content was just updated."""
    clear_item_chunks(message, session)
    result = process_content_item(message, session, backfill=polled_backfill(message, polled))
    result["status"] = "updated"
    return result


def _link_author_person(session, message: SlackMessage, workspace_id: str) -> None:
    """Link ``message`` to a Person record matching the Slack author, if any."""
    if not message.author_id:
        return
    person = find_person_by_slack_id(session, workspace_id, message.author_id)
    if person and person not in message.people:
        message.people.append(person)


def slack_access(session, workspace_id: str, slack_app_id) -> tuple[str | None, str | None, dict[str, str]]:
    """The app's access token, its API base URL and the workspace's user names. Commits
    first: fetching the user list can outlast Postgres' idle_in_transaction_session_timeout,
    which would kill the connection."""
    credentials = get_workspace_credentials(session, workspace_id, slack_app_id)
    access_token = credentials.access_token if credentials else None
    api_base_url = None
    if credentials and access_token:
        with contextlib.suppress(SlackAPIError):
            api_base_url = slack_api_base_url(credentials.slack_app)
    session.commit()
    if not (api_base_url and access_token):
        return access_token, api_base_url, {}
    return access_token, api_base_url, get_cached_user_mapping(workspace_id, access_token, api_base_url)


def resolved(content: str, users_by_id: dict[str, str]) -> str | None:
    """`content` with mentions, channel refs and links resolved; None when that changes nothing."""
    text = resolve_mentions(content, users_by_id)
    return text if text != content else None


def _apply_merge(session, existing: SlackMessage, msg_kwargs: StoredMessage) -> dict[str, Any]:
    """Merge incoming data into ``existing``; re-embed if content changed.

    The data was read from Slack with the app's own token, so any app that can
    read the message may update it. The storing app, whose token confirms
    pushed deletes, stays the first one; a row whose storing app is gone is
    taken over only by an app of the workspace's owner.
    """
    app_id = msg_kwargs["slack_app_id"]
    users_by_id: dict[str, str] = {}
    if msg_kwargs["content"] != existing.content:
        _, _, users_by_id = slack_access(session, msg_kwargs["workspace_id"], app_id)
    if existing.slack_app_id is None and app_id in workspace_owner_app_ids(session, msg_kwargs["workspace_id"]):
        existing.slack_app_id = app_id
    content_changed = merge_slack_message_state(
        existing,
        msg_kwargs["content"],
        msg_kwargs["edited_ts"],
        msg_kwargs["reactions"],
        msg_kwargs["files"],
    )
    _link_author_person(session, existing, msg_kwargs["workspace_id"])

    if content_changed:
        existing.resolved_content = resolved(existing.content or "", users_by_id)
        return _reembed_existing_message(session, existing, msg_kwargs["polled"])

    return {
        "status": "already_exists",
        "message_ts": existing.message_ts,
        "slackmessage_id": existing.id,
    }


SLACK_FILES_HOST = "files.slack.com"


def download_message_images(
    files: list[dict],
    access_token: str,
    message_ts: str,
    workspace_id: str,
    api_base_url: str,
) -> list[str]:
    """Download image attachments for a Slack message; returns relative paths.

    File URLs come from the event, so the token is only sent to Slack's file
    host or the host of the issuing app's own API.
    """
    headers = {"Authorization": f"Bearer {access_token}"}
    token_hosts = {SLACK_FILES_HOST, urlparse(api_base_url).hostname}
    saved: list[str] = []
    for file_info in files:
        if not file_info.get("mimetype", "").startswith("image/"):
            continue
        url = file_info.get("url_private_download") or file_info.get("url_private")
        if not url or urlparse(url).hostname not in token_hosts:
            continue
        path = download_slack_file(url, headers, message_ts, workspace_id)
        if path:
            saved.append(path)
    return saved


def _build_slack_message(msg_kwargs: StoredMessage, author_name: str | None,
                        resolved_content: str | None, saved_images: list) -> SlackMessage:
    """Construct a fresh SlackMessage ORM object (not yet added to a session)."""
    workspace_id = msg_kwargs["workspace_id"]
    channel_id = msg_kwargs["channel_id"]
    message_ts = msg_kwargs["message_ts"]
    content = msg_kwargs["content"]

    # Content hash deliberately includes content so edits hash differently.
    # Row identity is (message_ts, workspace_id, channel_id) — see unique index.
    content_hash = hashlib.sha256(
        f"{workspace_id}:{channel_id}:{message_ts}:{content}".encode()
    ).digest()

    return SlackMessage(
        slack_app_id=msg_kwargs["slack_app_id"],
        modality="message",
        sha256=content_hash,
        content=content,
        message_ts=message_ts,
        channel_id=channel_id,
        workspace_id=workspace_id,
        author_id=msg_kwargs["author_id"],
        author_name=author_name,
        thread_ts=msg_kwargs["thread_ts"],
        reply_count=msg_kwargs["reply_count"],
        message_type=msg_kwargs["subtype"] or "message",
        edited_ts=msg_kwargs["edited_ts"],
        reactions=msg_kwargs["reactions"],
        files=msg_kwargs["files"],
        resolved_content=resolved_content,
        images=saved_images or None,
    )


def _insert_new_slack_message(session, msg_kwargs: StoredMessage) -> dict[str, Any]:
    """Insert a brand-new SlackMessage. May raise IntegrityError on race."""
    workspace_id = msg_kwargs["workspace_id"]
    message_ts = msg_kwargs["message_ts"]
    content = msg_kwargs["content"]
    author_id = msg_kwargs["author_id"]
    slack_app_id = msg_kwargs["slack_app_id"]

    access_token, api_base_url, users_by_id = slack_access(session, workspace_id, slack_app_id)
    resolved_content = resolved(content, users_by_id)
    author_name = users_by_id.get(author_id) if author_id else None

    saved_images: list[str] = []
    if msg_kwargs["files"] and api_base_url and access_token:
        saved_images = download_message_images(
            msg_kwargs["files"], access_token, message_ts, workspace_id, api_base_url=api_base_url
        )

    message = _build_slack_message(msg_kwargs, author_name, resolved_content, saved_images)
    _link_author_person(session, message, workspace_id)
    return process_content_item(message, session, backfill=polled_backfill(message, msg_kwargs["polled"]))


def _try_add_slack_message(msg_kwargs: StoredMessage) -> dict[str, Any] | None:
    """First attempt: insert or merge in a single session.

    Returns the result dict on success, or None if a race was detected and
    the caller should re-fetch in a fresh session and merge.
    """
    try:
        with make_session() as session:
            existing = _get_existing_slack_message(session, message_id(msg_kwargs))
            if existing:
                return _apply_merge(session, existing, msg_kwargs)
            return _insert_new_slack_message(session, msg_kwargs)
    except IntegrityError:
        logger.info(
            f"Race on SlackMessage ({msg_kwargs['workspace_id']}, "
            f"{msg_kwargs['channel_id']}, {msg_kwargs['message_ts']}); "
            f"will merge from a fresh session"
        )
        return None


class SlackMessageNotStored(Exception):
    pass


def _merge_after_race(msg_kwargs: StoredMessage) -> dict[str, Any]:
    """Race recovery path: re-fetch the existing row in a fresh session and merge."""
    with make_session() as session:
        existing = _get_existing_slack_message(session, message_id(msg_kwargs))
        if not existing:
            # IntegrityError raised but no row visible — likely the winner's
            # transaction hasn't committed yet, or a different constraint failed.
            raise SlackMessageNotStored(
                f"IntegrityError raced but no SlackMessage row visible for "
                f"({msg_kwargs['workspace_id']}, {msg_kwargs['channel_id']}, "
                f"{msg_kwargs['message_ts']})"
            )
        return _apply_merge(session, existing, msg_kwargs)


def store_slack_message(
    workspace_id: str,
    channel_id: str,
    message_ts: str,
    author_id: str | None,
    content: str,
    slack_app_id: int,
    thread_ts: str | None = None,
    reply_count: int | None = None,
    subtype: str | None = None,
    edited_ts: str | None = None,
    reactions: list[dict] | None = None,
    files: list[dict] | None = None,
    polled: bool = False,
) -> dict[str, Any]:
    """Add or merge a Slack message in the database.

    The fields must be as Slack's API returned them to ``slack_app_id``'s own
    token: a history sync (``polled``) or a pushed event read back.

    On the happy path, inserts a new ``SlackMessage`` row and embeds it.
    If a row already exists (or appears mid-flight via a concurrent insert),
    incoming data is merged in using ``merge_slack_message_state`` and the
    embedding is regenerated when content changes.

    ``slack_app_id`` scopes credential lookup so the right Slack token is
    used to resolve mentions and download files.
    """
    logger.debug(f"Adding Slack message {message_ts} from channel {channel_id}")

    if not author_id:
        # Skip messages without an author (system messages, etc.)
        return {"status": "skipped", "reason": "no_author"}
    if not is_slack_ts(message_ts) or (thread_ts is not None and not is_slack_ts(thread_ts)):
        logger.info(f"Slack message in channel {channel_id} has a malformed timestamp; ignored")
        return {"status": "skipped", "reason": "malformed_ts"}

    # Channel auto-create commits independently so it survives a later
    # IntegrityError race on the message insert (B-pre-1).
    if not ensure_slack_channel(workspace_id, channel_id):
        logger.info(f"Slack channel {channel_id} belongs to another workspace; message ignored")
        return {"status": "skipped", "reason": "channel_in_another_workspace"}
    if not polled:
        mark_channel_pushed(channel_id)

    msg_kwargs: StoredMessage = {
        "workspace_id": workspace_id,
        "channel_id": channel_id,
        "message_ts": message_ts,
        "author_id": author_id,
        "content": content,
        "thread_ts": thread_ts,
        "reply_count": reply_count,
        "subtype": subtype,
        "edited_ts": edited_ts,
        "reactions": slack_reactions(reactions),
        "files": files,
        "slack_app_id": slack_app_id,
        "polled": polled,
    }

    result = _try_add_slack_message(msg_kwargs)
    if result is not None:
        return result

    # Race detected — re-fetch and merge in a fresh session.
    return _merge_after_race(msg_kwargs)


def find_message(client: SlackClient, channel_id: str, message_ts: str, thread_ts: str | None) -> dict | None:
    """The message at ``message_ts`` as the client's token sees it, or None."""
    window = {"channel": channel_id, "oldest": message_ts, "latest": message_ts, "inclusive": "true"}
    if thread_ts and thread_ts != message_ts:
        # A reply listing always starts with the thread's parent.
        listing = client.call("conversations.replies", ts=thread_ts, limit=2, **window)
    else:
        listing = client.call("conversations.history", limit=1, **window)
    return next((m for m in listing.get("messages", []) if m.get("ts") == message_ts), None)


def ts_key(ts: str) -> tuple[int, int]:
    """A Slack timestamp as a sortable key, without float rounding."""
    seconds, _, micros = ts.partition(".")
    return int(seconds), int(micros or 0)


def older_message(client: SlackClient, channel_id: str, message_ts: str, thread_ts: str | None) -> dict | None:
    """A message older than ``message_ts`` in its channel or thread that the client's
    token can read, or None. Finding one shows Slack's history window still reaches
    back past ``message_ts``, so the message's absence means it was deleted."""
    if thread_ts and thread_ts != message_ts:
        listing = client.call("conversations.replies", channel=channel_id, ts=thread_ts, limit=1)
    else:
        listing = client.call(
            "conversations.history", channel=channel_id, latest=message_ts, inclusive="false", limit=1
        )
    older = (m for m in listing.get("messages", []) if ts_key(m.get("ts", message_ts)) < ts_key(message_ts))
    return next(older, None)


# Slack errors that say "not now" rather than "this app can't read that".
TRANSIENT_SLACK_ERRORS = frozenset(
    {"ratelimited", "internal_error", "fatal_error", "service_unavailable", "request_timeout"}
)
PUSH_READ_BACK_RETRIES = 5
PUSH_READ_BACK_DELAY = 60  # seconds, times the attempt number


class PushedMessageUnread(Exception):
    """Slack couldn't serve the read-back of a pushed message just now."""


class ReadBack(NamedTuple):
    """What a push names (a message or a channel) as the pushing app's own token
    reads it. ``readable`` is False when that token can't read the channel or
    thread; ``found`` is None when it can but Slack has no such object."""

    readable: bool
    found: dict | None


UNREADABLE = ReadBack(readable=False, found=None)


def read_as_app(
    workspace_id: str,
    channel_id: str,
    slack_app_id: int,
    read: Callable[[SlackClient], dict | None],
    rate_limit_retries: int = MAX_RATE_LIMIT_RETRIES,
) -> ReadBack:
    """Run ``read`` against Slack with the app's own token for the workspace.
    PushedMessageUnread when Slack is rate limiting or failing, so the push is
    retried instead of dropped; ``rate_limit_retries`` is how often a rate-limited
    call waits in this task first."""
    with make_session() as session:
        credentials = get_workspace_credentials(session, workspace_id, slack_app_id)
        if not credentials or not credentials.access_token:
            return UNREADABLE
        try:
            client = slack_client_for(credentials, rate_limit_retries)
        except SlackAPIError:
            return UNREADABLE
    try:
        with client:
            return ReadBack(readable=True, found=read(client))
    except (httpx.TransportError, json.JSONDecodeError) as e:
        # A JSONDecodeError is Slack's edge answering with an HTML error page.
        raise PushedMessageUnread(type(e).__name__) from e
    except SlackAPIError as e:
        if e.error in TRANSIENT_SLACK_ERRORS:
            raise PushedMessageUnread(e.error) from e
        logger.info(f"Slack app {slack_app_id} can't read channel {channel_id}: {e.error}")
        return UNREADABLE


def read_back(
    workspace_id: str,
    channel_id: str,
    message_ts: str,
    thread_ts: str | None,
    slack_app_id: int,
    rate_limit_retries: int = MAX_RATE_LIMIT_RETRIES,
) -> ReadBack:
    """Read the message a push names back with the app's token."""
    return read_as_app(
        workspace_id,
        channel_id,
        slack_app_id,
        lambda client: find_message(client, channel_id, message_ts, thread_ts),
        rate_limit_retries,
    )


def read_pushed_message(
    workspace_id: str, channel_id: str, message_ts: str, thread_ts: str | None, slack_app_id: int
) -> dict | None:
    """The pushed message read back with the pushing app's own token; None
    when that app can't read it or Slack has no such message."""
    return read_back(workspace_id, channel_id, message_ts, thread_ts, slack_app_id).found


def stored_thread_ts(workspace_id: str, channel_id: str, message_ts: str) -> tuple[bool, str | None]:
    """Whether the message is stored, and the thread it is a reply in."""
    with make_session() as session:
        message = _get_existing_slack_message(session, MessageId(workspace_id, channel_id, message_ts))
        return message is not None, message and message.thread_ts


def same_owner(session, app_id: int, other_app_id: int | None) -> bool:
    """Whether both apps belong to one user (or are the same app)."""
    if other_app_id is None or app_id == other_app_id:
        return app_id == other_app_id
    owners = {
        row[0] for row in session.query(SlackApp.created_by_user_id).filter(SlackApp.id.in_([app_id, other_app_id]))
    }
    return len(owners) == 1 and None not in owners


def workspace_owner_app_ids(session, workspace_id: str) -> list[int]:
    """Apps created by the workspace's owner that hold a usable credential for it, oldest credential first."""
    workspace = session.get(SlackWorkspace, workspace_id)
    owner_id = workspace.owner_id if workspace else None
    if owner_id is None:
        return []
    credentials = (
        session.query(SlackUserCredentials)
        .join(SlackApp, SlackApp.id == SlackUserCredentials.slack_app_id)
        .filter(SlackUserCredentials.workspace_id == workspace_id, SlackApp.created_by_user_id == owner_id)
        .order_by(SlackUserCredentials.id)
    )
    return list(dict.fromkeys(cred.slack_app_id for cred in credentials if cred.is_usable()))


def delete_confirmer(
    workspace_id: str, channel_id: str, message_ts: str, pusher_id: int
) -> tuple[bool, str | None, int | None]:
    """Whether the message is stored, its thread, and the app whose token must
    confirm its deletion: the pusher when it or a sibling app of its owner
    stored the message, else the app that stored it. A message whose storing
    app is gone is confirmed by an app of the workspace's owner, and by none
    (the delete is ignored) when the owner has no usable one. Slack showing a
    message to one app and not another (history limits, missing scopes)
    mustn't let the other app delete it."""
    with make_session() as session:
        message = _get_existing_slack_message(session, MessageId(workspace_id, channel_id, message_ts))
        if message is None:
            return False, None, None
        storer = message.slack_app_id
        if storer is None:
            return True, message.thread_ts, next(iter(workspace_owner_app_ids(session, workspace_id)), None)
        if same_owner(session, pusher_id, storer):
            return True, message.thread_ts, pusher_id
        return True, message.thread_ts, storer


def store_pushed_slack_message(
    workspace_id: str,
    channel_id: str,
    message_ts: str,
    slack_app_id: int,
    author_id: str | None = None,
    thread_ts: str | None = None,
    **pushed_fields: Any,
) -> dict[str, Any]:
    """Apply a pushed message or edit.

    A signed push proves only which app sent it, not what Slack holds. The
    message is read back with the pushing app's own token and stored, or merged
    into the stored row, as Slack returns it: it lands only in channels that
    app can read, with the author and text Slack has. One the app can't read
    is dropped. Only the message's identity is taken from the push; the rest of
    what it claims (``pushed_fields``: content, edit, reactions, files) is not
    stored.
    """
    if not author_id:
        return {"status": "skipped", "reason": "no_author"}
    message = read_pushed_message(workspace_id, channel_id, message_ts, thread_ts, slack_app_id)
    if message is None:
        return {"status": "skipped", "reason": "not_readable"}
    fields = message_fields(message)
    if fields["subtype"] in SKIPPED_SUBTYPES:
        return {"status": "skipped", "reason": fields["subtype"]}
    return store_slack_message(workspace_id=workspace_id, channel_id=channel_id, slack_app_id=slack_app_id, **fields)


@app.task(name=ADD_SLACK_MESSAGE, bind=True, max_retries=PUSH_READ_BACK_RETRIES)
@tracked_task(job_type="add_slack_message")
def add_slack_message(self, **message: Any) -> dict[str, Any]:
    """Apply a pushed message event, retrying while Slack can't serve its read-back."""
    try:
        return store_pushed_slack_message(**message)
    except PushedMessageUnread as e:
        raise self.retry(exc=e, countdown=PUSH_READ_BACK_DELAY * (self.request.retries + 1))


# ---------------------------------------------------------------------------
# Push-event handlers (slack-changes.md §3.6)
# ---------------------------------------------------------------------------


@app.task(name=MARK_SLACK_MESSAGE_DELETED, bind=True, max_retries=PUSH_READ_BACK_RETRIES)
@tracked_task(job_type="mark_slack_message_deleted")
def mark_slack_message_deleted(
    self, workspace_id: str, channel_id: str, message_ts: str, slack_app_id: int
) -> dict[str, Any]:
    """Hard-delete a Slack message in response to a `message_deleted` event.

    The deletion is confirmed first with the token of the app that stored the
    message, the pusher's own when the same user owns both, or the workspace
    owner's when the storing app is gone (``delete_confirmer``): that token must read the channel, and Slack must no
    longer have the message (or only its tombstone). Slack answers the same for a
    message past the workspace's history window as for a deleted one, so when the
    confirming app isn't the pusher's, plain absence counts only if that token
    still reads an older message there. Removes the SlackMessage row, its Chunks
    and its Qdrant points. Message identity is
    ``(workspace_id, channel_id, message_ts)``.

    Confirming with another app's token spends its owner's Slack quota, so the
    pusher gets PUSH_CROSS_TOKEN_READS_PER_MINUTE such reads; past it the delete
    is ignored. Such a read never waits out a rate limit in the task: the push
    is retried later instead.
    """
    stored, thread_ts, confirmer = delete_confirmer(workspace_id, channel_id, message_ts, slack_app_id)
    if not stored:
        logger.info(f"mark_slack_message_deleted: no row for ({workspace_id}, {channel_id}, {message_ts})")
        return {"status": "not_found", "message_ts": message_ts}
    if confirmer is None:
        logger.info(f"No app may confirm the pushed delete of {message_ts} by Slack app {slack_app_id}; ignored")
        return {"status": "ignored", "message_ts": message_ts}
    own_token = confirmer == slack_app_id
    if not own_token and not cross_token_reads_allowed("slack", slack_app_id):
        logger.info(f"Slack app {slack_app_id} is over its cross-token read budget; delete of {message_ts} ignored")
        return {"status": "throttled", "message_ts": message_ts}
    try:
        seen = read_back(
            workspace_id, channel_id, message_ts, thread_ts, confirmer,
            MAX_RATE_LIMIT_RETRIES if own_token else 0,
        )
    except PushedMessageUnread as e:
        raise self.retry(exc=e, countdown=PUSH_READ_BACK_DELAY * (self.request.retries + 1))
    if not seen.readable or (seen.found is not None and seen.found.get("subtype") != "tombstone"):
        logger.info(f"Slack app {slack_app_id} pushed a delete of {message_ts} that Slack doesn't confirm; ignored")
        return {"status": "ignored", "message_ts": message_ts}
    if seen.found is None and not own_token:
        if not cross_token_reads_allowed("slack", slack_app_id):
            logger.info(f"Slack app {slack_app_id} is over its cross-token read budget; delete of {message_ts} ignored")
            return {"status": "throttled", "message_ts": message_ts}
        try:
            earlier = read_as_app(
                workspace_id, channel_id, confirmer,
                lambda client: older_message(client, channel_id, message_ts, thread_ts), 0,
            )
        except PushedMessageUnread as e:
            raise self.retry(exc=e, countdown=PUSH_READ_BACK_DELAY * (self.request.retries + 1))
        if earlier.found is None:
            logger.info(f"Slack app {slack_app_id} pushed a delete of {message_ts} past the history window; ignored")
            return {"status": "ignored", "message_ts": message_ts}

    with make_session() as session:
        message = _get_existing_slack_message(session, MessageId(workspace_id, channel_id, message_ts))
        if message is None:
            return {"status": "not_found", "message_ts": message_ts}
        clear_item_chunks(message, session)
        session.delete(message)
        session.commit()
        return {"status": "deleted", "message_ts": message_ts}


# A reaction can be processed before its message is stored; retry a few
# times, then drop it. History syncs only fetch new messages, so a dropped
# reaction stays missing until that message is next stored in full.
REACTION_RETRIES = 3
REACTION_RETRY_SECONDS = 30


def retry_reactions(retry_kwargs: dict[str, Any], attempt: int, status: str) -> dict[str, Any]:
    if attempt >= REACTION_RETRIES:
        return {"status": status, "message_ts": retry_kwargs["message_ts"]}
    update_slack_reactions.apply_async(kwargs=retry_kwargs, countdown=REACTION_RETRY_SECONDS * (attempt + 1))
    return {"status": "retrying", "message_ts": retry_kwargs["message_ts"]}


def store_reactions(workspace_id: str, channel_id: str, message_ts: str, reactions: Reactions) -> bool:
    """Replace a stored message's reactions; False when it is not stored."""
    with make_session() as session:
        message = (
            session.query(SlackMessage)
            .filter(
                SlackMessage.workspace_id == workspace_id,
                SlackMessage.channel_id == channel_id,
                SlackMessage.message_ts == message_ts,
            )
            .with_for_update(of=SlackMessage.__table__)
            .first()
        )
        if message is None:
            return False
        message.reactions = reactions
        session.commit()
        return True


@app.task(name=UPDATE_SLACK_REACTIONS)
@tracked_task
def update_slack_reactions(
    workspace_id: str,
    channel_id: str,
    message_ts: str,
    slack_app_id: int,
    attempt: int = 0,
    **pushed_change: Any,
) -> dict[str, Any]:
    """Apply a `reaction_added` / `reaction_removed` event to a SlackMessage.

    The message's reactions are read back with the pushing app's own token and
    stored as Slack lists them, so the push's own claim (``pushed_change``:
    action, emoji, user) only says which message to refresh. A message the app
    can't read keeps its reactions. A database error is retried a few times.
    """
    retry_kwargs = {
        "workspace_id": workspace_id,
        "channel_id": channel_id,
        "message_ts": message_ts,
        "slack_app_id": slack_app_id,
        "attempt": attempt + 1,
        **pushed_change,
    }
    stored, thread_ts = stored_thread_ts(workspace_id, channel_id, message_ts)
    if not stored:
        return retry_reactions(retry_kwargs, attempt, "not_found")
    try:
        message = read_pushed_message(workspace_id, channel_id, message_ts, thread_ts, slack_app_id)
    except PushedMessageUnread:
        return retry_reactions(retry_kwargs, attempt, "unread")
    if message is None:
        logger.info(f"Slack app {slack_app_id} can't read message {message_ts} it pushed a reaction for; ignored")
        return {"status": "ignored", "message_ts": message_ts}

    try:
        updated = store_reactions(workspace_id, channel_id, message_ts, slack_reactions(message.get("reactions") or []) or {})
    except OperationalError:
        # A lock conflict, or Postgres restarting or out of connections.
        logger.info(f"Reaction update for Slack message {message_ts} hit a database error")
        return retry_reactions(retry_kwargs, attempt, "failed")
    return {"status": "updated" if updated else "not_found", "message_ts": message_ts}


def read_channel_info(client: SlackClient, channel_id: str) -> dict | None:
    return client.call("conversations.info", channel=channel_id).get("channel")


@app.task(name=UPDATE_SLACK_CHANNEL, bind=True, max_retries=PUSH_READ_BACK_RETRIES)
@tracked_task(job_type="update_slack_channel")
def update_slack_channel(
    self,
    workspace_id: str,
    channel_id: str,
    channel_payload: dict,
    slack_app_id: int,
) -> dict[str, Any]:
    """Apply a pushed `channel_*` event (created, rename, archive, unarchive).

    The push only names the channel: it is read with the pushing app's own
    token (``conversations.info``) and its name, type and archived state are
    stored as Slack returns them. A channel that token can't read, which
    includes every other workspace's channels, is left alone and not created.
    ``channel_payload`` is what the push claimed and is not stored.
    """
    with make_session() as session:
        channel = session.get(SlackChannel, channel_id)
        if channel is not None and channel.workspace_id != workspace_id:
            logger.info(f"Slack channel {channel_id} belongs to another workspace; event ignored")
            return {"status": "ignored", "channel_id": channel_id}
    try:
        seen = read_as_app(workspace_id, channel_id, slack_app_id, lambda client: read_channel_info(client, channel_id))
    except PushedMessageUnread as e:
        raise self.retry(exc=e, countdown=PUSH_READ_BACK_DELAY * (self.request.retries + 1))
    info = seen.found
    if info is None or info.get("id") != channel_id:
        logger.info(f"Slack app {slack_app_id} pushed an event for channel {channel_id} it can't read; ignored")
        return {"status": "ignored", "channel_id": channel_id}

    with make_session() as session:
        channel = session.get(SlackChannel, channel_id)
        if channel is not None and channel.workspace_id != workspace_id:
            return {"status": "ignored", "channel_id": channel_id}
        created = channel is None
        if channel is None:
            channel, created = add_or_find(
                session,
                SlackChannel(id=channel_id, workspace_id=workspace_id, name=channel_id, channel_type=get_channel_type(info)),
                lambda: session.get(SlackChannel, channel_id),
            )
            if channel.workspace_id != workspace_id:
                return {"status": "ignored", "channel_id": channel_id}
        if info.get("name") and not info.get("is_im"):
            channel.name = info["name"]
        channel.channel_type = get_channel_type(info)
        channel.is_private = bool(info.get("is_private", False))
        channel.is_archived = bool(info.get("is_archived", False))
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            return {"status": "ignored", "channel_id": channel_id}
        return {"status": "created" if created else "updated", "channel_id": channel_id}


def slack_ts(moment: str) -> str:
    """The Slack timestamp of an ISO date or datetime, UTC unless it names a zone."""
    parsed = datetime.fromisoformat(moment)
    return f"{parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).timestamp():.6f}"


def rewound_cursor(newest_stored: str | None, since_ts: str | None) -> str | None:
    """Where a channel's history sync restarts: its newest stored top-level
    message or ``since_ts``, whichever is earlier; None is the whole history."""
    return min((ts for ts in (newest_stored, since_ts) if ts), key=float, default=None)


def rewind_channel(channel_id: str, cursor: str, target: str | None, dry_run: bool) -> bool:
    """Move a channel's cursor back to ``target``; False while its sync runs."""
    if dry_run:
        return not is_channel_sync_locked(channel_id)
    with channel_sync_lock(channel_id) as lock:
        return lock is not None and set_channel_cursor(channel_id, cursor, target)


@app.task(name=REWIND_SLACK_CURSORS)
@tracked_task
def rewind_slack_cursors(since: str | None = None, dry_run: bool = False) -> dict[str, Any]:
    """Rewind the history cursor of each collected channel to its newest stored
    top-level message, or to ``since`` (ISO date) when earlier, and resync it.

    A cursor past messages that were never stored hides them from every later
    sync; after the rewind they are fetched again, and messages already stored
    are merged rather than duplicated. Replies missing under parents older than
    the rewound cursor are only fetched again by rewinding to ``since``.
    Channels mid-sync are left alone and reported as busy. ``dry_run`` only
    reports what would be done.
    """
    since_ts = slack_ts(since) if since else None
    top_level = or_(SlackMessage.thread_ts.is_(None), SlackMessage.thread_ts == SlackMessage.message_ts)
    plans: list[tuple[str, str, str | None, list[int]]] = []
    with make_session() as session:
        newest: dict[str, str] = {
            channel_id: ts
            for channel_id, ts in session.query(SlackMessage.channel_id, func.max(SlackMessage.message_ts))
            .filter(top_level)
            .group_by(SlackMessage.channel_id)
        }
        channels = (
            session.query(SlackChannel)
            .filter(SlackChannel.last_message_ts.isnot(None), SlackChannel.is_archived.is_(False))
            .order_by(SlackChannel.id)
            .all()
        )
        for channel in channels:
            cursor = channel.last_message_ts or "0"
            target = rewound_cursor(newest.get(channel.id), since_ts)
            if channel.should_collect and float(target or 0) < float(cursor):
                app_ids = workspace_poll_plan(session, channel.workspace_id)[0]
                plans.append((channel.id, cursor, target, app_ids))

    rewound: list[dict[str, Any]] = []
    busy: list[str] = []
    for channel_id, cursor, target, app_ids in plans:
        if not rewind_channel(channel_id, cursor, target, dry_run):
            busy.append(channel_id)
            continue
        rewound.append({"channel_id": channel_id, "cursor": cursor, "rewound_to": target, "queued": bool(app_ids)})
        for app_id in [] if dry_run else app_ids:
            app.send_task(SYNC_SLACK_CHANNEL, kwargs={"channel_id": channel_id, "slack_app_id": app_id})
    logger.info(f"Rewound {len(rewound)} Slack channel cursors, {len(busy)} busy (dry run: {dry_run})")
    return {"dry_run": dry_run, "since": since_ts, "channels": rewound, "busy": busy}


@app.task(name=REFRESH_EDITED_SLACK_TEXT)
@tracked_task
def refresh_edited_slack_text(dry_run: bool = False) -> dict[str, Any]:
    """Re-resolve the mentions, channel refs and links of every edited Slack message
    and re-embed those whose shown text changes, as backfill so no subscription fires.

    Edits used to keep the text resolved before the edit. A workspace whose app has
    no usable token is skipped: without its user names, resolving would undo the
    names already shown. ``dry_run`` only counts.
    """
    edited = SlackMessage.edited_ts.is_not(None)
    with make_session() as session:
        pairs = session.query(SlackMessage.workspace_id, SlackMessage.slack_app_id).filter(edited).distinct().all()
    refreshed = skipped = 0
    for workspace_id, app_id in pairs:
        with make_session() as session:
            _, _, users_by_id = slack_access(session, workspace_id, app_id)
            if not users_by_id:
                skipped += 1
                continue
            messages = session.query(SlackMessage).filter(
                edited, SlackMessage.workspace_id == workspace_id, SlackMessage.slack_app_id == app_id
            ).all()
            for message in messages:
                text = resolved(message.content or "", users_by_id)
                if text == message.resolved_content:
                    continue
                refreshed += 1
                if dry_run:
                    continue
                message.resolved_content = text
                clear_item_chunks(message, session)
                process_content_item(message, session, backfill=True)
    logger.info(f"Refreshed {refreshed} edited Slack messages, skipped {skipped} workspaces (dry run: {dry_run})")
    return {"dry_run": dry_run, "refreshed": refreshed, "workspaces_skipped": skipped}


# Refreshing early leaves the current token working, so the lead only has to outlast
# a missed beat or two.
TOKEN_REFRESH_LEAD = 2 * SLACK_TOKEN_REFRESH_INTERVAL
# Slack's answers that mean the refresh token will never work again.
DEAD_REFRESH_ERRORS = frozenset({"invalid_refresh_token", "token_revoked"})


def refreshed_user_token(data: dict) -> dict | None:
    """The user token in an oauth.v2.access refresh reply: under authed_user, or at the
    top level when the refreshed token is a user token."""
    authed_user = data.get("authed_user")
    if isinstance(authed_user, dict) and authed_user.get("access_token"):
        return authed_user
    if data.get("access_token") and data.get("token_type", "user") == "user":
        return data
    return None


def refresh_credential(credential_id: int) -> str:
    """Rotates one credential's token pair; the outcome, for counting."""
    with make_session() as session:
        creds = session.get(SlackUserCredentials, credential_id)
        refresh_token = creds and creds.refresh_token
        if creds is None or not refresh_token:
            return "skipped"
        slack_app = creds.slack_app
        url, form = slack_app.token_url, {
            "client_id": slack_app.client_id,
            "client_secret": slack_app.client_secret or "",
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }

    try:
        with public_sync_http_client(timeout=30.0) as client:
            data = client.post(url, data=form).json()
    except (httpx.HTTPError, ValueError):
        logger.warning("Slack credential %s: token refresh request failed", credential_id, exc_info=True)
        return "failed"
    if not isinstance(data, dict):
        data = {}

    with make_session() as session:
        creds = session.get(SlackUserCredentials, credential_id, with_for_update=True)
        # A reconnect stored a new pair while the request was out; it stands.
        if creds is None or creds.refresh_token != refresh_token:
            return "replaced"
        token = refreshed_user_token(data) if data.get("ok") else None
        if token is None:
            error = data.get("error")
            if error in DEAD_REFRESH_ERRORS:
                creds.refresh_token = None
                session.commit()
                logger.warning("Slack credential %s: refresh token rejected (%s); reconnect needed", credential_id, error)
                return "dead"
            logger.warning("Slack credential %s: token refresh failed (%s)", credential_id, error)
            return "failed"
        creds.access_token = token["access_token"]
        creds.refresh_token = token.get("refresh_token") or refresh_token
        creds.token_expires_at = token_expiry(token.get("expires_in"))
        session.commit()
    return "refreshed"


@app.task(name=REFRESH_SLACK_TOKENS)
def refresh_slack_tokens() -> dict[str, int]:
    """Rotates every Slack user token that expires within TOKEN_REFRESH_LEAD, or has
    expired, and has a refresh token. Slack apps with token rotation issue 12-hour tokens."""
    with distributed_lock("slack-token-refresh", ttl_seconds=int(SLACK_TOKEN_REFRESH_INTERVAL.total_seconds())) as lock:
        if lock is None:
            return {"locked": 1}
        with make_session() as session:
            due = [
                credential_id
                for (credential_id,) in session.query(SlackUserCredentials.id).filter(
                    SlackUserCredentials.refresh_token_encrypted.isnot(None),
                    SlackUserCredentials.token_expires_at < datetime.now(timezone.utc) + TOKEN_REFRESH_LEAD,
                )
            ]
        return dict(Counter(refresh_credential(credential_id) for credential_id in due))
