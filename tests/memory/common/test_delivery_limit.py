"""A message whose task keeps killing its worker is dropped instead of crash-looping it."""

import logging

import fakeredis
import pytest
import redis
from celery import Celery
from celery.app.trace import build_tracer

from memory.common import celery_app, jobs
from memory.common.celery_app import MAX_DELIVERIES, DeliveryLimitedTask


@pytest.fixture
def redis_client(monkeypatch):
    client = fakeredis.FakeRedis()
    monkeypatch.setattr(celery_app, "get_redis", lambda: client)
    return client


@pytest.fixture
def probe():
    app = Celery("delivery-limit-test", task_cls=DeliveryLimitedTask)
    calls = []

    @app.task(name="tests.delivery_probe", ignore_result=True)
    def delivery_probe():
        calls.append(1)

    return build_tracer("tests.delivery_probe", delivery_probe, app=app), calls


def died_mid_task(task_id: str, times: int):
    """A worker that dies never reaches task_postrun, so only the start is recorded."""
    for _ in range(times):
        celery_app.record_delivery(task_id)


def run(tracer, task_id: str):
    return tracer(task_id, (), {}, {"id": task_id, "delivery_info": {}})


@pytest.mark.parametrize(
    "deaths, ran", [(0, True), (MAX_DELIVERIES - 1, True), (MAX_DELIVERIES, False)]
)
def test_task_runs_until_its_deliveries_are_used_up(redis_client, probe, deaths, ran):
    tracer, calls = probe
    died_mid_task("t1", deaths)

    run(tracer, "t1")

    assert calls == ([1] if ran else [])


def test_dropped_task_is_logged_by_id(redis_client, probe, caplog):
    tracer, _ = probe
    died_mid_task("t1", MAX_DELIVERIES)

    with caplog.at_level(logging.ERROR, logger=celery_app.logger.name):
        run(tracer, "t1")

    assert any(
        "t1" in r.getMessage() and "tests.delivery_probe" in r.getMessage()
        for r in caplog.records
    )


def test_finished_task_clears_its_count(redis_client, probe):
    tracer, calls = probe

    for _ in range(MAX_DELIVERIES + 1):
        run(tracer, "t1")

    assert len(calls) == MAX_DELIVERIES + 1


class DownRedis:
    def pipeline(self):
        raise redis.ConnectionError("down")

    def delete(self, *_):
        raise redis.ConnectionError("down")


def test_task_still_runs_when_redis_is_down(monkeypatch, probe):
    monkeypatch.setattr(celery_app, "get_redis", lambda: DownRedis())
    tracer, calls = probe

    run(tracer, "t1")

    assert calls == [1]


def test_tracked_tasks_own_guard_goes_first():
    """jobs fails a tracked task's job and notifies when it drops it; this only backs it up."""
    assert MAX_DELIVERIES > jobs.MAX_TASK_STARTS
