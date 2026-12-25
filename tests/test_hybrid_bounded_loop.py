import pytest

from orchestrator.action_contract import ExecutionMode
from orchestrator.contracts import RiskLevel
from orchestrator.approval_review import ApprovalReviewManager, build_evidence_proposal
from orchestrator.bounded_loop import BoundedTaskLoop
from orchestrator.runtime_control import HybridActionDispatcher, TaskController, UserInputMonitor
from safety import SafetyGate
from tests.hybrid_helpers import observation, make_policy_gate, typed_postcondition_hooks


@pytest.fixture(autouse=True)
def _stub_native_hooks_for_simulated_backend(monkeypatch):
    """These tests use Python callbacks, not the real Win32 SendInput backend.

    The interactive hook installation is tested separately and is still a hard
    LIVE prerequisite in production. Mark the synthetic monitor ready here so
    the tests exercise approval, evidence, dispatch, verification and cleanup.
    """
    monkeypatch.setattr(UserInputMonitor, "hooks_active", property(lambda self: True))


def _test_safety_gate():
    class EmptyBlocklistDB:
        def get_blocklist(self):
            return []

    return SafetyGate(EmptyBlocklistDB(), "PRIVATE")


def test_dry_run_stops_after_one_simulation_without_dispatch():
    obs=observation(); ctrl=TaskController("Click Save")
    p=build_evidence_proposal(obs,action_type="click_control",target_label="Save",
        intended_result="Click Save",postcondition="Saved",params={"control_type":"Button","automation_id":"saveButton"})
    mgr=ApprovalReviewManager()
    disp=HybridActionDispatcher(mode=ExecutionMode.DRY_RUN,controller=ctrl)
    loop=BoundedTaskLoop(controller=ctrl,dispatcher=disp,approvals=mgr,
        observer=lambda:obs,proposer=lambda objective,current,prior:p)
    out=loop.run()
    assert out.status == "dry_run" and out.metrics.dispatched == 0
    assert out.results[0].executed is False


def test_live_loop_requires_typed_approval_and_verifies_each_step():
    ctrl=TaskController("Click Save"); gate=_test_safety_gate(); policy=make_policy_gate(gate); mgr=ApprovalReviewManager(safety_gate=gate, policy_gate=policy)
    calls={"obs":0,"backend":0}
    def observe():
        calls["obs"]+=1; return observation(f"obs-{calls['obs']}")
    def propose(objective,obs,prior):
        if prior: return None
        return build_evidence_proposal(obs,action_type="click_control",target_label="Save",
            intended_result="Click Save",postcondition="Saved",params={"control_type":"Button","automation_id":"saveButton"})
    def approve(p,obs):
        return mgr.record_decision(p.proposal_id,approved=True,channel="typed",current_observation=obs)
    def backend(p,tracker,stop_check): calls["backend"]+=1; return {"ok":True}
    disp=HybridActionDispatcher(mode=ExecutionMode.LIVE,controller=ctrl,backend=backend,
        approval_manager=mgr, input_monitor=UserInputMonitor(ctrl), safety_gate=mgr.safety_gate, policy_gate=policy,
        release_key=lambda key: None, release_mouse=lambda button, point: None,
        **typed_postcondition_hooks())
    loop=BoundedTaskLoop(controller=ctrl,dispatcher=disp,approvals=mgr,
        observer=observe,proposer=propose,approval_prompter=approve,
        completion_verifier=lambda objective, current, prior: True)
    out=loop.run()
    assert out.status == "completed"
    assert calls["backend"] == 1 and out.metrics.dispatched == 1


def test_live_loop_pauses_when_no_human_approval_handler():
    obs=observation(); ctrl=TaskController("Click Save"); gate=_test_safety_gate(); policy=make_policy_gate(gate); mgr=ApprovalReviewManager(safety_gate=gate, policy_gate=policy)
    p=build_evidence_proposal(obs,action_type="click_control",target_label="Save",
        intended_result="Click Save",postcondition="Saved",params={"control_type":"Button","automation_id":"saveButton"})
    disp=HybridActionDispatcher(mode=ExecutionMode.LIVE,controller=ctrl,
        backend=lambda p,t,s:{"ok":True},approval_manager=mgr, input_monitor=UserInputMonitor(ctrl), safety_gate=mgr.safety_gate, policy_gate=policy,
        release_key=lambda key: None, release_mouse=lambda button, point: None,
        **typed_postcondition_hooks())
    out=BoundedTaskLoop(controller=ctrl,dispatcher=disp,approvals=mgr,
        observer=lambda:obs,proposer=lambda *args:p,approval_prompter=None).run()
    assert out.status == "awaiting_approval" and out.pending_proposal_id == p.proposal_id
    assert ctrl.state.value == "awaiting_approval"


def test_uncertain_backend_outcome_is_never_retried():
    obs=observation(); ctrl=TaskController("Click Save"); gate=_test_safety_gate(); policy=make_policy_gate(gate); mgr=ApprovalReviewManager(safety_gate=gate, policy_gate=policy)
    p=build_evidence_proposal(obs,action_type="click_control",target_label="Save",
        intended_result="Click Save",postcondition="Saved",params={"control_type":"Button","automation_id":"saveButton"})
    calls=[]
    def backend(p,t,s): calls.append(1); return {"ok":False}
    def approve(prop,current):
        return mgr.record_decision(prop.proposal_id,approved=True,channel="typed",current_observation=current)
    disp=HybridActionDispatcher(mode=ExecutionMode.LIVE,controller=ctrl,backend=backend,
        approval_manager=mgr, input_monitor=UserInputMonitor(ctrl), safety_gate=mgr.safety_gate, policy_gate=policy,
        release_key=lambda key: None, release_mouse=lambda button, point: None,
        **typed_postcondition_hooks(matched=False))
    out=BoundedTaskLoop(controller=ctrl,dispatcher=disp,approvals=mgr,
        observer=lambda:obs,proposer=lambda *args:p,approval_prompter=approve).run()
    assert out.status == "outcome_unknown" and len(calls) == 1


