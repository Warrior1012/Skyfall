import pytest
from orchestrator.action_contract import TaskState
from orchestrator.runtime_control import *
from tests.hybrid_helpers import observation, make_policy_gate, typed_postcondition_hooks


def test_takeover_and_double_escape_cancels():
    ctrl=TaskController("Edit a document")
    mon=UserInputMonitor(ctrl)
    mon.arm()
    assert mon.handle_event("key_down", 0x41, tagged=True) is False
    assert mon.handle_event("mouse_down", tagged=False, now_monotonic=1.0) is True
    assert ctrl.state == TaskState.TAKEN_OVER
    mon.disarm()  # dispatcher may have stopped polling after takeover
    assert mon.handle_event("key_down", 0x1B, now_monotonic=2.0) is False
    # Hooks remain installed; double Escape still cancels after takeover disarms.
    assert mon.handle_event("key_down", 0x1B, now_monotonic=2.2) is True
    assert ctrl.state == TaskState.CANCELLED


def test_resume_requires_explicit_consent_and_fresh_observation():
    first=observation("one"); second=observation("two")
    ctrl=TaskController("Open Notepad"); ctrl.observed(first); ctrl.user_takeover()
    with pytest.raises(RuntimeControlError): ctrl.resume(fresh_observation=second, explicit_continuation=False)
    with pytest.raises(RuntimeControlError): ctrl.resume(fresh_observation=first, explicit_continuation=True)
    ctrl.resume(fresh_observation=second, explicit_continuation=True)
    assert ctrl.state == TaskState.PENDING and ctrl.can_dispatch()


def test_uncertain_action_blocks_revise_until_reconciliation():
    ctrl=TaskController("Click save")
    ctrl.mark_outcome_unknown("p1")
    with pytest.raises(RuntimeControlError): ctrl.revise("another task")
    ctrl.reconcile_uncertain("p1", resolution="safe_to_replan")
    ctrl.revise("another task")
    assert ctrl.objective == "another task"


def test_held_inputs_release_in_reverse_order():
    calls=[]; tracker=HeldInputTracker()
    tracker.key_down("CTRL"); tracker.key_down("SHIFT"); tracker.mouse_down("left", (5,5))
    released=tracker.release_all(release_key=lambda k:calls.append("key:"+k),
        release_mouse=lambda b,p:calls.append(f"mouse:{b}@{p}"))
    assert released == ("mouse:left", "key:SHIFT", "key:CTRL")
    assert calls == ["mouse:left@(5, 5)","key:SHIFT","key:CTRL"]


def test_live_dispatch_refuses_to_run_without_ready_windows_hooks(monkeypatch):
    import orchestrator.runtime_control as runtime_control
    from orchestrator.action_contract import ExecutionMode
    from orchestrator.approval_review import build_evidence_proposal, ApprovalReviewManager
    from safety import SafetyGate
    obs = observation()
    proposal = build_evidence_proposal(
        obs, action_type="click_control", target_label="Save",
        intended_result="Click Save", postcondition="Saved",
    )
    ctrl = TaskController("Click Save")
    monitor = UserInputMonitor(ctrl)
    monkeypatch.setattr(runtime_control.sys, "platform", "win32")
    gate = SafetyGate(None, "PRIVATE")
    policy = make_policy_gate(gate)
    dispatcher = HybridActionDispatcher(
        mode=ExecutionMode.LIVE, controller=ctrl, backend=lambda *args: {"ok": True},
        approval_manager=ApprovalReviewManager(safety_gate=gate, policy_gate=policy), input_monitor=monitor, safety_gate=gate, policy_gate=policy,
        release_key=lambda key: None, release_mouse=lambda button, point: None,
        **typed_postcondition_hooks(),
    )
    result = dispatcher.dispatch(proposal, current_observation=obs)
    assert result.error_code == "E_INPUT_MONITOR_NOT_READY"


