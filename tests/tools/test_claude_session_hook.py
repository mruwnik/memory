import importlib.util
import json
import pathlib

import pytest

HOOK = pathlib.Path(__file__).parents[2] / "tools" / "claude_session_hook.py"


@pytest.fixture
def hook(monkeypatch):
    spec = importlib.util.spec_from_file_location("claude_session_hook", HOOK)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "API_URL", "https://memory.example")
    monkeypatch.setattr(module, "API_TOKEN", "t")
    sent = []
    monkeypatch.setattr(module, "send_batch", lambda session_id, cwd, events: sent.append(events))
    return module, sent


def line(**fields):
    base = {
        "parentUuid": "p-1",
        "isSidechain": True,
        "userType": "external",
        "cwd": "/work",
        "sessionId": "s-1",
        "version": "2.1.0",
        "gitBranch": "main",
        "timestamp": "2026-12-08T10:00:00Z",
    }
    return json.dumps(base | fields)


# Field names as Claude Code writes its transcript.
def test_a_transcript_turn_reaches_the_api_with_its_camel_case_fields(hook, tmp_path):
    module, sent = hook
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        "\n".join(
            [
                line(type="user", uuid="u-1", message={"role": "user", "content": "hi"}),
                line(type="user", uuid="u-2", isMeta=True, message={"role": "user", "content": "<caveat>"}),
                json.dumps({"type": "summary", "summary": "no uuid", "leafUuid": "u-1"}),
                line(type="assistant", uuid="a-1", message={"role": "assistant", "content": []}),
            ]
        )
    )

    module.upload_current_turn("s-1", "/work", str(transcript))

    [events] = sent
    picked = [
        (e["uuid"], e["parent_uuid"], e["is_meta"], e["is_sidechain"], e["user_type"], e["session_id"], e["git_branch"])
        for e in events
    ]
    assert picked == [
        ("u-1", "p-1", False, True, "external", "s-1", "main"),
        ("u-2", "p-1", True, True, "external", "s-1", "main"),
        ("a-1", "p-1", False, True, "external", "s-1", "main"),
    ]
