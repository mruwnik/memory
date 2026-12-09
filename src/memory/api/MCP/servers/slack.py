"""MCP subserver for Slack messaging."""

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_access_token

from memory.agents.subscription_input import bare, new_tag, preamble, untrusted
from memory.api.MCP.access import (
    build_mcp_user_access_filter,
    get_mcp_current_user,
    user_id_for_token,
)
from memory.api.MCP.visibility import READS_OUTSIDE, READ_ONLY, require_scopes, user_has, visible_when, writes
from memory.common import settings
from memory.common.access_control import apply_access_filter_to_query
from memory.common.db.connection import DBSession, make_session
from memory.common.db.models import SlackMessage
from memory.common.scopes import SCOPE_SLACK, SCOPE_SLACK_WRITE
from memory.common.db.models.slack import (
    SlackChannel,
    SlackUserCredentials,
    SlackWorkspace,
)
from memory.common.slack import async_slack_call, slack_api_base_url, visible_channels

logger = logging.getLogger(__name__)

slack_mcp = FastMCP("memory-slack")


# --- Visibility Checker ---


has_slack_workspaces = user_has(
    lambda session, user_id: session.query(SlackUserCredentials.id).filter_by(user_id=user_id).first() is not None
)


# --- Sync DB Helpers (run in thread) ---


def _get_user_credentials(session: DBSession, token: str) -> list[SlackUserCredentials]:
    """Get the current user's Slack credentials."""
    user_id = user_id_for_token(session, token)
    if user_id is None:
        raise ValueError("User not found")
    return session.query(SlackUserCredentials).filter_by(user_id=user_id).all()


def credentials_for(session: DBSession, token: str, workspace_id: str | None) -> SlackUserCredentials:
    """The user's credentials for `workspace_id`, or their only ones when it is None.
    With several workspaces there is no default: Slack refuses another workspace's
    ids, so guessing one fails."""
    credentials = _get_user_credentials(session, token)
    if workspace_id:
        found = next((c for c in credentials if c.workspace_id == workspace_id), None)
        if found is None:
            raise ValueError(f"Workspace {workspace_id} not found or not accessible")
        return found
    if not credentials:
        raise ValueError("No Slack workspaces connected")
    if len(credentials) > 1:
        workspaces = ", ".join(sorted(c.workspace_id for c in credentials))
        raise ValueError(f"You have several Slack workspaces connected ({workspaces}); pass workspace_id")
    return credentials[0]


NAMED_CHANNEL_TYPES = ("channel", "private_channel")
MAX_NAME_MATCHES = 5


def _resolve_channel(session: DBSession, workspace_id: str, channel: str) -> str:
    """Resolve a channel name to ID, or return the ID if already an ID."""
    # Detect if channel is an ID or name
    # Slack channel IDs start with C (public), D (DM), or G (private/group)
    if channel and channel[0] in "CDG" and channel[1:].isalnum():
        return channel

    # DMs are named after their peer's display name, which the peer chooses.
    ids = [
        row.id
        for row in session.query(SlackChannel.id)
        .filter(
            SlackChannel.workspace_id == workspace_id,
            SlackChannel.name == channel,
            SlackChannel.channel_type.in_(NAMED_CHANNEL_TYPES),
        )
        .order_by(SlackChannel.id)
        .limit(MAX_NAME_MATCHES)
    ]
    if not ids:
        raise ValueError(f"Channel '{channel}' not found in workspace")
    if len(ids) > 1:
        raise ValueError(f"Several channels are named '{channel}' ({', '.join(ids)}); give the channel id")
    return ids[0]


def _get_slack_token_for_dm(token: str, workspace_id: str | None) -> tuple[str, str]:
    """Get the Slack access token and API URL for sending a DM (runs in thread)."""
    with make_session() as session:
        credentials = credentials_for(session, token, workspace_id)
        if not credentials.access_token:
            raise ValueError("No access token for workspace")
        return credentials.access_token, slack_api_base_url(credentials.slack_app)


async def _open_dm_channel(slack_token: str, base_url: str, user_id: str) -> str:
    """Open a DM channel with a user, returning the channel ID."""
    data = await async_slack_call(
        slack_token, "conversations.open", base_url=base_url, users=user_id
    )
    channel = data.get("channel", {})
    channel_id = channel.get("id")
    if not channel_id:
        raise ValueError(f"Failed to open DM with user {user_id}")
    return channel_id


def _get_channel_credentials(
    token: str, workspace_id: str | None, channel: str
) -> tuple[str, str, str, str]:
    """
    Credentials for acting in a channel (runs in thread): those of the channel's
    own workspace when it is known and none is named.

    Returns: (workspace_id, channel_id, access_token, api_base_url)
    """
    with make_session() as session:
        known = None if workspace_id else session.get(SlackChannel, channel)
        workspace_id = workspace_id or (known and known.workspace_id)
        credentials = credentials_for(session, token, workspace_id)

        channel_id = _resolve_channel(session, credentials.workspace_id, channel)
        access_token = credentials.access_token

        if not access_token:
            raise ValueError("No access token for workspace")

        return (
            credentials.workspace_id,
            channel_id,
            access_token,
            slack_api_base_url(credentials.slack_app),
        )


