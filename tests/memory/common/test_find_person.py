"""Tests for memory.common.people lookup helpers."""

import json
import threading
import time

import pytest
from sqlalchemy import text

from memory.common.db.connection import make_session
from memory.common.db.models import ArticleFeed, Person
from memory.common.db.upsert import add_or_find
from memory.common.people import (
    discord_ids,
    find_person_by_email,
    find_person_by_name,
    find_or_create_person,
    name_matches,
    people_with_email,
    people_with_slack_id,
    slack_accounts,
    sync_slack_users_to_people,
)


@pytest.fixture
def alice_person(db_session):
    person = Person(
        identifier="alice",
        display_name="Alice",
        aliases=["Alice"],
        contact_info={"email": "alice@company.com"},
    )
    db_session.add(person)
    db_session.commit()
    return person


def test_find_person_by_name_email_uses_exact_match(db_session, alice_person):
    """Regression: an email-shaped `name` argument must NOT be treated
    as a substring pattern. Previously, find_person_by_name wrapped the
    input in `%...%` wildcards, which meant a query for
    `alice@company.com.attacker.tld` would match Alice's record. That
    breaks user signup auto-linking — an attacker who registers with a
    crafted email could inherit an existing Person's identity / team
    memberships.
    """
    # The attacker's email contains alice@company.com as a substring.
    found = find_person_by_name(db_session, "alice@company.com.attacker.tld")
    # Must NOT match Alice's record.
    assert found is None


def test_find_person_by_name_email_exact_still_matches(db_session, alice_person):
    """Exact (case-insensitive) email lookups via find_person_by_name
    must still resolve. Casing is normalised to lower."""
    found = find_person_by_name(db_session, "ALICE@company.com")
    assert found is not None
    assert found.id == alice_person.id


def test_find_or_create_person_does_not_inherit_via_substring(db_session, alice_person):
    """End-to-end regression for the auto-link flow:
    find_or_create_person must NOT match an existing Person by email
    substring when called with a similarly-shaped input."""
    # find_or_create_person without explicit email; only name=email-shaped.
    person, created = find_or_create_person(
        db_session,
        name="alice@company.com.attacker.tld",
        create_if_missing=False,
    )
    # Must not have inherited Alice's record.
    assert person is None
    assert created is False


def test_find_person_by_email_exact_match_baseline(db_session, alice_person):
    """Sanity-check find_person_by_email already uses exact-match
    semantics (no wildcard wrapping) so the redirect from
    find_person_by_name preserves the right behaviour."""
    assert find_person_by_email(db_session, "alice@company.com") is alice_person
    # A substring-like attacker query must miss.
    assert find_person_by_email(db_session, "alice@company.com.attacker.tld") is None


@pytest.mark.parametrize(
    "email, query, found",
    [
        ("alice@company.com", "Alice@Company.com", True),
        (["old@company.com", "Alice@Company.com"], "alice@company.com", True),
        (["old@company.com"], "alice@company.com", False),
        ({"work": "alice@company.com"}, "alice@company.com", False),
    ],
)
def test_find_person_by_email_scalar_or_list(db_session, email, query, found):
    person = Person(identifier="emails", display_name="Emails", contact_info={"email": email})
    db_session.add(person)
    db_session.commit()

    assert (find_person_by_email(db_session, query) is person) == found


@pytest.mark.parametrize("identity", ["name", "alias", "email"])
def test_name_lookup_refuses_ambiguous_people(db_session, identity):
    name = "victim@example.com"
    first = Person(identifier="real", display_name=name)
    other = Person(identifier="other", display_name=name if identity == "name" else "Other",
                   aliases=[name] if identity == "alias" else [],
                   contact_info={"email": name} if identity == "email" else {})
    db_session.add_all([first, other])
    db_session.commit()
    assert find_person_by_name(db_session, name) is None


@pytest.mark.parametrize("rival", ["linked", "trusted"])
def test_email_lookup_passes_over_a_planted_person(db_session, admin_user, regular_user, rival):
    """A non-admin's Person sharing an email mustn't hide the real one from ingest."""
    email = {"email": "victim@example.com"}
    planted = Person(identifier="planted", display_name="P", contact_info=email, creator_id=regular_user.id)
    real = Person(identifier="real", display_name="R", contact_info=email,
                  user_id={"linked": regular_user.id, "trusted": None}[rival])
    db_session.add_all([planted, real])
    db_session.commit()

    assert find_person_by_email(db_session, "victim@example.com") is real


