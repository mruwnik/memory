"""Utilities for finding and creating Person records.

This module provides shared logic for matching names/emails to existing Person
records and optionally creating new ones. Used by:
- Meeting transcript processing (attendee linking)
- Slack sync (workspace user linking)
- Any other integration that needs to map external users to People
"""

import logging
import re
from typing import TYPE_CHECKING, Any, TypeAlias

from sqlalchemy import ColumnElement, Text, or_
from sqlalchemy import cast as sql_cast
from sqlalchemy import func as sql_func
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Query, Session, scoped_session

from memory.common.db.models import Person, User
from memory.common.db.upsert import add_or_find
from memory.common.db.models.sources import GithubUser

if TYPE_CHECKING:
    from memory.common.db.models.source_item import SourceItem

logger = logging.getLogger(__name__)

# Type alias for session types - scoped_session behaves like Session at runtime
DBSession: TypeAlias = Session | scoped_session[Session]


def json_string(value: str):
    return sql_func.to_jsonb(sql_cast(value, Text))


def contact_values(value: Any) -> list:
    """A contact_info value as a list, primary first: merges turn differing values into lists."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def primary_contact(value: Any) -> Any:
    return next(iter(contact_values(value)), None)


def discord_ids(contact_info: dict | None) -> list[str]:
    """Discord user ids from contact_info["discord"], primary first. Usernames are
    skipped: one can pass to another account after a rename. So are numbers too big
    to be a snowflake, which the BigInteger id columns can't hold."""
    values = (str(v).strip() for v in contact_values((contact_info or {}).get("discord")))
    return [v for v in values if re.fullmatch(r"[0-9]{1,19}", v) and int(v) < 2**63]


def slack_accounts(contact_info: dict | None) -> list[tuple[str, str]]:
    """(workspace_id, user_id) pairs from contact_info["slack"], primary first."""
    return [
        (workspace_id, user_id)
        for workspaces in contact_values((contact_info or {}).get("slack"))
        if isinstance(workspaces, dict)
        for workspace_id, info in workspaces.items()
        if isinstance(info, dict)
        for user_id in contact_values(info.get("user_id"))
    ]


def make_identifier(name: str) -> str:
    """Create a person identifier from a name (e.g. 'John Smith' -> 'john_smith')."""
    identifier = re.sub(r"\s+", "_", name.lower().strip())
    return "".join(c for c in identifier if c.isalnum() or c == "_")


def find_person_by_name(session: DBSession, name: str | None) -> Person | None:
    """Try to find a Person record by name, alias, or email.

    Match names, aliases and email case-insensitively. Return None if
    different people match, including across different identity fields.

    Args:
        session: Database session
        name: Name or email to search for

    Returns:
        Matching Person or None
    """
    if not name:
        return None

    name_lower = name.lower().strip()
    matches = list(name_matches(name_lower))
    if "@" in name_lower:
        matches.append(email_matches(name_lower))
    # Names and aliases are not unique identities. Never arbitrarily choose
    # a recipient when multiple people match, including across match types.
    candidates = session.query(Person).filter(or_(*matches)).limit(2).all()
    return candidates[0] if len(candidates) == 1 else None


def name_matches(name_lower: str) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    """Display-name and alias matches for a lowercased name, in the forms
    the people_lower_* indexes cover."""
    return (
        sql_func.lower(Person.display_name) == name_lower,
        sql_func.people_lower_aliases(Person.aliases, type_=ARRAY(Text)).contains([name_lower]),
    )


def email_matches(email_lower: str) -> ColumnElement[bool]:
    # Lowercasing the JSON text keeps it valid JSON, and @> matches a scalar
    # string or any element of a list, so either shape of contact_info.email works.
    # Spelled with ->, as people_lower_email_idx is, so the index matches the query.
    email = Person.contact_info.op("->")("email")
    stored_lower = sql_cast(sql_func.lower(sql_cast(email, Text)), JSONB)
    return stored_lower.contains(json_string(email_lower))


def people_with_email(session: DBSession, email: str) -> Query[Person]:
    return session.query(Person).filter(email_matches(email.lower().strip()))


def find_person_by_email(session: DBSession, email: str | None) -> Person | None:
    """Find the one Person with this email address, else None.

    Several Persons can share an email when a non-admin made one: then the one
    linked to a user wins, else the one ingest or an admin made.
    """
    if not email:
        return None

    matches = people_with_email(session, email).all()
    tiers = (
        matches,
        [p for p in matches if p.user_id is not None],
        [p for p in matches if p.creator_trusted],
    )
    return next((tier[0] for tier in tiers if len(tier) == 1), None)


