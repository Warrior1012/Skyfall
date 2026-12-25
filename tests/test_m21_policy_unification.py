from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest

from orchestrator.action_contract import RiskLevel as ActionRiskLevel
from orchestrator.approval_review import (
    ApprovalReviewError,
    ApprovalReviewManager,
    build_evidence_proposal,
)
from orchestrator.contracts import (
    RiskLevel, SideEffect, SkillSpec,
)
from orchestrator.planning import validate_plan_json
from orchestrator.policy import PolicyGate, PolicyError
from orchestrator.registry import SkillRegistry
from orchestrator.state import StateStore
from tests.hybrid_helpers import observation


def _policy_gate(*, store=None, blocklist=None):
    registry = SkillRegistry([
        SkillSpec(
            "safe_read", 1, "A harmless test skill.",
            base_risk=RiskLevel.L1_AUTO,
            side_effect=SideEffect.NONE,
        )
    ])
    registry.freeze()
    return PolicyGate(registry, store, blocklist_provider=blocklist)


def test_policygate_owns_the_hybrid_desktop_risk_floor():
    assert PolicyGate.classify_hybrid_action("inspect_window") == RiskLevel.L1_AUTO
    assert PolicyGate.classify_hybrid_action("click_control") == RiskLevel.L2_CONFIRM
    assert PolicyGate.classify_hybrid_action("type_text") == RiskLevel.L3_EXPLICIT
    assert PolicyGate.classify_hybrid_action("press_key", {"key": "TAB"}) == RiskLevel.L2_CONFIRM
    assert PolicyGate.classify_hybrid_action("press_key", {"key": "ENTER"}) == RiskLevel.L3_EXPLICIT
    assert PolicyGate.classify_hybrid_action("press_key", {"key": "WIN"}) == RiskLevel.L4_NEVER
    assert PolicyGate.classify_hybrid_action("run_shell") == RiskLevel.L4_NEVER


def test_policygate_blocks_unlisted_click_roles_and_plaintext_edit_values():
    gate = _policy_gate()
    obs = observation()

    bad_click = build_evidence_proposal(
        obs, action_type="click_control", target_label="Save",
        intended_result="Click Save", postcondition="Save state changes",
        params={"control_type": "Text"},
    )
    click_decision = gate.assess_hybrid_action(bad_click)
    assert click_decision.blocked
    assert click_decision.risk_level == RiskLevel.L4_NEVER

    edit_obs = observation(label="Search", control_type="Edit")
    plaintext = build_evidence_proposal(
        edit_obs, action_type="type_text", target_label="Search",
        intended_result="Enter text", postcondition="Edit value matches",
        params={"text": "sensitive-example"},
    )
    text_decision = gate.assess_hybrid_action(plaintext)
    assert text_decision.blocked
    assert text_decision.risk_level == RiskLevel.L4_NEVER


def test_policygate_requires_secret_reference_for_text_entry():
    gate = _policy_gate()
    obs = observation(label="Search", control_type="Edit")
    proposal = build_evidence_proposal(
        obs, action_type="type_text", target_label="Search",
        intended_result="Enter approved text", postcondition="Edit value matches",
        params={"secret_ref": "sv1:0123456789abcdef0123456789abcdef"},
    )
    decision = gate.assess_hybrid_action(proposal)
    assert not decision.blocked
    assert decision.risk_level == RiskLevel.L3_EXPLICIT
    assert decision.requires_approval


def test_policygate_applies_process_blocklist_to_hybrid_action():
    gate = _policy_gate(blocklist=lambda: [{
        "action": "BLOCK_ALL",
        "match_type": "process_name",
        "pattern": "notepad.exe",
        "enabled": True,
    }])
    proposal = build_evidence_proposal(
        observation(), action_type="click_control", target_label="Save",
        intended_result="Click Save", postcondition="Save state changes",
        params={"control_type": "Button"},
    )
    decision = gate.assess_hybrid_action(proposal)
    assert decision.blocked
    assert decision.risk_level == RiskLevel.L4_NEVER
    assert decision.target_pid == proposal.window.pid
    assert decision.target_hwnd == proposal.window.handle


def test_policygate_fails_closed_when_privacy_blocklist_is_unavailable():
    def broken_blocklist():
        raise OSError("database unavailable")

    gate = _policy_gate(blocklist=broken_blocklist)
    proposal = build_evidence_proposal(
        observation(), action_type="click_control", target_label="Save",
        intended_result="Click Save", postcondition="Save state changes",
        params={"control_type": "Button"},
    )
    with pytest.raises(PolicyError, match="blocklist could not be read"):
        gate.assess_hybrid_action(proposal)


