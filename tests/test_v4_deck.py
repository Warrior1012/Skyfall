"""M10 tests for offline, editable PowerPoint generation."""
import json
from io import BytesIO

import pytest
from pptx import Presentation

from orchestrator.contracts import RiskLevel, SideEffect
from orchestrator.executor import Executor
from orchestrator.planning import validate_plan_json
from orchestrator.policy import PolicyGate
from orchestrator.registry import SkillRegistry
from orchestrator.skills.base import CancellationToken, ExecutionCancelled, ExecutionContext, SkillRuntimeRegistry
from orchestrator.skills.deck import DeckSkillError, deck_skill_specs, register_deck_skill_bindings
from orchestrator.state import StateStore
from orchestrator.workspace import Workspace


def _build(tmp_path, slides, *, theme="midnight"):
    registry = SkillRegistry(deck_skill_specs())
    registry.freeze()
    params = {
        "title": "Skyfall V4",
        "subtitle": "Local-first desktop work agent",
        "slides": slides,
        "theme": theme,
    }
    raw = json.dumps({
        "version": 1,
        "objective": "Create an editable presentation",
        "nodes": [{"id": "deck", "skill": "presentation_create", "params": params}],
    })
    plan = validate_plan_json(raw, registry)
    store = StateStore(tmp_path / "state.db")
    store.create_plan(plan, plan_id="deck-plan", registry=registry)
    policy = PolicyGate(registry, store)
    runtime = SkillRuntimeRegistry(registry)
    register_deck_skill_bindings(runtime)
    runtime.freeze()
    workspace = Workspace(tmp_path / "workspaces", "deck-plan", min_free_disk_bytes=0)
    executor = Executor(registry, store, policy, runtime)
    return plan, store, policy, runtime, workspace, executor, params


def _approve(policy):
    return lambda decision: policy.record_human_approval(
        decision, confirmation_channel="typed"
    )


def test_native_deck_contains_cover_and_supported_layouts_and_is_editable(tmp_path):
    slides = [
        {"kind": "bullets", "title": "The problem", "bullets": ["Context matters", "Work is fragmented"]},
        {
            "kind": "two_column", "title": "Plan",
            "left_heading": "Build", "left_bullets": ["Safe foundation", "Typed skills"],
            "right_heading": "Verify", "right_bullets": ["Windows CI", "Real desktop checks"],
        },
        {"kind": "quote", "quote": "The model proposes; deterministic code decides.", "attribution": "Skyfall design rule"},
        {"kind": "section", "title": "Next phase", "subtitle": "Native content creation"},
        {"kind": "closing", "title": "Questions", "bullets": ["Review the plan", "Agree on next steps"]},
    ]
    plan, store, policy, _, workspace, executor, _ = _build(tmp_path, slides, theme="ocean")
    result = executor.run(
        plan, plan_id="deck-plan", workspace=workspace,
        approval_handler=_approve(policy),
    )
    assert result.status == "completed"
    artifact = workspace.list_artifacts()[0]
    assert artifact.relative_path.startswith("presentations/deck/")
    prs = Presentation(BytesIO(workspace.read_bytes(artifact.relative_path)))
    assert len(prs.slides) == len(slides) + 1
    assert abs(prs.slide_width / prs.slide_height - 16 / 9) < 0.001
    all_text = "\n".join(
        shape.text for slide in prs.slides for shape in slide.shapes if shape.has_text_frame
    )
    assert "Skyfall V4" in all_text
    assert "The problem" in all_text
    assert "The model proposes; deterministic code decides." in all_text
    assert store.list_nodes("deck-plan")[0]["state"] == "completed"


@pytest.mark.parametrize("theme", ["midnight", "paper", "ocean"])
def test_all_themes_generate_a_valid_presentation(tmp_path, theme):
    slides = [{"kind": "bullets", "title": "Overview", "bullets": ["One point"]}]
    plan, _, policy, _, workspace, executor, _ = _build(tmp_path, slides, theme=theme)
    result = executor.run(
        plan, plan_id="deck-plan", workspace=workspace,
        approval_handler=_approve(policy),
    )
    assert result.status == "completed"
    artifact = workspace.list_artifacts()[0]
    assert len(Presentation(BytesIO(workspace.read_bytes(artifact.relative_path))).slides) == 2


@pytest.mark.parametrize("slides", [
    [],
    [{"kind": "unknown", "title": "No"}],
    [{"kind": "bullets", "title": "No bullets", "bullets": []}],
    [{"kind": "bullets", "title": "Extra", "bullets": ["One"], "script": "bad"}],
    [{"kind": "two_column", "title": "Missing right", "left_heading": "L",
      "left_bullets": ["a"], "right_heading": "R"}],
    [{"kind": "quote", "quote": "A quote", "unexpected": True}],
])
def test_deck_schema_rejects_invalid_slide_data(tmp_path, slides):
    plan, _, _, runtime, workspace, _, params = _build(tmp_path, slides)
    context = ExecutionContext(
        plan_id="deck-plan", node_id="deck", workspace=workspace,
        cancellation=CancellationToken(), policy_receipt=object(),
    )
    with pytest.raises(DeckSkillError):
        runtime.get("presentation_create").execute(context, params)


def test_deck_is_confined_to_workspace_and_declared_as_local_write_only():
    spec = deck_skill_specs()[0]
    assert spec.side_effect == SideEffect.WORKSPACE_WRITE
    assert spec.base_risk == RiskLevel.L2_CONFIRM
    assert not spec.uses_network
    assert not spec.requires_gpu
    assert spec.idempotent is False


def test_cancellation_before_render_does_not_create_a_file(tmp_path):
    slides = [{"kind": "bullets", "title": "Overview", "bullets": ["One point"]}]
    _, _, _, runtime, workspace, _, params = _build(tmp_path, slides)
    token = CancellationToken()
    token.cancel()
    context = ExecutionContext(
        plan_id="deck-plan", node_id="deck", workspace=workspace,
        cancellation=token, policy_receipt=object(),
    )
    with pytest.raises(ExecutionCancelled):
        runtime.get("presentation_create").execute(context, params)
    assert workspace.list_artifacts() == ()
