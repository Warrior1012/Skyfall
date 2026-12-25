from types import SimpleNamespace
import pytest

from orchestrator.action_contract import ExecutionMode
from orchestrator.hybrid_runtime import HybridRuntimeError, build_v4_hybrid_runtime
from tests.hybrid_helpers import observation


def _session():
    config = SimpleNamespace(privacy_mode="PRIVATE", max_steps_per_task=15)
    return SimpleNamespace(config=config, database=None)


def test_v4_composition_defaults_to_dry_run_and_private():
    obs = observation()
    runtime = build_v4_hybrid_runtime(
        _session(), objective="Click Save", observer=lambda: obs,
        proposer=lambda objective, current, prior: None,
    )
    assert runtime.dispatcher.mode == ExecutionMode.DRY_RUN
    assert runtime.safety_gate.privacy_mode.value == "PRIVATE"
    assert runtime.controller.objective == "Click Save"


def test_live_composition_requires_real_backend_verifier_and_release_callbacks():
    obs = observation()
    with pytest.raises(HybridRuntimeError, match="backend and verifier"):
        build_v4_hybrid_runtime(
            _session(), objective="Click Save", observer=lambda: obs,
            proposer=lambda objective, current, prior: None, mode=ExecutionMode.LIVE,
        )
    with pytest.raises(HybridRuntimeError, match="emergency-release"):
        build_v4_hybrid_runtime(
            _session(), objective="Click Save", observer=lambda: obs,
            proposer=lambda objective, current, prior: None, mode=ExecutionMode.LIVE,
            backend=lambda *args: None, verifier=lambda *args: (True, "ok"),
        )
