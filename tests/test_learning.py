from __future__ import annotations

import pytest

from orchestrator.learning import LearningError, LearningStore
from orchestrator.state import StateStore


def make_store(tmp_path):
    state = StateStore(tmp_path / "skyfall.db")
    return state, LearningStore(state)


def test_learning_is_disabled_by_default_and_requires_explicit_consent(tmp_path):
    _, store = make_store(tmp_path)
    assert store.enabled is False
    with pytest.raises(LearningError):
        store.record_episode(
            task_kind="document_export", app_id="notepad", outcome="success",
            summary="Exported a test document.",
        )
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    assert store.enabled is True


def test_episode_records_only_bounded_structured_summary(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    episode_id = store.record_episode(
        task_kind="document_export", app_id="notepad", outcome="success",
        summary="Exported a disposable test document.",
        tags=("export", "verified"), provenance="task_outcome",
    )
    found = store.search_episodes(task_kind="document_export")
    assert len(found) == 1
    assert found[0].episode_id == episode_id
    assert found[0].tags == ("export", "verified")


def test_sensitive_source_and_credential_content_are_rejected(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    with pytest.raises(LearningError):
        store.record_episode(
            task_kind="password_manager", app_id="browser", outcome="success",
            summary="Visited a page.",
        )
    with pytest.raises(LearningError):
        store.record_episode(
            task_kind="document_export", app_id="notepad", outcome="success",
            summary="api_key=super-secret-value",
        )


def test_fact_search_orders_verified_and_high_confidence(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    store.add_fact(
        subject="notepad", predicate="supports", object_text="plain text export",
        confidence=0.7, provenance="user_confirmed", verified=False,
    )
    store.add_fact(
        subject="notepad", predicate="supports", object_text="UTF-8 text",
        confidence=0.9, provenance="user_confirmed", verified=True,
        confirmation="VERIFY SKYFALL FACT",
    )
    facts = store.search_facts(query="notepad")
    assert len(facts) == 2
    assert facts[0].verified is True


def test_skill_draft_is_not_active_until_explicit_promotion(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    skill_id = store.create_skill_draft(
        name="export_document",
        specification={"preconditions": ["document_open"], "steps": ["use_export_menu"]},
        confidence=0.8, provenance="verified_episode",
    )
    assert store.list_skills(status="draft")[0].skill_id == skill_id
    with pytest.raises(LearningError):
        store.promote_skill(skill_id, confirmation="PROMOTE SKYFALL SKILL")
    evidence = store.validate_skill(
        skill_id, validator=lambda spec: "preconditions" in spec and "steps" in spec,
        evidence="local deterministic regression suite passed",
    )
    assert len(evidence) == 64
    store.promote_skill(skill_id, confirmation="PROMOTE SKYFALL SKILL")
    assert store.list_skills(status="active")[0].skill_id == skill_id


def test_erase_requires_confirmation_and_disables_learning(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    store.record_episode(
        task_kind="document_export", app_id="notepad", outcome="success",
        summary="Test summary.",
    )
    with pytest.raises(LearningError):
        store.erase_all(confirmation="yes")
    store.erase_all(confirmation="ERASE SKYFALL LEARNING")
    assert store.enabled is False
