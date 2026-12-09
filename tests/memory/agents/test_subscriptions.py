import itertools
import threading
import time
from datetime import timedelta
from datetime import datetime, timezone
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from memory.agents import subscriptions
from memory.agents.subscriptions import (
    IngestConfig,
    IngestFilter,
    ItemFacts,
    Me,
    changes_caused,
    content_version,
    item_facts,
    failed_filter,
    posted_ref,
    regex_search,
)
from memory.common.celery_app import FIRE_SUBSCRIPTION
from memory.common.db.models import (
    AgentDefinition,
    AgentRun,
    Subscription,
    Delivery,
    BeeperMessage,
    BlogPost,
    DiscordBot,
    DiscordChannel,
    DiscordMessage,
    DiscordServer,
    DiscordUser,
    GithubIssue,
    GithubPR,
    GithubPRData,
    HumanUser,
    MailMessage,
    Person,
    Task,
    SlackChannel,
    SlackMessage,
    SlackWorkspace,
)
from memory.common.db.models.slack import SlackApp, SlackUserCredentials
from memory.common.db.models.sources import CONTENT_FULL, CONTENT_METADATA, GithubRepo
from memory.common.content_processing import process_content_item
from tests.conftest import route_item, unique_sha256

SPEC = {"system_prompt": "x", "model": "anthropic/m", "reasoning": "high"}
TRIGGER_NAMES = (f"t{i}" for i in itertools.count())


def facts(**overrides):
    base: dict[str, Any] = dict(
        source_type="blog_post",
        tags=frozenset({"ai"}),
        channel_id=None,
        authors=frozenset({"alice", "u1"}),
        author_ids=frozenset({"u1"}),
        text="A post about Agent Runs",
    )
    return ItemFacts(**(base | overrides))


@pytest.mark.parametrize(
    "config,expected",
    [
        ({"filter": {}}, "set at least one of"),
        ({"filter": {"exclude_channel_ids": ["C1"]}}, "set at least one of"),
        (
            {"filter": {"known_people_only": True, "exclude_own": False, "exclude_changed_by": ["x"]}},
            "set at least one of",
        ),
        ({"filter": {"source_types": ["nope"]}}, "unknown source types"),
        ({"filter": {"regex": "("}}, "regex does not compile"),
        ({"filter": {"regex": "a" * 501}}, "at most 500"),
        # The engine unrolls counted repeats when it compiles: this one takes about 300 MB.
        ({"filter": {"regex": "(?:a{1000}){1000}"}}, "regex is too large"),
        ({"filter": {"regex": r"\p{L}{1000}\p{L}{1000}"}}, "regex is too large"),
        ({"filter": {"regex": "a{4294967295}"}}, "regex is too large"),
        (
            {"filter": {"tags_any": ["x"]}, "delivery": {"mode": "batch", "window_sec": 5}},
            "greater than or equal to 60",
        ),
        ({"filter": {"tags_any": ["x"]}, "bogus": 1}, "Extra inputs"),
        ({"filter": {"tags_any": ["x"]}, "on_changes": ["commits"]}, "on_changes needs on_edit"),
        (
            {"filter": {"tags_any": ["x"]}, "on_edit": True, "on_changes": ["pushed"]},
            "Input should be",
        ),
    ],
)
def test_config_validation_names_the_problem(config, expected):
    with pytest.raises(ValidationError, match=expected):
        IngestConfig.model_validate(config)


@pytest.mark.parametrize(
    "change",
    ["labels", "assignees", "draft", "checks_complete", "title", "due", "priority", "state"],
)
def test_on_changes_can_name_what_syncs_report(change):
    config = IngestConfig.model_validate(
        {"filter": {"tags_any": ["x"]}, "on_edit": True, "on_changes": [change]}
    )

    assert config.refires([change]) is True


@pytest.mark.parametrize(
    "f,expected",
    [
        ({"source_types": ["blog_post"]}, True),
        ({"source_types": ["mail_message"]}, False),
        ({"tags_any": ["ai", "x"]}, True),
        ({"tags_any": ["x"]}, False),
        ({"channel_ids": ["10"]}, False),
        ({"text_contains": ["agent runs"]}, True),
        ({"text_contains": ["nothing"]}, False),
        ({"regex": r"Agent\s+Runs"}, True),
        ({"regex": r"^Runs"}, False),
        ({"regex": r"\p{Lu}\w+\s+Runs"}, True),
        ({"regex": r"A.{0,5000}Runs"}, True),
        ({"tags_any": ["ai"], "exclude_authors": ["ALICE"]}, False),
        ({"tags_any": ["ai"], "text_contains": ["nothing"]}, False),
        ({"repos": ["EquiStamp/Memory"]}, True),
        ({"repos": ["equistamp/other"]}, False),
        ({"mentions_me": True}, True),
        ({"tags_any": ["ai"], "mentions_me": True, "repos": ["x/y"]}, False),
        ({"authors_any": ["U1", "bob"]}, True),
        # A name isn't an identity: anyone can take one.
        ({"authors_any": ["alice"]}, False),
        ({"dms_to_me": True}, False),
    ],
)
def test_matches_every_set_criterion(f, expected):
    item = facts(repo="equistamp/memory", mentions=frozenset({"200", "u_other"}))
    assert (failed_filter(IngestFilter.model_validate(f), item, Me(bots=frozenset({"200"}))) is None) is expected


@pytest.mark.parametrize("mine", [frozenset(), frozenset({"u_bot"})])
def test_mentions_me_needs_a_mention_of_one_of_mine(mine):
    f = IngestFilter.model_validate({"mentions_me": True})

    assert (failed_filter(f, facts(mentions=frozenset({"200"})), Me(bots=mine)) is None) is False


@pytest.mark.parametrize(
    "direct,collector,expected",
    [
        (True, "slack_app:1", True),
        (True, "slack_app:2", False),
        (True, None, False),
        (False, "slack_app:1", False),
    ],
)
def test_dms_to_me_are_direct_messages_that_reached_me(direct, collector, expected):
    f = IngestFilter.model_validate({"dms_to_me": True})
    me = Me(collectors=frozenset({"slack_app:1"}))

    assert (failed_filter(f, facts(direct=direct, collector=collector), me) is None) is expected