def find_person_by_slack_id(
    session: DBSession, workspace_id: str, slack_user_id: str
) -> Person | None:
    """Find a Person by their Slack user ID in a specific workspace.

    Slack user info is stored in contact_info["slack"][workspace_id]["user_id"].

    Args:
        session: Database session
        workspace_id: Slack workspace/team ID
        slack_user_id: Slack user ID (e.g., "U123ABC")

    Returns:
        Matching Person or None
    """
    return people_with_slack_id(session, workspace_id, slack_user_id).order_by(Person.id).first()


def people_with_slack_id(session: DBSession, workspace_id: str, slack_user_id: str) -> Query:
    """The Persons linked to this Slack user, in each shape slack_accounts reads."""
    infos = ({"user_id": slack_user_id}, {"user_id": [slack_user_id]})
    shapes = [
        {"slack": slack}
        for info in infos
        for slack in ({workspace_id: info}, [{workspace_id: info}])
    ]
    return session.query(Person).filter(or_(*(Person.contact_info.contains(s) for s in shapes)))


def find_person_by_github(session: DBSession, login: str | None) -> Person | None:
    """Find a Person by their GitHub login.

    Checks the relational link (``GithubUser`` keyed on username) first, then
    falls back to ``contact_info["github"]`` for People whose handle was set
    manually before a ``GithubUser`` row existed.

    Args:
        session: Database session
        login: GitHub username

    Returns:
        Matching Person or None
    """
    if not login:
        return None

    github_user = (
        session.query(GithubUser).filter(GithubUser.username == login).one_or_none()
    )
    if github_user and github_user.person is not None:
        return github_user.person

    # order_by keeps the pick deterministic across re-syncs if two People
    # happen to carry the same handle (no DB uniqueness on the JSONB field).
    return (
        session.query(Person)
        .filter(Person.contact_info["github"].contains(json_string(login)))
        .order_by(Person.id)
        .first()
    )


def link_github_user_to_person(
    session: DBSession,
    person: Person,
    github_id: int,
    login: str,
    display_name: str | None = None,
    avatar_url: str | None = None,
    email: str | None = None,
    linked_by_id: bool | None = None,
) -> GithubUser:
    """Link a GitHub account to a Person, upserting the ``GithubUser`` row.
    ``linked_by_id`` records whether the Person was made for this account
    (None keeps what the row says).

    Also records the login in ``contact_info["github"]`` so readers of contact
    info stay consistent with the relational link.

    Args:
        session: Database session
        person: Person to link
        github_id: GitHub's numeric user id (the ``GithubUser`` primary key)
        login: GitHub username
        display_name: Optional GitHub display name
        avatar_url: Optional avatar URL
        email: Optional public email

    Returns:
        The linked GithubUser row.
    """
    github_user = session.get(GithubUser, github_id)

    # The login may currently be held by a *different* id — a recycled GitHub
    # username. ``username`` is unique, so drop that stale row first or the
    # insert/update below would raise an IntegrityError and never converge.
    stale = (
        session.query(GithubUser)
        .filter(GithubUser.username == login, GithubUser.id != github_id)
        .one_or_none()
    )
    if stale is not None:
        # The displaced Person must stop advertising a handle that is now
        # someone else's, or the contact_info fallback would match them.
        displaced = stale.person
        if displaced is not None and displaced.id != person.id:
            github = contact_values((displaced.contact_info or {}).get("github"))
            if login in github:
                remaining = [h for h in github if h != login]
                rest = {k: v for k, v in displaced.contact_info.items() if k != "github"}
                displaced.contact_info = {**rest, "github": remaining} if remaining else rest
        session.delete(stale)
        session.flush()

    if github_user is None:
        github_user = GithubUser(id=github_id, username=login)
        session.add(github_user)

    github_user.username = login
    github_user.person_id = person.id
    if linked_by_id is not None:
        github_user.linked_by_id = linked_by_id
    if display_name is not None:
        github_user.display_name = display_name
    if avatar_url is not None:
        github_user.avatar_url = avatar_url
    if email is not None:
        github_user.email = email

    # The linked login is verified, so it goes first; other handles stay.
    others = [h for h in contact_values((person.contact_info or {}).get("github")) if h != login]
    person.contact_info = {**(person.contact_info or {}), "github": [login, *others] if others else login}
    session.flush()
    logger.info(f"Linked GitHub user {login} to person {person.id}")
    return github_user


