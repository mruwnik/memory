"""Filing a source into a project needs a role there that allows its sensitivity."""

import pytest

from memory.common.db.models import Person, Team
from memory.common.db.models.beeper import BeeperAccount, BeeperChat, BeeperNetwork
from memory.common.db.models.discord import DiscordBot, DiscordChannel, DiscordServer
from memory.common.db.models.slack import SlackApp, SlackChannel, SlackUserCredentials, SlackWorkspace
from memory.common.db.models.sources import (
    CalendarAccount,
    EmailAccount,
    GoogleAccount,
    GoogleFolder,
    Project,
    TranscriptAccount,
    project_teams,
    team_members,
)


@pytest.fixture
def projects(db_session, user):
    """(a project the user contributes to, one they aren't in)."""
    mine, theirs = Project(title="Mine", state="open"), Project(title="Theirs", state="open")
    team = Team(name="T", slug="t", is_active=True)
    user.person = Person(identifier="me", display_name="Me")
    db_session.add_all([mine, theirs, team])
    db_session.flush()
    db_session.execute(team_members.insert().values(team_id=team.id, person_id=user.person.id, role="member"))
    db_session.execute(project_teams.insert().values(project_id=mine.id, team_id=team.id))
    db_session.commit()
    return mine.id, theirs.id


def email(db, user_id, project_id, sensitivity="basic") -> str:
    account = EmailAccount(
        user_id=user_id, name="e", email_address="e@example.com", account_type="imap",
        imap_server="imap.example.com", username="u", password="p", project_id=project_id,
        sensitivity=sensitivity,
    )
    db.add(account)
    db.commit()
    return f"/email-accounts/{account.id}"


def calendar(db, user_id, project_id, sensitivity="basic") -> str:
    account = CalendarAccount(
        user_id=user_id, name="c", calendar_type="google", project_id=project_id, sensitivity=sensitivity
    )
    db.add(account)
    db.commit()
    return f"/calendar-accounts/{account.id}"


def transcripts(db, user_id, project_id, sensitivity="basic") -> str:
    account = TranscriptAccount(
        user_id=user_id, name="t", provider="fireflies", project_id=project_id, sensitivity=sensitivity
    )
    db.add(account)
    db.commit()
    return f"/transcript-accounts/{account.id}"


def drive_folder(db, user_id, project_id, sensitivity="basic") -> str:
    account = GoogleAccount(user_id=user_id, name="g", email="g@example.com")
    account.folders.append(
        GoogleFolder(folder_id="f", folder_name="F", project_id=project_id, sensitivity=sensitivity)
    )
    db.add(account)
    db.commit()
    return f"/google-drive/accounts/{account.id}/folders/{account.folders[0].id}"


SOURCES = [email, calendar, transcripts, drive_folder]


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize(
    "starts_in, body, status",
    [
        (None, lambda ids: {"project_id": ids["mine"], "sensitivity": "basic"}, 200),
        (None, lambda ids: {"project_id": ids["mine"], "sensitivity": "internal"}, 403),
        (None, lambda ids: {"project_id": ids["mine"], "sensitivity": "confidential"}, 403),
        (None, lambda ids: {"project_id": ids["theirs"], "sensitivity": "basic"}, 403),
        ("mine", lambda ids: {"sensitivity": "basic"}, 200),
        ("mine", lambda ids: {"sensitivity": "confidential"}, 403),
    ],
)
def test_a_contributor_files_sources_only_at_sensitivities_their_role_allows(
    member_client, db_session, user, projects, source, starts_in, body, status
):
    ids = dict(zip(["mine", "theirs"], projects)) | {None: None}
    path = source(db_session, user.id, ids[starts_in])

    assert member_client.patch(path, json=body(ids)).status_code == status


@pytest.mark.parametrize("source", SOURCES)
def test_saving_a_source_where_it_already_is_needs_no_role_for_it(
    member_client, db_session, user, projects, source
):
    path = source(db_session, user.id, projects[0], "confidential")

    body = {"project_id": projects[0], "sensitivity": "confidential", "active": False}
    assert member_client.patch(path, json=body).status_code == 200


def discord(db, user_id, project_id, child_sensitivity, sensitivity="basic") -> tuple[str, str]:
    bot = DiscordBot(id=501, application_id=501, name="bot")
    bot.created_by_user_id = user_id
    server = DiscordServer(
        id=502, name="S", bot_id=501, verified=True, project_id=project_id, sensitivity=sensitivity
    )
    db.add_all([bot, server])
    db.flush()
    db.add(DiscordChannel(id=503, name="c", channel_type="text", server_id=502, sensitivity=child_sensitivity))
    db.commit()
    return "/discord/servers/502", "/discord/channels/503"


