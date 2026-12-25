from dataclasses import fields
import hashlib

import pytest

from orchestrator.postconditions import (
    ActionBinding,
    EvaluationPolicy,
    PostActionObservation,
    PostconditionError,
    PostconditionKind,
    PostconditionReason,
    PostconditionSpec,
    PostconditionStatus,
    ReadbackEvidence,
    UIAControlEvidence,
    VisualHintEvidence,
    VisualHintSource,
    evaluate_postcondition,
)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@pytest.fixture
def setup_context():
    action = ActionBinding(
        proposal_id="proposal-1", proposal_digest=digest("proposal"),
        window_id="123:456", pre_observation_id="obs-before",
        pre_fingerprint=digest("before"), dispatched_monotonic=10.0,
    )
    observation = PostActionObservation(
        observation_id="obs-after", window_id="123:456", fingerprint=digest("after"),
        observed_monotonic=10.2, ttl_seconds=3.0,
    )
    policy = EvaluationPolicy(
        trusted_uia_adapters=frozenset({"skyfall.uia.v1"}),
        trusted_readback_adapters=frozenset({"skyfall.readback.v1"}),
    )
    return action, observation, policy


def uia(action, observation, **overrides):
    values = dict(
        proposal_id=action.proposal_id, proposal_digest=action.proposal_digest,
        window_id=action.window_id, observation_id=observation.observation_id,
        observation_fingerprint=observation.fingerprint, observed_monotonic=10.3,
        adapter_id="skyfall.uia.v1", target_control_id="save-button",
        control_type="Button", present=True, enabled=True, visible=True, selected=None,
        tree_complete=True,
    )
    values.update(overrides)
    return UIAControlEvidence(**values)


def readback(action, observation, **overrides):
    values = dict(
        proposal_id=action.proposal_id, proposal_digest=action.proposal_digest,
        window_id=action.window_id, observation_id=observation.observation_id,
        observation_fingerprint=observation.fingerprint, observed_monotonic=10.3,
        adapter_id="skyfall.readback.v1", condition_id="document-saved", matched=True,
    )
    values.update(overrides)
    return ReadbackEvidence(**values)


def test_trusted_uia_enabled_state_can_verify_exact_post_action_observation(setup_context):
    action, observation, policy = setup_context
    result = evaluate_postcondition(
        PostconditionSpec("save-enabled", PostconditionKind.CONTROL_ENABLED, "save-button", "Button"),
        action, observation, [uia(action, observation)], policy=policy, now_monotonic=10.4,
    )
    assert result.status == PostconditionStatus.VERIFIED
    assert result.reason_code == PostconditionReason.VERIFIED_UIA_STATE
    assert result.proposal_id == action.proposal_id
    assert result.observation_id == observation.observation_id


def test_trusted_uia_mismatch_is_failed_not_unknown(setup_context):
    action, observation, policy = setup_context
    result = evaluate_postcondition(
        PostconditionSpec("save-enabled", PostconditionKind.CONTROL_ENABLED, "save-button", "Button"),
        action, observation, [uia(action, observation, enabled=False)],
        policy=policy, now_monotonic=10.4,
    )
    assert result.status == PostconditionStatus.FAILED
    assert result.reason_code == PostconditionReason.FAILED_UIA_STATE


def test_absence_requires_a_complete_uia_tree(setup_context):
    action, observation, policy = setup_context
    spec = PostconditionSpec("dialog-closed", PostconditionKind.CONTROL_ABSENT, "save-dialog", "Window")
    incomplete = evaluate_postcondition(
        spec, action, observation,
        [uia(action, observation, target_control_id="save-dialog", present=False, tree_complete=False)],
        policy=policy, now_monotonic=10.4,
    )
    complete = evaluate_postcondition(
        spec, action, observation,
        [uia(action, observation, target_control_id="save-dialog", present=False, tree_complete=True)],
        policy=policy, now_monotonic=10.4,
    )
    assert incomplete.status == PostconditionStatus.UNKNOWN
    assert incomplete.reason_code == PostconditionReason.UNKNOWN_REQUIRED_STATE_UNAVAILABLE
    assert complete.status == PostconditionStatus.VERIFIED


