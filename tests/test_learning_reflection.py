import json

import pytest

from orchestrator.learning import LearningError, LearningStore
from orchestrator.learning_reflection import LocalReflectionEngine, ReflectionError
from orchestrator.state import StateStore


def _enabled_store(tmp_path):
    store = LearningStore(StateStore(tmp_path / "skyfall.db"))
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    episode_id = store.record_episode(
        task_kind="v4_plan", app_id="skyfall.v4", outcome="success",
        summary="A presentation task completed with one verified node.",
        tags=("v4", "success"), provenance="v4_executor_result",
    )
    return store, episode_id


def test_local_reflection_creates_unverified_fact_and_skill_draft(tmp_path):
    store, episode_id = _enabled_store(tmp_path)
    response = {
        "facts": [{
            "subject": "skyfall.v4", "predicate": "completed",
            "object": "presentation task", "confidence": 0.6,
        }],
        "skill": {
            "name": "presentation_workflow",
            "preconditions": ["presentation request validated"],
            "steps": ["use registered presentation skill"],
            "postconditions": ["artifact exists and is validated"],
            "app_scope": "skyfall.v4",
        },
    }
    store.record_feedback(episode_id, rating=1)
    calls = []
    def generate(prompt, *, max_tokens):
        calls.append((prompt, max_tokens))
        return json.dumps(response)

    result = LocalReflectionEngine(store, generate).reflect_episode(episode_id)
    assert '"user_feedback_rating":1' in calls[0][0]
    assert result["status"] == "drafts_created"
    assert len(result["fact_ids"]) == 1
    fact = store.search_facts(query="presentation")[0]
    assert fact.verified is False
    assert episode_id in fact.provenance
    skill = store.list_skills(status="draft")[0]
    assert skill.status == "draft"
    assert episode_id in skill.provenance
    assert skill.specification["execution_authority"] == "none"
    assert calls and calls[0][1] == 384


def test_reflection_fails_closed_when_learning_disabled(tmp_path):
    store, episode_id = _enabled_store(tmp_path)
    store.set_enabled(False, confirmation="DISABLE SKYFALL LEARNING")
    engine = LocalReflectionEngine(store, lambda *_a, **_k: "{}")
    with pytest.raises(ReflectionError):
        engine.reflect_episode(episode_id)


def test_reflection_rejects_duplicate_json_keys(tmp_path):
    store, episode_id = _enabled_store(tmp_path)
    raw = '{"facts":[],"facts":[],"skill":null}'
    engine = LocalReflectionEngine(store, lambda *_a, **_k: raw)
    with pytest.raises(ReflectionError):
        engine.reflect_episode(episode_id)


def test_reflection_rejects_extra_schema_fields(tmp_path):
    store, episode_id = _enabled_store(tmp_path)
    raw = '{"facts":[],"skill":null,"execute":true}'
    engine = LocalReflectionEngine(store, lambda *_a, **_k: raw)
    with pytest.raises(ReflectionError):
        engine.reflect_episode(episode_id)


def test_invalid_skill_draft_does_not_leave_partial_fact_writes(tmp_path):
    store, episode_id = _enabled_store(tmp_path)
    response = {
        "facts": [{
            "subject": "skyfall.v4", "predicate": "completed",
            "object": "test workflow", "confidence": 0.6,
        }],
        "skill": {
            "name": "broken_workflow",
            "preconditions": ["ready"],
            "steps": [],
            "postconditions": ["done"],
            "app_scope": "skyfall.v4",
        },
    }
    engine = LocalReflectionEngine(store, lambda *_a, **_k: json.dumps(response))
    with pytest.raises(ReflectionError):
        engine.reflect_episode(episode_id)
    assert store.search_facts(query="test workflow") == ()
