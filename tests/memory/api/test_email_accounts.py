"""
Tests for email accounts API endpoints.
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from memory.api import email_accounts
from memory.api.email_accounts import EmailAccountCreate, EmailAccountUpdate
from memory.common.db.models import EmailAccount, GoogleAccount, HumanUser, Project
from memory.common.db.models.events import ITEM, REMOVED, Event
from memory.common.db.models.source_items import EmailAttachment, MailMessage
from tests.conftest import unique_sha256


@pytest.fixture(autouse=True)
def _stub_email_hostname_validation():
    """No-op the SSRF hostname check for this file's happy-path account tests.

    The fictitious imap/smtp hostnames here would otherwise hit real DNS and
    be rejected. SSRF rejection itself is covered by
    test_email_account_validators.py against the real validator, so stubbing
    it here is scoped and safe.
    """
    with patch.object(email_accounts, "validate_public_hostname", lambda host: None):
        yield


# Test list_accounts


def test_list_accounts_returns_user_accounts_only(client, user, db_session):
    """List should only return accounts owned by the specified user when filtered."""
    # Create accounts for current user
    account1 = EmailAccount(
        user_id=user.id,
        name="Personal",
        email_address="personal@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
    )
    account2 = EmailAccount(
        user_id=user.id,
        name="Work",
        email_address="work@example.com",
        account_type="imap",
        imap_server="imap.work.com",
        username="user",
        password="pass",
    )
    # Create a different user first
    other_user = HumanUser(
        id=999,
        email="other@example.com",
        name="Other User",
        password_hash="bcrypt_hash_placeholder",
    )
    db_session.add(other_user)
    db_session.flush()

    # Create account for different user
    other_account = EmailAccount(
        user_id=other_user.id,
        name="Other",
        email_address="other_account@example.com",
        account_type="imap",
        imap_server="imap.other.com",
        username="user",
        password="pass",
    )

    db_session.add_all([account1, account2, other_account])
    db_session.commit()

    # Filter by user_id to get only the current user's accounts
    response = client.get(f"/email-accounts?user_id={user.id}")

    assert response.status_code == 200
    data = response.json()
    assert len(data) == 2
    emails = {acc["email_address"] for acc in data}
    assert emails == {"personal@example.com", "work@example.com"}


def test_list_accounts_empty_when_no_accounts(client, user, db_session):
    """List should return empty array when user has no accounts."""
    response = client.get("/email-accounts")

    assert response.status_code == 200
    assert response.json() == []


def test_list_accounts_includes_google_account_info(client, user, db_session):
    """List should include GoogleAccount info when linked."""
    google_account = GoogleAccount(
        user_id=user.id,
        name="My Google",
        email="google@example.com",
        access_token="token",
        refresh_token="refresh",
        token_expires_at=datetime.now(timezone.utc),
        scopes=["mail"],
    )
    db_session.add(google_account)
    db_session.flush()

    email_account = EmailAccount(
        user_id=user.id,
        name="Gmail Account",
        email_address="gmail@example.com",
        account_type="gmail",
        google_account_id=google_account.id,
    )
    db_session.add(email_account)
    db_session.commit()

    response = client.get("/email-accounts")

    assert response.status_code == 200
    data = response.json()
    assert len(data) == 1
    assert data[0]["google_account"] is not None
    assert data[0]["google_account"]["name"] == "My Google"
    assert data[0]["google_account"]["email"] == "google@example.com"


# Test create_account - IMAP


def test_create_imap_account_success(client, user, db_session):
    """Creating an IMAP account should succeed with valid data."""
    payload = {
        "name": "Test Account",
        "email_address": "test@example.com",
        "account_type": "imap",
        "imap_server": "imap.example.com",
        "imap_port": 993,
        "username": "testuser",
        "password": "testpass",
        "use_ssl": True,
        "tags": ["personal"],
        "folders": ["INBOX", "Sent"],
    }

    response = client.post("/email-accounts", json=payload)

    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "Test Account"
    assert data["email_address"] == "test@example.com"
    assert data["account_type"] == "imap"
    assert data["imap_server"] == "imap.example.com"
    assert data["imap_port"] == 993
    assert data["username"] == "testuser"
    assert "password" not in data  # Should not return password
    assert data["tags"] == ["personal"]
    assert data["folders"] == ["INBOX", "Sent"]

    # Verify in database
    account = (
        db_session.query(EmailAccount)
        .filter_by(email_address="test@example.com")
        .first()
    )
    assert account is not None
    assert account.user_id == user.id
    assert account.password == "testpass"


def test_create_imap_account_with_smtp(client, user, db_session):
    """Creating an IMAP account with SMTP settings should work."""
    payload = {
        "name": "Test",
        "email_address": "test@example.com",
        "account_type": "imap",
        "imap_server": "imap.example.com",
        "username": "user",
        "password": "pass",
        "smtp_server": "smtp.example.com",
        "smtp_port": 587,
    }

    response = client.post("/email-accounts", json=payload)

    assert response.status_code == 200
    data = response.json()
    assert data["smtp_server"] == "smtp.example.com"
    assert data["smtp_port"] == 587


@pytest.mark.parametrize(
    "missing_field,payload_override",
    [
        ("imap_server", {"imap_server": None}),
        ("username", {"username": None}),
        ("password", {"password": None}),
    ],
)
def test_create_imap_account_missing_required_fields(
    client, user, db_session, missing_field, payload_override
):
    """Creating IMAP account without required fields should fail."""
    payload = {
        "name": "Test",
        "email_address": "test@example.com",
        "account_type": "imap",
        "imap_server": "imap.example.com",
        "username": "user",
        "password": "pass",
    }
    payload.update(payload_override)

    response = client.post("/email-accounts", json=payload)

    assert response.status_code == 422


# Test create_account - Gmail


def test_create_gmail_account_success(client, user, db_session):
    """Creating a Gmail account with valid GoogleAccount should succeed."""
    google_account = GoogleAccount(
        user_id=user.id,
        name="My Google",
        email="google@example.com",
        access_token="token",
        refresh_token="refresh",
        token_expires_at=datetime.now(timezone.utc),
        scopes=["mail"],
    )
    db_session.add(google_account)
    db_session.flush()

    payload = {
        "name": "Gmail",
        "email_address": "gmail@example.com",
        "account_type": "gmail",
        "google_account_id": google_account.id,
        "folders": ["INBOX"],
    }

    response = client.post("/email-accounts", json=payload)

    assert response.status_code == 200
    data = response.json()
    assert data["account_type"] == "gmail"
    assert data["google_account_id"] == google_account.id
    assert data["google_account"]["name"] == "My Google"
    assert data["folders"] == ["INBOX"]


def test_create_gmail_account_without_google_account_id(client, user, db_session):
    """Creating Gmail account without google_account_id should fail."""
    payload = {
        "name": "Gmail",
        "email_address": "gmail@example.com",
        "account_type": "gmail",
    }

    response = client.post("/email-accounts", json=payload)

    assert response.status_code == 422


def test_create_gmail_account_with_invalid_google_account(client, user, db_session):
    """Creating Gmail account with non-existent GoogleAccount should fail."""
    payload = {
        "name": "Gmail",
        "email_address": "gmail@example.com",
        "account_type": "gmail",
        "google_account_id": 99999,
    }

    response = client.post("/email-accounts", json=payload)

    assert response.status_code == 400
    assert "google account" in response.json()["detail"].lower()


# Test create_account - validation


def test_create_account_duplicate_email(client, user, db_session):
    """Creating account with duplicate email should fail."""
    existing = EmailAccount(
        user_id=user.id,
        name="Existing",
        email_address="test@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
    )
    db_session.add(existing)
    db_session.commit()

    payload = {
        "name": "New",
        "email_address": "test@example.com",
        "account_type": "imap",
        "imap_server": "imap.example.com",
        "username": "user2",
        "password": "pass2",
    }

    response = client.post("/email-accounts", json=payload)

    assert response.status_code == 400
    assert "already exists" in response.json()["detail"].lower()


@pytest.mark.parametrize(
    "invalid_port",
    [0, -1, 65536, 100000],
)
def test_create_account_invalid_smtp_port(client, user, db_session, invalid_port):
    """Creating account with invalid SMTP port should fail."""
    payload = {
        "name": "Test",
        "email_address": "test@example.com",
        "account_type": "imap",
        "imap_server": "imap.example.com",
        "username": "user",
        "password": "pass",
        "smtp_server": "smtp.example.com",
        "smtp_port": invalid_port,
    }

    response = client.post("/email-accounts", json=payload)

    assert response.status_code == 422


def test_create_account_sets_defaults(client, user, db_session):
    """Creating account should set default values correctly."""
    payload = {
        "name": "Test",
        "email_address": "test@example.com",
        "account_type": "imap",
        "imap_server": "imap.example.com",
        "username": "user",
        "password": "pass",
    }

    response = client.post("/email-accounts", json=payload)

    assert response.status_code == 200
    data = response.json()
    assert data["imap_port"] == 993  # Default
    assert data["use_ssl"] is True  # Default
    assert data["send_enabled"] is False  # Default
    assert data["active"] is True  # Default
    assert data["folders"] == []  # Default empty
    assert data["tags"] == []  # Default empty


# Test get_account


# Test update_account


def test_update_account_name(client, user, db_session):
    """Updating account name should work."""
    account = EmailAccount(
        user_id=user.id,
        name="Old Name",
        email_address="test@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
    )
    db_session.add(account)
    db_session.commit()

    response = client.patch(f"/email-accounts/{account.id}", json={"name": "New Name"})

    assert response.status_code == 200
    assert response.json()["name"] == "New Name"

    db_session.refresh(account)
    assert account.name == "New Name"


@pytest.mark.parametrize(
    "field,value",
    [
        ("imap_server", "new.imap.com"),
        ("imap_port", 143),
        ("use_ssl", False),
        ("smtp_server", "smtp.new.com"),
        ("smtp_port", 25),
        ("folders", ["INBOX", "Archive"]),
        ("tags", ["work", "important"]),
        ("check_interval", 15),
        ("active", False),
        ("send_enabled", False),
    ],
)
def test_update_account_fields(client, user, db_session, field, value):
    """Updating various account fields should work."""
    account = EmailAccount(
        user_id=user.id,
        name="Test",
        email_address="test@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
    )
    db_session.add(account)
    db_session.commit()

    response = client.patch(f"/email-accounts/{account.id}", json={field: value})

    assert response.status_code == 200
    assert response.json()[field] == value


@pytest.mark.parametrize("field", ["smtp_server", "smtp_port"])
def test_update_account_clears_smtp_field_sent_as_null(client, user, db_session, field):
    """Null goes back to the default: the server inferred from IMAP, the standard port."""
    account = EmailAccount(
        user_id=user.id,
        name="Test",
        email_address="test@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
        smtp_server="smtp.example.com",
        smtp_port=465,
    )
    db_session.add(account)
    db_session.commit()

    response = client.patch(f"/email-accounts/{account.id}", json={field: None})

    assert response.status_code == 200
    assert response.json()[field] is None


def test_update_account_multiple_fields(client, user, db_session):
    """Updating multiple fields at once should work."""
    account = EmailAccount(
        user_id=user.id,
        name="Test",
        email_address="test@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
    )
    db_session.add(account)
    db_session.commit()

    payload = {
        "name": "Updated",
        "imap_port": 143,
        "tags": ["updated"],
    }

    response = client.patch(f"/email-accounts/{account.id}", json=payload)

    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "Updated"
    assert data["imap_port"] == 143
    assert data["tags"] == ["updated"]


@pytest.mark.parametrize("body, keeps_project", [({"project_id": None}, False), ({"name": "Renamed"}, True)])
def test_update_account_null_clears_project_and_omitted_keeps_it(client, user, db_session, body, keeps_project):
    account = EmailAccount(
        user_id=user.id,
        name="Work",
        email_address="test@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
        project=Project(title="Acme", state="open"),
    )
    db_session.add(account)
    db_session.commit()

    response = client.patch(f"/email-accounts/{account.id}", json=body)

    assert response.status_code == 200
    db_session.refresh(account)
    assert (account.project_id is not None) is keeps_project


def add_google(db_session, user, email):
    google = GoogleAccount(
        user_id=user.id,
        name=email,
        email=email,
        access_token="token",
        refresh_token="refresh",
        token_expires_at=datetime.now(timezone.utc),
        scopes=["mail"],
    )
    db_session.add(google)
    db_session.flush()
    return google


@pytest.mark.parametrize(
    "others, status, stored",
    [([], 200, "b@example.com"), (["b@example.com"], 400, "a@example.com")],
)
def test_switching_a_gmail_account_to_another_google_account_moves_its_address(
    client, user, db_session, others, status, stored
):
    a, b = add_google(db_session, user, "a@example.com"), add_google(db_session, user, "b@example.com")
    account = EmailAccount(
        user_id=user.id, name="Mail", email_address="a@example.com", account_type="gmail", google_account_id=a.id
    )
    taken = [EmailAccount(user_id=user.id, name=o, email_address=o, account_type="imap") for o in others]
    db_session.add_all([account, *taken])
    db_session.commit()

    response = client.patch(
        f"/email-accounts/{account.id}", json={"google_account_id": b.id, "email_address": "forged@example.com"}
    )

    db_session.refresh(account)
    assert (response.status_code, account.email_address) == (status, stored)


def test_update_account_not_owned(regular_client, user, db_session):
    """Updating account owned by different user should return 404."""
    other_user = HumanUser(
        id=999,
        email="other@example.com",
        name="Other User",
        password_hash="bcrypt_hash_placeholder",
    )
    db_session.add(other_user)
    db_session.flush()

    other_account = EmailAccount(
        user_id=other_user.id,
        name="Other",
        email_address="other_acc2@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
    )
    db_session.add(other_account)
    db_session.commit()

    response = regular_client.patch(
        f"/email-accounts/{other_account.id}", json={"name": "Hacked"}
    )

    assert response.status_code == 404


def test_update_account_not_found(client, user, db_session):
    """Updating non-existent account should return 404."""
    response = client.patch("/email-accounts/99999", json={"name": "New"})

    assert response.status_code == 404


# Test delete_account


def test_delete_account_removes_its_mail_with_removed_events(client, user, db_session):
    # The mail goes by database cascade, which the ORM's removed-event hook never sees.
    account = EmailAccount(
        user_id=user.id,
        name="Test",
        email_address="test@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
    )
    message = MailMessage(sha256=unique_sha256("mail"), email_account=account)
    attachment = EmailAttachment(sha256=unique_sha256("att"), modality="doc", mail_message=message)
    db_session.add_all([account, message, attachment])
    db_session.commit()
    account_id, item_ids = account.id, {message.id, attachment.id}
    for obj in (attachment, message, account):
        db_session.expunge(obj)

    response = client.delete(f"/email-accounts/{account_id}")

    assert response.json()["status"] == "deleted"
    assert db_session.query(EmailAccount).filter_by(id=account_id).first() is None
    removed = db_session.query(Event.item_id).filter(Event.kind == ITEM, Event.action == REMOVED)
    assert {i for (i,) in removed} == item_ids


def test_delete_account_not_owned(regular_client, user, db_session):
    """Deleting account owned by different user should return 404."""
    other_user = HumanUser(
        id=999,
        email="other@example.com",
        name="Other User",
        password_hash="bcrypt_hash_placeholder",
    )
    db_session.add(other_user)
    db_session.flush()

    other_account = EmailAccount(
        user_id=other_user.id,
        name="Other",
        email_address="other_acc3@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
    )
    db_session.add(other_account)
    db_session.commit()

    response = regular_client.delete(f"/email-accounts/{other_account.id}")

    assert response.status_code == 404

    # Verify not deleted
    still_exists = db_session.query(EmailAccount).filter_by(id=other_account.id).first()
    assert still_exists is not None


def test_delete_account_not_found(client, user, db_session):
    """Deleting non-existent account should return 404."""
    response = client.delete("/email-accounts/99999")

    assert response.status_code == 404


# Test trigger_sync


@patch("memory.api.email_accounts.celery_app")
def test_trigger_sync_success(mock_app, client, user, db_session):
    """Triggering sync should queue Celery task."""
    mock_task = MagicMock()
    mock_task.id = "task-uuid-123"
    mock_app.send_task.return_value = mock_task

    account = EmailAccount(
        user_id=user.id,
        name="Test",
        email_address="test@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
    )
    db_session.add(account)
    db_session.commit()

    response = client.post(f"/email-accounts/{account.id}/sync")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "scheduled"
    assert data["task_id"] == "task-uuid-123"

    # Verify task was queued correctly
    mock_app.send_task.assert_called_once()
    call_args = mock_app.send_task.call_args
    # Check positional arg (SYNC_ACCOUNT constant)
    assert call_args[1]["args"] == [account.id]


@patch("memory.api.email_accounts.celery_app")
def test_trigger_sync_with_since_date(mock_app, client, user, db_session):
    """Triggering sync with since_date should pass it to task."""
    mock_task = MagicMock()
    mock_task.id = "task-uuid"
    mock_app.send_task.return_value = mock_task

    account = EmailAccount(
        user_id=user.id,
        name="Test",
        email_address="test@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
    )
    db_session.add(account)
    db_session.commit()

    since = "2024-01-01T00:00:00Z"
    response = client.post(f"/email-accounts/{account.id}/sync?since_date={since}")

    assert response.status_code == 200

    call_args = mock_app.send_task.call_args[1]
    assert call_args["args"] == [account.id]
    assert call_args["kwargs"]["since_date"] == since


@patch("memory.api.email_accounts.celery_app")
def test_trigger_sync_not_owned(mock_app, regular_client, user, db_session):
    """Triggering sync on account owned by different user should return 404."""
    other_user = HumanUser(
        id=999,
        email="other@example.com",
        name="Other User",
        password_hash="bcrypt_hash_placeholder",
    )
    db_session.add(other_user)
    db_session.flush()

    other_account = EmailAccount(
        user_id=other_user.id,
        name="Other",
        email_address="other_acc4@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
    )
    db_session.add(other_account)
    db_session.commit()

    response = regular_client.post(f"/email-accounts/{other_account.id}/sync")

    assert response.status_code == 404
    mock_app.send_task.assert_not_called()


# Test test_connection


@patch("memory.api.email_accounts.imap_connection")
def test_connection_success(mock_imap, client, user, db_session):
    """Testing connection with valid credentials should succeed."""
    # Mock the IMAP connection context manager and list() method
    mock_conn = MagicMock()
    mock_conn.list.return_value = (
        "OK",
        [
            b'(\\HasNoChildren) "/" INBOX',
            b'(\\HasNoChildren \\Sent) "/" Sent',
            b'(\\Noselect \\HasChildren) "/" virtual',
        ],
    )
    mock_imap.return_value.__enter__.return_value = mock_conn
    mock_imap.return_value.__exit__.return_value = None

    account = EmailAccount(
        user_id=user.id,
        name="Test",
        email_address="test@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        imap_port=993,
        username="user",
        password="pass",
        use_ssl=True,
    )
    db_session.add(account)
    db_session.commit()

    response = client.post("/email-accounts/test", json={"id": account.id})

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert "message" in data
    assert [f["name"] for f in data["folders"]] == ["INBOX", "Sent", "virtual"]
    by_name = {f["name"]: f for f in data["folders"]}
    assert by_name["Sent"]["flags"] == ["\\HasNoChildren", "\\Sent"]
    assert by_name["virtual"]["selectable"] is False
    assert by_name["INBOX"]["selectable"] is True

    # Verify connection was attempted with the stored account's values
    mock_imap.assert_called_once()
    call_arg = mock_imap.call_args[0][0]
    assert call_arg.imap_server == "imap.example.com"
    assert call_arg.username == "user"


@patch("memory.api.email_accounts.imap_connection")
def test_connection_failure(mock_imap, client, user, db_session):
    """Testing connection with invalid credentials should return error."""
    mock_imap.return_value.__enter__.side_effect = Exception("Authentication failed")

    account = EmailAccount(
        user_id=user.id,
        name="Test",
        email_address="test@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="wrongpass",
    )
    db_session.add(account)
    db_session.commit()

    response = client.post("/email-accounts/test", json={"id": account.id})

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "error"
    # The endpoint returns a generic message (not the underlying exception
    # text) so differential errors can't be used to enumerate internal
    # hosts/ports — see the connection-test handler's rationale.
    assert data["message"] == "Connection failed"


@patch("memory.api.email_accounts.imap_connection")
def test_connection_not_owned(mock_imap, regular_client, user, db_session):
    """Testing connection on account owned by different user should return 404."""
    other_user = HumanUser(
        id=999,
        email="other@example.com",
        name="Other User",
        password_hash="bcrypt_hash_placeholder",
    )
    db_session.add(other_user)
    db_session.flush()

    other_account = EmailAccount(
        user_id=other_user.id,
        name="Other",
        email_address="other_acc5@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
    )
    db_session.add(other_account)
    db_session.commit()

    response = regular_client.post(
        "/email-accounts/test", json={"id": other_account.id}
    )

    assert response.status_code == 404
    mock_imap.assert_not_called()


def test_connection_gmail_account(client, user, db_session):
    """Testing connection on Gmail account should handle appropriately."""
    google_account = GoogleAccount(
        user_id=user.id,
        name="Google",
        email="google@example.com",
        access_token="token",
        refresh_token="refresh",
        token_expires_at=datetime.now(timezone.utc),
        scopes=["mail"],
    )
    db_session.add(google_account)
    db_session.flush()

    gmail_account = EmailAccount(
        user_id=user.id,
        name="Gmail",
        email_address="gmail@example.com",
        account_type="gmail",
        google_account_id=google_account.id,
    )
    db_session.add(gmail_account)
    db_session.commit()

    # Gmail accounts don't have IMAP credentials, so test should fail
    response = client.post("/email-accounts/test", json={"id": gmail_account.id})

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "error"


@patch("memory.api.email_accounts.imap_connection")
def test_connection_typed_credentials_no_id(mock_imap, client, user, db_session):
    """Posting full IMAP creds with no id should test them directly."""
    mock_conn = MagicMock()
    mock_conn.list.return_value = ("OK", [b'(\\HasNoChildren) "/" INBOX'])
    mock_imap.return_value.__enter__.return_value = mock_conn
    mock_imap.return_value.__exit__.return_value = None

    response = client.post(
        "/email-accounts/test",
        json={
            "imap_server": "imap.example.com",
            "imap_port": 993,
            "username": "typed-user",
            "password": "typed-pass",
        },
    )

    assert response.status_code == 200
    assert response.json()["status"] == "success"
    probe = mock_imap.call_args[0][0]
    assert probe.username == "typed-user"
    assert probe.password == "typed-pass"


@patch("memory.api.email_accounts.imap_connection")
def test_connection_provided_params_override_stored(
    mock_imap, client, user, db_session
):
    """A provided imap_server should override the stored one."""
    mock_conn = MagicMock()
    mock_conn.list.return_value = ("OK", [b'(\\HasNoChildren) "/" INBOX'])
    mock_imap.return_value.__enter__.return_value = mock_conn
    mock_imap.return_value.__exit__.return_value = None

    account = EmailAccount(
        user_id=user.id,
        name="Test",
        email_address="override@example.com",
        account_type="imap",
        imap_server="stored.example.com",
        imap_port=993,
        username="stored-user",
        password="stored-pass",
    )
    db_session.add(account)
    db_session.commit()

    response = client.post(
        "/email-accounts/test",
        json={"id": account.id, "imap_server": "typed.example.com"},
    )

    assert response.status_code == 200
    probe = mock_imap.call_args[0][0]
    assert probe.imap_server == "typed.example.com"
    # untouched fields fall back to stored
    assert probe.username == "stored-user"


@patch("memory.api.email_accounts.imap_connection")
def test_connection_blank_password_uses_stored(mock_imap, client, user, db_session):
    """A blank password with an id should fall back to the stored password."""
    mock_conn = MagicMock()
    mock_conn.list.return_value = ("OK", [b'(\\HasNoChildren) "/" INBOX'])
    mock_imap.return_value.__enter__.return_value = mock_conn
    mock_imap.return_value.__exit__.return_value = None

    account = EmailAccount(
        user_id=user.id,
        name="Test",
        email_address="blankpw@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        imap_port=993,
        username="user",
        password="stored-secret",
    )
    db_session.add(account)
    db_session.commit()

    response = client.post(
        "/email-accounts/test",
        json={"id": account.id, "username": "user", "password": ""},
    )

    assert response.status_code == 200
    probe = mock_imap.call_args[0][0]
    assert probe.password == "stored-secret"


@pytest.mark.parametrize("bad_server", ["127.0.0.1", "localhost", "10.0.0.5"])
def test_connection_rejects_private_host(client, user, db_session, bad_server):
    """Private/loopback IMAP hosts are rejected with 400 (SSRF guard).

    The file-wide ``_stub_email_hostname_validation`` autouse fixture
    no-ops the SSRF check for happy-path tests; restore the real
    validator here so this test exercises the actual guard.
    """
    from memory.common.ssrf import validate_public_hostname

    with patch.object(
        email_accounts, "validate_public_hostname", validate_public_hostname
    ):
        response = client.post(
            "/email-accounts/test",
            json={
                "imap_server": bad_server,
                "imap_port": 993,
                "username": "u",
                "password": "p",
            },
        )
    assert response.status_code == 400


def test_connection_rejects_bad_port(client, user, db_session):
    """Non-standard IMAP port is rejected with 400 (port allowlist)."""
    response = client.post(
        "/email-accounts/test",
        json={
            "imap_server": "imap.example.com",
            "imap_port": 5432,
            "username": "u",
            "password": "p",
        },
    )
    assert response.status_code == 400


# Test helper function: account_to_response


def test_account_to_response_with_timestamps(db_session, user):
    """account_to_response should format timestamps as ISO strings."""
    now = datetime.now(timezone.utc)
    account = EmailAccount(
        user_id=user.id,
        name="Test",
        email_address="test@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
        created_at=now,
        updated_at=now,
        last_sync_at=now,
    )
    db_session.add(account)
    db_session.commit()

    result = email_accounts.account_to_response(account, db_session, user)

    assert result.created_at == now.isoformat()
    assert result.updated_at == now.isoformat()
    assert result.last_sync_at == now.isoformat()


def test_account_to_response_null_timestamps(db_session, user):
    """account_to_response should handle null timestamps."""
    account = EmailAccount(
        user_id=user.id,
        name="Test",
        email_address="test@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
        last_sync_at=None,
    )
    db_session.add(account)
    db_session.commit()

    result = email_accounts.account_to_response(account, db_session, user)

    assert result.last_sync_at is None


def test_account_to_response_without_google_account(db_session, user):
    """account_to_response should handle accounts without GoogleAccount link."""
    account = EmailAccount(
        user_id=user.id,
        name="IMAP",
        email_address="imap@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
        google_account_id=None,
    )
    db_session.add(account)
    db_session.commit()

    result = email_accounts.account_to_response(account, db_session, user)

    assert result.google_account_id is None
    assert result.google_account is None


def test_account_to_response_with_google_account(db_session, user):
    """account_to_response should include GoogleAccount details when linked."""
    google_account = GoogleAccount(
        user_id=user.id,
        name="My Google",
        email="google@example.com",
        access_token="token",
        refresh_token="refresh",
        token_expires_at=datetime.now(timezone.utc),
        scopes=["mail"],
    )
    db_session.add(google_account)
    db_session.flush()

    account = EmailAccount(
        user_id=user.id,
        name="Gmail",
        email_address="gmail@example.com",
        account_type="gmail",
        google_account_id=google_account.id,
    )
    db_session.add(account)
    db_session.flush()

    result = email_accounts.account_to_response(account, db_session, user)

    assert result.google_account is not None
    assert result.google_account.name == "My Google"
    assert result.google_account.email == "google@example.com"


# Test "hidden" tombstone sensitivity


def test_email_account_update_accepts_hidden_sensitivity():
    """EmailAccountUpdate explicitly allows 'hidden' (Literal widened)."""
    assert EmailAccountUpdate(sensitivity="hidden").sensitivity == "hidden"


def test_email_account_create_accepts_hidden_sensitivity():
    """EmailAccountCreate explicitly allows 'hidden' (Literal widened)."""
    model = EmailAccountCreate(
        name="Acct",
        email_address="hidden@example.com",
        imap_server="imap.example.com",
        username="user",
        password="pass",
        sensitivity="hidden",
    )
    assert model.sensitivity == "hidden"


def test_email_account_commits_with_hidden_sensitivity(user, db_session):
    """valid_email_account_sensitivity constraint permits 'hidden'."""
    account = EmailAccount(
        user_id=user.id,
        name="Hidden",
        email_address="hidden-commit@example.com",
        account_type="imap",
        imap_server="imap.example.com",
        username="user",
        password="pass",
        sensitivity="hidden",
    )
    db_session.add(account)
    db_session.commit()
    db_session.refresh(account)
    assert account.sensitivity == "hidden"


def test_content_item_commits_with_hidden_sensitivity(db_session):
    """valid_sensitivity_level constraint on source_item permits 'hidden'."""
    from tests.conftest import unique_sha256

    from memory.common.db.models import Note

    note = Note(
        content="hidden content row",
        modality="text",
        sha256=unique_sha256("hidden-source-item"),
        sensitivity="hidden",
    )
    db_session.add(note)
    db_session.commit()
    db_session.refresh(note)
    assert note.sensitivity == "hidden"


def test_gmail_folders_list_and_failure(client, user, db_session):
    account = GoogleAccount(user_id=user.id, name="Google", email="test@example.com",
                            access_token="token", refresh_token="refresh",
                            token_expires_at=datetime.now(timezone.utc), scopes=["mail"])
    db_session.add(account)
    db_session.flush()
    with patch.object(email_accounts, "refresh_credentials"), patch.object(email_accounts, "build") as build:
        execute = build.return_value.users().labels().list().execute
        execute.return_value = {"labels": [{"id": "INBOX", "name": "INBOX"}, {"id": "Label_1", "name": "Projects"}]}
        response = client.get(f"/email-accounts/gmail/{account.id}/folders")
        assert response.status_code == 200
        assert [folder["name"] for folder in response.json()] == ["INBOX", "Projects"]
        execute.side_effect = RuntimeError("private detail")
        response = client.get(f"/email-accounts/gmail/{account.id}/folders")
        assert response.status_code == 502
        assert "private detail" not in response.text


def test_gmail_folders_hold_no_transaction_while_asking_gmail(client, user, db_session):
    # Postgres kills a connection left idle in a transaction for a minute.
    account = GoogleAccount(user_id=user.id, name="Google", email="test@example.com",
                            access_token="token", refresh_token="refresh", scopes=["mail"])
    db_session.add(account)
    db_session.commit()
    opened = []

    def list_labels():
        opened.append(db_session.in_transaction())
        return {"labels": []}

    with patch.object(email_accounts, "build") as build:
        build.return_value.users().labels().list().execute.side_effect = list_labels
        response = client.get(f"/email-accounts/gmail/{account.id}/folders")

    assert (response.status_code, opened) == (200, [False])


def test_gmail_folders_missing_account(client):
    with patch.object(email_accounts, "build") as build:
        response = client.get("/email-accounts/gmail/9999999/folders")
        assert response.status_code == 404
        build.assert_not_called()


def test_gmail_folders_reject_other_users_account(user, regular_user, db_session):
    from fastapi import HTTPException

    account = GoogleAccount(user_id=user.id, name="Private", email="owner@example.com",
                            access_token="token", refresh_token="refresh",
                            token_expires_at=datetime.now(timezone.utc), scopes=["mail"])
    db_session.add(account)
    db_session.flush()
    assert user.id != regular_user.id
    with patch.object(email_accounts, "build") as build:
        with pytest.raises(HTTPException) as exc:
            email_accounts.gmail_folders(account.id, regular_user, db_session)
        assert exc.value.status_code == 404
        build.assert_not_called()
