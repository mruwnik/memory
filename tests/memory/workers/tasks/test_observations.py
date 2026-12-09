from contextlib import nullcontext

import pytest

from memory.common.db.models import AgentObservation, Project
from memory.workers.tasks import observations

ARGS = dict(subject="Preference", content="Dark mode", observation_type="preference")


@pytest.fixture
def stored_in(db_session, monkeypatch):
    monkeypatch.setattr(observations, "make_session", lambda: nullcontext(db_session))
    # Real persistence and deduplication, without an external embedder.
    monkeypatch.setattr("memory.common.content_processing.embed_source_item", lambda *args: 0)
    return db_session


@pytest.mark.parametrize(
    "extra, expected",
    [
        (
            {},
            {"tags": [], "evidence": None, "session_id": None, "agent_model": "unknown", "confidence": {},
             "project_id": None, "sensitivity": "basic"},
        ),
        (
            {"tags": ["ui"], "evidence": {"quote": "I prefer dark"}, "session_id": "s-1",
             "agent_model": "claude-x", "confidences": {"observation_accuracy": 0.8},
             "sensitivity": "internal"},
            {"tags": ["ui"], "evidence": {"quote": "I prefer dark"}, "session_id": "s-1", "agent_model": "claude-x",
             "confidence": {"observation_accuracy": 0.8}, "project_id": None, "sensitivity": "internal"},
        ),
    ],
)
@pytest.mark.stores_items("agent_observation")
def test_an_observation_is_stored_with_its_fields(stored_in, regular_user, extra, expected):
    result = observations.sync_observation(**ARGS, **extra, creator_id=regular_user.id)

    obs = stored_in.get(AgentObservation, result["agentobservation_id"])
    assert (obs.subject, obs.content, obs.observation_type, obs.creator_id, obs.size, obs.modality) == (
        "Preference", "Dark mode", "preference", regular_user.id, len("Dark mode"), "observation",
    )
    assert {
        "tags": obs.tags, "evidence": obs.evidence, "session_id": obs.session_id, "agent_model": obs.agent_model,
        "confidence": obs.confidence_dict, "project_id": obs.project_id, "sensitivity": obs.sensitivity,
    } == expected


def test_an_observation_keeps_the_project_it_was_made_in(stored_in, regular_user):
    project = Project(title="Acme", state="open")
    stored_in.add(project)
    stored_in.commit()

    result = observations.sync_observation(**ARGS, creator_id=regular_user.id, project_id=project.id)

    assert stored_in.get(AgentObservation, result["agentobservation_id"]).project_id == project.id


@pytest.mark.parametrize("change", [{"content": "Light mode"}, {"subject": "Theme"}, {"observation_type": "belief"}])
def test_an_observation_differing_in_any_part_is_a_new_one(stored_in, regular_user, change):
    first = observations.sync_observation(**ARGS, creator_id=regular_user.id)
    second = observations.sync_observation(**(ARGS | change), creator_id=regular_user.id)

    assert first["agentobservation_id"] != second["agentobservation_id"]


@pytest.mark.parametrize("legacy", [0, 1])
def test_observation_dedup_preserves_each_creators_copy(stored_in, regular_user, admin_user, legacy):
    # A row hashed the way observations were before ownership joined the key
    legacy_row = AgentObservation(
        **ARGS, creator_id=regular_user.id, size=9, mime_type="text/plain", agent_model="unknown",
        sha256=observations.create_content_hash("Dark modePreferencepreference"),
    )
    stored_in.add_all([legacy_row][:legacy])
    stored_in.commit()

    first = observations.sync_observation(**ARGS, creator_id=regular_user.id)
    second = observations.sync_observation(**ARGS, creator_id=admin_user.id)
    anonymous = observations.sync_observation(**ARGS)
    repeated = [observations.sync_observation(**ARGS, creator_id=u) for u in (regular_user.id, admin_user.id, None)]

    ids = [r["agentobservation_id"] for r in (first, second, anonymous)]
    assert len(set(ids)) == 3
    assert [(r["status"], r["agentobservation_id"]) for r in repeated] == [("already_exists", i) for i in ids]
    assert [stored_in.get(AgentObservation, i).creator_id for i in ids] == [regular_user.id, admin_user.id, None]
    assert stored_in.query(AgentObservation).count() == 3
