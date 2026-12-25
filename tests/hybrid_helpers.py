from datetime import datetime, timedelta, timezone
import hashlib, time
from orchestrator.action_contract import DesktopObservation, EvidenceSource, ObservedElement, WindowIdentity

def observation(obs_id="obs-1", label="Save", control_type="Button", window_title="Untitled - Notepad"):
    window = WindowIdentity(123, 456, "notepad.exe", hashlib.sha256(window_title.encode("utf-8")).hexdigest(), (0,0,1200,800))
    element = ObservedElement(label, control_type, "saveButton", True, True, (10,10,100,50))
    return DesktopObservation(obs_id, EvidenceSource.UIA, window, (element,), time.monotonic(), 10.0)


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