@pytest.mark.parametrize(
    "item,direct,collector",
    [
        (
            SlackMessage(
                type="slack_message",
                channel_id="D1",
                slack_app_id=3,
                channel=SlackChannel(id="D1", name="bob", channel_type="dm"),
            ),
            True,
            "slack_app:3",
        ),
        (
            SlackMessage(
                type="slack_message",
                channel_id="C1",
                slack_app_id=3,
                channel=SlackChannel(id="C1", name="general", channel_type="channel"),
            ),
            False,
            "slack_app:3",
        ),
        (
            DiscordMessage(
                type="discord_message",
                channel_id=10,
                author_id=1,
                channel=DiscordChannel(
                    id=10, name="bob", channel_type="dm", bot=DiscordBot(application_id=700)
                ),
            ),
            True,
            "discord_bot:700",
        ),
        (
            DiscordMessage(
                type="discord_message",
                channel_id=10,
                author_id=1,
                bot=DiscordBot(application_id=800),
                channel=DiscordChannel(
                    id=10, name="bob", channel_type="dm", bot=DiscordBot(application_id=700)
                ),
            ),
            True,
            "discord_bot:800",
        ),
        (BlogPost(type="blog_post"), False, None),
    ],
)
def test_message_facts_say_whether_they_are_direct_and_what_collected_them(item, direct, collector):
    got = subscriptions.with_direct(item_facts(item), item)

    assert (got.direct, got.collector) == (direct, collector)


@pytest.mark.parametrize(
    "f,changes,actors,expected",
    [
        ({}, ["review"], {}, ["review"]),
        ({"exclude_changed_by": ["Worker"]}, ["review"], {"review": ["worker"]}, []),
        (
            {"exclude_changed_by": ["worker"]},
            ["commits", "review"],
            {"review": ["worker"]},
            ["commits"],
        ),
        (
            {"exclude_changed_by": ["worker"]},
            ["review"],
            {"review": ["worker", "bob"]},
            ["review"],
        ),
        # A new item or an edit nobody is named for was made by its author.
        ({"exclude_changed_by": ["u1"]}, ["new"], {}, []),
        ({"exclude_changed_by": ["u1"]}, ["edited"], {}, []),
        ({"exclude_changed_by": ["u1"]}, ["state"], {}, ["state"]),
        ({"changed_by_any": ["bob"]}, ["review", "comments"], {"review": ["bob"]}, ["review"]),
        ({"changed_by_any": ["U1"]}, ["new"], {}, ["new"]),
        ({"changed_by_any": ["alice"]}, ["new"], {}, []),
        # Nobody is known to have made it, so it wasn't one of them.
        ({"changed_by_any": ["u1"]}, ["state"], {}, []),
    ],
)
def test_changes_are_kept_by_who_caused_them(f, changes, actors, expected):
    got = changes_caused(
        IngestFilter.model_validate({"tags_any": ["ai"]} | f), changes, actors, facts().author_ids
    )

    assert got == expected


@pytest.mark.parametrize(
    "item,author_ids",
    [
        (
            DiscordMessage(
                type="discord_message",
                channel_id=1,
                author_id=100,
                author=DiscordUser(id=100, username="alice"),
            ),
            {"100"},
        ),
        (SlackMessage(type="slack_message", channel_id="C1", author_id="U1", author_name="Bob"), {"u1"}),
        (BeeperMessage(type="beeper_message", chat_id=5, sender_id="@a:b", sender_name="A"), {"@a:b"}),
        (GithubPR(kind="pr", repo_path="o/r", author="Al"), {"al"}),
        # Anyone can write any From header.
        (MailMessage(sender="Al <al@example.com>"), set()),
        (BlogPost(type="blog_post", author="Al"), set()),
    ],
)
def test_only_ids_a_platform_vouches_for_identify_an_author(item, author_ids):
    assert item_facts(item).author_ids == frozenset(author_ids)


@pytest.mark.parametrize(
    "item,mentions",
    [
        (
            DiscordMessage(
                type="discord_message", channel_id=1, author_id=1, content="<@200> hi <@!201>"
            ),
            {"200", "201"},
        ),
        (
            SlackMessage(type="slack_message", channel_id="C1", content="<@U1> and <@W2|bob>"),
            {"u1", "w2"},
        ),
        (SlackMessage(type="slack_message", channel_id="C1", content="<#C1> <!here>"), set()),
    ],
)
def test_message_facts_carry_the_ids_they_mention(item, mentions):
    assert item_facts(item).mentions == frozenset(mentions)


def test_github_facts_carry_the_repo():
    item = GithubPR(kind="pr", repo_path="EquiStamp/Memory", author="al")

    assert item_facts(item).repo == "equistamp/memory"


@pytest.mark.parametrize("source_type", ["book_section", "email_attachment"])
@pytest.mark.parametrize(
    "f,expected",
    [
        ({"tags_any": ["ai"]}, "source_types"),
        ({"text_contains": ["agent"]}, "source_types"),
        ({"source_types": ["blog_post"]}, "source_types"),
        ({"source_types": ["book_section", "email_attachment"]}, None),
        ({"source_types": ["book_section", "email_attachment"], "tags_any": ["ai"]}, None),
    ],
)
def test_sections_and_attachments_only_match_a_filter_naming_their_type(source_type, f, expected):
    # One book is hundreds of sections: a filter written before they had events mustn't start firing on each.
    assert failed_filter(IngestFilter.model_validate(f), facts(source_type=source_type)) == expected


@pytest.mark.parametrize(
    "source_types,item,expected",
    [
        (["github_pr"], GithubPR(kind="pr", repo_path="o/r"), True),
        (["github_pr"], GithubIssue(kind="issue", repo_path="o/r"), False),
        (["github_issue"], GithubIssue(kind="issue", repo_path="o/r"), True),
        (["github_issue"], GithubPR(kind="pr", repo_path="o/r"), False),
    ],
)
def test_source_types_tell_prs_from_issues(source_types, item, expected):
    f = IngestFilter.model_validate({"source_types": source_types})

    assert (failed_filter(f, item_facts(item)) is None) is expected


def test_beeper_facts_carry_chat_and_sender():
    item = BeeperMessage(
        type="beeper_message", chat_id=5, sender_id="@a:beeper.com", sender_name="Alice"
    )

    got = item_facts(item)

    assert (got.channel_id, got.authors) == ("5", frozenset({"@a:beeper.com", "alice"}))


