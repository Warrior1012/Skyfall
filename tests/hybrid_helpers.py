from datetime import datetime, timedelta, timezone
import hashlib, time
from orchestrator.action_contract import DesktopObservation, EvidenceSource, ObservedElement, WindowIdentity

def observation(obs_id="obs-1", label="Save", control_type="Button", window_title="Untitled - Notepad"):
    window = WindowIdentity(123, 456, "notepad.exe", hashlib.sha256(window_title.encode("utf-8")).hexdigest(), (0,0,1200,800))
    element = ObservedElement(label, control_type, "saveButton", True, True, (10,10,100,50))
    return DesktopObservation(
        obs_id, EvidenceSource.UIA, window, (element,), time.monotonic(), 10.0,
        tree_complete=True,
    )


def make_policy_gate(safety_gate=None):
    """Build the real V4 PolicyGate for hybrid runtime unit tests."""
    from orchestrator.contracts import RiskLevel, SideEffect, SkillSpec
    from orchestrator.policy import PolicyGate
    from orchestrator.registry import SkillRegistry

    registry = SkillRegistry([
        SkillSpec(
            "test_read", 1, "Test-only safe read.",
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        )
    ])
    registry.freeze()
    database = getattr(safety_gate, "db", None)
    provider = getattr(database, "get_blocklist", None)
    return PolicyGate(registry, blocklist_provider=provider if callable(provider) else None)


def typed_postcondition_hooks(*, adapter_id="tests.hybrid_runtime_control", matched=True, include_observer=True):
    """Return explicit fake host hooks for LIVE dispatcher tests."""
    from orchestrator.postconditions import (
        EvaluationPolicy, PostconditionKind, PostconditionSpec, ReadbackEvidence,
    )

    def resolve(_proposal):
        return PostconditionSpec(
            condition_id="test_action_observed",
            kind=PostconditionKind.READBACK_MATCH,
        )

    def observe_after_action():
        # Windows runners may expose a coarse monotonic clock. A test adapter
        # must model a genuinely post-dispatch capture, not reuse the dispatch
        # timestamp because two immediate reads landed in the same clock tick.
        started = time.monotonic()
        deadline = started + 0.25
        while True:
            now = time.monotonic()
            if now > started:
                break
            if now >= deadline:
                raise RuntimeError("test monotonic clock did not advance")
            time.sleep(0.001)
        return observation("post-action", label="Saved")

    def provide_evidence(proposal, spec, post_observation, _output):
        return (ReadbackEvidence(
            proposal_id=proposal.proposal_id,
            proposal_digest=proposal.digest(),
            window_id=post_observation.window.window_id,
            observation_id=post_observation.observation_id,
            observation_fingerprint=post_observation.fingerprint,
            observed_monotonic=post_observation.observed_monotonic,
            adapter_id=adapter_id,
            condition_id=spec.condition_id,
            matched=matched,
        ),)

    hooks = {
        "postcondition_spec_resolver": resolve,
        "postcondition_evidence_provider": provide_evidence,
        "postcondition_policy": EvaluationPolicy(
            trusted_readback_adapters=frozenset({adapter_id}),
        ),
    }
    if include_observer:
        hooks["post_action_observer"] = observe_after_action
    return hooks
