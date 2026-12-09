from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from memory.common import notify_delivery, settings
from memory.common.db.models.discord import DiscordBot, DiscordChannel, DiscordServer
from memory.common.db.models.slack import SlackApp, SlackChannel, SlackUserCredentials, SlackWorkspace
from memory.workers.tasks import notifications


def make_notification_params(channel, target, **kw):
    return notify_delivery.NotificationParams(
        notification_channel=channel,
        notification_target=target,
        message=kw.get("message", "hello"),
        user_id=kw.get("user_id", 1),
        topic=kw.get("topic"),
        data=kw.get("data", {}),
    )


@contextmanager
def null_session():
    yield None


# --- delivery-method derivation ---


@pytest.mark.parametrize(
    "target,is_dm",
    [
        ("U12345", True),
        ("W12345", True),
        ("C12345", False),
        ("G12345", False),
        ("D12345", False),
        ("u-lowercase-ok", True),
    ],
)
def test_slack_target_is_dm(target, is_dm):
    assert notify_delivery.slack_target_is_dm(target) is is_dm


@pytest.mark.parametrize(
    "target,is_channel",
    [
        ("424242", True),  # known channel id (created below)
        (424242, True),  # int snowflake (celery JSON boundary) ⇒ same answer
        ("999999", False),  # unknown id ⇒ treated as user DM
        (999999, False),  # int unknown id ⇒ user DM, not a crash
        ("not-a-number", False),
    ],
)
def test_discord_target_is_channel(db_session, target, is_channel):
    server = DiscordServer(id=700, name="G", collect_messages=False)
    db_session.add(server)
    db_session.add(
        DiscordChannel(id=424242, server_id=700, name="general", channel_type="text")
    )
    db_session.commit()
    assert notify_delivery.discord_target_is_channel(db_session, target) is is_channel


def test_send_via_discord_routes_to_channel(monkeypatch):
    calls = {}
    monkeypatch.setattr(notify_delivery, "make_session", null_session)
    monkeypatch.setattr(notify_delivery, "resolve_discord_bot_id", lambda s, p: 7)
    monkeypatch.setattr(notify_delivery, "discord_target_is_channel", lambda s, t: True)
    monkeypatch.setattr(
        notify_delivery.discord_utils,
        "send_to_channel",
        lambda bot, target, msg: calls.update(channel=(bot, target, msg)) or True,
    )
    monkeypatch.setattr(
        notify_delivery.discord_utils,
        "send_dm",
        lambda *a: calls.update(dm=a) or True,
    )
    assert (
        notify_delivery.send_via_discord(make_notification_params("discord", "555"))
        is True
    )
    assert calls["channel"] == (7, "555", "hello")
    assert "dm" not in calls


def test_send_via_discord_routes_to_dm(monkeypatch):
    calls = {}
    monkeypatch.setattr(notify_delivery, "make_session", null_session)
    monkeypatch.setattr(notify_delivery, "resolve_discord_bot_id", lambda s, p: 7)
    monkeypatch.setattr(
        notify_delivery, "discord_target_is_channel", lambda s, t: False
    )
    monkeypatch.setattr(
        notify_delivery.discord_utils,
        "send_to_channel",
        lambda *a: calls.update(channel=a) or True,
    )
    monkeypatch.setattr(
        notify_delivery.discord_utils,
        "send_dm",
        lambda bot, target, msg: calls.update(dm=(bot, target, msg)) or True,
    )
    assert (
        notify_delivery.send_via_discord(make_notification_params("discord", "778899"))
        is True
    )
    assert calls["dm"] == (7, "778899", "hello")
    assert "channel" not in calls


def test_send_via_discord_normalizes_int_target(monkeypatch):
    # An int snowflake target (raw from serialize() across the celery JSON
    # boundary) must not crash and must reach the collector API as a str.
    calls = {}
    monkeypatch.setattr(notify_delivery, "make_session", null_session)
    monkeypatch.setattr(notify_delivery, "resolve_discord_bot_id", lambda s, p: 7)
    monkeypatch.setattr(
        notify_delivery, "discord_target_is_channel", lambda s, t: False
    )
    monkeypatch.setattr(
        notify_delivery.discord_utils,
        "send_dm",
        lambda bot, target, msg: calls.update(dm=(bot, target, msg)) or True,
    )
    assert (
        notify_delivery.send_via_discord(make_notification_params("discord", 778899))
        is True
    )
    assert calls["dm"] == (7, "778899", "hello")


@pytest.fixture
def two_slack_workspaces(db_session, regular_user):
    """The user is connected to T1 (the older credential) and T2; C500 and U777 live in T2."""
    app = SlackApp(client_id="c", name="app", created_by_user_id=regular_user.id)
    db_session.add_all([app, SlackWorkspace(id="T1", name="one"), SlackWorkspace(id="T2", name="two")])
    db_session.flush()
    for workspace in ("T1", "T2"):
        credential = SlackUserCredentials(slack_app_id=app.id, workspace_id=workspace, user_id=regular_user.id)
        credential.access_token = f"tok-{workspace}"
        db_session.add(credential)
        db_session.flush()
    db_session.add(SlackChannel(id="C500", workspace_id="T2", name="alerts", channel_type="channel"))
    db_session.commit()
    return regular_user


