"""M11 tests for the guided V4 composition root and local execution path."""
import json

from config import AppConfig
from orchestrator.app import build_skill_system, build_v4_session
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
