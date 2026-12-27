"""M6 tests for startup recovery, safe requeue and no automatic execution."""
import pytest

from orchestrator.contracts import (
    ParamSpec, RiskLevel, SideEffect, SkillSpec, ValueType,
)
from orchestrator.planning import validate_plan_json
from orchestrator.recovery import RecoveryError, RecoveryManager
from orchestrator.registry import SkillRegistry
from orchestrator.state import StateError, StateStore


def fixture(tmp_path):
    registry=SkillRegistry([
        SkillSpec(
            "safe_read",1,"Read local data.",
            params=(ParamSpec("path",ValueType.PATH),),
            outputs=(),base_risk=RiskLevel.L1_AUTO,
            side_effect=SideEffect.NONE,idempotent=True,
        ),
        SkillSpec(
            "remote_send",1,"Send a remote message.",
            params=(ParamSpec("message",ValueType.STRING),),
            outputs=(),base_risk=RiskLevel.L3_EXPLICIT,
            side_effect=SideEffect.NETWORK,idempotent=False,uses_network=True,
        ),
    ])
    registry.freeze()
    raw='{"version":1,"nodes":[{"id":"read","skill":"safe_read","params":{"path":"input.txt"}},{"id":"send","skill":"remote_send","params":{"message":"hello"},"depends_on":["read"]}]}'
    validated=validate_plan_json(raw,registry)
    store=StateStore(tmp_path/"state.db")
    store.create_plan(validated,plan_id="plan-1",registry=registry)
    return registry,validated,store,RecoveryManager(store,registry)


def test_startup_scan_classifies_running_nodes_without_executing_anything(tmp_path):
    registry,validated,store,recovery=fixture(tmp_path)
    store.transition_node("plan-1","read","running")
    store.transition_node("plan-1","send","running")
    store.set_plan_status("plan-1","running")
    result=recovery.scan_startup()
    assert result.reclassified_interrupted==1
    assert result.reclassified_outcome_unknown==1
    summary=result.plans[0]
    assert summary.plan_id=="plan-1"
    assert summary.status=="interrupted"
    assert summary.interrupted_nodes==("read",)
    assert summary.outcome_unknown_nodes==("send",)
    assert not summary.can_prepare_resume
    assert store.list_nodes("plan-1")[0]["state"]=="interrupted"
    assert store.list_nodes("plan-1")[1]["state"]=="outcome_unknown"


def test_safe_interrupted_plan_requires_explicit_prepare_then_separate_execute(tmp_path):
    registry,validated,store,recovery=fixture(tmp_path)
    store.transition_node("plan-1","read","running")
    store.set_plan_status("plan-1","running")
    recovery.scan_startup()
    summary=recovery.scan_startup().plans[0]
    assert summary.can_prepare_resume
    prepared=recovery.prepare_resume("plan-1",validated)
    assert prepared.status=="validated"
    assert prepared.requeued_nodes==("read",)
    assert prepared.execution_started is False
    assert store.get_plan("plan-1")["status"]=="validated"
    assert store.list_nodes("plan-1")[0]["state"]=="pending"


def test_plan_finalization_crash_window_is_detected_even_when_no_node_is_running(tmp_path):
    registry,validated,store,recovery=fixture(tmp_path)
    store.transition_node("plan-1","read","running")
    store.transition_node("plan-1","read","completed")
    store.transition_node("plan-1","send","skipped")
    store.set_plan_status("plan-1","running")
    scan=recovery.scan_startup()
    assert scan.reclassified_interrupted==0
    assert scan.reclassified_outcome_unknown==0
    assert store.get_plan("plan-1")["status"]=="interrupted"
    assert scan.plans[0].blocked_nodes==("send",)


def test_recovery_rejects_registry_drift_and_unknown_outcome(tmp_path):
    registry,validated,store,recovery=fixture(tmp_path)
    store.transition_node("plan-1","read","running")
    store.transition_node("plan-1","send","running")
    store.set_plan_status("plan-1","running")
    recovery.scan_startup()
    changed=SkillRegistry([
        SkillSpec("safe_read",2,"Changed",params=(ParamSpec("path",ValueType.PATH),),outputs=(),base_risk=RiskLevel.L1_AUTO,side_effect=SideEffect.NONE),
        SkillSpec("remote_send",1,"Send",params=(ParamSpec("message",ValueType.STRING),),outputs=(),base_risk=RiskLevel.L3_EXPLICIT,side_effect=SideEffect.NETWORK,idempotent=False,uses_network=True),
    ])
    changed.freeze()
    with pytest.raises(RecoveryError,match="registry changed"):
        RecoveryManager(store,changed).prepare_resume("plan-1",validated)
    with pytest.raises(RecoveryError,match="outcome_unknown"):
        recovery.prepare_resume("plan-1",validated)


def test_recovery_abandon_is_explicit_and_terminal(tmp_path):
    registry,validated,store,recovery=fixture(tmp_path)
    store.transition_node("plan-1","read","running")
    store.set_plan_status("plan-1","running")
    recovery.scan_startup()
    recovery.abandon("plan-1")
    assert store.get_plan("plan-1")["status"]=="abandoned"
    with pytest.raises(RecoveryError,match="Only an interrupted"):
        recovery.prepare_resume("plan-1",validated)


def test_prepare_resume_is_transactional_when_one_node_is_unsafe(tmp_path):
    registry,validated,store,recovery=fixture(tmp_path)
    store.transition_node("plan-1","read","running")
    store.transition_node("plan-1","send","running")
    store.set_plan_status("plan-1","running")
    recovery.scan_startup()
    before=[row["state"] for row in store.list_nodes("plan-1")]
    with pytest.raises(RecoveryError,match="outcome_unknown"):
        recovery.prepare_resume("plan-1",validated)
    assert [row["state"] for row in store.list_nodes("plan-1")]==before
