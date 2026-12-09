"""REST driver for the daily Discord catch-up and the history backfill.

Messages go through the same ``ADD_DISCORD_MESSAGE`` task as live ones, so a
message stored by a webhook, the gateway or this crawl is stored once.
"""

import logging
import random
from datetime import datetime, timedelta, timezone

from sqlalchemy import func

from memory.common import discord_events
from memory.common.celery_app import ADD_DISCORD_MESSAGE, BACKFILL_DISCORD_CHANNEL
from memory.common.db.connection import make_session
from memory.common.db.models import DiscordBot, DiscordChannel, DiscordMessage
from memory.discord.rest import BotAccess, DiscordAPIError, DiscordRest

logger = logging.getLogger(__name__)

DISCORD_EPOCH_MS = 1420070400000
# Channel types whose messages are collected: text, voice chat, news, stage, forum.
COLLECTED_CHANNEL_TYPES = frozenset({0, 2, 5, 13, 15})
CLOCK_MARGIN = timedelta(minutes=1)


def snowflake_at(moment: datetime) -> int:
    """The smallest snowflake Discord could mint at ``moment``."""
    return (int(moment.timestamp() * 1000) - DISCORD_EPOCH_MS) << 22


def stored_message_id_bounds(channel_id: int) -> tuple[int | None, int | None]:
    with make_session() as session:
        low, high = (
            session.query(func.min(DiscordMessage.message_id), func.max(DiscordMessage.message_id))
            .filter(DiscordMessage.channel_id == channel_id)
            .one()
        )
        return low, high


def verify_unlisted(
    access: BotAccess, channel_id: int, celery_app, listed: set[int], after: int, before: int
) -> None:
    """Queue a per-message check of stored messages between two ids that a full
    listing of that range left out, limited to those this bot's owner may
    change. A listing is no proof of deletion: Discord lists nothing to a bot
    without Read Message History, which the gateway still feeds."""
    with make_session() as session:
        bot = session.get(DiscordBot, access.bot_id)
        if bot is None:
            return
        bot_ids = discord_events.owner_bot_ids(session, bot)
        stored = session.query(DiscordMessage).filter(
            DiscordMessage.channel_id == channel_id,
            DiscordMessage.message_id > after,
            DiscordMessage.message_id < before,
        )
        unlisted = sorted(
            m.id for m in stored if m.message_id not in listed and discord_events.may_change(session, m, bot_ids)
        )
    discord_events.queue_verification(celery_app, access.bot_id, unlisted)


def queue_messages(
    access: BotAccess,
    messages: list[dict],
    server_id: int | None,
    celery_app,
    is_edit: bool,
    backfill: bool = False,
) -> None:
    with make_session() as session:
        for message in messages:
            # server_id was read when the crawl began; the channel may have moved since.
            discord_events.ensure_message_entities(
                session, message | {"guild_id": server_id}, access.bot_id, access.push_only
            )
        session.commit()
    for message in messages:
        celery_app.send_task(
            ADD_DISCORD_MESSAGE,
            kwargs=discord_events.message_task_kwargs(message, access.bot_id, is_edit) | {"backfill": backfill},
        )


async def crawl(
    rest: DiscordRest,
    access: BotAccess,
    channel_id: int,
    server_id: int | None,
    celery_app,
    budget: int,
    before: int | None,
    stop_at: int | None = None,
    is_edit: bool = False,
    seen: set[int] | None = None,
    backfill: bool = False,
) -> tuple[int, int | None, bool]:
    """Queue messages newest-first from ``before`` (the newest if None) until
    ``stop_at``, the start of the channel, or the budget. ``is_edit`` rewrites
    stored messages whose content changed; ``backfill`` marks them history. The
    ids queued are added to ``seen``.

    Returns (processed, oldest id fetched, reached the end).
    """
    processed = 0
    oldest: int | None = None
    while processed < budget:
        page = await rest.messages(channel_id, before=before)
        fresh = [m for m in page if stop_at is None or int(m["id"]) > stop_at]
        taken = fresh[: budget - processed]
        queue_messages(access, taken, server_id, celery_app, is_edit, backfill)
        processed += len(taken)
        if seen is not None:
            seen.update(int(m["id"]) for m in taken)
        if taken:
            oldest = int(taken[-1]["id"])
        if len(taken) < len(fresh):
            break
        # Only an empty page ends the channel: a compatible API may cap pages below PAGE_SIZE.
        if not page or len(fresh) < len(page):
            return processed, oldest, True
        before = int(page[-1]["id"])
    return processed, oldest, False


