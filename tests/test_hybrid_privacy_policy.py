import pytest

from orchestrator.action_contract import ExecutionMode
from orchestrator.approval_review import ApprovalReviewManager, build_evidence_proposal
from orchestrator.runtime_control import HybridActionDispatcher, TaskController, UserInputMonitor
from safety import SafetyGate
from tests.hybrid_helpers import observation, make_policy_gate


def test_live_dispatch_enforces_v4_block_all_process_privacy_rule(monkeypatch):
    # The physical hook requirement is covered separately. This test isolates
    # the V4 policy authorization path on every CI operating system.
    import orchestrator.runtime_control as runtime_control
    monkeypatch.setattr(runtime_control.sys, "platform", "linux")

    class BlockedDB:
        def get_blocklist(self):
            return [{"action": "BLOCK_ALL", "match_type": "process_name", "pattern": "private.exe"}]

    gate = SafetyGate(BlockedDB(), "PRIVATE")
    obs = observation()
    proposal = build_evidence_proposal(
        obs, action_type="click_control", target_label="Save",
        intended_result="Click Save", postcondition="Saved",
        params={"control_type":"Button","automation_id":"saveButton"},
        safety_gate=gate,
    )
    policy = make_policy_gate(gate)
    approvals = ApprovalReviewManager(safety_gate=gate, policy_gate=policy)
    approvals.register_proposal(proposal)
    approvals.request_review(proposal.proposal_id)
    decision = approvals.record_decision(
        proposal.proposal_id, approved=True, channel="typed", current_observation=obs,
    )
    backend_calls = []
    controller = TaskController("Click Save in private.exe")
    dispatcher = HybridActionDispatcher(
        mode=ExecutionMode.LIVE, controller=controller,
        backend=lambda *args: backend_calls.append(True),
        verifier=lambda _proposal, _output: (True, "postcondition_ok"),
        approval_manager=approvals, input_monitor=UserInputMonitor(controller),
        safety_gate=gate, policy_gate=policy, release_key=lambda _key: None,
        release_mouse=lambda _button, _point: None,
    )
    result = dispatcher.dispatch(proposal, approval=decision, current_observation=obs)
    assert result.status == "rejected"
    assert result.error_code == "E_POLICY_HARD_BLOCK"
    assert backend_calls == []
