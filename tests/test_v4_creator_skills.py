"""M8a tests for safe, offline HTML creator skill bindings."""
import json

import pytest

from orchestrator.contracts import RiskLevel, SideEffect
from orchestrator.skills.creator import creator_skill_specs, register_creator_skill_bindings
from orchestrator.executor import Executor
from orchestrator.policy import PolicyGate
from orchestrator.planning import validate_plan_json
from orchestrator.registry import SkillRegistry
from orchestrator.skills.base import (
    CancellationToken, ExecutionCancelled, ExecutionContext, SkillRuntimeRegistry,
)
from orchestrator.state import StateStore
from orchestrator.workspace import Workspace


def _build(tmp_path, skill_name, params):
    registry = SkillRegistry(creator_skill_specs())
    registry.freeze()
    raw = json.dumps({
        "version": 1,
        "objective": "Create a local HTML artifact",
        "nodes": [{"id": "create", "skill": skill_name, "params": params}],
    })
    plan = validate_plan_json(raw, registry)
    store = StateStore(tmp_path / "state.db")
    store.create_plan(plan, plan_id="creator-plan", registry=registry)
    policy = PolicyGate(registry, store)
    runtime = SkillRuntimeRegistry(registry)
    register_creator_skill_bindings(runtime)
    runtime.freeze()
    workspace = Workspace(tmp_path / "workspaces", "creator-plan", min_free_disk_bytes=0)
    executor = Executor(registry, store, policy, runtime)
    return plan, store, policy, workspace, executor


def _approve(policy):
    return lambda decision: policy.record_human_approval(
        decision, confirmation_channel="typed"
    )


def test_html_page_skill_writes_confined_escaped_verified_artifact(tmp_path):
    hostile_title = "Hello <script>alert(1)</script>"
    plan, store, policy, workspace, executor = _build(
        tmp_path,
        "creator_html_page",
        {"template": "landing", "title": hostile_title, "tagline": "Private & simple"},
    )
    result = executor.run(
        plan, plan_id="creator-plan", workspace=workspace,
        approval_handler=_approve(policy),
    )
    assert result.status == "completed"
    artifacts = workspace.list_artifacts()
    assert len(artifacts) == 1
    assert artifacts[0].relative_path.startswith("creator/create/")
    html = workspace.read_bytes(artifacts[0].relative_path).decode("utf-8")
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script>" not in html
    assert "Content-Security-Policy" in html
    assert "default-src 'none'" in html
    assert store.list_nodes("creator-plan")[0]["state"] == "completed"


def test_thumbnail_html_is_static_and_declares_1280_by_720(tmp_path):
    plan, _, policy, workspace, executor = _build(
        tmp_path,
        "creator_thumbnail_html",
        {"title": "Skyfall V4", "tagline": "Desktop work agent"},
    )
    result = executor.run(
        plan, plan_id="creator-plan", workspace=workspace,
        approval_handler=_approve(policy),
    )
    assert result.status == "completed"
    artifacts = workspace.list_artifacts()
    assert len(artifacts) == 1
    html = workspace.read_bytes(artifacts[0].relative_path).decode("utf-8")
    assert "width:1280px;height:720px" in html
    assert "Content-Security-Policy" in html
    assert "<script" not in html.casefold()


def test_creator_skills_are_workspace_only_and_never_launch_processes():
    specs = creator_skill_specs()
    assert {spec.name for spec in specs} == {"creator_html_page", "creator_thumbnail_html"}
    assert all(spec.side_effect == SideEffect.WORKSPACE_WRITE for spec in specs)
    assert all(spec.base_risk == RiskLevel.L2_CONFIRM for spec in specs)
    assert all(not spec.uses_network and not spec.requires_gpu for spec in specs)


def test_creator_skill_cancellation_before_write_leaves_workspace_empty(tmp_path):
    registry = SkillRegistry(creator_skill_specs())
    registry.freeze()
    runtime = SkillRuntimeRegistry(registry)
    register_creator_skill_bindings(runtime)
    runtime.freeze()
    workspace = Workspace(tmp_path / "workspaces", "cancel-plan", min_free_disk_bytes=0)
    token = CancellationToken()
    token.cancel()
    context = ExecutionContext(
        plan_id="cancel-plan", node_id="create", workspace=workspace,
        cancellation=token, policy_receipt=object(),
    )
    with pytest.raises(ExecutionCancelled):
        runtime.get("creator_html_page").execute(
            context, {"template": "landing", "title": "Should not write"}
        )
    assert workspace.list_artifacts() == ()