def test_hybrid_manager_uses_v4_policygate_and_persists_target_bound_receipt(tmp_path):
    store = StateStore(tmp_path / "m21.db")
    gate = _policy_gate(store=store)
    obs = observation()
    proposal = build_evidence_proposal(
        obs, action_type="click_control", target_label="Save",
        intended_result="Click Save", postcondition="Save state changes",
        params={"control_type": "Button", "automation_id": "saveButton"},
    )
    manager = ApprovalReviewManager(
        policy_gate=gate, state_store=store, session_id="m21-session",
    )
    manager.register_proposal(proposal)
    review = manager.request_review(proposal.proposal_id)
    assert review["requires_human"] is True
    assert review["risk_level"] == "L2_CONFIRM"

    decision = manager.record_decision(
        proposal.proposal_id, approved=True, channel="typed",
        current_observation=obs,
    )
    receipt = store.list_hybrid_approval_receipts("m21-session")[0]
    assert receipt["task_id"] == "m21-session"
    assert receipt["step_id"] == proposal.proposal_id
    assert receipt["plan_version"] == 1
    assert receipt["action_type"] == "click_control"
    assert receipt["target_pid"] == proposal.window.pid
    assert receipt["target_hwnd"] == proposal.window.handle
    assert receipt["proposal_digest"] == proposal.digest()
    assert manager.consume_decision(proposal.proposal_id).decision_id == decision.decision_id

    with sqlite3.connect(store.path) as con:
        row = con.execute(
            "SELECT scope,owner_id,step_id,action_type,target_pid,target_hwnd,approval_hash "
            "FROM v4_approval_receipts WHERE scope='hybrid'"
        ).fetchone()
    assert row == (
        "hybrid", "m21-session", proposal.proposal_id, "click_control",
        proposal.window.pid, proposal.window.handle, proposal.digest(),
    )


def test_dag_and_hybrid_approvals_share_one_live_receipt_table(tmp_path):
    store = StateStore(tmp_path / "shared-ledger.db")
    registry = SkillRegistry([
        SkillSpec("safe_read", 1, "Read local data.", base_risk=RiskLevel.L1_AUTO,
                  side_effect=SideEffect.NONE)
    ])
    registry.freeze()
    validated = validate_plan_json(
        '{"version":1,"nodes":[{"id":"read","skill":"safe_read","params":{}}]}',
        registry,
    )
    store.create_plan(validated, plan_id="dag-plan", registry=registry)
    from orchestrator.state import approval_digest
    dag_hash = approval_digest(validated.digest, "read", {}, RiskLevel.L2_CONFIRM)
    dag_id = store.record_approval(
        "dag-plan", "read", approval_hash=dag_hash,
        risk_level=RiskLevel.L2_CONFIRM,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=2),
        approved_by="typed:test",
    )

    hybrid_id = store.record_hybrid_approval(
        session_id="hybrid-session",
        proposal_id="proposal-1",
        proposal_digest="a" * 64,
        evidence_sha256="b" * 64,
        risk_level=RiskLevel.L2_CONFIRM,
        channel="typed",
        approved=True,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=2),
        task_id="hybrid-task",
        step_id="step-1",
        plan_version=2,
        action_type="click_control",
        target_pid=123,
        target_hwnd=456,
    )
    with sqlite3.connect(store.path) as con:
        rows = con.execute(
            "SELECT scope,COUNT(*) FROM v4_approval_receipts GROUP BY scope ORDER BY scope"
        ).fetchall()
        old_dag = con.execute("SELECT COUNT(*) FROM v4_approvals").fetchone()[0]
        old_hybrid = con.execute("SELECT COUNT(*) FROM v4_hybrid_approval_receipts").fetchone()[0]
    assert rows == [("dag", 1), ("hybrid", 1)]
    assert old_dag == 0
    assert old_hybrid == 0

    store.consume_approval(dag_id, expected_hash=dag_hash)
    consumed = store.consume_hybrid_approval(
        hybrid_id,
        session_id="hybrid-session",
        proposal_id="proposal-1",
        proposal_digest="a" * 64,
        evidence_sha256="b" * 64,
        risk_level=RiskLevel.L2_CONFIRM,
        task_id="hybrid-task",
        step_id="step-1",
        plan_version=2,
        action_type="click_control",
        target_pid=123,
        target_hwnd=456,
    )
    assert consumed["approval_id"] == hybrid_id


def test_hybrid_receipt_cannot_be_consumed_for_another_target_or_action(tmp_path):
    store = StateStore(tmp_path / "target-binding.db")
    approval_id = store.record_hybrid_approval(
        session_id="session",
        proposal_id="proposal",
        proposal_digest="a" * 64,
        evidence_sha256="b" * 64,
        risk_level=RiskLevel.L2_CONFIRM,
        channel="typed",
        approved=True,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
        task_id="task",
        step_id="step",
        action_type="click_control",
        target_pid=123,
        target_hwnd=456,
    )
    with pytest.raises(Exception, match="target HWND mismatch"):
        store.consume_hybrid_approval(
            approval_id,
            session_id="session",
            proposal_id="proposal",
            proposal_digest="a" * 64,
            evidence_sha256="b" * 64,
            risk_level=RiskLevel.L2_CONFIRM,
            task_id="task",
            step_id="step",
            action_type="click_control",
            target_pid=123,
            target_hwnd=999,
        )