@pytest.mark.parametrize(
    "f,item,expected",
    [
        (
            {"source_types": ["slack_message"], "exclude_channel_ids": ["C1"]},
            SlackMessage(type="slack_message", channel_id="C1", message_ts="1.0"),
            False,
        ),
        # Slack thread replies carry their parent channel's id.
        (
            {"source_types": ["slack_message"], "exclude_channel_ids": ["C1"]},
            SlackMessage(
                type="slack_message", channel_id="C1", message_ts="2.0", thread_ts="1.0"
            ),
            False,
        ),
        (
            {"source_types": ["discord_message"], "exclude_channel_ids": ["10"]},
            DiscordMessage(type="discord_message", channel_id=10, author_id=1),
            False,
        ),
        (
            {"source_types": ["discord_message"], "exclude_channel_ids": ["10"]},
            DiscordMessage(
                type="discord_message",
                channel_id=20,
                author_id=1,
                channel=DiscordChannel(id=20, name="t", channel_type="thread", parent_id=10),
            ),
            False,
        ),
        (
            {"source_types": ["slack_message"], "exclude_channel_ids": ["C1"]},
            SlackMessage(type="slack_message", channel_id="C2", message_ts="1.0"),
            True,
        ),
        (
            {"source_types": ["discord_message"], "exclude_channel_ids": ["10"]},
            DiscordMessage(
                type="discord_message",
                channel_id=20,
                author_id=1,
                channel=DiscordChannel(id=20, name="t", channel_type="thread", parent_id=11),
            ),
            True,
        ),
        (
            {"channel_ids": ["10"]},
            DiscordMessage(
                type="discord_message",
                channel_id=20,
                author_id=1,
                channel=DiscordChannel(id=20, name="t", channel_type="thread", parent_id=10),
            ),
            True,
        ),
        (
            {"channel_ids": ["10"]},
            DiscordMessage(
                type="discord_message",
                channel_id=20,
                author_id=1,
                channel=DiscordChannel(id=20, name="t", channel_type="thread", parent_id=11),
            ),
            False,
        ),
        (
            {"channel_ids": ["C1", "C2"], "exclude_channel_ids": ["C2"]},
            SlackMessage(type="slack_message", channel_id="C1", message_ts="1.0"),
            True,
        ),
        (
            {"channel_ids": ["C1", "C2"], "exclude_channel_ids": ["C2"]},
            SlackMessage(type="slack_message", channel_id="C2", message_ts="1.0"),
            False,
        ),
        (
            {"channel_ids": [" C1 "], "exclude_channel_ids": [" C2"]},
            SlackMessage(type="slack_message", channel_id="C1", message_ts="1.0"),
            True,
        ),
        (
            {"channel_ids": [" C1 ", "C2"], "exclude_channel_ids": ["C2 "]},
            SlackMessage(type="slack_message", channel_id="C2", message_ts="1.0"),
            False,
        ),
    ],
)
def test_channel_filters_cover_a_channels_threads(f, item, expected):
    assert (failed_filter(IngestFilter.model_validate(f), item_facts(item)) is None) is expected


def test_regexes_match_off_the_main_thread():
    found = []
    worker = threading.Thread(target=lambda: found.append(regex_search("b+", "abbc")))
    worker.start()
    worker.join()

    assert found == [True]


def test_a_runaway_regex_times_out_as_no_match_named_apart():
    started = time.monotonic()
    runaway = IngestFilter.model_validate({"regex": r"(a|aa)+$"})

    assert regex_search(r"(a|aa)+$", "a" * 60 + "!") is None
    assert failed_filter(runaway, facts(text="a" * 60 + "!")) == "regex_timeout"
    assert time.monotonic() - started < 3


def test_discord_facts_carry_channel_and_author_identities():
    message = DiscordMessage(
        type="discord_message",
        channel_id=10,
        author_id=100,
        author=DiscordUser(id=100, username="Alice", display_name="Al"),
        content="hi",
        tags=["t"],
    )

    got = item_facts(message)

    assert (got.source_type, got.channel_id, got.authors, got.text) == (
        "discord_message",
        "10",
        frozenset({"100", "alice", "al"}),
        "hi",
    )


def make_definition(db, user):
    d = AgentDefinition(user_id=user.id, name="t", spec=SPEC)
    db.add(d)
    db.commit()
    return d


def make_subscription(db, definition, enabled=True, **config):
    t = Subscription(
        user_id=definition.user_id,
        name=next(TRIGGER_NAMES),
        definition_id=definition.id,
        handler={"agent": definition.id},
        kind="ingest",
        enabled=enabled,
        config=IngestConfig.model_validate(
            {"filter": {"tags_any": ["ai"]}} | config
        ).model_dump(mode="json"),
    )
    db.add(t)
    db.commit()
    return t


def blog_post(db, tags=("ai",), project_id=None, inserted_at=None):
    post = BlogPost(
        **({"inserted_at": inserted_at} if inserted_at else {}),
        sha256=unique_sha256("post"),
        modality="blog",
        title="Post",
        content="about agents",
        tags=list(tags),
        embed_status="STORED",
        project_id=project_id,
    )
    db.add(post)
    db.commit()
    return post


def test_per_item_subscriptions_fire_at_once(
    db_session, admin_user, no_celery_dispatch
):
    d = make_definition(db_session, admin_user)
    on = make_subscription(db_session, d)
    make_subscription(db_session, d, enabled=False)
    make_subscription(db_session, d, filter={"tags_any": ["other"]})
    post = blog_post(db_session)

    matched = route_item(db_session, post.id)

    assert matched == [on.id]
    no_celery_dispatch.assert_called_once_with(
        FIRE_SUBSCRIPTION,
        args=[on.id, [f"{post.id}:{content_version(post).hex()}"]],
    )


def test_code_slug_subscriptions_are_matched_and_fired(db_session, admin_user, no_celery_dispatch):
    slugged = Subscription(
        user_id=admin_user.id,
        name="q",
        handler={"agent": "fact-check"},
        kind="ingest",
        config=IngestConfig.model_validate({"filter": {"tags_any": ["ai"]}}).model_dump(),
    )
    db_session.add(slugged)
    db_session.commit()
    post = blog_post(db_session)

    assert route_item(db_session, post.id) == [slugged.id]
    no_celery_dispatch.assert_called_once_with(
        FIRE_SUBSCRIPTION, args=[slugged.id, [f"{post.id}:{content_version(post).hex()}"]]
    )


@pytest.mark.parametrize(
    "with_definition,handler",
    [
        (True, {"agent": 999}),
        (True, {"queue": "inbox"}),
        (False, {"agent": 1}),
        (False, {}),
        (False, {"agent": "x", "queue": "y"}),
        (False, {"agent": ""}),
        (False, {"queue": ""}),
        (False, {"queue": "inbox", "extra": 1}),
    ],
)
def test_a_subscriptions_handler_must_agree_with_its_definition(
    db_session, admin_user, with_definition, handler
):
    d = make_definition(db_session, admin_user)
    db_session.add(
        Subscription(
            user_id=admin_user.id,
            name="t",
            definition_id=d.id if with_definition else None,
            handler=handler,
            kind="ingest",
            config={},
        )
    )

    with pytest.raises(IntegrityError, match="subscriptions_handler_check"):
        db_session.commit()


def test_items_the_owner_cannot_read_never_match(
    db_session, regular_user, no_celery_dispatch
):
    d = make_definition(db_session, regular_user)
    make_subscription(db_session, d)
    post = blog_post(db_session, project_id=None)

    assert route_item(db_session, post.id) == []
    no_celery_dispatch.assert_not_called()


