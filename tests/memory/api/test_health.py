import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from memory.api.MCP import base
from memory.common import version
from tests.conftest import on_event_loop


@pytest.mark.asyncio
async def test_health_stays_healthy_when_release_check_raises(monkeypatch, db_engine):
    async def failing_get(self, url, **kwargs):
        raise RuntimeError("release source exploded")

    monkeypatch.setattr(httpx.AsyncClient, "get", failing_get)
    monkeypatch.setattr(version.settings, "LATEST_RELEASE_URL", "https://example.test/latest")
    monkeypatch.setattr(version, "latest_release_cache", None)
    monkeypatch.setattr(base, "engine", db_engine)
    monkeypatch.setattr(base, "get_qdrant_client", MagicMock)
    monkeypatch.setattr(base, "health_cache", None)

    response = await base.health_check(MagicMock())
    body = json.loads(bytes(response.body))

    assert response.status_code == 200
    assert body["database"] == "healthy"
    assert body["latest_release"] is None
    assert body["db_revision"] == body["expected_revision"]
    assert body["boot_id"] == base.BOOT_ID


@pytest.mark.asyncio
async def test_health_checks_dependencies_off_the_event_loop_once_per_interval(monkeypatch, db_engine):
    # /health is unauthenticated and unlimited, so each call must not cost a blocking DB and Qdrant round trip.
    checks = []
    clock = [0.0]

    def slow_qdrant():
        checks.append(on_event_loop())
        clock[0] += base.HEALTH_CACHE_SECONDS
        return MagicMock()

    monkeypatch.setattr(version.settings, "LATEST_RELEASE_URL", "")
    monkeypatch.setattr(base, "engine", db_engine)
    monkeypatch.setattr(base, "get_qdrant_client", slow_qdrant)
    monkeypatch.setattr(base, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(base, "health_cache", None)

    statuses = [(await base.health_check(MagicMock())).status_code for _ in range(3)]
    clock[0] += base.HEALTH_CACHE_SECONDS
    await base.health_check(MagicMock())

    assert (statuses, checks) == ([200, 200, 200], [False, False])
