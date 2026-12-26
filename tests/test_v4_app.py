"""M11 tests for the guided V4 composition root and local execution path."""
import json

from types import SimpleNamespace

from config import AppConfig
from orchestrator.app import TaskProposal, build_skill_system, build_v4_session
from orchestrator.action_contract import ExecutionMode
from orchestrator.bounded_loop import LoopMetrics, LoopResult
from orchestrator.contracts import RiskLevel
from safety import SafetyGate
from orchestrator.skills.base import CancellationToken


def _deck_response(objective):
    return json.dumps({
        "version": 1,
        "objective": objective,
        "nodes": [{
            "id": "deck",
            "skill": "presentation_create",
            "params": {
                "title": "Skyfall V4",
                "subtitle": "M11 guided runtime",
                "theme": "paper",
                "slides": [{
                    "kind": "bullets",
                    "title": "Operating rules",
                    "bullets": ["Local first", "Human approval", "Verify before success"],
                }],
            },
        }],
    })


def test_default_skill_system_is_frozen_and_has_creator_desktop_and_deck_bindings():
    class EmptyBlocklistDB:
        @staticmethod
        def get_blocklist():
            return ()
    system = build_skill_system(SafetyGate(EmptyBlocklistDB(), "PRIVATE"))
    assert system.registry.frozen
    assert system.runtime.frozen
    assert "creator_video_trim" in system.registry.names()
    assert "creator_blender_character" in system.registry.names()
    assert "creator_html_page" in system.registry.names()
    assert "presentation_create" in system.registry.names()
    assert "desktop_inspect_window" in system.registry.names()
    assert "desktop_click_control" in system.registry.names()
    assert "desktop_set_edit_text" in system.registry.names()
    assert "research_synthesize_sources" in system.registry.names()
    assert "coding_propose_edit" in system.registry.names()
    assert "workspace_import_file" in system.registry.names()
    assert "research_fetch_url" in system.registry.names()
    assert set(system.registry.names()) == {
        system.runtime.get(name).name for name in system.registry.names()
    }


def test_guided_session_proposes_locally_then_requires_typed_approval_to_execute(tmp_path):
    objective = "Create an editable PowerPoint about Skyfall operating rules"
    calls = []

    def local_generator(prompt, **kwargs):
        calls.append((prompt, kwargs))
        return _deck_response(objective)

    config = AppConfig(
        privacy_mode="PRIVATE",
        ollama_model="fake-local-model",
        save_history=True,
    )
    session = build_v4_session(
        config=config,
        database_path=tmp_path / "skyfall.db",
        workspace_root=tmp_path / "workspaces",
        ollama_generate=local_generator,
    )
    proposal = session.propose(objective)
    assert proposal.objective == objective
    assert len(calls) == 1
    assert calls[0][1]["max_tokens"] == 1024
    assert "cloud_chat" not in calls[0][0]
    assert session.state_store.get_plan(proposal.plan_id) is None

    assert session.learning.enabled is False
    session.set_learning_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    approval_channels = []

    def typed_approval(decision):
        assert decision.risk_level == RiskLevel.L2_CONFIRM
        approval_channels.append("typed")
        return session.policy.record_human_approval(
            decision, confirmation_channel="typed", approved_by="test",
        )

    result = session.execute(proposal, approval_handler=typed_approval)
    assert result.status == "completed"
    episodes = session.search_learning(task_kind="v4_plan")
    assert len(episodes) == 1
    assert episodes[0].outcome == "success"
    assert "completed_nodes=1" in episodes[0].summary
    skill_episodes = session.search_learning(task_kind="presentation_create")
    assert len(skill_episodes) == 1
    assert skill_episodes[0].outcome == "success"
    assert "presentation_create" in skill_episodes[0].summary
    assert approval_channels == ["typed"]
    assert session.state_store.get_plan(proposal.plan_id)["status"] == "completed"
    artifacts = session.state_store.list_artifacts(proposal.plan_id)
    assert len(artifacts) == 1
    assert artifacts[0]["relative_path"].endswith(".pptx")


def test_proposal_cancellation_happens_before_any_state_is_persisted(tmp_path):
    objective = "Create a presentation"
    calls = []

    def local_generator(_prompt, **_kwargs):
        calls.append("called")
        return _deck_response(objective)

    config = AppConfig(privacy_mode="PRIVATE")
    session = build_v4_session(
        config=config,
        database_path=tmp_path / "skyfall.db",
        workspace_root=tmp_path / "workspaces",
        ollama_generate=local_generator,
    )
    token = CancellationToken()
    token.cancel()
    try:
        session.propose(objective, cancellation=token)
    except Exception as exc:
        assert type(exc).__name__ == "ExecutionCancelled"
    else:
        raise AssertionError("Cancelled proposal should not return a plan.")
    assert calls == []
    assert session.state_store.list_plans() == ()