def new_person_for_user(session: DBSession, user: User, email: str | None = None) -> Person:
    """A new, bare Person linked to ``user``, named after them. Flushed, not committed.

    ``email`` goes into its contact info, so ingest links that address's mail
    and calendar items to it: pass only an address an admin set.
    """
    name = user.name or user.email.split("@")[0]
    identifier = make_identifier(name)
    if session.query(Person).filter(Person.identifier == identifier).first():
        identifier = f"{identifier}_{user.id}"
    person = Person(
        identifier=identifier,
        display_name=name,
        aliases=[name],
        contact_info={"email": email} if email else {},
        creator_id=user.id,
        user_id=user.id,
    )
    session.add(person)
    session.flush()
    return person


def link_person_to_user(session: DBSession, user: User) -> Person | None:
    """At account creation, link the new User to the unlinked Person with their
    email, else to a new Person, so every user has an identity for team/project
    membership.

    Only email matches: a Person's names and aliases are free text chosen by
    whoever created it. Only a Person that ingest or an admin made counts, so
    a non-admin can't plant one carrying someone else's email. The email is
    the one the account was created with; a later self-service change to it
    proves nothing, so nothing else may call this.

    Commits the session, including anything the caller flushed. Returns the
    linked Person, or None when the email's Person belongs to another user
    (nothing is committed then).
    """
    matches = people_with_email(session, user.email).filter(Person.creator_trusted).limit(2).all()
    if len(matches) != 1:
        person = new_person_for_user(session, user, email=user.email)
        session.commit()
        return person
    person = matches[0]
    if person.user_id is not None:
        return None
    person.user_id = user.id
    session.commit()
    return person


def find_or_create_person(
    session: DBSession,
    name: str,
    email: str | None = None,
    create_if_missing: bool = True,
    creator_id: int | None = None,
) -> tuple[Person | None, bool]:
    """Find existing person or optionally create new one.

    Uses find_person for lookup, with an extra email check if provided
    separately from the name. Falls back to creating a new Person.

    Args:
        session: Database session
        name: Display name or identifier for the person
        email: Optional email for matching/creation
        create_if_missing: If True, create a new Person when no match found

    Returns:
        Tuple of (Person or None, was_created)
    """
    # Try email first if provided as a separate param
    if email:
        person = find_person_by_email(session, email)
        if person:
            return person, False

    # Use the standard lookup chain (name/alias → direct identifier → slugified)
    person = find_person(session, name)
    if person:
        return person, False

    if not create_if_missing:
        return None, False

    # Create new person (thin identity record)
    identifier = make_identifier(name)
    person = Person(
        identifier=identifier,
        display_name=name,
        aliases=[name],
        contact_info={"email": email} if email else {},
        creator_id=creator_id,
    )
    person, created = add_or_find(
        session, person, lambda: session.query(Person).filter(Person.identifier == identifier).first()
    )
    if created:
        logger.info(f"Created person {person.id}")
    return person, created


def find_person(session: DBSession, identifier: str | None) -> Person | None:
    """Find a Person by trying multiple lookup strategies.

    Tries in order:
    1. By email (if identifier contains @)
    2. By name/alias
    3. By identifier slug

    Args:
        session: Database session
        identifier: Email, name, or identifier to search for

    Returns:
        Matching Person or None
    """
    if not identifier:
        return None

    # Try email lookup first if it looks like an email
    if "@" in identifier:
        if person := find_person_by_email(session, identifier):
            return person

    # Try name/alias lookup
    if person := find_person_by_name(session, identifier):
        return person

    # Try direct identifier match first (handles hyphens, etc.)
    result = session.query(Person).filter(Person.identifier == identifier.lower().strip()).first()
    if result:
        return result

    # Try slugified identifier as fallback
    slug = make_identifier(identifier)
    return session.query(Person).filter(Person.identifier == slug).first()


def resolve_people(
    session: DBSession,
    identifiers: set[str] | list[str],
    create_if_missing: bool = False,
) -> list["Person"]:
    """Resolve identifiers (emails, names, slugs) to Person records.

    Args:
        session: Database session for person lookup
        identifiers: Collection of emails, names, or identifiers to look up
        create_if_missing: If True, create Person records for unmatched identifiers

    Returns:
        Deduplicated list of resolved Person records
    """
    resolved: list[Person] = []
    seen: set[int] = set()

    for identifier in identifiers:
        if not identifier:
            continue

        person = find_person(session, identifier)

        if not person and create_if_missing:
            email = identifier if "@" in identifier else None
            name = identifier if "@" not in identifier else identifier.split("@")[0]
            person, _ = find_or_create_person(session, name=name, email=email)

        if person and person.id not in seen:
            resolved.append(person)
            seen.add(person.id)

    return resolved


