import json
from types import SimpleNamespace

import pytest

from orchestrator.action_contract import ExecutionMode
from orchestrator.approval_review import ApprovalReviewManager, build_evidence_proposal
from orchestrator.mcp_host import MCPDesktopHost, MCPDesktopHostError
from orchestrator.runtime_control import TaskController
from orchestrator.secret_vault import SessionVault
from safety import SafetyGate
from tests.hybrid_helpers import observation


class _EmptyDB:
    def get_blocklist(self):
        return []


class _FakeStop:
    def __init__(self, controller, answer="YES"):
        self.controller = controller
        self.answer = answer
        self.started = False
        self.stopped = False
        self.approval_calls = []

    def start(self):
        self.started = True
        return True

    def request_approval(self, proposal, *, confirmation_word, preview_text=None, timeout=120):
        self.approval_calls.append((proposal.proposal_id, confirmation_word, preview_text, timeout))
        return self.answer

    def stop(self):
        self.stopped = True


class _FakeDispatcher:
    def __init__(self):
        self.calls = []

    def dispatch(self, proposal, *, approval, current_observation):
        self.calls.append((proposal, approval, current_observation))
        return SimpleNamespace(
            status="executed", executed=True, verified=True, error_code=None,
        )


def _build_fake_host(*, answer="YES", proposal=None, objective="Click Save", initial_observation=None, target_observation=None, vault=None):
    gate = SafetyGate(_EmptyDB(), "PRIVATE")
    initial = initial_observation or observation("mcp-initial")
    proposal = proposal or build_evidence_proposal(
        initial,
        action_type="click_control",
        target_label="Save",
        intended_result="Click Save",
        postcondition="The target UI changes",
        safety_gate=gate,
    )
    controller = TaskController(objective)
    approvals = ApprovalReviewManager(safety_gate=gate)
    dispatcher = _FakeDispatcher()
    vault = vault if vault is not None else SessionVault()
    runtime = SimpleNamespace(
        controller=controller,
        safety_gate=gate,
        secret_vault=vault,
        approvals=approvals,
        loop=SimpleNamespace(
            observer=lambda: initial,
            proposer=lambda task, obs, results: proposal,
        ),
        dispatcher=dispatcher,
        start_windows_controls=lambda: True,
        stop_windows_controls=lambda: vault.clear(),
        clear_secrets=vault.clear,
    )
    stop_instances = []

    def runtime_builder(session, *, objective, mode, max_steps):
        assert mode == ExecutionMode.LIVE
        assert max_steps == 1
        return runtime

    def stop_factory(ctrl):
        instance = _FakeStop(ctrl, answer=answer)
        stop_instances.append(instance)
        return instance

    fresh = target_observation or observation("mcp-fresh")
    host = MCPDesktopHost(
        SimpleNamespace(database=_EmptyDB(), config=SimpleNamespace(privacy_mode="PRIVATE")),
        runtime_builder=runtime_builder,
        stop_control_factory=stop_factory,
        target_observer=lambda _runtime, _proposal: fresh,
    )
    return host, runtime, stop_instances, proposal


def test_mcp_service_propose_only_stages_one_action_and_status_is_redacted():
    host, runtime, stops, proposal = _build_fake_host()
    response = host.service.handle_jsonrpc(json.dumps({
        "jsonrpc":"2.0", "id":1, "method":"tools/call",
        "params":{"name":"skyfall_propose","arguments":{"objective":"Click Save"}},
    }))
    assert response["result"]["content"]
    body = json.loads(response["result"]["content"][0]["text"])
    assert body["proposal_id"] == proposal.proposal_id
    assert body["status"] == "awaiting_host_review"
    assert len(runtime.dispatcher.calls) == 0
    status = host.status()
    assert status["pending_action"] is True
    assert status["pending_risk"] == proposal.risk_level.name
    assert "target_label" not in status
    assert "screenshot" not in status
    assert stops[0].started


def test_mcp_execute_authorized_requires_visible_typed_approval_and_dispatches_once():
    host, runtime, stops, proposal = _build_fake_host(answer="YES")
    staged = host.propose("Click Save")
    result = host.execute_authorized(staged.proposal_id)

    assert result == {
        "status":"executed", "executed":True, "verified":True, "error_code":None,
    }
    assert len(runtime.dispatcher.calls) == 1
    used_proposal, decision, fresh = runtime.dispatcher.calls[0]
    assert used_proposal.proposal_id == proposal.proposal_id
    assert decision.channel == "typed"
    assert fresh.observation_id == "mcp-fresh"
    assert stops[0].approval_calls[0][1] == "YES"
    assert stops[0].stopped
    assert host.status()["pending_action"] is False