def test_sle_records_only_trusted_terminal_per_skill_outcomes(tmp_path):
    config = AppConfig(privacy_mode="PRIVATE", ollama_model="fake-local-model")
    session = build_v4_session(
        config=config,
        database_path=tmp_path / "skyfall.db",
        workspace_root=tmp_path / "workspaces",
        ollama_generate=lambda *_args, **_kwargs: "{}",
    )
    session.set_learning_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    nodes = (
        SimpleNamespace(node_id="node_ok", skill_name="presentation_create"),
        SimpleNamespace(node_id="node_failed", skill_name="creator_html_page"),
        SimpleNamespace(node_id="node_unknown", skill_name="unregistered_skill"),
    )
    proposal = TaskProposal(
        plan_id="test-plan",
        validated_plan=SimpleNamespace(plan=SimpleNamespace(nodes=nodes)),
    )
    session._record_learning_outcome(
        proposal, outcome="failure", completed_nodes=("node_ok",),
        failed_node="node_failed", failure_reason="E_EXEC_SKILL_FAILED",
    )
    successes = session.search_learning(task_kind="presentation_create")
    failures = session.search_learning(task_kind="creator_html_page")
    unknown = session.search_learning(task_kind="unregistered_skill")
    overall = session.search_learning(task_kind="v4_plan")
    assert len(successes) == 1 and successes[0].outcome == "success"
    assert len(failures) == 1 and failures[0].outcome == "failure"
    assert unknown == ()
    assert len(overall) == 1 and overall[0].outcome == "failure"


def test_sle_records_only_host_confirmed_hybrid_completion_metadata(tmp_path):
    session = build_v4_session(
        config=AppConfig(privacy_mode="PRIVATE", ollama_model="fake-local-model"),
        database_path=tmp_path / "skyfall.db",
        workspace_root=tmp_path / "workspaces",
        ollama_generate=lambda *_args, **_kwargs: "{}",
    )
    metrics = LoopMetrics(
        total_ms=250, observations=3, proposals=2, dispatched=2, replans=0, retries=0,
    )
    completed = LoopResult(
        status="completed", steps=2, pending_proposal_id=None, error_code=None,
        reason="host verifier confirmed completion", results=(), metrics=metrics,
    )
    assert session.record_hybrid_learning_outcome(
        completed, execution_mode=ExecutionMode.LIVE
    ) is False
    session.set_learning_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    # A typed completion prompt alone cannot create a learning event in DRY_RUN.
    assert session.record_hybrid_learning_outcome(
        completed, execution_mode=ExecutionMode.DRY_RUN
    ) is False
    assert session.record_hybrid_learning_outcome(
        completed, execution_mode=ExecutionMode.LIVE
    ) is True
    episodes = session.search_learning(task_kind="hybrid_task")
    assert len(episodes) == 1
    assert episodes[0].app_id == "skyfall.hybrid"
    assert episodes[0].outcome == "success"
    assert "steps=2" in episodes[0].summary
    assert "dispatches=2" in episodes[0].summary
    assert "replans=0" in episodes[0].summary
    assert episodes[0].provenance == "v4_hybrid_result"
    for status in (
        "dry_run", "outcome_unknown", "stopped", "failed", "blocked",
        "step_limit", "replan_limit", "awaiting_completion_check", "awaiting_approval",
    ):
        result = LoopResult(
            status=status, steps=2, pending_proposal_id=None, error_code="E_TEST",
            reason="not a verified completion", results=(), metrics=metrics,
        )
        assert session.record_hybrid_learning_outcome(
            result, execution_mode=ExecutionMode.LIVE
        ) is False
    assert len(session.search_learning(task_kind="hybrid_task")) == 1
    session.close()