def test_held_input_release_failure_is_retained_for_cleanup_retry():
    tracker = HeldInputTracker()
    tracker.key_down("CTRL")
    released = tracker.release_all(
        release_key=lambda key: (_ for _ in ()).throw(OSError("release failed")),
        release_mouse=lambda button, point: None,
    )
    assert released == ()
    assert tracker.last_release_errors == ("key:OSError",)
    retried = tracker.release_all(
        release_key=lambda key: None, release_mouse=lambda button, point: None,
    )
    assert retried == ("key:CTRL",)
    assert tracker.last_release_errors == ()



def test_ctrl_alt_escape_cancels_even_when_monitor_is_not_armed():
    ctrl = TaskController("Edit a document")
    cancelled = []
    mon = UserInputMonitor(ctrl, on_cancel=lambda: cancelled.append(True))
    assert mon.handle_event("key_down", 0x11, now_monotonic=1.0) is False
    assert mon.handle_event("key_down", 0x12, now_monotonic=1.1) is False
    assert mon.handle_event("key_down", 0x1B, now_monotonic=1.2) is True
    assert ctrl.state == TaskState.CANCELLED
    assert cancelled == [True]


def test_agent_tagged_ctrl_alt_escape_does_not_cancel():
    ctrl = TaskController("Edit a document")
    mon = UserInputMonitor(ctrl)
    assert mon.handle_event("key_down", 0x11, tagged=True) is False
    assert mon.handle_event("key_down", 0x12, tagged=True) is False
    assert mon.handle_event("key_down", 0x1B, tagged=True) is False
    assert ctrl.state == TaskState.PENDING
    assert mon.handle_event("key_down", 0x1B, now_monotonic=2.0) is False
    assert ctrl.state == TaskState.PENDING



def test_live_dispatch_consumes_l1_auto_decision_once(monkeypatch):
    import orchestrator.runtime_control as runtime_control
    monkeypatch.setattr(runtime_control.sys, "platform", "linux")
    from orchestrator.action_contract import ExecutionMode
    from orchestrator.approval_review import ApprovalReviewManager, build_evidence_proposal, ApprovalReviewError
    from safety import SafetyGate

    class EmptyDB:
        def get_blocklist(self):
            return []

    gate = SafetyGate(EmptyDB(), "PRIVATE")
    obs = observation()
    proposal = build_evidence_proposal(
        obs, action_type="inspect_window", target_label="Current window",
        intended_result="Inspect current window",
        postcondition="Current window metadata was inspected",
        safety_gate=gate,
    )
    ctrl = TaskController("Inspect current window")
    policy = make_policy_gate(gate)
    approvals = ApprovalReviewManager(safety_gate=gate, policy_gate=policy)
    approvals.register_proposal(proposal)
    approvals.request_review(proposal.proposal_id)
    decision = approvals.auto_decision_if_allowed(proposal.proposal_id)
    dispatcher = HybridActionDispatcher(
        mode=ExecutionMode.LIVE,
        controller=ctrl,
        backend=lambda *args: {"ok": True},
        approval_manager=approvals,
        input_monitor=UserInputMonitor(ctrl),
        safety_gate=gate,
        policy_gate=policy,
        release_key=lambda _key: None,
        release_mouse=lambda _button, _point: None,
        **typed_postcondition_hooks(),
    )
    result = dispatcher.dispatch(
        proposal, approval=decision, current_observation=obs,
    )
    # This test is about single-use approval consumption. The action may be
    # verified or conservatively left uncertain by the typed postcondition path.
    assert result.status in {"executed", "outcome_unknown"}
    assert result.executed is True
    with pytest.raises(ApprovalReviewError, match="already been consumed"):
        approvals.consume_decision(proposal.proposal_id)


def test_live_dispatch_requires_typed_postcondition_contract():
    from orchestrator.action_contract import ExecutionMode

    with pytest.raises(RuntimeControlError, match="typed postcondition"):
        HybridActionDispatcher(
            mode=ExecutionMode.LIVE,
            controller=TaskController("Test typed verification"),
            backend=lambda *args: None,
        )