def test_control_inactive_requires_exact_state_or_a_complete_tree(setup_context):
    action, observation, policy = setup_context
    spec = PostconditionSpec(
        "target-inactive", PostconditionKind.CONTROL_INACTIVE, "save-button", "Button",
    )

    incomplete_absence = evaluate_postcondition(
        spec, action, observation,
        [uia(action, observation, present=False, tree_complete=False)],
        policy=policy, now_monotonic=10.4,
    )
    assert incomplete_absence.status == PostconditionStatus.UNKNOWN
    assert incomplete_absence.reason_code == PostconditionReason.UNKNOWN_REQUIRED_STATE_UNAVAILABLE

    complete_absence = evaluate_postcondition(
        spec, action, observation,
        [uia(action, observation, present=False, tree_complete=True)],
        policy=policy, now_monotonic=10.4,
    )
    assert complete_absence.status == PostconditionStatus.VERIFIED

    disabled = evaluate_postcondition(
        spec, action, observation,
        [uia(action, observation, enabled=False, visible=True)],
        policy=policy, now_monotonic=10.4,
    )
    assert disabled.status == PostconditionStatus.VERIFIED

    hidden = evaluate_postcondition(
        spec, action, observation,
        [uia(action, observation, enabled=True, visible=False)],
        policy=policy, now_monotonic=10.4,
    )
    assert hidden.status == PostconditionStatus.VERIFIED

    truncated_but_disabled = evaluate_postcondition(
        spec, action, observation,
        [uia(action, observation, enabled=False, visible=True, tree_complete=False)],
        policy=policy, now_monotonic=10.4,
    )
    assert truncated_but_disabled.status == PostconditionStatus.UNKNOWN

    still_active = evaluate_postcondition(
        spec, action, observation,
        [uia(action, observation, enabled=True, visible=True)],
        policy=policy, now_monotonic=10.4,
    )
    assert still_active.status == PostconditionStatus.FAILED

    unobservable = evaluate_postcondition(
        spec, action, observation,
        [uia(action, observation, enabled=None, visible=None)],
        policy=policy, now_monotonic=10.4,
    )
    assert unobservable.status == PostconditionStatus.UNKNOWN


def test_readback_uses_boolean_match_only(setup_context):
    action, observation, policy = setup_context
    spec = PostconditionSpec("document-saved", PostconditionKind.READBACK_MATCH)
    ok = evaluate_postcondition(spec, action, observation, [readback(action, observation)],
                                policy=policy, now_monotonic=10.4)
    bad = evaluate_postcondition(spec, action, observation, [readback(action, observation, matched=False)],
                                 policy=policy, now_monotonic=10.4)
    assert ok.status == PostconditionStatus.VERIFIED
    assert bad.status == PostconditionStatus.FAILED
    assert ok.reason_code == PostconditionReason.VERIFIED_READBACK_MATCH
    assert bad.reason_code == PostconditionReason.FAILED_READBACK_MATCH
    field_names = {field.name for field in fields(ReadbackEvidence)}
    assert not ({"value", "actual_value", "expected_value", "text", "snippet"} & field_names)


@pytest.mark.parametrize("source", [VisualHintSource.OCR, VisualHintSource.GEOMETRY, VisualHintSource.VISION])
def test_visual_hint_cannot_verify_or_fail_a_postcondition(setup_context, source):
    action, observation, policy = setup_context
    hint = VisualHintEvidence(
        window_id=action.window_id, observation_id=observation.observation_id,
        observation_fingerprint=observation.fingerprint, source=source,
        appears_satisfied=True, observed_monotonic=10.3,
    )
    spec = PostconditionSpec("save-enabled", PostconditionKind.CONTROL_ENABLED, "save-button", "Button")
    result = evaluate_postcondition(spec, action, observation, [hint], policy=policy, now_monotonic=10.4)
    assert result.status == PostconditionStatus.UNKNOWN
    assert result.reason_code == PostconditionReason.UNKNOWN_VISUAL_ONLY


def test_stale_post_observation_is_unknown(setup_context):
    action, observation, policy = setup_context
    result = evaluate_postcondition(
        PostconditionSpec("save-enabled", PostconditionKind.CONTROL_ENABLED, "save-button", "Button"),
        action, observation, [uia(action, observation)], policy=policy, now_monotonic=20.0,
    )
    assert result.status == PostconditionStatus.UNKNOWN
    assert result.reason_code == PostconditionReason.UNKNOWN_OBSERVATION_STALE