@pytest.mark.parametrize(
    "made_by_owner, linked_to_me, fires",
    [
        # Another user's item that names the owner (as attendee, correspondent): theirs to send.
        (False, False, False),
        (False, True, True),
        (True, False, True),
    ],
)
def test_items_readable_only_through_a_person_link_match_on_opt_in(
    db_session, regular_user, no_celery_dispatch, made_by_owner, linked_to_me, fires
):
    me = Person(identifier="me", display_name="Me", user_id=regular_user.id)
    db_session.add(me)
    d = make_definition(db_session, regular_user)
    make_subscription(db_session, d, filter={"tags_any": ["ai"], "linked_to_me": linked_to_me})
    post = blog_post(db_session, project_id=None)
    post.creator_id = regular_user.id if made_by_owner else None
    post.people.append(me)
    db_session.commit()

    assert bool(route_item(db_session, post.id)) is fires


def discord_message(db, author_id, bot_token="tok", content="ai news", owner=None):
    bot = DiscordBot(
        id=200, application_id=200, name="ourbot", created_by_user_id=owner and owner.id
    )
    bot.token = bot_token
    db.add_all(
        [
            DiscordServer(id=1, name="s"),
            DiscordUser(id=100, username="alice"),
            DiscordUser(id=200, username="ourbot"),
            bot,
        ]
    )
    db.flush()
    db.add(DiscordChannel(id=10, server_id=1, name="general", channel_type="text"))
    db.flush()
    message = DiscordMessage(
        sha256=unique_sha256("dm"),
        modality="message",
        content=content,
        message_id=1,
        channel_id=10,
        server_id=1,
        author_id=author_id,
        sent_at=datetime.now(timezone.utc),
        embed_status="STORED",
        tags=["ai"],
    )
    db.add(message)
    db.commit()
    return message


@pytest.mark.parametrize(
    "author_id, bot_token, fires",
    [(100, "tok", True), (200, "tok", False), (200, None, True)],
)
def test_our_own_discord_bots_never_trigger(
    db_session, admin_user, no_celery_dispatch, author_id, bot_token, fires
):
    """Only bots that authenticate with a token are known to post as their
    application id; a token-less row's id is just what its owner typed."""
    make_subscription(db_session, make_definition(db_session, admin_user))
    message = discord_message(db_session, author_id, bot_token)

    assert bool(route_item(db_session, message.id)) is fires


def test_a_name_that_spells_our_bots_id_still_triggers(db_session, admin_user, no_celery_dispatch):
    """Anyone can take a display name; only an id says who posted."""
    make_subscription(db_session, make_definition(db_session, admin_user))
    message = discord_message(db_session, 100)
    db_session.get(DiscordUser, 100).username = "200"
    db_session.commit()

    assert route_item(db_session, message.id) != []


@pytest.mark.parametrize("content,fires", [("<@200>", True), ("hi", False)])
def test_a_short_message_mentioning_our_bot_fires(
    db_session, admin_user, no_celery_dispatch, content, fires
):
    subscription = make_subscription(
        db_session,
        make_definition(db_session, admin_user),
        filter={"source_types": ["discord_message"], "mentions_me": True},
    )
    message = discord_message(db_session, 100, content=content, owner=admin_user)
    message.embed_status = "RAW"

    process_content_item(message, db_session)

    assert message.embed_status == "SKIPPED"
    assert subscriptions.route_events() == ([subscription.id] if fires else [])


def slack_message(db, owner, author_id):
    app = SlackApp(client_id="c", name="app")
    db.add_all([app, SlackWorkspace(id="T1", name="w")])
    db.flush()
    db.add_all(
        [
            SlackChannel(id="C1", workspace_id="T1", name="general", channel_type="channel"),
            SlackUserCredentials(
                slack_app_id=app.id,
                workspace_id="T1",
                user_id=owner.id,
                slack_user_id="U_OWNER",
                bot_user_id="U_BOT",
            ),
        ]
    )
    db.flush()
    message = SlackMessage(
        sha256=unique_sha256("sm"),
        modality="message",
        content="ai news",
        message_ts="1.0",
        channel_id="C1",
        workspace_id="T1",
        author_id=author_id,
        embed_status="STORED",
        tags=["ai"],
    )
    db.add(message)
    db.commit()
    return message


@pytest.mark.parametrize(
    "exclude_own,author_id,fires",
    [
        (None, "U_OTHER", True),
        (None, "U_OWNER", False),
        (None, "U_BOT", False),
        (True, "U_OWNER", False),
        (False, "U_OWNER", True),
        (False, "U_BOT", False),
    ],
)
def test_the_owners_slack_user_triggers_only_without_exclude_own_and_bot_users_never(
    db_session, admin_user, no_celery_dispatch, exclude_own, author_id, fires
):
    f = {"tags_any": ["ai"]} | ({} if exclude_own is None else {"exclude_own": exclude_own})
    make_subscription(db_session, make_definition(db_session, admin_user), filter=f)
    message = slack_message(db_session, admin_user, author_id)

    assert bool(route_item(db_session, message.id)) is fires


def delivery(item_id, version, edited=False, changes=()):
    return Delivery(
        item_id=item_id, content_hash=version, edited=edited, changes=list(changes)
    )


def test_dedupe_keys_ignore_order_and_change_with_the_claimed_version():
    a = delivery(1, b"\x01" * 32)
    b = delivery(5, b"\x05" * 32)
    b_edited = delivery(5, b"\x06" * 32, edited=True)

    assert subscriptions.dedupe_key(3, [b, a]) == subscriptions.dedupe_key(3, [a, b])
    assert subscriptions.dedupe_key(3, [b]) == f"3:5:{'05' * 8}"
    assert subscriptions.dedupe_key(3, [b]) != subscriptions.dedupe_key(3, [b_edited])


@pytest.mark.parametrize(
    "deliveries,expected",
    [
        (
            [delivery(1, b"a", changes=["new"]), delivery(2, b"b", True, ["commits"])],
            {"1": ["new"], "2": ["commits"]},
        ),
        # Buffered fresh, then edited before the batch went out: the run is its first sight.
        (
            [delivery(1, b"a", changes=["new"]), delivery(1, b"b", True, ["comments", "edited"])],
            {"1": ["new"]},
        ),
        # Never seen, matched for the news its sync reported.
        (
            [delivery(1, b"a", changes=["commits", "new"]), delivery(1, b"b", True, ["comments"])],
            {"1": ["commits", "new"]},
        ),
    ],
)
def test_changes_by_item_merges_each_items_deliveries(deliveries, expected):
    assert subscriptions.changes_by_item(deliveries) == expected


def test_content_versions_follow_what_an_agent_sees():
    post = BlogPost(title="T", content="body")
    retitled = BlogPost(title="T2", content="body")
    slack = SlackMessage(content="hi <@U1>", resolved_content="hi @al")
    slack_edited = SlackMessage(content="bye <@U1>", resolved_content="bye @al")

    assert content_version(post) == content_version(BlogPost(title="T", content="body"))
    assert content_version(post) != content_version(retitled)
    assert content_version(slack) != content_version(slack_edited)


