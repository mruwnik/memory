import pytest
from sqlalchemy import literal, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DataError, InvalidRequestError, OperationalError

from memory.common.db.connection import get_engine, limit_statement_time, make_session, released, strip_nul
from memory.common.db.models import User


@pytest.mark.parametrize(
    "value, expected",
    [
        ("a\x00b", "ab"),
        (None, None),
        (3, 3),
        (b"a\x00b", b"a\x00b"),
        (memoryview(b"a\x00b"), memoryview(b"a\x00b")),
        (("a\x00", 1), ("a", 1)),
        (["\x00", ("b\x00",)], ["", ("b",)]),
        ({"k\x00": {"n": ["x\x00y", None]}}, {"k": {"n": ["xy", None]}}),
    ],
)
def test_strip_nul(value, expected):
    result = strip_nul(value)
    assert result == expected
    assert type(result) is type(expected)


@pytest.mark.parametrize(
    "use_db",
    [
        lambda session, user: session.query(User).count(),
        lambda session, user: session.refresh(user),
        lambda session, user: session.get(User, user.id + 1),
    ],
)
def test_released_commits_and_refuses_db_use_in_the_block(db_session, regular_user, use_db):
    regular_user.name = "Renamed"

    with pytest.raises(InvalidRequestError, match="Autobegin is disabled"):
        with released(db_session):
            assert not db_session.in_transaction()
            use_db(db_session, regular_user)

    # Committed before the block, and the session works again after it.
    db_session.expire_all()
    assert db_session.get(User, regular_user.id).name == "Renamed"


def test_jsonb_values_with_nul_are_stored_without_it(test_db):
    with get_engine().connect() as conn:
        stored = conn.execute(select(literal({"title": "a\x00b"}, JSONB))).scalar()
    assert stored == {"title": "ab"}


def test_limit_statement_time_cancels_slow_statements_until_the_transaction_ends(test_db):
    with make_session() as db:
        limit_statement_time(db, 0.05)
        with pytest.raises(OperationalError):
            db.execute(text("SELECT pg_sleep(1)"))
        db.rollback()
        assert db.execute(text("SELECT pg_sleep(0.1)")).scalar() == ""


def test_a_database_error_never_carries_its_bound_values(test_db):
    with get_engine().connect() as conn:
        with pytest.raises(DataError) as failed:
            conn.execute(text("SELECT CAST(:secret AS text), 1 / 0"), {"secret": "hunter2"})

    assert "hunter2" not in str(failed.value)