def test_email_lookup_refuses_ambiguous_people(db_session):
    for identifier in ["one", "two"]:
        db_session.add(Person(identifier=identifier, display_name=identifier, contact_info={"email": "same@example.com"}))
    db_session.commit()
    assert find_person_by_email(db_session, "same@example.com") is None


@pytest.mark.parametrize(
    "email,linked",
    [("alice@company.com", True), (None, False), ("other@company.com", False)],
)
def test_slack_users_link_to_people_by_email_only(db_session, alice_person, email, linked):
    """A Slack display name is the user's to choose, so it never links them to a Person."""
    user = {"id": "U1", "name": "alice", "profile": {"display_name": "Alice", "email": email}}

    sync_slack_users_to_people(db_session, "T1", [user])

    db_session.refresh(alice_person)
    assert (("T1", "U1") in slack_accounts(alice_person.contact_info)) is linked


@pytest.mark.parametrize(
    "contact_info, expected",
    [
        (None, []),
        ({}, []),
        ({"discord": None}, []),
        ({"discord": "123456789"}, ["123456789"]),
        ({"discord": " 123456789 "}, ["123456789"]),
        ({"discord": 123456789}, ["123456789"]),
        ({"discord": "someuser"}, []),
        ({"discord": "someuser#1234"}, []),
        ({"discord": "-5"}, []),
        ({"discord": "１２３"}, []),
        ({"discord": ["111", "someuser", 222]}, ["111", "222"]),
        ({"discord": ["someuser", "333"]}, ["333"]),
        ({"discord": str(2**63 - 1)}, [str(2**63 - 1)]),
        ({"discord": str(2**63)}, []),
        ({"discord": "9" * 30}, []),
        ({"email": "a@b.c"}, []),
    ],
)
def test_discord_ids(contact_info, expected):
    assert discord_ids(contact_info) == expected


@pytest.mark.parametrize(
    "lookup, index",
    [
        (lambda db: db.query(Person).filter(name_matches("alice")[0]), "people_lower_display_name_idx"),
        (lambda db: db.query(Person).filter(name_matches("alice")[1]), "people_lower_aliases_idx"),
        (lambda db: people_with_email(db, "alice@company.com"), "people_lower_email_idx"),
        (lambda db: people_with_slack_id(db, "T1", "U1"), "people_contact_info_idx"),
    ],
)
def test_person_lookups_use_an_index(db_session, lookup, index):
    db_session.execute(text("SET LOCAL enable_seqscan = off"))
    compiled = lookup(db_session).statement.compile(dialect=db_session.bind.dialect)
    # JSONB has no literal renderer, so its containment values go in as JSON text.
    params = {k: json.dumps(v) if isinstance(v, dict) else v for k, v in compiled.params.items()}
    plan = db_session.connection().exec_driver_sql(f"EXPLAIN {compiled}", params).scalars().all()

    assert any(index in line for line in plan)


@pytest.mark.parametrize("name", ["alice", "ALICE", " Alice "])
def test_find_person_by_name_matches_aliases_case_insensitively(db_session, name):
    person = Person(identifier="a1", display_name="Someone", aliases=["Alice", "Al"])
    db_session.add(person)
    db_session.commit()

    assert find_person_by_name(db_session, name) is person


def new_feed(db):
    feed, _ = add_or_find(
        db,
        ArticleFeed(url="https://race.example.com/feed", title="feed", active=True),
        lambda: db.query(ArticleFeed).filter(ArticleFeed.url == "https://race.example.com/feed").first(),
    )
    return feed


def new_person(db):
    return find_or_create_person(db, "Racing Person")[0]


@pytest.mark.transactional_db
@pytest.mark.parametrize("create", [new_person, new_feed])
def test_a_concurrent_create_gets_the_row_the_other_made(db_session, create):
    # Both miss the SELECT; the second's INSERT waits on the first's commit.
    inserted, first_id = threading.Event(), []

    def first():
        with make_session() as db:
            made = create(db)
            inserted.set()
            time.sleep(0.5)
            db.commit()
            first_id.append(made.id)

    thread = threading.Thread(target=first)
    thread.start()
    inserted.wait(5)
    with make_session() as db:
        second = create(db).id
        db.commit()
    thread.join()

    assert [second] == first_id