@pytest.mark.parametrize(
    "target, expect_open",
    [("U777", True), ("C500", False)],
)
def test_slack_notifications_go_through_the_targets_workspace(monkeypatch, two_slack_workspaces, target, expect_open):
    calls = []

    async def fake_call(token, method, **kw):
        calls.append((token, method, kw))
        if token != "tok-T2":
            raise ValueError("Slack API error: user_not_found" if method == "conversations.open" else "Slack API error: channel_not_found")
        if method == "conversations.open":
            return {"channel": {"id": "D-opened"}}
        return {"ok": True}

    monkeypatch.setattr(notify_delivery, "async_slack_call", fake_call)

    params = make_notification_params("slack", target, user_id=two_slack_workspaces.id)
    assert notify_delivery.send_via_slack(params) is True

    posts = [(token, kw["channel"]) for token, method, kw in calls if method == "chat.postMessage"]
    assert posts[-1] == ("tok-T2", "D-opened" if expect_open else target)
    assert any(method == "conversations.open" for _, method, _ in calls) is expect_open


def test_a_known_channel_is_only_tried_in_its_own_workspace(monkeypatch, two_slack_workspaces):
    tokens = []

    async def fake_call(token, method, **kw):
        tokens.append(token)
        return {"ok": True}

    monkeypatch.setattr(notify_delivery, "async_slack_call", fake_call)

    assert notify_delivery.send_via_slack(make_notification_params("slack", "C500", user_id=two_slack_workspaces.id))
    assert tokens == ["tok-T2"]


@pytest.mark.parametrize("data", [{}, {"from_address": "me@example.com"}])
@pytest.mark.parametrize("send_enabled, sent", [(True, ["you@example.com"]), (False, [])])
def test_email_notifications_go_only_through_a_send_enabled_mailbox(
    monkeypatch, db_session, regular_user, add_sending_email, data, send_enabled, sent
):
    account = add_sending_email(regular_user, "me@example.com")
    account.send_enabled = send_enabled
    db_session.commit()
    outbox = []
    monkeypatch.setattr(notify_delivery, "prepare_send_config", lambda session, account: account.id)
    monkeypatch.setattr(
        notify_delivery, "send_email", lambda config, to, **kw: outbox.extend(to) or Mock(success=True)
    )

    delivered = notify_delivery.send_via_email(
        make_notification_params("email", "you@example.com", user_id=regular_user.id, data=data)
    )

    assert (delivered, outbox) == (send_enabled, sent)


@pytest.mark.parametrize(
    "reset_sender, password_reset, sent",
    [
        ("me@example.com", True, ["you@example.com"]),
        ("me@example.com", False, []),
        ("", True, []),
        ("other@example.com", True, []),
    ],
)
def test_reset_mail_goes_out_from_the_reset_sender_even_with_its_sending_off(
    monkeypatch, db_session, regular_user, add_sending_email, reset_sender, password_reset, sent
):
    account = add_sending_email(regular_user, "me@example.com")
    account.send_enabled = False
    db_session.commit()
    monkeypatch.setattr(settings, "PASSWORD_RESET_FROM_EMAIL", reset_sender)
    outbox = []
    monkeypatch.setattr(notify_delivery, "prepare_send_config", lambda session, account: account.id)
    monkeypatch.setattr(
        notify_delivery, "send_email", lambda config, to, **kw: outbox.extend(to) or Mock(success=True)
    )
    data = {"from_address": "me@example.com", "password_reset": password_reset}

    notify_delivery.send_via_email(
        make_notification_params("email", "you@example.com", user_id=regular_user.id, data=data)
    )

    assert outbox == sent


@pytest.mark.parametrize(
    "channel, sender",
    [("discord", "send_via_discord"), ("slack", "send_via_slack"), ("email", "send_via_email")],
)
def test_deliver_notification_routes_by_channel(monkeypatch, channel, sender):
    sent = []
    for name in ("send_via_discord", "send_via_slack", "send_via_email"):
        monkeypatch.setattr(notify_delivery, name, lambda p, name=name: sent.append(name) or True)

    assert notify_delivery.deliver_notification(make_notification_params(channel, "x")) is True
    assert sent == [sender]


def test_deliver_notification_refuses_an_unknown_channel():
    assert notify_delivery.deliver_notification(make_notification_params("sms", "1")) is False


def test_send_notification_task_delivers_its_arguments(monkeypatch):
    delivered = []
    monkeypatch.setattr(notifications, "deliver_notification", lambda p: delivered.append(p) or True)

    result = notifications.send_notification(
        channel="discord",
        target="123456789",
        message="**Hi**\n\nthere",
        user_id=5,
        topic="Hi",
        data={"discord_bot_id": 7},
    )

    assert result == {"sent": True}
    assert delivered == [make_notification_params(
        "discord", "123456789", message="**Hi**\n\nthere", user_id=5, topic="Hi",
        data={"discord_bot_id": 7},
    )]


@pytest.mark.parametrize(
    "stored, owner_bots, sends_with",
    [
        ("own", 1, "own"),
        ("foreign", 1, "own"),
        ("foreign", 0, None),
        (None, 1, "own"),
    ],
)
def test_a_stored_discord_bot_is_used_only_if_the_owner_may_use_it(
    db_session, admin_user, regular_user, stored, owner_bots, sends_with
):
    own = DiscordBot(application_id=1, name="own", created_by_user_id=regular_user.id)
    foreign = DiscordBot(application_id=2, name="foreign", created_by_user_id=admin_user.id)
    db_session.add_all([foreign, *[own][:owner_bots]])
    db_session.commit()
    ids = {"own": own.id, "foreign": foreign.id, None: None}
    params = make_notification_params(
        "discord", "123", user_id=regular_user.id, data={"discord_bot_id": ids[stored]}
    )

    assert notify_delivery.resolve_discord_bot_id(db_session, params) == ids[sends_with]