# All available channel fields that can be requested
CHANNEL_FIELDS = {
    "id",
    "name",
    "type",
    "is_private",
    "is_archived",
    "workspace_id",
    "collect_messages",
    "effective_collect",
    "last_message_ts",
    "project_id",
    "sensitivity",
}

# Default fields for list_channels
DEFAULT_CHANNEL_FIELDS = ["id", "name", "type", "is_private"]


def _channel_to_dict(tag: str, channel: SlackChannel, fields: list[str]) -> dict[str, Any]:
    """Convert a channel to a dict with only the requested fields."""
    field_map = {
        "id": lambda ch: ch.id,
        # Any workspace member can create or rename a channel.
        "name": lambda ch: ch.name and untrusted(tag, ch.id, "name", ch.name),
        "type": lambda ch: ch.channel_type,
        "is_private": lambda ch: ch.is_private,
        "is_archived": lambda ch: ch.is_archived,
        "workspace_id": lambda ch: ch.workspace_id,
        "collect_messages": lambda ch: ch.collect_messages,
        "effective_collect": lambda ch: ch.should_collect,
        "last_message_ts": lambda ch: ch.last_message_ts,
        "project_id": lambda ch: ch.project_id,
        "sensitivity": lambda ch: ch.sensitivity or "basic",
    }
    return {f: field_map[f](channel) for f in fields if f in field_map}


def _get_channels_data(
    token: str,
    workspace_id: str | None,
    include_private: bool,
    include_dms: bool,
    include_archived: bool,
    fields: list[str],
) -> dict[str, Any]:
    """Get channels list data (runs in thread)."""
    with make_session() as session:
        credentials = credentials_for(session, token, workspace_id)

        workspace = session.get(SlackWorkspace, credentials.workspace_id)
        if not workspace:
            raise ValueError("Workspace not found")

        caller = get_mcp_current_user(session)
        if caller is None:
            raise ValueError("Not authenticated")
        query = visible_channels(
            session.query(SlackChannel).filter(SlackChannel.workspace_id == credentials.workspace_id),
            workspace,
            caller,
        )

        if not include_archived:
            query = query.filter(SlackChannel.is_archived == False)  # noqa: E712

        if not include_private:
            query = query.filter(SlackChannel.is_private == False)  # noqa: E712

        if not include_dms:
            query = query.filter(
                SlackChannel.channel_type.notin_(["dm", "mpim"])
            )

        channels = query.order_by(SlackChannel.name).all()
        tag = new_tag()
        return {
            "untrusted": preamble(tag),
            "workspace_id": credentials.workspace_id,
            "workspace_name": workspace.name and untrusted(tag, workspace.id, "workspace_name", workspace.name),
            "channels": [_channel_to_dict(tag, ch, fields) for ch in channels],
            "count": len(channels),
        }


def thread_message(tag: str, message: SlackMessage) -> dict[str, Any]:
    return {
        "id": message.id,
        "ts": message.message_ts,
        "user": message.author_id and bare(message.author_id),
        "author": message.author_name and untrusted(tag, message.id, "author", message.author_name),
        "text": untrusted(tag, message.id, "text", message.resolved_content or message.content or ""),
    }


def history_message(tag: str, message: dict[str, Any]) -> dict[str, Any]:
    ts, user = message.get("ts"), message.get("user")
    return {
        "ts": ts,
        "user": user and bare(user),
        "text": untrusted(tag, ts, "text", message.get("text") or ""),
        "thread_ts": message.get("thread_ts"),
        "reply_count": message.get("reply_count"),
    }


def fetch_thread(session: DBSession, item_id: int, limit: int) -> dict[str, Any]:
    access = build_mcp_user_access_filter(session, get_mcp_current_user(session))

    def readable(*criteria):
        return apply_access_filter_to_query(session.query(SlackMessage).filter(*criteria), access)

    item = readable(SlackMessage.id == item_id).one_or_none()
    if item is None:
        raise ValueError(f"Slack message {item_id} not found")
    root = item.thread_ts or item.message_ts
    channel = (SlackMessage.workspace_id == item.workspace_id, SlackMessage.channel_id == item.channel_id)
    parent = readable(*channel, SlackMessage.message_ts == root).one_or_none()
    replies = (
        readable(*channel, SlackMessage.thread_ts == root, SlackMessage.message_ts != root)
        .order_by(SlackMessage.message_ts.desc())
        .limit(limit)
        .all()
    )
    tag = new_tag()
    return {
        "untrusted": preamble(tag),
        "workspace_id": item.workspace_id,
        "channel_id": item.channel_id,
        "thread_ts": root,
        "parent": parent and thread_message(tag, parent),
        "replies": [thread_message(tag, m) for m in reversed(replies)],
    }


