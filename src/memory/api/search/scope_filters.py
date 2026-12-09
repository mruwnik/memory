"""Cross-type scoping for item enumeration: a content date range, channel, author, repo.

Each concept lives in a different column per item type (a mail's sent_at, a
GitHub issue's created_at, a Discord message's channel), so each filter is an
OR of per-type id subqueries. The subqueries never correlate with the outer
query, so they compose with any joins the caller already made.
"""

import typing
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import Text, cast, func, or_, select

from memory.api.search.date_range import event_time_clause
from memory.api.search.filters import beeper_chat_ids, escape_like
from memory.api.search.types import MCPSearchFilters
from memory.common.db.models import (
    BeeperMessage,
    BlogPost,
    ChatMessage,
    Comic,
    DiscordChannel,
    DiscordMessage,
    DiscordUser,
    ForumPost,
    GitCommit,
    GithubItem,
    MailMessage,
    SlackChannel,
    SlackMessage,
    SourceItem,
)

def ids_of(model, *conditions):
    return SourceItem.id.in_(select(model.id).where(*conditions).correlate(None))


def parse_bound(name: str, value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as e:
        raise ValueError(f"{name} must be an ISO date or datetime, got {value!r}") from e
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def end_bound(name: str, value: str) -> datetime:
    """An inclusive upper bound; a bare date means through the end of that day."""
    end = parse_bound(name, value)
    try:
        date.fromisoformat(value)
    except ValueError:
        return end
    return end + timedelta(days=1) - timedelta(microseconds=1)


# Content date filters both search arms compare as given, so they are parsed
# once here: a value Qdrant can't read as a datetime would empty the vector arm.
START_DATE_FILTERS = ("min_sent_at", "min_published")
END_DATE_FILTERS = ("max_sent_at", "max_published")


def with_parsed_dates(filters: MCPSearchFilters) -> MCPSearchFilters:
    """``filters`` with its content date bounds as full ISO datetimes. Raises ValueError."""
    parsed = {
        **{k: parse_bound(k, v).isoformat() for k in START_DATE_FILTERS if (v := filters.get(k))},
        **{k: end_bound(k, v).isoformat() for k in END_DATE_FILTERS if (v := filters.get(k))},
    }
    return typing.cast(MCPSearchFilters, filters | parsed)


def channel_clause(channel: str):
    name = channel.lstrip("#").lower()
    return or_(
        ids_of(
            DiscordMessage,
            or_(
                cast(DiscordMessage.channel_id, Text) == channel,
                DiscordMessage.channel_id.in_(
                    select(DiscordChannel.id).where(func.lower(DiscordChannel.name) == name)
                ),
            ),
        ),
        ids_of(
            SlackMessage,
            or_(
                SlackMessage.channel_id == channel,
                SlackMessage.channel_id.in_(
                    select(SlackChannel.id).where(func.lower(SlackChannel.name) == name)
                ),
            ),
        ),
        ids_of(ChatMessage, ChatMessage.channel_id == channel),
        ids_of(BeeperMessage, BeeperMessage.chat_id.in_(beeper_chat_ids(None, channel))),
    )


def author_clause(author: str):
    lowered = author.lower()
    forum_author = func.unnest(ForumPost.authors).column_valued("name")
    return or_(
        ids_of(
            DiscordMessage,
            or_(
                cast(DiscordMessage.author_id, Text) == author,
                DiscordMessage.author_id.in_(
                    select(DiscordUser.id).where(
                        or_(
                            func.lower(DiscordUser.username) == lowered,
                            func.lower(DiscordUser.display_name) == lowered,
                        )
                    )
                ),
            ),
        ),
        ids_of(
            SlackMessage,
            or_(SlackMessage.author_id == author, func.lower(SlackMessage.author_name) == lowered),
        ),
        ids_of(ChatMessage, func.lower(ChatMessage.author) == lowered),
        ids_of(
            BeeperMessage,
            or_(BeeperMessage.sender_id == author, func.lower(BeeperMessage.sender_name) == lowered),
        ),
        ids_of(GithubItem, func.lower(GithubItem.author) == lowered),
        ids_of(BlogPost, func.lower(BlogPost.author) == lowered),
        ids_of(Comic, func.lower(Comic.author) == lowered),
        ids_of(
            ForumPost,
            select(forum_author)
            .where(func.lower(forum_author) == lowered)
            .exists(),
        ),
        ids_of(
            GitCommit,
            or_(
                func.lower(GitCommit.author_name) == lowered,
                func.lower(GitCommit.author_email) == lowered,
            ),
        ),
        # Sender headers mix display names and addresses, so match a substring.
        ids_of(MailMessage, MailMessage.sender.ilike(f"%{escape_like(author)}%", escape="\\")),
    )


def repo_clause(repo: str):
    lowered = repo.lower()
    return or_(
        ids_of(GithubItem, func.lower(GithubItem.repo_path) == lowered),
        ids_of(GitCommit, func.lower(GitCommit.repo_path) == lowered),
    )


def apply_scope_filters(
    query,
    *,
    since: str | None = None,
    until: str | None = None,
    channel: str | None = None,
    author: str | None = None,
    repo: str | None = None,
):
    if since:
        start = parse_bound("since", since)
        query = query.filter(event_time_clause(lambda column: column >= start))
    if until:
        end = end_bound("until", until)
        query = query.filter(event_time_clause(lambda column: column <= end))
    if channel:
        query = query.filter(channel_clause(channel))
    if author:
        query = query.filter(author_clause(author))
    if repo:
        query = query.filter(repo_clause(repo))
    return query