def test_verifier_output_does_not_echo_untrusted_text():
    ctrl=TaskController("Click Save"); gate=_test_safety_gate(); policy=make_policy_gate(gate); mgr=ApprovalReviewManager(safety_gate=gate, policy_gate=policy)
    disp=HybridActionDispatcher(
        mode=ExecutionMode.LIVE, controller=ctrl,
        backend=lambda p,t,s: {"diagnostic": "password=DoNotLeak123"},
        approval_manager=mgr, input_monitor=UserInputMonitor(ctrl), safety_gate=gate, policy_gate=policy,
        release_key=lambda key: None, release_mouse=lambda button, point: None,
        **typed_postcondition_hooks(matched=False),
    )
    obs=observation()
    p=build_evidence_proposal(obs,action_type="click_control",target_label="Save",
        intended_result="Click Save",postcondition="Saved",params={"control_type":"Button","automation_id":"saveButton"})
    mgr=disp.approval_manager; mgr.register_proposal(p); mgr.request_review(p.proposal_id)
    decision=mgr.record_decision(p.proposal_id,approved=True,channel="typed",current_observation=obs)
    result=disp.dispatch(p,approval=decision,current_observation=obs)
    assert result.status == "outcome_unknown"
    assert "DoNotLeak" not in repr(result)
    assert result.verification_reason == "failed_readback_match"


def test_dispatcher_recomputes_risk_and_rejects_underclassified_proposal():
    obs = observation()
    proposal = build_evidence_proposal(
        obs, action_type="click_control", target_label="Save",
        intended_result="Click Save", postcondition="Saved",
        params={"control_type":"Button","automation_id":"saveButton"},
        risk_level=RiskLevel.L1_AUTO,
    )
    ctrl = TaskController("Click Save")
    calls = []
    disp = HybridActionDispatcher(
        mode=ExecutionMode.DRY_RUN, controller=ctrl,
        backend=lambda *args: calls.append("backend"),
    )
    result = disp.dispatch(proposal, current_observation=obs)
    assert result.status == "rejected"
    assert result.error_code == "E_RISK_UNDERCLASSIFIED"
    assert calls == []


def test_dispatcher_requires_fresh_observation_even_in_dry_run():
    obs = observation()
    proposal = build_evidence_proposal(
        obs, action_type="click_control", target_label="Save",
        intended_result="Click Save", postcondition="Saved",
    )
    result = HybridActionDispatcher(
        mode=ExecutionMode.DRY_RUN, controller=TaskController("Click Save")
    ).dispatch(proposal)
    assert result.error_code == "E_OBSERVATION_MISSING"


def test_input_release_failure_overrides_success_with_uncertain_outcome():
    obs=observation(); ctrl=TaskController("Click Save"); gate=_test_safety_gate(); policy=make_policy_gate(gate); mgr=ApprovalReviewManager(safety_gate=gate, policy_gate=policy)
    p=build_evidence_proposal(obs,action_type="click_control",target_label="Save",
        intended_result="Click Save",postcondition="Saved",params={"control_type":"Button","automation_id":"saveButton"})
    disp=HybridActionDispatcher(
        mode=ExecutionMode.LIVE, controller=ctrl, backend=lambda p,t,s: {"ok": True},
        approval_manager=mgr,
        input_monitor=UserInputMonitor(ctrl), safety_gate=gate, policy_gate=policy,
        **typed_postcondition_hooks(),
        release_key=lambda key: (_ for _ in ()).throw(OSError("release failed")),
        release_mouse=lambda button, point: None,
    )
    mgr.register_proposal(p); mgr.request_review(p.proposal_id)
    decision=mgr.record_decision(p.proposal_id,approved=True,channel="typed",current_observation=obs)
    # Simulate a pressed key still tracked when the backend returns.
    disp.tracker.key_down("CTRL")
    result=disp.dispatch(p,approval=decision,current_observation=obs)
    assert result.status == "outcome_unknown"
    assert result.error_code == "E_INPUT_RELEASE_FAILED"



def test_model_silence_does_not_mark_task_completed_without_host_verification():
    obs = observation()
    ctrl = TaskController("Save the current document")
    mgr = ApprovalReviewManager()
    disp = HybridActionDispatcher(mode=ExecutionMode.DRY_RUN, controller=ctrl)
    out = BoundedTaskLoop(
        controller=ctrl, dispatcher=disp, approvals=mgr,
        observer=lambda: obs, proposer=lambda *args: None,
    ).run()
    assert out.status == "awaiting_completion_check"
    assert out.error_code == "E_COMPLETION_UNVERIFIED"
    assert ctrl.state.value != "completed"


def test_host_completion_verifier_must_return_true():
    obs = observation()
    ctrl = TaskController("Save the current document")
    mgr = ApprovalReviewManager()
    disp = HybridActionDispatcher(mode=ExecutionMode.DRY_RUN, controller=ctrl)
    out = BoundedTaskLoop(
        controller=ctrl, dispatcher=disp, approvals=mgr,
        observer=lambda: obs, proposer=lambda *args: None,
        completion_verifier=lambda *args: False,
    ).run()
    assert out.status == "awaiting_completion_check"
    assert ctrl.state.value != "completed"
