import asyncio

import pytest

from memory.api import large_bodies

UPLOADS = [
    ("PUT", "/ingest/upload?token=v1.bad.sig", {"content": b"%PDF-1.4 fake"}),
    ("POST", "/books/upload", {"files": {"file": ("b.txt", b"x", "text/plain")}}),
    ("POST", "/photos/upload", {"files": {"file": ("p.txt", b"x", "text/plain")}}),
    ("POST", "/reports/upload", {"files": {"file": ("r.txt", b"x", "text/plain")}}),
]


@pytest.mark.parametrize("method, path, kwargs", UPLOADS)
def test_an_upload_past_the_free_slots_is_refused_before_it_is_handled(
    client, user, monkeypatch, method, path, kwargs
):
    monkeypatch.setattr(large_bodies, "LARGE_BODIES", asyncio.Semaphore(0))

    response = client.request(method, path, **kwargs)

    assert (response.status_code, response.headers.get("retry-after")) == (503, "5")


@pytest.mark.parametrize("method, path, kwargs", UPLOADS)
def test_an_upload_with_a_free_slot_is_handled_and_gives_the_slot_back(
    client, user, monkeypatch, method, path, kwargs
):
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr(large_bodies, "LARGE_BODIES", slots)

    response = client.request(method, path, **kwargs)

    # Each request is malformed, so the handler refuses it.
    assert (response.status_code in (400, 403), slots.locked()) == (True, False)


def upload_scope(user_id: int | None = 7) -> dict:
    state = {} if user_id is None else {"authenticated_user_id": user_id}
    return {"type": "http", "method": "POST", "path": "/books/upload", "headers": [], "state": state}


async def stalled_receive() -> dict:
    await asyncio.Event().wait()
    return {}


async def body_reader(scope, receive, send) -> None:
    """An upload handler: reads the body to its end, then answers 200."""
    while (message := await receive())["type"] == "http.request" and message.get("more_body"):
        pass
    status = 200 if message["type"] == "http.request" else 499
    await send({"type": "http.response.start", "status": status, "headers": []})
    await send({"type": "http.response.body", "body": b""})


async def run(middleware, scope, receive) -> list[int]:
    sent = []

    async def send(message):
        if message["type"] == "http.response.start":
            sent.append(message["status"])

    await middleware(scope, receive, send)
    return sent


@pytest.mark.asyncio
async def test_an_upload_whose_body_stalls_is_cut_off_and_gives_its_slot_back(monkeypatch):
    slots = asyncio.Semaphore(1)
    monkeypatch.setattr(large_bodies, "LARGE_BODIES", slots)
    monkeypatch.setattr(large_bodies, "body_seconds", lambda path: 0.05)

    statuses = await run(large_bodies.LargeBodySlotMiddleware(body_reader), upload_scope(), stalled_receive)

    assert (statuses, slots.locked()) == ([499], False)


@pytest.mark.asyncio
@pytest.mark.parametrize("second_user, status", [(7, 503), (8, 200)])
async def test_one_user_holds_at_most_one_upload_slot(monkeypatch, second_user, status):
    monkeypatch.setattr(large_bodies, "LARGE_BODIES", asyncio.Semaphore(2))
    middleware = large_bodies.LargeBodySlotMiddleware(body_reader)
    first = asyncio.create_task(run(middleware, upload_scope(7), stalled_receive))
    await asyncio.sleep(0)

    async def whole_body() -> dict:
        return {"type": "http.request", "body": b"x", "more_body": False}

    statuses = await run(middleware, upload_scope(second_user), whole_body)
    first.cancel()

    assert statuses == [status]
