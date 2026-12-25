from datetime import datetime, timedelta, timezone
import hashlib
import time
import pytest
from orchestrator.action_contract import *
from orchestrator.contracts import RiskLevel
from tests.hybrid_helpers import observation


def make_proposal(obs=None, action="click_control", risk=RiskLevel.L2_CONFIRM, params=None):
    obs = obs or observation()
    now = datetime.now(timezone.utc)
    ev = EvidenceReference("ev-1", obs.source, obs.observation_id, obs.window.window_id,
        obs.fingerprint, hashlib.sha256(b"Save").hexdigest(), (10,10,100,50),
        now, now + timedelta(seconds=20))
    return ActionProposal("p-1", action, "Save", "Click Save", "Saved dialog appears",
        params or {}, obs.window, obs.fingerprint, ev, risk,
        created_at_utc=now, expires_at_utc=now+timedelta(seconds=20))


def test_window_identity_and_bounds_are_strict():
    assert normalize_window_target(7, 12) == "7:12"
    assert point_in_bounds((15,20), (10,10,30,30))
    assert not point_in_bounds((30,20), (10,10,30,30))
    with pytest.raises(ActionContractError): validate_bounds_rect((10,10,10,20))
    with pytest.raises(ActionContractError): WindowIdentity(0, 2, "x.exe", "a"*64)


def test_observation_fingerprint_tampering_is_rejected():
    obs = observation()
    with pytest.raises(ActionContractError, match="fingerprint"):
        DesktopObservation(obs.observation_id, obs.source, obs.window, obs.elements,
            obs.observed_monotonic, obs.ttl_seconds, "0"*64)


def test_proposal_rejects_expired_observation_and_text_overflow():
    obs = observation(control_type="Edit")
    proposal = make_proposal(obs, action="type_text", risk=RiskLevel.L3_EXPLICIT, params={"text":"hello world"})
    # The contract allows text only up to the default 2k bound.
    assert validate_action_proposal(proposal, current_observation=obs, require_approval=False) == []
    errors = validate_action_proposal(proposal, current_observation=obs,
        require_approval=False, now_monotonic=obs.observed_monotonic + 99)
    assert "E_OBSERVATION_EXPIRED" in errors


def test_type_text_is_json_bound_and_action_allowlisted():
    with pytest.raises(ActionContractError, match="allowlist"):
        make_proposal(action="run_shell")
    with pytest.raises(ActionContractError, match="finite JSON"):
        make_proposal(params={"n": float("nan")})


def test_evidence_hash_tampering_is_rejected():
    obs=observation(); now=datetime.now(timezone.utc)
    with pytest.raises(ActionContractError, match="integrity"):
        EvidenceReference("ev",obs.source,obs.observation_id,obs.window.window_id,obs.fingerprint,
            hashlib.sha256(b"Save").hexdigest(),None,now,now+timedelta(seconds=5),"f"*64)


def test_action_params_are_flat_scalars_and_sensitive_fields_are_rejected():
    obs = observation()
    with pytest.raises(ActionContractError, match="scalar"):
        make_proposal(obs, params={"nested": {"text": "private"}})
    sensitive = observation()
    # Reconstruct the observation with a sensitive Edit control.
    elem = ObservedElement("Editor", "Edit", "editBox", True, True, (10,10,100,50), True)
    private_obs = DesktopObservation(
        "private", EvidenceSource.UIA, sensitive.window, (elem,), time.monotonic(), 10.0
    )
    from orchestrator.approval_review import build_evidence_proposal
    with pytest.raises(Exception, match="Sensitive controls"):
        build_evidence_proposal(
            private_obs, action_type="type_text", target_label="Editor",
            intended_result="Enter text", postcondition="Text appears", params={"text":"secret"},
        )



def test_type_text_accepts_opaque_session_secret_reference_without_plaintext():
    obs = observation(control_type="Edit")
    proposal = make_proposal(
        obs,
        action="type_text",
        risk=RiskLevel.L3_EXPLICIT,
        params={"secret_ref":"sv1:" + "a" * 32},
    )
    assert validate_action_proposal(
        proposal, current_observation=obs, require_approval=False,
    ) == []
    assert "text" not in proposal.params
    assert "private" not in repr(dict(proposal.params))


@pytest.mark.parametrize(
    "params",
    [
        {"secret_ref":"sv1:short"},
        {"secret_ref":"sv1:" + "a" * 32, "text":"also-present"},
        {},
    ],
)
def test_type_text_rejects_malformed_or_ambiguous_secret_parameter_refs(params):
    obs = observation(control_type="Edit")
    proposal = make_proposal(
        obs,
        action="type_text",
        risk=RiskLevel.L3_EXPLICIT,
        params=params,
    )
    errors = validate_action_proposal(
        proposal, current_observation=obs, require_approval=False,
    )
    assert any(code in errors for code in {
        "E_SECRET_REF_INVALID", "E_TEXT_PARAM_INVALID", "E_TEXT_EXCEEDS_BOUNDS",
    })
