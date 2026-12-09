import os
import subprocess
import sys

import pytest
from sqlalchemy import select

from memory.agents.mcp_client import memory_tools
from memory.common import instance_settings
from memory.common.db.models import APIKey, InstanceSetting, Task
from memory.common.db.models.events import Event


async def listed(token: str, scopes: list[str]) -> set[str]:
    async with memory_tools(token, scopes) as tools:
        return {t.name for t in await tools.list()}


@pytest.mark.asyncio
async def test_call_runs_as_the_given_user(db_session, admin_session):
    async with memory_tools(admin_session.token, ["*"]) as tools:
        text, is_error = await tools.call("meta_get_user", {})

    assert not is_error
    assert "admin@example.com" in text


@pytest.mark.asyncio
async def test_requested_scopes_narrow_the_users_tools(db_session, user_session):
    names = await listed(user_session.token, ["teams"])

    assert "teams_list_all" in names
    assert "meta_get_user" not in names


@pytest.mark.asyncio
async def test_requested_scopes_cannot_widen_the_users_tools(db_session, user_session):
    # regular_user has scopes ["teams"]; people_tidbit_list needs "people"
    names = await listed(user_session.token, ["*", "people"])

    assert "teams_list_all" in names
    assert "people_tidbit_list" not in names


@pytest.mark.asyncio
async def test_api_key_is_limited_to_its_own_scopes(db_session, admin_user):
    key = APIKey.create(user_id=admin_user.id, name="narrow", scopes=["teams"])
    db_session.add(key)
    db_session.commit()

    names = await listed(key.key, ["*"])

    assert "teams_list_all" in names
    assert "meta_get_user" not in names


@pytest.mark.asyncio
@pytest.mark.parametrize("scopes", [[], ["people"]])
async def test_no_effective_scopes_leaves_no_tools(db_session, user_session, scopes):
    assert await listed(user_session.token, scopes) == set()


@pytest.mark.asyncio
async def test_unknown_token_is_refused(db_session):
    with pytest.raises(ValueError, match="unknown or expired token"):
        await listed("not-a-session", ["*"])


@pytest.mark.asyncio
async def test_identity_is_pinned_per_client(db_session, admin_session, user_session):
    async with memory_tools(admin_session.token, ["*"]) as admin_tools:
        async with memory_tools(user_session.token, ["teams"]) as user_tools:
            user_text, _ = await user_tools.call("meta_get_user", {})
            admin_text, _ = await admin_tools.call("meta_get_user", {})

    assert "Access denied" in user_text
    assert "admin@example.com" in admin_text


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["meta_get_user", "no_such_tool"])
async def test_denied_call_is_an_error_result(db_session, user_session, name):
    async with memory_tools(user_session.token, ["teams"]) as tools:
        text, is_error = await tools.call(name, {})

    assert is_error
    assert text == f"Access denied: {name}"


@pytest.mark.asyncio
async def test_a_server_disabled_in_the_ui_is_gone_from_the_next_run(db_session, admin_session):
    assert "people_list_all" in await listed(admin_session.token, ["*"])

    db_session.add(InstanceSetting(key="disabled_mcp_servers", value=["people"]))
    db_session.commit()
    instance_settings.invalidate_cache()

    names = await listed(admin_session.token, ["*"])
    async with memory_tools(admin_session.token, ["*"]) as tools:
        text, is_error = await tools.call("people_list_all", {})

    assert ("people_list_all" in names, "meta_get_user" in names) == (False, True)
    assert (text, is_error) == ("Access denied: people_list_all", True)


def test_importing_does_not_load_the_mcp_server():
    # The agents subserver imports this module while base is mounting it.
    code = "import sys, memory.agents.mcp_client; print('memory.api.MCP.base' in sys.modules)"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )

    assert out.stdout.strip() == "False"


@pytest.mark.asyncio
async def test_what_a_tool_writes_inside_a_run_names_the_run(db_session, admin_session):
    task = Task(task_title="Pay rent", status="pending", sha256=b"t" * 32, modality="task", size=0, creator_id=admin_session.user_id)
    db_session.add(task)
    db_session.commit()

    async with memory_tools(admin_session.token, ["*"], run_id="run-1") as tools:
        _, is_error = await tools.call("organizer_update_task", {"task_id": task.id, "status": "done"})

    assert not is_error
    assert db_session.scalars(select(Event.caused_by_run).where(Event.item_id == task.id)).all() == ["run-1"]