def catching_up(processed: int, oldest: int | None, stop_at: int) -> dict:
    """A run whose catch-up ran out of budget: its continuation resumes it."""
    return {
        "processed": processed,
        "done": False,
        "oldest_message_id": None,
        "catch_up": [oldest, stop_at],
    }


async def backfill_channel_messages(
    access: BotAccess,
    channel_id: int,
    celery_app,
    max_messages: int,
    before_id: int | None = None,
    catch_up_days: int = 2,
    catch_up: tuple[int, int] | list[int] | None = None,
) -> dict:
    """Catch up on recent messages, then queue up to ``max_messages`` older
    than what is stored. Each pass has its own budget of ``max_messages``.

    The first run (``before_id`` None) re-reads the last ``catch_up_days`` and
    everything after the newest stored message, storing messages a webhook
    missed and rewriting ones whose content changed (missed edits), and when
    it read that whole window having each stored message it no longer lists
    checked, so the deleted ones go (missed deletes); then it crawls history from the oldest stored message.
    Missed reactions are not repaired: a message listing doesn't show them per user. Continuation
    runs carry the history cursor in ``before_id``: messages are stored
    asynchronously, so re-reading MIN(stored) would refetch the same window.
    A catch-up that runs out of budget returns ``catch_up`` (where it stopped,
    and where it stops), and the continuation passed it finishes the catch-up
    before any history: history starts below the oldest stored message, so the
    rest of a long outage would otherwise never be read.

    A DM's history is crawled only once its owner switches it on: one
    collected by default may predate its bot's arrival in Memory, so it gets
    just the ``catch_up_days`` window.

    Returns ``{"processed", "done", "oldest_message_id"}``; ``done`` means the
    crawl reached the start of the channel.
    """
    processed = 0
    oldest_seen: int | None = None
    with make_session() as session:
        channel = session.get(DiscordChannel, channel_id)
        server_id = channel.server_id if channel else None
        is_forum = channel is not None and channel.channel_type == "forum"
        recent_only = channel is not None and channel.is_direct and channel.collect_messages is not True
    if is_forum:
        # A forum's posts are threads, which discover_channel_threads crawls.
        return {"processed": 0, "done": True, "oldest_message_id": None}
    try:
        async with DiscordRest(access) as rest:
            if before_id is None:
                low, high = stored_message_id_bounds(channel_id)
                if catch_up is not None:
                    resume_at, stop_at = catch_up
                    processed, oldest, read_all = await crawl(
                        rest, access, channel_id, server_id, celery_app,
                        max_messages, before=resume_at, stop_at=stop_at, is_edit=True,
                    )
                    if not read_all:
                        return catching_up(processed, oldest or resume_at, stop_at)
                elif high is not None or recent_only:
                    started = datetime.now(timezone.utc)
                    window = snowflake_at(started - timedelta(days=catch_up_days))
                    stop_at = window if recent_only or high is None else min(high, window)
                    listed: set[int] = set()
                    processed, oldest, read_all = await crawl(
                        rest, access, channel_id, server_id, celery_app,
                        max_messages, before=None, stop_at=stop_at, is_edit=True, seen=listed,
                    )
                    if not read_all:
                        return catching_up(processed, oldest, stop_at)
                    # Messages sent after the listing began aren't in it; the margin covers clock skew.
                    verify_unlisted(
                        access, channel_id, celery_app, listed, stop_at, snowflake_at(started - CLOCK_MARGIN)
                    )
                before_id = low
            if recent_only:
                return {"processed": processed, "done": True, "oldest_message_id": None}
            count, oldest_seen, reached_start = await crawl(
                rest, access, channel_id, server_id, celery_app,
                max_messages, before=before_id, backfill=True,
            )
            processed += count
            oldest_seen = oldest_seen or before_id
    except DiscordAPIError as e:
        if not e.skippable:
            raise
        logger.info("Cannot read Discord channel %s (%s); skipping backfill", channel_id, e)
        return {"processed": processed, "done": True, "oldest_message_id": None}

    return {
        "processed": processed,
        "done": reached_start,
        "oldest_message_id": oldest_seen,
    }


