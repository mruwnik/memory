"""Filing a source into a project needs a role there that allows its sensitivity."""

import pytest

from memory.common.db.models import Person, Team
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


def email(db, user_id, project_id) -> str:
    account = EmailAccount(
        user_id=user_id, name="e", email_address="e@example.com", account_type="imap",
        imap_server="imap.example.com", username="u", password="p", project_id=project_id,
    )
    db.add(account)
    db.commit()
    return f"/email-accounts/{account.id}"


def calendar(db, user_id, project_id) -> str:
    account = CalendarAccount(user_id=user_id, name="c", calendar_type="google", project_id=project_id)
    db.add(account)
    db.commit()
    return f"/calendar-accounts/{account.id}"


def transcripts(db, user_id, project_id) -> str:
    account = TranscriptAccount(user_id=user_id, name="t", provider="fireflies", project_id=project_id)
    db.add(account)
    db.commit()
    return f"/transcript-accounts/{account.id}"


def drive_folder(db, user_id, project_id) -> str:
    account = GoogleAccount(user_id=user_id, name="g", email="g@example.com")
    account.folders.append(GoogleFolder(folder_id="f", folder_name="F", project_id=project_id))
    db.add(account)
    db.commit()
    return f"/google-drive/accounts/{account.id}/folders/{account.folders[0].id}"


SOURCES = [email, calendar, transcripts, drive_folder]


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize(
    "starts_in, project, sensitivity, status",
    [
        (None, "mine", "basic", 200),
        (None, "mine", "internal", 403),
        (None, "mine", "confidential", 403),
        (None, "theirs", "basic", 403),
        ("mine", None, "basic", 200),
        ("mine", None, "confidential", 403),
    ],
)
def test_a_contributor_files_sources_only_at_sensitivities_their_role_allows(
    member_client, db_session, user, projects, source, starts_in, project, sensitivity, status
):
    ids = dict(zip(["mine", "theirs"], projects)) | {None: None}
    path = source(db_session, user.id, ids[starts_in])
    # project None: the request leaves the project out, so it stays where it started.
    fields = {"mine": ("project_id", "sensitivity"), "theirs": ("project_id", "sensitivity"), None: ("sensitivity",)}
    values = {"project_id": ids[project], "sensitivity": sensitivity}

    response = member_client.patch(path, json={k: values[k] for k in fields[project]})

    assert response.status_code == status