# --- MCP Tools ---


@slack_mcp.tool(annotations=writes(destructive=False, idempotent=False, open_world=True))
@visible_when(require_scopes(SCOPE_SLACK_WRITE), has_slack_workspaces)
async def send(
    message: str,
    channel: str | None = None,
    user: str | None = None,
    workspace_id: str | None = None,
    thread_ts: str | None = None,
) -> dict[str, Any]:
    """
    Send a message to a Slack channel or user. It is posted as you, with your own
    Slack credentials.

    Args:
        message: The message content to send
        channel: Channel ID (e.g., C12345678) or channel name (e.g., "general")
        user: User ID (e.g., U12345678) to send a DM to. If provided, opens a DM with the user.
        workspace_id: Workspace ID; needed only if you have several workspaces and it can't be told from a channel ID
        thread_ts: Optional thread timestamp to reply to

    Returns:
        Dict with success status and message details
    """
    if not message:
        raise ValueError("Message cannot be empty")

    if not channel and not user:
        raise ValueError("Either channel or user is required")

    if channel and user:
        raise ValueError("Specify either channel or user, not both")

    # Get access token from FastMCP context
    access_token = get_access_token()
    if not access_token:
        raise ValueError("Not authenticated")

    # If user specified, we need to open a DM channel
    if user:
        # Get credentials in thread to avoid blocking
        slack_token, base_url = await asyncio.to_thread(
            _get_slack_token_for_dm, access_token.token, workspace_id
        )
        # Open DM channel with the user
        channel_id = await _open_dm_channel(slack_token, base_url, user)
    else:
        # Run DB operations in thread to avoid blocking event loop
        assert channel is not None  # for type checker
        _, channel_id, slack_token, base_url = await asyncio.to_thread(
            _get_channel_credentials, access_token.token, workspace_id, channel
        )

    # Build API params
    params: dict[str, Any] = {
        "channel": channel_id,
        "text": message,
    }
    if thread_ts:
        params["thread_ts"] = thread_ts

    # Make async API call (session is now closed)
    data = await async_slack_call(slack_token, "chat.postMessage", base_url=base_url, **params)

    return {
        "success": True,
        "channel": channel_id,
        "ts": data.get("ts"),
        "message_preview": message[:100] + "..." if len(message) > 100 else message,
    }


@slack_mcp.tool(annotations=writes(destructive=False, idempotent=True, open_world=True))
@visible_when(require_scopes(SCOPE_SLACK_WRITE), has_slack_workspaces)
async def add_reaction(
    channel: str,
    message_ts: str,
    emoji: str,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """
    Add a reaction emoji to a Slack message.

    Args:
        channel: Channel ID (e.g., C12345678) or channel name (e.g., "general")
        message_ts: The timestamp of the message to react to
        emoji: The emoji name (without colons, e.g., "thumbsup" not ":thumbsup:")
        workspace_id: Workspace ID; needed only if you have several workspaces and it can't be told from a channel ID

    Returns:
        Dict with success status
    """
    if not emoji:
        raise ValueError("Emoji cannot be empty")

    # Remove colons if present
    emoji = emoji.strip(":")

    # Get access token from FastMCP context
    access_token = get_access_token()
    if not access_token:
        raise ValueError("Not authenticated")

    # Run DB operations in thread
    _, channel_id, slack_token, base_url = await asyncio.to_thread(
        _get_channel_credentials, access_token.token, workspace_id, channel
    )

    # Make async API call
    await async_slack_call(
        slack_token,
        "reactions.add",
        base_url=base_url,
        channel=channel_id,
        timestamp=message_ts,
        name=emoji,
    )

    return {
        "success": True,
        "channel": channel_id,
        "message_ts": message_ts,
        "emoji": emoji,
    }


@slack_mcp.tool(annotations=READ_ONLY)
@visible_when(require_scopes(SCOPE_SLACK), has_slack_workspaces)
async def list_channels(
    workspace_id: str | None = None,
    include_private: bool = True,
    include_dms: bool = False,
    include_archived: bool = False,
    fields: list[str] | None = None,
) -> dict[str, Any]:
    """
    List a Slack workspace's stored channels. Its other members' DMs and private
    channels are listed only to the workspace's owner (the first user to connect it)
    and admins; everyone else sees its public channels and their own DMs and
    private channels.

    Args:
        workspace_id: Workspace ID; needed only if you have several workspaces
        include_private: Include private channels (default True)
        include_dms: Include DMs and group DMs (default False)
        include_archived: Include archived channels (default False)
        fields: List of fields to include for each channel.
                Default: ["id", "name", "type", "is_private"]
                Available fields:
                - id: Channel ID (e.g., C12345678)
                - name: Channel name
                - type: Channel type (public_channel, private_channel, dm, mpim)
                - is_private: Whether the channel is private
                - is_archived: Whether the channel is archived
                - workspace_id: The workspace ID this channel belongs to
                - collect_messages: Whether message collection is enabled (null = inherit)
                - effective_collect: Actual collection status after inheritance
                - last_message_ts: Timestamp of last synced message
                - project_id: Associated project ID for access control
                - sensitivity: Sensitivity level (public, basic, internal, confidential)

    Returns:
        Dict with untrusted (names the tag its name and workspace_name blocks
        carry), workspace_id, workspace_name, channels and count
    """
    # Get access token from FastMCP context
    access_token = get_access_token()
    if not access_token:
        raise ValueError("Not authenticated")

    # Validate and default fields
    requested_fields = fields or DEFAULT_CHANNEL_FIELDS
    invalid_fields = set(requested_fields) - CHANNEL_FIELDS
    if invalid_fields:
        raise ValueError(f"Invalid fields: {invalid_fields}. Available: {CHANNEL_FIELDS}")

    # Run DB operations in thread - this returns all the data we need
    return await asyncio.to_thread(
        _get_channels_data,
        access_token.token,
        workspace_id,
        include_private,
        include_dms,
        include_archived,
        requested_fields,
    )


def slack_ts(value: str) -> str:
    """A message ts as given, or an ISO datetime (UTC unless it says) as one."""
    if re.fullmatch(r"\d+(\.\d+)?", value):
        return value
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"not an ISO datetime or message ts: {value!r}") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return f"{moment.timestamp():.6f}"