def test_v4_proposals_consult_verified_local_memory_only_when_sle_enabled(tmp_path):
    objective = "Create a PowerPoint presentation"
    prompts = []

    def local_generator(prompt, **kwargs):
        prompts.append(prompt)
        return _deck_response(objective)

    session = build_v4_session(
        config=AppConfig(privacy_mode="PRIVATE", ollama_model="fake-local-model"),
        database_path=tmp_path / "skyfall.db",
        workspace_root=tmp_path / "workspaces",
        ollama_generate=local_generator,
    )
    # Learning is opt-in; a disabled store must not be consulted.
    session.propose(objective)
    assert "recalled_memory" not in prompts[-1]

    session.set_learning_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    episode_id = session.learning.record_registered_skill_outcome(
        registry=session.registry,
        skill_name="presentation_create",
        outcome="success",
    )
    verified_id = session.learning.add_fact(
        subject="presentation", predicate="uses", object_text="verified paper layout",
        confidence=0.9, provenance="user_manual",
    )
    unverified_id = session.learning.add_fact(
        subject="presentation", predicate="avoids", object_text="unverified dark layout",
        confidence=1.0, provenance="user_manual",
    )
    verified_preview = session.learning.get_fact(verified_id)
    session.learning.verify_fact(
        verified_id, expected_fact=verified_preview,
        confirmation=f"VERIFY SKYFALL FACT {verified_id}"
    )
    _, candidate_id = session.learning.persist_reflection_drafts(
        episode_id=episode_id,
        facts=[],
        skill={
            "name": "presentation_workflow",
            "specification": {
                "app_scope": "presentation",
                "preconditions": ["the presentation request is validated"],
                "steps": ["use the registered presentation skill"],
                "postconditions": ["the presentation artifact is verified"],
            },
            "confidence": 0.4,
        },
    )

    proposal = session.propose(objective)
    assert proposal.objective == objective
    assert "recalled_memory" in prompts[-1]
    assert "presentation_create" in prompts[-1]
    assert "verified paper layout" in prompts[-1]
    assert "unverified dark layout" not in prompts[-1]
    assert "presentation_workflow" not in prompts[-1]

    session.learning.approve_skill_for_recall(
        candidate_id,
        expected_specification=session.learning.get_skill(candidate_id).specification,
        confirmation=f"APPROVE SKYFALL SKILL FOR RECALL {candidate_id}",
    )
    approved_proposal = session.propose(objective)
    assert approved_proposal.objective == objective
    assert "presentation_workflow" in prompts[-1]
    assert "use the registered presentation skill" in prompts[-1]
    approved_record = session.learning.get_skill(candidate_id)
    assert approved_record.status == "draft"
    assert approved_record.approved_by == "user"
    assert len(approved_record.approved_spec_digest) == 64
    assert "must never be copied as direct execution steps" in prompts[-1]

    session.set_learning_enabled(False, confirmation="DISABLE SKYFALL LEARNING")
    proposal_without_recall = session.propose(objective)
    assert proposal_without_recall.objective == objective
    assert "recalled_memory" not in prompts[-1]
    session.close()


def test_v4_proposal_falls_back_without_corrupt_recall_context(tmp_path):
    objective = "Create a PowerPoint presentation"
    prompts = []

    def local_generator(prompt, **kwargs):
        prompts.append(prompt)
        return _deck_response(objective)

    session = build_v4_session(
        config=AppConfig(privacy_mode="PRIVATE", ollama_model="fake-local-model"),
        database_path=tmp_path / "skyfall.db",
        workspace_root=tmp_path / "workspaces",
        ollama_generate=local_generator,
    )
    session.set_learning_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    session.learning.build_recall_context = lambda _query: '{"episodes": [], "bad": true}'
    proposal = session.propose(objective)
    assert proposal.objective == objective
    assert "recalled_memory" not in prompts[-1]
    session.close()


def test_sle_does_not_learn_exceptional_or_ambiguous_execution_exit(tmp_path, monkeypatch):
    objective = "Create a PowerPoint presentation"
    session = build_v4_session(
        config=AppConfig(privacy_mode="PRIVATE", ollama_model="fake-local-model"),
        database_path=tmp_path / "skyfall.db",
        workspace_root=tmp_path / "workspaces",
        ollama_generate=lambda *_args, **_kwargs: _deck_response(objective),
    )
    session.set_learning_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    proposal = session.propose(objective)

    def interrupted_execution(*_args, **_kwargs):
        raise RuntimeError("simulated ambiguous runtime interruption")

    monkeypatch.setattr(session.executor, "run", interrupted_execution)
    try:
        session.execute(proposal)
    except RuntimeError as exc:
        assert "ambiguous runtime interruption" in str(exc)
    else:
        raise AssertionError("Simulated runtime interruption must propagate.")
    assert session.search_learning(task_kind="v4_plan") == ()
    assert session.search_learning(task_kind="presentation_create") == ()
    session.close()


def test_v4_session_rejects_learning_store_on_a_separate_database(tmp_path):
    from orchestrator.app import V4AppError
    from orchestrator.learning import LearningStore
    import pytest

    objective = "Create a PowerPoint presentation"
    wrong_store = LearningStore(tmp_path / "separate-learning.db")
    with pytest.raises(V4AppError, match="authoritative V4 StateStore database"):
        build_v4_session(
            config=AppConfig(privacy_mode="PRIVATE", ollama_model="fake-local-model"),
            database_path=tmp_path / "authoritative-v4.db",
            workspace_root=tmp_path / "workspaces",
            ollama_generate=lambda *_args, **_kwargs: _deck_response(objective),
            learning_store=wrong_store,
        )