def pr(**overrides):
    fields = {
        "title": "T",
        "content": "body",
        "head_sha": "a",
        "state": "open",
        "checks": {"tests": "failure"},
        "labels": ["bug"],
        "assignees": ["bo"],
        "draft": False,
    }
    return GithubPR(**{**fields, **overrides})


@pytest.mark.parametrize(
    "changed",
    [
        {"head_sha": "b"},
        {"state": "closed"},
        {"merged_at": datetime(2024, 1, 2, tzinfo=timezone.utc)},
        {"checks": {"tests": "success"}},
        {"pr_data": GithubPRData(reviews=[{"id": 1, "state": "approved"}])},
        {"labels": ["bug", "urgent"]},
        {"assignees": ["al"]},
        {"draft": True},
    ],
)
def test_content_version_counts_what_a_github_sync_reports(changed):
    assert content_version(pr()) == content_version(pr())
    assert content_version(pr()) != content_version(pr(**changed))


STORED_FIELDS = {
    "body_hash": "body",
    "github_updated_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
    "pr_data": GithubPRData(review_comments=[{"id": 9}]),
}

STANDIN_CHANGES = [
    {"body_hash": "edited"},
    {"github_updated_at": datetime(2024, 1, 2, tzinfo=timezone.utc)},
    {"github_updated_at": None},
    {"pr_data": GithubPRData(review_comments=[{"id": 9}, {"id": 10}])},
]

REPOS = [
    None,
    GithubRepo(content_mode=CONTENT_FULL),
    GithubRepo(content_mode=CONTENT_METADATA),
]


def stored_pr(repo, **changed):
    return pr(repo=repo, **{**STORED_FIELDS, **changed})


@pytest.mark.parametrize("changed", STANDIN_CHANGES)
@pytest.mark.parametrize("repo", REPOS)
def test_content_version_counts_body_hash_updated_at_and_review_comments(changed, repo):
    assert content_version(stored_pr(repo)) == content_version(stored_pr(repo))
    assert content_version(stored_pr(repo)) != content_version(stored_pr(repo, **changed))


def test_content_version_ignores_the_comment_count():
    assert content_version(stored_pr(None, comment_count=1)) == content_version(
        stored_pr(None, comment_count=2)
    )


@pytest.mark.parametrize("before", [CONTENT_FULL, CONTENT_METADATA])
@pytest.mark.parametrize("after", [CONTENT_FULL, CONTENT_METADATA])
def test_flipping_the_repo_content_mode_keeps_the_item_version(before, after):
    item = stored_pr(GithubRepo(content_mode=before))
    version = content_version(item)

    assert item.repo is not None
    item.repo.content_mode = after
    flipped = content_version(item)
    item.repo = None

    assert (flipped, content_version(item)) == (version, version)


def test_content_version_ignores_label_and_assignee_order():
    assert content_version(pr(labels=["urgent", "bug"], assignees=["bo", "al"])) == content_version(
        pr(labels=["bug", "urgent"], assignees=["al", "bo"])
    )


@pytest.mark.parametrize("on_edit", [False, True])
@pytest.mark.parametrize(
    "delivery", [{"mode": "per_item"}, {"mode": "batch", "window_sec": 60, "max_items": 10}]
)
def test_reprocessing_a_matched_item_matches_nothing(
    db_session, admin_user, no_celery_dispatch, delivery, on_edit
):
    subscription = make_subscription(
        db_session,
        make_definition(db_session, admin_user),
        delivery=delivery,
        on_edit=on_edit,
    )
    post = blog_post(db_session)

    first = route_item(db_session, post.id)
    again = route_item(db_session, post.id)

    assert (first, again) == ([subscription.id], [])
    assert db_session.query(Delivery).count() == 1


def edit(db, item):
    """Change the content only: not every ingester updates sha256 on an edit."""
    item.content = f"{item.content}, edited"
    db.commit()


@pytest.mark.parametrize("on_edit,runs", [(False, 1), (True, 2)])
def test_an_edit_fires_again_only_with_on_edit(
    db_session, admin_user, no_celery_dispatch, on_edit, runs
):
    make_subscription(db_session, make_definition(db_session, admin_user), on_edit=on_edit)
    post = blog_post(db_session)

    route_item(db_session, post.id)
    edit(db_session, post)
    route_item(db_session, post.id)
    route_item(db_session, post.id)

    assert no_celery_dispatch.call_count == runs
    assert db_session.query(Delivery).count() == runs


def test_on_changes_limits_which_edits_fire(
    db_session, admin_user, no_celery_dispatch
):
    subscription = make_subscription(
        db_session, make_definition(db_session, admin_user), on_edit=True, on_changes=["commits"]
    )
    post = blog_post(db_session)

    new = route_item(db_session, post.id, changes=["state"])
    edit(db_session, post)
    commented = route_item(db_session, post.id, changes=["comments"])
    unknown = route_item(db_session, post.id)
    pushed = route_item(db_session, post.id, changes=["comments", "commits"])

    assert (new, commented, unknown, pushed) == ([subscription.id], [], [], [subscription.id])
    assert sorted(m.changes for m in db_session.query(Delivery)) == [
        ["comments", "commits"],
        ["new", "state"],
    ]


@pytest.mark.parametrize(
    "change, tag",
    [
        (lambda task: setattr(task, "status", "done"), "state"),
        (lambda task: setattr(task, "priority", "urgent"), "priority"),
        (lambda task: setattr(task, "task_title", "Pay rent today"), "title"),
        (lambda task: setattr(task, "due_date", datetime(2030, 1, 1, tzinfo=timezone.utc)), "due"),
        (lambda task: task.people.append(Person(identifier="alice", display_name="Alice")), "assignees"),
    ],
)
def test_a_task_change_reaches_an_on_edit_subscription_that_saw_the_task(
    db_session, admin_user, no_celery_dispatch, change, tag
):
    subscription = make_subscription(db_session, make_definition(db_session, admin_user), on_edit=True)
    task = Task(
        task_title="Pay rent", status="pending", tags=["ai"], sha256=unique_sha256("task"), modality="task",
        embed_status="STORED", creator_id=admin_user.id,
    )
    db_session.add(task)
    db_session.commit()
    first = route_item(db_session, task.id, changes=["new"])

    change(task)
    db_session.commit()

    assert (first, route_item(db_session, task.id, changes=[tag])) == ([subscription.id], [subscription.id])