@slack_mcp.tool(annotations=READS_OUTSIDE)
@visible_when(require_scopes(SCOPE_SLACK), has_slack_workspaces)
async def get_channel_history(
    channel: str,
    workspace_id: str | None = None,
    limit: int = 50,
    before: str | None = None,
    after: str | None = None,
) -> dict[str, Any]:
    """
    Get message history from a Slack channel, read live from Slack with your own
    Slack credentials (not from what Memory stored).

    Args:
        channel: Channel ID (e.g., C12345678) or channel name (e.g., "general")
        workspace_id: Workspace ID; needed only if you have several workspaces and it can't be told from a channel ID
        limit: Maximum number of messages (default 50, max 100)
        before: ISO datetime (UTC unless it has an offset) or message ts - only get messages before this
        after: ISO datetime (UTC unless it has an offset) or message ts - only get messages after this

    Returns:
        Dict with untrusted (names the tag its text blocks carry), channel_id,
        workspace_id, messages newest first, count and has_more; each message has
        ts, user (a Slack user id), text, thread_ts and reply_count
    """
    if not channel:
        raise ValueError("Channel is required")

    limit = max(1, min(100, limit))

    # Get access token from FastMCP context
    access_token = get_access_token()
    if not access_token:
        raise ValueError("Not authenticated")

    # Run DB operations in thread
    ws_id, channel_id, slack_token, base_url = await asyncio.to_thread(
        _get_channel_credentials, access_token.token, workspace_id, channel
    )

    # Build API params
    params: dict[str, Any] = {
        "channel": channel_id,
        "limit": limit,
    }
    if before:
        params["latest"] = slack_ts(before)
    if after:
        params["oldest"] = slack_ts(after)

    # Make async API call
    data = await async_slack_call(
        slack_token, "conversations.history", base_url=base_url, **params
    )
    messages = data.get("messages", [])
    tag = new_tag()
    return {
        "untrusted": preamble(tag),
        "channel_id": channel_id,
        "workspace_id": ws_id,
        "messages": [history_message(tag, m) for m in messages],
        "count": len(messages),
        "has_more": data.get("has_more", False),
    }


@slack_mcp.tool(annotations=READ_ONLY)
@visible_when(require_scopes(SCOPE_SLACK))
async def thread(item_id: int, limit: int = settings.CHAT_THREAD_REPLIES) -> dict[str, Any]:
    """
    Get the thread a stored Slack message is in: its parent and latest replies.
    Use on a message from search or a subscription delivery to see the conversation
    around it. Only messages you can read are returned.

    Args:
        item_id: The message's item id (the `id` in search results or a delivery's input)
        limit: How many of the latest replies to return, oldest first (max 100)

    Returns:
        Dict with untrusted (names the tag its author and text blocks carry),
        workspace_id, channel_id, thread_ts, parent (null if you can't read it)
        and replies; each message has id, ts, user, author and text
    """
    with make_session() as session:
        return await asyncio.to_thread(fetch_thread, session, item_id, max(1, min(100, limit)))