def test_mcp_execute_denies_nonmatching_confirmation_without_dispatch():
    host, runtime, stops, _ = _build_fake_host(answer="NO")
    proposal = host.propose("Click Save")
    result = host.execute_authorized(proposal.proposal_id)

    assert result["status"] == "denied"
    assert result["executed"] is False
    assert runtime.dispatcher.calls == []
    assert stops[0].stopped


def test_mcp_host_rejects_second_pending_proposal_and_wrong_proposal_id():
    host, runtime, stops, proposal = _build_fake_host()
    first = host.propose("Click Save")
    with pytest.raises(MCPDesktopHostError, match="Another desktop action is pending"):
        host.propose("Click Save again")
    missing = host.execute_authorized("unknown-id")
    assert missing["status"] == "failed"
    assert missing["executed"] is False
    assert stops[0].stopped is False
    assert host.status()["pending_action"] is True
    host.close()
    assert stops[0].stopped
    assert host.status()["host"] == "closed"


def test_mcp_type_text_preview_stays_local_and_vault_is_cleared_after_execution():
    gate = SafetyGate(_EmptyDB(), "PRIVATE")
    initial = observation("mcp-edit-initial", label="Search", control_type="Edit")
    vault = SessionVault()
    secret_ref = vault.put("hello")
    proposal = build_evidence_proposal(
        initial,
        action_type="type_text",
        target_label="Search",
        intended_result="Enter approved text",
        postcondition="The exact Edit value is matched in memory",
        params={"secret_ref":secret_ref.token},
        safety_gate=gate,
    )
    fresh = observation("mcp-edit-fresh", label="Search", control_type="Edit")
    host, runtime, stops, _ = _build_fake_host(
        answer="APPROVE",
        proposal=proposal,
        objective="Enter hello into Search",
        initial_observation=initial,
        target_observation=fresh,
        vault=vault,
    )

    staged = host.propose("Enter hello into Search")
    assert staged.action_type == "type_text"
    assert "text" not in staged.params
    assert "hello" not in repr(dict(staged.params))
    result = host.execute_authorized(staged.proposal_id)

    assert result["status"] == "executed"
    assert stops[0].approval_calls[0][1] == "APPROVE"
    assert stops[0].approval_calls[0][2] == "[REDACTED: text will be entered into the selected field]"
    assert "hello" not in repr(stops[0].approval_calls[0])
    assert len(vault) == 0
    assert "hello" not in json.dumps(host.status())



def test_host_shutdown_cleanup_wipes_runtime_session_vault():
    from orchestrator.hybrid_runtime import HybridRuntime

    class Hooks:
        def __init__(self):
            self.stopped = False
        def stop_windows_hooks(self):
            self.stopped = True

    vault = SessionVault()
    reference = vault.put("host-shutdown-secret")
    buffer = vault._values[reference.token][0]
    hooks = Hooks()
    runtime = HybridRuntime(
        safety_gate=None,
        controller=None,
        approvals=None,
        dispatcher=None,
        loop=None,
        input_monitor=hooks,
        secret_vault=vault,
    )

    MCPDesktopHost._cleanup(runtime, None, "mcp_host_shutdown")

    assert hooks.stopped
    assert not any(buffer)
    assert len(vault) == 0


def test_mcp_host_rejects_proposal_bound_to_another_window_before_approval():
    gate = SafetyGate(_EmptyDB(), "PRIVATE")
    other_window = observation("mcp-other-window", window_title="Different - Browser")
    proposal = build_evidence_proposal(
        other_window,
        action_type="click_control",
        target_label="Save",
        intended_result="Click Save",
        postcondition="The target UI changes",
        safety_gate=gate,
    )
    host, runtime, stops, _ = _build_fake_host(proposal=proposal)

    with pytest.raises(MCPDesktopHostError, match="E_WINDOW_CHANGED"):
        host.propose("Click Save")

    assert stops[0].started
    assert stops[0].stopped
    assert host.status()["pending_action"] is False
