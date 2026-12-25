from datetime import datetime, timedelta, timezone
import pytest
from orchestrator.action_contract import DesktopObservation, RiskLevel
from orchestrator.approval_review import *
from tests.hybrid_helpers import observation
from orchestrator.state import StateStore
import json


def proposal_for(obs, action="click_control"):
    return build_evidence_proposal(obs, action_type=action, target_label="Save",
        intended_result="Click Save", postcondition="Save indicator appears",
        params={"text":"example"} if action == "type_text" else {})


def test_approval_is_bound_to_evidence_and_consumed_once():
    obs=observation(); p=proposal_for(obs); mgr=ApprovalReviewManager()
    mgr.register_proposal(p)
    assert mgr.request_review(p.proposal_id)["requires_human"] is True
    dec=mgr.record_decision(p.proposal_id, approved=True, channel="typed", current_observation=obs)
    assert dec.proposal_digest == p.digest()
    assert mgr.consume_decision(p.proposal_id).decision_id == dec.decision_id
    with pytest.raises(ApprovalReviewError, match="already been consumed"):
        mgr.consume_decision(p.proposal_id)


def test_l3_requires_typed_confirmation():
    obs=observation(control_type="Edit"); p=proposal_for(obs, action="type_text"); mgr=ApprovalReviewManager()
    assert p.risk_level == RiskLevel.L3_EXPLICIT
    mgr.register_proposal(p); mgr.request_review(p.proposal_id)
    with pytest.raises(Exception, match="typed confirmation"):
        mgr.record_decision(p.proposal_id, approved=True, channel="voice", current_observation=obs)
    dec=mgr.record_decision(p.proposal_id, approved=True, channel="typed", current_observation=obs)
    assert dec.approved


def test_l1_automatic_approval_does_not_allow_l2():
    obs=observation(); p=build_evidence_proposal(obs, action_type="inspect_window",
        target_label="Current window", intended_result="Inspect", postcondition="Observation returned")
    mgr=ApprovalReviewManager(); mgr.register_proposal(p)
    assert mgr.request_review(p.proposal_id)["requires_human"] is False
    assert mgr.auto_decision_if_allowed(p.proposal_id).channel == "auto"
    p2=proposal_for(obs); mgr.register_proposal(p2)
    with pytest.raises(ApprovalReviewError, match="L1_AUTO"):
        mgr.auto_decision_if_allowed(p2.proposal_id)


def test_stale_evidence_cannot_be_approved():
    obs=observation(); p=proposal_for(obs); mgr=ApprovalReviewManager()
    mgr.register_proposal(p); mgr.request_review(p.proposal_id)
    changed=observation("new", label="Different")
    with pytest.raises(ApprovalReviewError, match="stale"):
        mgr.record_decision(p.proposal_id, approved=True, channel="typed", current_observation=changed)


def test_zero_leak_verifier_never_returns_compared_strings():
    bad=zero_leak_verify_text("PrivatePassword", "WrongSecret")
    assert not bad.verified and bad.reason_code == "text_mismatch"
    assert "PrivatePassword" not in repr(bad) and "WrongSecret" not in repr(bad)
    assert zero_leak_verify_text("abc","abc").verified



def test_proposal_preserves_host_uia_fingerprint_in_evidence():
    original = observation()
    host_hash = "a" * 64
    obs = DesktopObservation(
        observation_id=original.observation_id,
        source=original.source,
        window=original.window,
        elements=original.elements,
        observed_monotonic=original.observed_monotonic,
        ttl_seconds=original.ttl_seconds,
        host_fingerprint=host_hash,
    )
    proposal = build_evidence_proposal(
        obs, action_type="click_control", target_label="Save",
        intended_result="Click Save", postcondition="Saved",
    )
    assert proposal.evidence.host_fingerprint == host_hash



def test_approval_manager_persists_hash_only_receipt_and_consumes_it(tmp_path):
    store = StateStore(tmp_path / "hybrid.db")
    obs = observation(control_type="Edit")
    proposal = proposal_for(obs, action="type_text")
    manager = ApprovalReviewManager(state_store=store, session_id="test-hybrid-session")
    manager.register_proposal(proposal)
    manager.request_review(proposal.proposal_id)

    decision = manager.record_decision(
        proposal.proposal_id,
        approved=True,
        channel="typed",
        current_observation=obs,
    )
    receipts = store.list_hybrid_approval_receipts("test-hybrid-session")
    assert len(receipts) == 1
    serialized = json.dumps(receipts[0])
    assert "example" not in serialized
    assert proposal.digest() == receipts[0]["proposal_digest"]
    assert manager.consume_decision(proposal.proposal_id).decision_id == decision.decision_id
    with pytest.raises(ApprovalReviewError, match="already been consumed"):
        manager.consume_decision(proposal.proposal_id)


def test_persisted_receipt_does_not_restore_an_executable_proposal_after_restart(tmp_path):
    store = StateStore(tmp_path / "hybrid.db")
    obs = observation()
    proposal = proposal_for(obs)
    manager = ApprovalReviewManager(state_store=store, session_id="restart-session")
    manager.register_proposal(proposal)
    manager.request_review(proposal.proposal_id)
    manager.record_decision(
        proposal.proposal_id,
        approved=True,
        channel="typed",
        current_observation=obs,
    )

    restarted = ApprovalReviewManager(state_store=store, session_id="restart-session")
    with pytest.raises(ApprovalReviewError, match="No human approval"):
        restarted.consume_decision(proposal.proposal_id)
    assert len(store.list_hybrid_approval_receipts("restart-session")) == 1