def test_pre_action_or_reused_observation_is_unknown(setup_context):
    action, _, policy = setup_context
    before = PostActionObservation("obs-before", "123:456", digest("before"), 9.9, 3.0)
    result = evaluate_postcondition(
        PostconditionSpec("save-enabled", PostconditionKind.CONTROL_ENABLED, "save-button", "Button"),
        action, before, [], policy=policy, now_monotonic=10.4,
    )
    assert result.status == PostconditionStatus.UNKNOWN
    assert result.reason_code == PostconditionReason.UNKNOWN_OBSERVATION_REUSED

    fresh_id_but_old_timestamp = PostActionObservation("obs-new", "123:456", digest("new"), 9.9, 3.0)
    result = evaluate_postcondition(
        PostconditionSpec("save-enabled", PostconditionKind.CONTROL_ENABLED, "save-button", "Button"),
        action, fresh_id_but_old_timestamp, [], policy=policy, now_monotonic=10.4,
    )
    assert result.reason_code == PostconditionReason.UNKNOWN_OBSERVATION_PRE_ACTION


def test_wrong_window_or_proposal_identity_cannot_verify(setup_context):
    action, observation, policy = setup_context
    wrong_window = PostActionObservation("obs-x", "999:888", digest("x"), 10.2, 3.0)
    wrong_window_result = evaluate_postcondition(
        PostconditionSpec("save-enabled", PostconditionKind.CONTROL_ENABLED, "save-button", "Button"),
        action, wrong_window, [], policy=policy, now_monotonic=10.4,
    )
    assert wrong_window_result.reason_code == PostconditionReason.UNKNOWN_WINDOW_IDENTITY_MISMATCH

    wrong_action = uia(action, observation, proposal_digest=digest("other"))
    wrong_action_result = evaluate_postcondition(
        PostconditionSpec("save-enabled", PostconditionKind.CONTROL_ENABLED, "save-button", "Button"),
        action, observation, [wrong_action], policy=policy, now_monotonic=10.4,
    )
    assert wrong_action_result.reason_code == PostconditionReason.UNKNOWN_EVIDENCE_IDENTITY_MISMATCH


def test_unregistered_adapter_is_never_trusted(setup_context):
    action, observation, policy = setup_context
    result = evaluate_postcondition(
        PostconditionSpec("save-enabled", PostconditionKind.CONTROL_ENABLED, "save-button", "Button"),
        action, observation, [uia(action, observation, adapter_id="untrusted.adapter")],
        policy=policy, now_monotonic=10.4,
    )
    assert result.status == PostconditionStatus.UNKNOWN
    assert result.reason_code == PostconditionReason.UNKNOWN_ADAPTER_UNTRUSTED


def test_conflicting_trusted_evidence_is_unknown(setup_context):
    action, observation, policy = setup_context
    items = [uia(action, observation, enabled=True), uia(action, observation, enabled=False)]
    result = evaluate_postcondition(
        PostconditionSpec("save-enabled", PostconditionKind.CONTROL_ENABLED, "save-button", "Button"),
        action, observation, items, policy=policy, now_monotonic=10.4,
    )
    assert result.status == PostconditionStatus.UNKNOWN
    assert result.reason_code == PostconditionReason.UNKNOWN_EVIDENCE_CONFLICT


def test_evidence_must_match_exact_observation_fingerprint(setup_context):
    action, observation, policy = setup_context
    wrong = uia(action, observation, observation_fingerprint=digest("different"))
    result = evaluate_postcondition(
        PostconditionSpec("save-enabled", PostconditionKind.CONTROL_ENABLED, "save-button", "Button"),
        action, observation, [wrong], policy=policy, now_monotonic=10.4,
    )
    assert result.status == PostconditionStatus.UNKNOWN
    assert result.reason_code == PostconditionReason.UNKNOWN_EVIDENCE_IDENTITY_MISMATCH


def test_sensitive_data_is_not_a_field_of_any_evidence_contract():
    for contract in (UIAControlEvidence, ReadbackEvidence, VisualHintEvidence):
        names = {field.name for field in fields(contract)}
        assert not ({"text", "value", "actual_value", "expected_value", "password", "snippet", "clipboard"} & names)


def test_contract_rejects_noncanonical_window_identity_and_invalid_ttl():
    with pytest.raises(PostconditionError):
        ActionBinding("proposal-1", digest("p"), "not-a-window", "obs-before", digest("f"), 10.0)
    with pytest.raises(PostconditionError):
        PostActionObservation("obs-after", "123:456", digest("f"), 10.0, 0.01)