def slack(db, user_id, project_id, child_sensitivity, sensitivity="basic") -> tuple[str, str]:
    app = SlackApp(client_id="app-place", name="app", setup_state="live", created_by_user_id=user_id)
    db.add_all([app, SlackWorkspace(
        id="T0PLACE", name="W", owner_id=user_id, project_id=project_id, sensitivity=sensitivity
    )])
    db.flush()
    credentials = SlackUserCredentials(slack_app_id=app.id, workspace_id="T0PLACE", user_id=user_id, scopes=[])
    credentials.access_token = "xoxp-x"
    db.add(credentials)
    db.add(SlackChannel(id="C0PLACE", workspace_id="T0PLACE", name="c", channel_type="channel", sensitivity=child_sensitivity))
    db.commit()
    return "/slack/workspaces/T0PLACE", "/slack/channels/C0PLACE"


def beeper(db, user_id, project_id, child_sensitivity, sensitivity="basic") -> tuple[str, str]:
    account = BeeperAccount(created_by_user_id=user_id, server_url="http://beeper-place:23373")
    network = BeeperNetwork(
        account=account, network_account_id="n", network="signal", project_id=project_id,
        sensitivity=sensitivity,
    )
    chat = BeeperChat(network=network, chat_id="!c", sensitivity=child_sensitivity)
    db.add_all([account, network, chat])
    db.commit()
    return f"/beeper/networks/{network.id}", f"/beeper/chats/{chat.id}"


TREES = [discord, slack, beeper]


@pytest.mark.parametrize("tree", TREES)
@pytest.mark.parametrize("sensitivity, status", [("basic", 200), ("confidential", 403)])
def test_a_channel_without_a_project_is_checked_in_its_parents_project(
    member_client, db_session, user, projects, tree, sensitivity, status
):
    _, child = tree(db_session, user.id, projects[0], "basic")

    assert member_client.patch(child, json={"sensitivity": sensitivity}).status_code == status


@pytest.mark.parametrize("tree", TREES)
@pytest.mark.parametrize("child_sensitivity, status", [("basic", 200), ("confidential", 403)])
def test_moving_a_source_checks_the_channels_that_follow_it(
    member_client, db_session, user, projects, tree, child_sensitivity, status
):
    parent, _ = tree(db_session, user.id, None, child_sensitivity)

    assert member_client.patch(parent, json={"project_id": projects[0]}).status_code == status


@pytest.mark.parametrize("tree", TREES)
def test_saving_sources_and_channels_where_they_already_are_needs_no_role_for_it(
    member_client, db_session, user, projects, tree
):
    parent, child = tree(db_session, user.id, projects[0], "confidential", "confidential")

    assert member_client.patch(parent, json={"project_id": projects[0], "sensitivity": "confidential"}).status_code == 200
    assert member_client.patch(child, json={"sensitivity": "confidential"}).status_code == 200


@pytest.mark.parametrize("tree", TREES)
def test_raising_a_source_to_its_channels_sensitivity_is_checked(
    member_client, db_session, user, projects, tree
):
    parent, _ = tree(db_session, user.id, projects[0], "confidential")

    assert member_client.patch(parent, json={"sensitivity": "confidential"}).status_code == 403


@pytest.mark.parametrize("source", SOURCES)
def test_a_contributor_cannot_lower_a_source_filed_above_their_role(
    member_client, db_session, user, projects, source
):
    path = source(db_session, user.id, projects[0], "confidential")

    assert member_client.patch(path, json={"sensitivity": "basic"}).status_code == 403


def test_a_contributor_cannot_hide_an_email_account_filed_above_their_role(
    member_client, db_session, user, projects
):
    """Unhiding is checked only against the new level, so hiding must not be a way out."""
    path = email(db_session, user.id, projects[0], "confidential")

    assert member_client.patch(path, json={"sensitivity": "hidden"}).status_code == 403


def hide(mine):
    return {"sensitivity": "hidden"}


def lower(mine):
    return {"sensitivity": "basic"}


def move_to_own_project(mine):
    return {"project_id": mine}


@pytest.mark.parametrize(
    "source, body",
    [(source, body) for source in SOURCES for body in [lower, move_to_own_project]]
    + [(email, hide), (drive_folder, hide)],
)
def test_an_owner_outside_their_sources_project_cannot_move_it(
    member_client, db_session, user, projects, source, body
):
    """Hiding isn't exempt: unhiding is checked only against the new level."""
    path = source(db_session, user.id, projects[1], "confidential")

    response = member_client.patch(path, json=body(projects[0]))

    assert (response.status_code, response.json()["detail"]) == (
        403, "Your role in this source's current project can't move it"
    )


@pytest.mark.parametrize("tree", TREES)
def test_a_contributor_cannot_lower_a_shared_source_filed_above_their_role(
    member_client, db_session, user, projects, tree
):
    parent, _ = tree(db_session, user.id, projects[0], "basic", "confidential")

    assert member_client.patch(parent, json={"sensitivity": "basic"}).status_code == 403


def test_a_member_can_hide_an_email_account_filed_in_their_project(member_client, db_session, user, projects):
    path = email(db_session, user.id, projects[0])

    assert member_client.patch(path, json={"sensitivity": "hidden"}).status_code == 200