async def discover_channel_threads(access: BotAccess, channel_id: int, celery_app) -> list[int]:
    """Store the active and archived threads (and forum posts) under a channel
    as channels, and dispatch a backfill for each. Private archived threads
    need Manage Threads and are skipped without it."""
    threads: dict[int, dict] = {}
    with make_session() as session:
        channel = session.get(DiscordChannel, channel_id)
        server_id = channel.server_id if channel else None
    try:
        async with DiscordRest(access) as rest:
            if server_id is not None:
                for thread in await rest.active_threads(server_id):
                    if discord_events.snowflake(thread.get("parent_id")) == channel_id:
                        threads[int(thread["id"])] = thread
            for thread in await rest.archived_threads(channel_id, private=False):
                threads[int(thread["id"])] = thread
            try:
                for thread in await rest.archived_threads(channel_id, private=True):
                    threads[int(thread["id"])] = thread
            except DiscordAPIError as e:
                if not e.skippable:
                    raise
                logger.info("No access to private archived threads in %s", channel_id)
    except DiscordAPIError as e:
        if not e.skippable:
            raise
        logger.info("Cannot access Discord channel %s for thread discovery (%s)", channel_id, e)

    # The parent's stored server was read before the listing; a thread in another one means it has moved since.
    # A thread naming no server is in its parent's.
    threads = {
        thread_id: thread for thread_id, thread in threads.items()
        if (discord_events.snowflake(thread.get("guild_id")) or server_id) == server_id
    }
    if not threads:
        return []
    with make_session() as session:
        for thread in threads.values():
            discord_events.ensure_listed_channel(session, thread, server_id, access.bot_id, trusted=True)
        session.commit()
    # Stagger dispatches: a forum can have hundreds of archived threads.
    for thread_id in threads:
        celery_app.send_task(BACKFILL_DISCORD_CHANNEL, args=[thread_id], countdown=random.randint(0, 60))
    return list(threads)


async def discover_bot_servers(access: BotAccess) -> int:
    """Store the servers a bot is in and their channels; returns the server count."""
    async with DiscordRest(access) as rest:
        guilds = await rest.my_guilds()
        listed: list[tuple[dict, list[dict]]] = []
        for guild in guilds:
            try:
                listed.append((guild, await rest.guild_channels(int(guild["id"]))))
            except DiscordAPIError as e:
                if not e.skippable:
                    raise
                logger.info("Cannot list channels of Discord server %s (%s)", guild.get("id"), e)
                listed.append((guild, []))

    with make_session() as session:
        for guild, channels in listed:
            server_id = int(guild["id"])
            discord_events.verify_server(
                session, server_id, access.bot_id, collect=access.push_only, name=guild.get("name")
            )
            for channel in channels:
                if channel.get("type") in COLLECTED_CHANNEL_TYPES:
                    discord_events.ensure_listed_channel(session, channel, server_id, access.bot_id, trusted=True)
        if bot := session.get(DiscordBot, access.bot_id):
            bot.last_sync_at = datetime.now(timezone.utc)
        session.commit()
    return len(listed)