def link_people(
    session: DBSession,
    source_item: "SourceItem",
    identifiers: set[str] | list[str],
    create_if_missing: bool = False,
) -> int:
    """Link Person records to a SourceItem based on identifiers.

    For each identifier, tries to find a matching Person by email, name,
    or identifier slug. Skips duplicates and None values.

    Args:
        session: Database session for person lookup
        source_item: The SourceItem to link people to
        identifiers: Collection of emails, names, or identifiers to look up
        create_if_missing: If True, create Person records for unmatched identifiers

    Returns:
        Number of people linked
    """
    linked = 0
    for identifier in identifiers:
        if not identifier:
            continue

        person = find_person(session, identifier)

        # Optionally create if not found and we have enough info
        if not person and create_if_missing:
            email = identifier if "@" in identifier else None
            name = identifier if "@" not in identifier else identifier.split("@")[0]
            person, _ = find_or_create_person(session, name=name, email=email)

        if person and person not in source_item.people:
            source_item.people.append(person)
            linked += 1

    return linked


def reconcile_people(
    session: DBSession,
    source_item: "SourceItem",
    identifiers: set[str] | list[str],
    create_if_missing: bool = False,
) -> None:
    """Reconcile person associations to match the given identifiers.

    Adds people for new identifiers and removes people no longer in the list.
    Unlike link_people (which only adds), this sets the people list to exactly
    match the resolved identifiers.

    Args:
        session: Database session for person lookup
        source_item: The SourceItem to update associations for
        identifiers: Collection of emails, names, or identifiers to look up
        create_if_missing: If True, create Person records for unmatched identifiers
    """
    source_item.people = resolve_people(session, identifiers, create_if_missing)


def link_slack_user_to_person(
    session: DBSession,
    person: Person,
    workspace_id: str,
    slack_user_id: str,
    slack_username: str | None = None,
    slack_display_name: str | None = None,
) -> None:
    """Link a Slack user to an existing Person record.

    Stores Slack user info in contact_info["slack"][workspace_id].

    Args:
        session: Database session
        person: Person to link
        workspace_id: Slack workspace/team ID
        slack_user_id: Slack user ID
        slack_username: Optional Slack username
        slack_display_name: Optional Slack display name
    """
    if not person.contact_info:
        person.contact_info = {}

    slack_info = person.contact_info.get("slack", {})
    slack_info[workspace_id] = {
        "user_id": slack_user_id,
        "username": slack_username,
        "display_name": slack_display_name,
    }
    person.contact_info = {**person.contact_info, "slack": slack_info}
    session.flush()
    logger.info(
        f"Linked Slack user {slack_user_id} to person '{person.identifier}' "
        f"in workspace {workspace_id}"
    )


def sync_slack_users_to_people(session: DBSession, workspace_id: str, users: list[dict]) -> dict:
    """Link Slack workspace users to the Persons with their email address.

    Only by email: a Slack name is the user's to choose, and a link says who
    wrote their messages.

    Returns:
        Dict with counts: {"matched": N, "skipped": N}
    """
    matched = 0
    skipped = 0

    for user in users:
        user_id = user.get("id")
        if not user_id:
            continue

        # Skip bots and deleted users
        if user.get("is_bot") or user.get("deleted"):
            continue

        profile = user.get("profile", {})
        email = profile.get("email")
        display_name = (
            profile.get("display_name")
            or profile.get("real_name")
            or user.get("name")
        )

        if not display_name:
            skipped += 1
            continue

        # Check if already linked
        existing = find_person_by_slack_id(session, workspace_id, user_id)
        if existing:
            matched += 1
            continue

        person = find_person_by_email(session, email)
        if person is None:
            skipped += 1
            continue
        link_slack_user_to_person(
            session,
            person,
            workspace_id,
            user_id,
            slack_username=user.get("name"),
            slack_display_name=display_name,
        )
        matched += 1

    session.commit()
    logger.info(
        f"Slack user sync for workspace {workspace_id}: {matched} matched, {skipped} skipped"
    )
    return {"matched": matched, "skipped": skipped}