def test_a_batch_holds_each_version_of_an_item_edited_while_waiting(
    db_session, admin_user, no_celery_dispatch
):
    subscription = make_subscription(
        db_session,
        make_definition(db_session, admin_user),
        delivery={"mode": "batch", "window_sec": 60, "max_items": 10},
        on_edit=True,
    )
    post = blog_post(db_session)

    first = route_item(db_session, post.id)
    edit(db_session, post)
    edited = route_item(db_session, post.id)

    assert (first, edited) == ([subscription.id], [subscription.id])
    assert sorted(m.edited for m in db_session.query(Delivery)) == [False, True]


@pytest.mark.parametrize("on_edit", [False, True])
def test_items_stored_before_the_subscription_was_active_never_match(
    db_session, admin_user, no_celery_dispatch, on_edit
):
    subscription = make_subscription(
        db_session, make_definition(db_session, admin_user), on_edit=on_edit
    )
    old = blog_post(db_session, inserted_at=subscription.active_since - timedelta(minutes=1))

    before = route_item(db_session, old.id)
    edit(db_session, old)

    assert (before, route_item(db_session, old.id)) == ([], [])


def test_an_edit_to_an_item_matched_long_ago_still_fires(
    db_session, admin_user, no_celery_dispatch
):
    long_ago = datetime.now(timezone.utc) - timedelta(days=60)
    subscription = make_subscription(
        db_session, make_definition(db_session, admin_user), on_edit=True
    )
    subscription.active_since = long_ago
    post = blog_post(db_session, inserted_at=long_ago)
    db_session.add(
        Delivery(
            subscription_id=subscription.id,
            item_id=post.id,
            content_hash=content_version(post),
            created_at=long_ago,
        )
    )
    db_session.commit()

    unchanged = route_item(db_session, post.id)
    edit(db_session, post)

    assert (unchanged, route_item(db_session, post.id)) == ([], [subscription.id])


@pytest.mark.parametrize(
    "keeps_newest,kept",
    [
        ({}, {b"fresh", b"edited new", b"pending"}),
        ({"on_edit": True}, {b"fresh", b"stale newest", b"edited new", b"pending"}),
        # A removal needs to know the item was delivered.
        ({"on_remove": True}, {b"fresh", b"stale newest", b"edited new", b"pending"}),
    ],
)
def test_old_claims_are_purged_but_on_edit_and_on_remove_keep_each_present_items_newest(
    db_session, admin_user, keeps_newest, kept
):
    subscription = make_subscription(db_session, make_definition(db_session, admin_user), **keeps_newest)
    fresh, stale, edited, stuck, gone = (blog_post(db_session) for _ in range(5))
    now = datetime.now(timezone.utc)
    claims = [
        (fresh, b"fresh", now, "done"),
        (stale, b"stale oldest", now - timedelta(days=40), "done"),
        (stale, b"stale newest", now - timedelta(days=31), "skipped:inaccessible"),
        (edited, b"edited old", now - timedelta(days=40), "done"),
        (edited, b"edited new", now, "done"),
        (stuck, b"pending", now - timedelta(days=40), "pending"),
        (gone, b"gone newest", now - timedelta(days=31), "done"),
    ]
    db_session.add_all(
        Delivery(
            subscription_id=subscription.id, item_id=item.id, content_hash=version, created_at=at, status=status
        )
        for item, version, at, status in claims
    )
    db_session.delete(gone)
    db_session.commit()

    purged = subscriptions.purge_deliveries(db_session, timedelta(days=30))

    assert purged == len(claims) - len(kept)
    assert {bytes(m.content_hash) for m in db_session.query(Delivery)} == kept


def test_items_older_than_claim_retention_never_match(
    db_session, admin_user, no_celery_dispatch
):
    subscription = make_subscription(db_session, make_definition(db_session, admin_user))
    subscription.active_since = datetime.now(timezone.utc) - timedelta(days=60)
    db_session.commit()
    old = blog_post(
        db_session,
        inserted_at=datetime.now(timezone.utc) - subscriptions.DELIVERY_RETENTION - timedelta(hours=1),
    )

    assert route_item(db_session, old.id) == []


def queue_subscription(db, owner, **filter_fields):
    t = Subscription(
        user_id=owner.id,
        name=next(TRIGGER_NAMES),
        handler={"queue": "inbox"},
        kind="ingest",
        config=IngestConfig.model_validate(
            {"filter": {"tags_any": ["ai"]} | filter_fields}
        ).model_dump(mode="json"),
    )
    db.add(t)
    db.commit()
    return t


@pytest.mark.parametrize("queue_filter,queue_sees_it", [({}, True), ({"exclude_own": True}, False)])
def test_only_queue_handlers_see_their_owners_own_slack_messages_by_default(
    db_session, admin_user, no_celery_dispatch, queue_filter, queue_sees_it
):
    """For a bot its owner talks to, the owner's messages are the input."""
    agent_handled = make_subscription(db_session, make_definition(db_session, admin_user))
    queued = queue_subscription(db_session, admin_user, **queue_filter)
    message = slack_message(db_session, admin_user, "U_OWNER")

    matched = route_item(db_session, message.id)

    assert (queued.id in matched, agent_handled.id in matched) == (queue_sees_it, False)


@pytest.fixture
def stranger(db_session):
    """A non-admin who isn't the subscription's owner."""
    user = HumanUser(name="S", email="s@example.com", password_hash="x", scopes=["read"])
    db_session.add(user)
    db_session.commit()
    return user


def known_people_subscription(db, owner):
    owner.scopes = ["read"]
    db.commit()
    return make_subscription(
        db, make_definition(db, owner), filter={"tags_any": ["ai"], "known_people_only": True}
    )


def message_by_person(db, owner, **person):
    """A Discord message the owner can read, by an author linked to a new Person."""
    message = discord_message(db, 100)
    message.creator_id = owner.id
    alice = Person(identifier="alice", display_name="Alice", **person)
    db.add(alice)
    db.flush()
    db.get(DiscordUser, 100).person_id = alice.id
    db.commit()
    return message


@pytest.mark.parametrize(
    "made_by,fires", [("regular_user", True), ("admin_user", True), ("stranger", False)]
)
def test_known_people_only_trusts_persons_the_owner_or_an_admin_recorded(
    request, db_session, regular_user, no_celery_dispatch, made_by, fires
):
    """A non-admin could record a Person under anyone's account."""
    known_people_subscription(db_session, regular_user)
    maker = request.getfixturevalue(made_by)
    message = message_by_person(db_session, regular_user, creator_id=maker.id)

    assert bool(route_item(db_session, message.id)) is fires


def test_persons_ingest_made_vouch_for_nobody(db_session, regular_user, no_celery_dispatch):
    """Ingest makes a Person for everyone it sees."""
    known_people_subscription(db_session, regular_user)
    message = message_by_person(db_session, regular_user)

    assert route_item(db_session, message.id) == []