def test_malformed_observation_and_unbounded_evidence_fail_closed(setup_context):
    action, observation, policy = setup_context
    spec = PostconditionSpec("save-enabled", PostconditionKind.CONTROL_ENABLED, "save-button", "Button")
    malformed = evaluate_postcondition(spec, action, object(), [], policy=policy, now_monotonic=10.4)
    assert malformed.status == PostconditionStatus.UNKNOWN
    assert malformed.reason_code == PostconditionReason.UNKNOWN_INPUT_INVALID

    too_many = evaluate_postcondition(
        spec, action, observation, (None for _ in range(513)), policy=policy, now_monotonic=10.4,
    )
    assert too_many.status == PostconditionStatus.UNKNOWN
    assert too_many.reason_code == PostconditionReason.UNKNOWN_INPUT_INVALID


def test_stale_visual_hint_does_not_upgrade_missing_proof_to_visual_only(setup_context):
    action, observation, policy = setup_context
    hint = VisualHintEvidence(
        window_id=action.window_id, observation_id=observation.observation_id,
        observation_fingerprint=observation.fingerprint, source=VisualHintSource.OCR,
        appears_satisfied=True, observed_monotonic=5.0,
    )
    result = evaluate_postcondition(
        PostconditionSpec("save-enabled", PostconditionKind.CONTROL_ENABLED, "save-button", "Button"),
        action, observation, [hint], policy=policy, now_monotonic=10.4,
    )
    assert result.status == PostconditionStatus.UNKNOWN
    assert result.reason_code == PostconditionReason.UNKNOWN_EVIDENCE_MISSING


def test_present_control_type_must_match_the_postcondition_contract(setup_context):
    action, observation, policy = setup_context
    result = evaluate_postcondition(
        PostconditionSpec("save-enabled", PostconditionKind.CONTROL_ENABLED, "save-button", "Hyperlink"),
        action, observation, [uia(action, observation, control_type="Button")],
        policy=policy, now_monotonic=10.4,
    )
    assert result.status == PostconditionStatus.UNKNOWN
    assert result.reason_code == PostconditionReason.UNKNOWN_EVIDENCE_IDENTITY_MISMATCH


def test_action_binding_and_post_observation_adapters_use_existing_contract_shape():
    from types import SimpleNamespace

    proposal = SimpleNamespace(
        proposal_id="proposal-1",
        fingerprint=digest("before"),
        evidence=SimpleNamespace(observation_id="obs-before"),
        window=SimpleNamespace(window_id="123:456"),
        digest=lambda: digest("proposal"),
    )
    binding = ActionBinding.from_proposal(proposal, dispatched_monotonic=10.0)
    desktop_observation = SimpleNamespace(
        observation_id="obs-after",
        fingerprint=digest("after"),
        observed_monotonic=10.2,
        ttl_seconds=3.0,
        window=SimpleNamespace(window_id="123:456"),
    )
    post_observation = PostActionObservation.from_desktop_observation(desktop_observation)
    assert binding.pre_observation_id == "obs-before"
    assert binding.proposal_digest == digest("proposal")
    assert post_observation.observation_id == "obs-after"


def test_evaluation_policy_rejects_a_string_instead_of_adapter_collection():
    with pytest.raises(PostconditionError):
        EvaluationPolicy(trusted_uia_adapters="not-a-set")


def test_readback_may_be_bracketed_before_fresh_post_observation_but_after_dispatch(setup_context):
    action, observation, policy = setup_context
    evidence = readback(action, observation, observed_monotonic=10.15)
    result = evaluate_postcondition(
        PostconditionSpec("document-saved", PostconditionKind.READBACK_MATCH),
        action, observation, [evidence], policy=policy, now_monotonic=10.4,
    )
    assert result.status == PostconditionStatus.VERIFIED

    before_dispatch = readback(action, observation, observed_monotonic=9.9)
    rejected = evaluate_postcondition(
        PostconditionSpec("document-saved", PostconditionKind.READBACK_MATCH),
        action, observation, [before_dispatch], policy=policy, now_monotonic=10.4,
    )
    assert rejected.status == PostconditionStatus.UNKNOWN
    assert rejected.reason_code == PostconditionReason.UNKNOWN_EVIDENCE_IDENTITY_MISMATCH
