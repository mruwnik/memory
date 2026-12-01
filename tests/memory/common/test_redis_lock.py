import fakeredis
import pytest

from memory.common.redis_lock import Lock


def make_lock(client) -> Lock:
    return Lock(key="memory:lock:test", token="ours", ttl_seconds=60, client=client)


@pytest.mark.parametrize("owner, expected", [("ours", False), ("theirs", True)])
def test_lock_taken_over(owner, expected):
    client = fakeredis.FakeRedis()
    client.set("memory:lock:test", owner)

    assert make_lock(client).taken_over() is expected


def test_expired_lock_nobody_took_is_not_taken_over():
    assert make_lock(fakeredis.FakeRedis()).taken_over() is False