@pytest.mark.parametrize(
    "f,linked_to,fires",
    [
        ({"tags_any": ["ai"]}, "regular_user", False),
        ({"tags_any": ["ai"], "exclude_own": False}, "regular_user", True),
        ({"tags_any": ["ai"]}, "stranger", True),
    ],
)
def test_the_owners_linked_discord_account_triggers_only_without_exclude_own(
    request, db_session, regular_user, no_celery_dispatch, f, linked_to, fires
):
    make_subscription(db_session, make_definition(db_session, regular_user), filter=f)
    linked = request.getfixturevalue(linked_to)
    message = message_by_person(db_session, regular_user, user_id=linked.id)

    assert bool(route_item(db_session, message.id)) is fires


def test_persons_linked_to_a_user_are_known(
    db_session, regular_user, stranger, no_celery_dispatch
):
    subscription = known_people_subscription(db_session, regular_user)
    message = message_by_person(db_session, regular_user, user_id=stranger.id)

    assert route_item(db_session, message.id) == [subscription.id]


@pytest.mark.parametrize("slack_user,fires", [("U_OTHER", True), ("U_ELSE", False)])
def test_known_people_only_finds_slack_authors_by_their_slack_id(
    db_session, admin_user, no_celery_dispatch, slack_user, fires
):
    make_subscription(
        db_session,
        make_definition(db_session, admin_user),
        filter={"tags_any": ["ai"], "known_people_only": True},
    )
    message = slack_message(db_session, admin_user, "U_OTHER")
    db_session.add(
        Person(
            identifier="bob",
            display_name="Bob",
            creator_id=admin_user.id,
            contact_info={"slack": {"T1": {"user_id": slack_user}}},
        )
    )
    db_session.commit()

    assert bool(route_item(db_session, message.id)) is fires


def slack_thread(db, owner, root_author, reply_thread_ts):
    """A root by root_author and a reply to it by someone else; returns the reply."""
    root = slack_message(db, owner, root_author)
    root.thread_ts = "1.0"
    reply = SlackMessage(
        sha256=unique_sha256("sm"),
        modality="message",
        content="ai news",
        message_ts="2.0",
        thread_ts=reply_thread_ts,
        channel_id="C1",
        workspace_id="T1",
        author_id="U_OTHER",
        embed_status="STORED",
        tags=["ai"],
    )
    db.add(reply)
    db.commit()
    return reply


@pytest.mark.parametrize(
    "root_author,thread_ts,fires",
    [("U_OWNER", "1.0", True), ("U_BOT", "1.0", True), ("U_X", "1.0", False), ("U_OWNER", None, False)],
)
def test_threads_im_in_match_slack_threads_my_user_or_bot_posted_in(
    db_session, admin_user, no_celery_dispatch, root_author, thread_ts, fires
):
    make_subscription(
        db_session,
        make_definition(db_session, admin_user),
        filter={"source_types": ["slack_message"], "threads_im_in": True},
    )
    reply = slack_thread(db_session, admin_user, root_author, thread_ts)

    assert bool(route_item(db_session, reply.id)) is fires


@pytest.mark.parametrize("starter_author,fires", [(200, True), (100, False)])
def test_threads_im_in_match_discord_threads_my_bot_started(
    db_session, admin_user, no_celery_dispatch, starter_author, fires
):
    make_subscription(
        db_session,
        make_definition(db_session, admin_user),
        filter={"source_types": ["discord_message"], "threads_im_in": True},
    )
    starter = discord_message(db_session, starter_author, owner=admin_user)
    starter.message_id = 20
    db_session.add(
        DiscordChannel(id=20, server_id=1, name="t", channel_type="thread", parent_id=10)
    )
    db_session.flush()
    reply = DiscordMessage(
        sha256=unique_sha256("dm"),
        modality="message",
        content="ai news",
        message_id=21,
        channel_id=20,
        server_id=1,
        author_id=100,
        sent_at=datetime.now(timezone.utc),
        embed_status="STORED",
        tags=["ai"],
    )
    db_session.add(reply)
    db_session.commit()

    assert bool(route_item(db_session, reply.id)) is fires


@pytest.mark.parametrize("app_owner,fires", [("admin_user", True), ("stranger", False)])
def test_dms_to_me_match_direct_messages_through_my_slack_app(
    request, db_session, admin_user, no_celery_dispatch, app_owner, fires
):
    make_subscription(db_session, make_definition(db_session, admin_user), filter={"dms_to_me": True})
    message = slack_message(db_session, admin_user, "U_OTHER")
    app = db_session.query(SlackApp).one()
    app.created_by_user_id = request.getfixturevalue(app_owner).id
    db_session.add(SlackChannel(id="D1", workspace_id="T1", name="bob", channel_type="dm"))
    db_session.flush()
    message.channel_id, message.slack_app_id = "D1", app.id
    db_session.commit()

    assert bool(route_item(db_session, message.id)) is fires


@pytest.mark.parametrize("bot_owner,fires", [("admin_user", True), ("stranger", False)])
def test_dms_to_me_match_discord_dms_to_my_bot(
    request, db_session, admin_user, no_celery_dispatch, bot_owner, fires
):
    make_subscription(db_session, make_definition(db_session, admin_user), filter={"dms_to_me": True})
    message = discord_message(db_session, 100, owner=request.getfixturevalue(bot_owner))
    db_session.add(DiscordChannel(id=30, name="alice", channel_type="dm", bot_id=200))
    db_session.flush()
    message.channel_id, message.server_id = 30, None
    db_session.commit()

    assert bool(route_item(db_session, message.id)) is fires


def own_discord_message(db, owner, bot_owner, channel_id, author_id):
    """A Discord message by `author_id`, where 100 is the owner's linked account, 200
    the bot `bot_owner` registered, channel 10 a server channel and 30 a DM with the bot."""
    message = discord_message(db, author_id, owner=bot_owner)
    me = Person(identifier="me", display_name="Me", user_id=owner.id)
    db.add_all([me, DiscordChannel(id=30, name="me", channel_type="dm", bot_id=200)])
    db.flush()
    db.get(DiscordUser, 100).person_id = me.id
    message.channel_id, message.server_id = channel_id, {10: 1, 30: None}[channel_id]
    db.commit()
    return message


def own_slack_message(db, owner, app_owner, channel_id, author_id):
    """A Slack message by `author_id` collected by an app `app_owner` registered, in
    C1, a public channel, or D1, a DM with the app's bot user U_BOT."""
    message = slack_message(db, owner, author_id)
    app = db.query(SlackApp).one()
    app.created_by_user_id = app_owner.id
    db.add(SlackChannel(id="D1", workspace_id="T1", name="me", channel_type="dm"))
    db.flush()
    message.channel_id, message.slack_app_id = channel_id, app.id
    db.commit()
    return message


@pytest.mark.parametrize(
    "make_message,channel_id,collector_owner,author_id,fires",
    [
        # Writing to your own bot is how you address your agent.
        (own_discord_message, 30, "admin_user", 100, True),
        (own_slack_message, "D1", "admin_user", "U_OWNER", True),
        (own_discord_message, 10, "admin_user", 100, False),
        (own_slack_message, "C1", "admin_user", "U_OWNER", False),
        (own_discord_message, 30, "stranger", 100, False),
        (own_slack_message, "D1", "stranger", "U_OWNER", False),
        # The bot's replies in that DM never re-trigger its agent.
        (own_discord_message, 30, "admin_user", 200, False),
        (own_slack_message, "D1", "admin_user", "U_BOT", False),
    ],
)
def test_exclude_own_keeps_my_direct_messages_to_my_own_bots(
    request, db_session, admin_user, no_celery_dispatch, make_message, channel_id, collector_owner, author_id, fires
):
    make_subscription(db_session, make_definition(db_session, admin_user))
    collector = request.getfixturevalue(collector_owner)
    message = make_message(db_session, admin_user, collector, channel_id, author_id)

    assert bool(route_item(db_session, message.id)) is fires


@pytest.mark.parametrize(
    "changes,delivered",
    [(["review"], []), (["commits", "review"], [["commits", "new"]])],
)
def test_changes_only_excluded_identities_made_never_fire(
    db_session, admin_user, no_celery_dispatch, changes, delivered
):
    make_subscription(
        db_session,
        make_definition(db_session, admin_user),
        filter={"tags_any": ["ai"], "exclude_changed_by": ["review-bot"]},
    )
    post = blog_post(db_session)

    route_item(db_session, post.id, changes=changes, actors={"review": ["Review-Bot"]})

    assert [m.changes for m in db_session.query(Delivery)] == delivered


@pytest.mark.parametrize(
    "item,ref",
    [
        (SlackMessage(type="slack_message", channel_id="C1", message_ts="1.5"), ("slack", "C1:1.5")),
        (DiscordMessage(type="discord_message", channel_id=1, author_id=1, message_id=99), ("discord", "99")),
        (MailMessage(message_id="<a@b>"), ("email", "<a@b>")),
        (BeeperMessage(type="beeper_message", chat_id=1, message_id="m1"), ("beeper", "m1")),
        # A worker's comments and reviews change a PR; they don't post one.
        (GithubPR(kind="pr", repo_path="EquiStamp/Memory", number=7), None),
        (BlogPost(type="blog_post"), None),
    ],
)
def test_items_name_themselves_as_a_report_names_what_it_posted(item, ref):
    assert posted_ref(item) == ref


def posted_run(db, subscription, posted, age=timedelta(0)):
    run = AgentRun(
        user_id=subscription.user_id,
        spec=SPEC,
        input="x",
        trigger_kind="ingest",
        trigger_ref={},
        max_cost_usd=1,
        subscription_id=subscription.id,
        status="done",
        posted=posted,
        created_at=datetime.now(timezone.utc) - age,
    )
    db.add(run)
    db.commit()
    return run


@pytest.mark.parametrize(
    "posted,age,poster_fires",
    [
        ([{"source": "slack", "external_id": "C1:1.0"}], timedelta(0), False),
        ([{"source": "slack", "external_id": "C2:1.0"}], timedelta(0), True),
        ([{"source": "discord", "external_id": "C1:1.0"}], timedelta(0), True),
        # Posts are ingested within minutes, so older reports aren't searched.
        ([{"source": "slack", "external_id": "C1:1.0"}], timedelta(days=8), True),
    ],
)
def test_what_a_subscriptions_runs_posted_never_triggers_it_again(
    db_session, admin_user, no_celery_dispatch, posted, age, poster_fires
):
    d = make_definition(db_session, admin_user)
    poster, other = make_subscription(db_session, d), make_subscription(db_session, d)
    posted_run(db_session, poster, posted, age)
    message = slack_message(db_session, admin_user, "U_OTHER")

    matched = route_item(db_session, message.id)

    assert (poster.id in matched, other.id in matched) == (poster_fires, True)


@pytest.mark.parametrize("offset, poster_fires", [(0, False), (1000, True)])
def test_an_item_a_queue_worker_reports_by_id_never_triggers_its_subscription(
    db_session, admin_user, no_celery_dispatch, offset, poster_fires
):
    # A queue worker's own tool calls carry no run, so a note or task it writes
    # is known to be its own only from its report
    d = make_definition(db_session, admin_user)
    poster, other = make_subscription(db_session, d), make_subscription(db_session, d)
    message = slack_message(db_session, admin_user, "U_OTHER")
    posted_run(db_session, poster, [{"item_id": message.id + offset}])

    matched = route_item(db_session, message.id)

    assert (poster.id in matched, other.id in matched) == (poster_fires, True)


@pytest.mark.parametrize("caused_by_writer, writer_fires", [(True, False), (False, True)])
def test_what_a_subscriptions_own_run_wrote_never_triggers_it_again(
    db_session, admin_user, no_celery_dispatch, caused_by_writer, writer_fires
):
    d = make_definition(db_session, admin_user)
    writer, other = make_subscription(db_session, d), make_subscription(db_session, d)
    run = posted_run(db_session, writer, None)
    message = slack_message(db_session, admin_user, "U_OTHER")

    matched = route_item(db_session, message.id, caused_by_run=run.id if caused_by_writer else None)

    assert (writer.id in matched, other.id in matched) == (writer_fires, True)


@pytest.mark.parametrize("depth", [1, 2])
def test_what_a_subscription_runs_descendant_wrote_never_triggers_it_again(
    db_session, admin_user, no_celery_dispatch, depth
):
    d = make_definition(db_session, admin_user)
    writer, other = make_subscription(db_session, d), make_subscription(db_session, d)
    run = posted_run(db_session, writer, None)
    for generation in range(1, depth + 1):
        run = AgentRun(
            user_id=admin_user.id, spec=SPEC, input="x", trigger_kind="agent", trigger_ref={},
            max_cost_usd=1, status="done", parent_run_id=run.id, depth=generation,
        )
        db_session.add(run)
        db_session.commit()
    message = slack_message(db_session, admin_user, "U_OTHER")

    matched = route_item(db_session, message.id, caused_by_run=run.id)

    assert (writer.id in matched, other.id in matched) == (False, True)


def test_a_regex_is_checked_by_the_engine_that_matches_it():
    f = IngestFilter.model_validate({"regex": r"\p{Lu}gent"})

    assert failed_filter(f, facts()) is None


def test_a_regex_the_engine_refuses_at_match_time_matches_nothing(caplog):
    with caplog.at_level("WARNING"):
        assert regex_search("(", "anything", subscription_id=7) is False

    assert [r.getMessage() for r in caplog.records] == ["subscription 7's regex could not be matched"]
