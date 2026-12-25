"""M23 race-safety and failure-mode tests for the shared local model lifecycle."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from llm_provider import LLMProvider, ProviderError
from orchestrator.contracts import ParamSpec, RiskLevel, SideEffect, SkillSpec, ValueType
from orchestrator.gpu import (
    GpuBusyError,
    GpuCleanupError,
    GpuCleanupPendingError,
    GpuLeaseManager,
    GpuLifecycleError,
    GpuStaleEpochError,
    GpuUnavailableError,
    ModelLifecycleState,
    ModelReadinessLevel,
    VramMeasurement,
)
from orchestrator.gpu_probe import (
    nvidia_smi_vram_measurement,
    optional_nvidia_smi_measurement_probe,
)
from orchestrator.perception.coordinate_transform import CoordinateTransform
from orchestrator.perception.som import build_som_snapshot
from orchestrator.planner_llm import ConstrainedPlanner, PlannerError
from orchestrator.registry import SkillRegistry
from orchestrator.vision import LocalVisionCandidateSelector, VisionSelectionError


def _make_registry() -> SkillRegistry:
    registry = SkillRegistry()
    registry.register(
        SkillSpec(
            name="echo_note",
            version=1,
            description="Echo a note",
            params=(ParamSpec("text", ValueType.STRING, required=True, max_length=100),),
            outputs=(),
            base_risk=RiskLevel.L1_AUTO,
            side_effect=SideEffect.NONE,
        )
    )
    registry.freeze()
    return registry


def _make_valid_plan_json(objective: str) -> str:
    return json.dumps({
        "version": 1,
        "objective": objective,
        "nodes": [{"id": "step_1", "skill": "echo_note", "params": {"text": "hi"}}],
    })


def _make_som_snapshot(observation_id: str = "obs-1"):
    transform = CoordinateTransform(
        crop_origin=(0, 0),
        crop_size=(320, 240),
        window_rect=(0, 0, 320, 240),
        virtual_screen_rect=(0, 0, 1920, 1080),
        dpi_scale=(1.0, 1.0),
    )
    return build_som_snapshot(
        observation_id=observation_id,
        scope="123:456",
        transform=transform,
        uia_elements=[
            {
                "name": "Save",
                "control_type": "Button",
                "automation_id": "btn_save",
                "visible": True,
                "enabled": True,
                "sensitive": False,
                "bounds": [10, 10, 80, 40],
            }
        ],
        ocr_texts=[],
        visual_candidates=[],
        ttl_seconds=30.0,
        max_candidates=10,
    )


def _dummy_frame():
    return np.zeros((240, 320, 3), dtype=np.uint8)


class _DummyResponse:
    def __init__(self, body: bytes, status: int = 200):
        self._body = body
        self._offset = 0
        self.status = status

    def read(self, n: int = -1) -> bytes:
        if n < 0:
            data = self._body[self._offset:]
            self._offset = len(self._body)
            return data
        data = self._body[self._offset:self._offset + n]
        self._offset += len(data)
        return data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _make_provider() -> LLMProvider:
    config = SimpleNamespace(
        ollama_base_url="http://127.0.0.1:11434",
        ollama_model="qwen2.5:3b-instruct",
        request_timeout_seconds=10,
    )
    safety = SimpleNamespace(privacy_mode=SimpleNamespace(value="PRIVATE"), db=None)
    return LLMProvider(config, safety, db=None)


# 1. Planner vs VLM contention through shared lease
def test_planner_and_vlm_contend_on_shared_gpu_lease():
    gpu = GpuLeaseManager(max_reserved_vram_mb=4608)
    entered = threading.Event()
    release_planner = threading.Event()
    vlm_error: list[Exception] = []

    def slow_planner_generate(prompt, *, task_id=None, stop_check=None, max_tokens=1024):
        entered.set()
        release_planner.wait(timeout=2.0)
        return _make_valid_plan_json("Echo hello")

    planner = ConstrainedPlanner(
        _make_registry(),
        slow_planner_generate,
        gpu_manager=gpu,
        model_name="qwen2.5:3b-instruct",
        reserved_vram_mb=2048,
        readiness_probe=lambda model, stop_check=None: True,
    )
    selector = LocalVisionCandidateSelector(
        lambda *a, **kw: "{}",
        model_name="qwen2.5-vl:3b",
        gpu_manager=gpu,
        reserved_vram_mb=2048,
    )

    t = threading.Thread(target=lambda: planner.propose("Echo hello", task_id="plan-1"))
    t.start()
    assert entered.wait(timeout=2.0)
    try:
        selector.select("Click Save", _dummy_frame(), _make_som_snapshot(), task_id="vis-1")
    except VisionSelectionError as exc:
        vlm_error.append(exc)
    finally:
        release_planner.set()
        t.join(timeout=2.0)

    assert len(vlm_error) == 1
    assert "GpuBusyError" in str(vlm_error[0])
    assert gpu.active_lease is None
    assert gpu.lifecycle_state == ModelLifecycleState.UNLOADED


# 2. Load/unload transitions while a lease is active
def test_transition_to_loading_rejected_while_other_lease_active():
    gpu = GpuLeaseManager(max_reserved_vram_mb=4608)
    with gpu.acquire("task-a", "planner", requested_vram_mb=1024, model_name="m1") as lease_a:
        with pytest.raises(GpuBusyError):
            gpu.transition_to_loading("m2")
        epoch = gpu.transition_to_loading("m1", lease=lease_a)
        assert epoch == 1
        assert gpu.lifecycle_state == ModelLifecycleState.LOADING
        with pytest.raises(GpuLifecycleError):
            gpu.mark_model_ready("m1", lease=lease_a, readiness_level=ModelReadinessLevel.INSTALLED)
        gpu.mark_model_ready("m1", lease=lease_a, readiness_level=ModelReadinessLevel.GENERATION_READY)
        assert gpu.lifecycle_state == ModelLifecycleState.READY
    assert gpu.lifecycle_state == ModelLifecycleState.UNLOADED
    assert gpu.vram_epoch == 2


# 3. Unload happens BEFORE lease slot clears; unload error blocks new work
def test_unload_runs_before_slot_release_and_error_blocks_new_work():
    gpu = GpuLeaseManager(max_reserved_vram_mb=4608)
    seen_active_during_unload: list[bool] = []

    def failing_unloader():
        seen_active_during_unload.append(gpu.active_lease is not None)
        raise RuntimeError("cuda unload failed")

    with pytest.raises(GpuCleanupError):
        with gpu.acquire("task-1", "planner", requested_vram_mb=1024, model_name="m1") as lease:
            lease.register_unloader("planner:m1", failing_unloader)
            gpu.transition_to_loading("m1", lease=lease)
            gpu.mark_model_ready("m1", lease=lease)

    assert seen_active_during_unload == [True]
    assert gpu.lifecycle_state == ModelLifecycleState.FAILED
    assert gpu.cleanup_errors
    with pytest.raises(GpuCleanupPendingError):
        gpu.acquire("task-2", "vision", requested_vram_mb=1024, model_name="v1")
    with pytest.raises(GpuCleanupPendingError):
        gpu.transition_to_loading("v1")


# 4. Cleanup retry and state recovery
def test_cleanup_retry_recovers_from_failed_state():
    gpu = GpuLeaseManager(max_reserved_vram_mb=4608)
    attempts = {"count": 0}

    def flaky_unloader():
        attempts["count"] += 1
        if attempts["count"] == 1:
            return False
        return True

    with pytest.raises(GpuCleanupError):
        with gpu.acquire("task-1", "planner", requested_vram_mb=1024, model_name="m1") as lease:
            lease.register_unloader("flaky", flaky_unloader)
            gpu.transition_to_loading("m1", lease=lease)

    assert gpu.lifecycle_state == ModelLifecycleState.FAILED
    gpu.retry_cleanup()
    assert attempts["count"] == 2
    assert gpu.lifecycle_state == ModelLifecycleState.UNLOADED
    assert gpu.cleanup_errors == ()
    with gpu.acquire("task-2", "vision", requested_vram_mb=1024, model_name="v1") as lease2:
        assert lease2.info.task_id == "task-2"


# 5. Model readiness failure and malformed Ollama /api/tags payload
def test_ollama_tags_malformed_and_readiness_probe_failure():
    provider = _make_provider()

    with patch.object(provider, "_open_no_redirect", return_value=_DummyResponse(b"not-json")):
        with pytest.raises(ProviderError) as exc_info:
            provider.ollama_check_installed("qwen2.5:3b-instruct")
        assert exc_info.value.code == "E_API_03"

    with patch.object(provider, "_open_no_redirect", return_value=_DummyResponse(b'{"models":"bad"}')):
        with pytest.raises(ProviderError) as exc_info:
            provider.ollama_check_installed("qwen2.5:3b-instruct")
        assert exc_info.value.code == "E_API_03"

    with patch.object(provider, "_open_no_redirect", return_value=_DummyResponse(b'{"models":[{"id":1}]}')):
        with pytest.raises(ProviderError) as exc_info:
            provider.ollama_check_installed("qwen2.5:3b-instruct")
        assert exc_info.value.code == "E_API_03"

    with patch.object(
        provider,
        "_open_no_redirect",
        return_value=_DummyResponse(b'{"models":[{"name":"qwen2.5:3b-instruct"}]}'),
    ):
        assert provider.ollama_check_installed("qwen2.5:3b-instruct") is True

    with patch.object(provider, "_open_no_redirect", return_value=_DummyResponse(b'{"done":true}')):
        with pytest.raises(ProviderError) as exc_info:
            provider.ollama_probe_ready("qwen2.5:3b-instruct")
        assert exc_info.value.code == "E_API_03"

    gpu = GpuLeaseManager(max_reserved_vram_mb=4608)
    planner = ConstrainedPlanner(
        _make_registry(),
        lambda *a, **kw: _make_valid_plan_json("Echo hello"),
        gpu_manager=gpu,
        model_name="qwen2.5:3b-instruct",
        reserved_vram_mb=1024,
        readiness_probe=lambda model, stop_check=None: False,
    )
    with pytest.raises(PlannerError, match="readiness"):
        planner.propose("Echo hello", task_id="plan-r")


# 6. Correct configured planner model identity
def test_planner_rejects_placeholder_or_empty_model_name():
    gpu = GpuLeaseManager(max_reserved_vram_mb=4608)
    with pytest.raises(PlannerError, match="placeholder"):
        ConstrainedPlanner(
            _make_registry(),
            lambda *a, **kw: "{}",
            gpu_manager=gpu,
            model_name="planner",
        )
    with pytest.raises(PlannerError, match="placeholder"):
        ConstrainedPlanner(
            _make_registry(),
            lambda *a, **kw: "{}",
            gpu_manager=gpu,
            model_name="",
        )
    with pytest.raises(PlannerError, match="readiness_probe"):
        ConstrainedPlanner(
            _make_registry(),
            lambda *a, **kw: _make_valid_plan_json("Echo hello"),
            gpu_manager=gpu,
            model_name="qwen2.5:3b-instruct",
            reserved_vram_mb=1024,
        )
    planner = ConstrainedPlanner(
        _make_registry(),
        lambda *a, **kw: _make_valid_plan_json("Echo hello"),
        gpu_manager=gpu,
        model_name="qwen2.5:3b-instruct",
        reserved_vram_mb=1024,
        readiness_probe=lambda model, stop_check=None: True,
    )
    assert planner.model_name == "qwen2.5:3b-instruct"


# 7. Epoch invalidation rejects stale observation before proposal creation
def test_stale_vram_epoch_rejected_before_proposal():
    gpu = GpuLeaseManager(max_reserved_vram_mb=4608)
    snapshot = _make_som_snapshot("obs-epoch-1")
    obs_epoch = gpu.vram_epoch

    # Simulate a model load/unload transition after the observation was captured.
    with gpu.acquire("other", "planner", requested_vram_mb=1024, model_name="qwen2.5:3b-instruct") as lease:
        gpu.transition_to_loading("qwen2.5:3b-instruct", lease=lease)
    assert gpu.vram_epoch > obs_epoch

    selector = LocalVisionCandidateSelector(
        lambda *a, **kw: json.dumps({
            "action": "click_control",
            "candidate_id": 1,
            "observation_id": snapshot.observation_id,
            "fingerprint": snapshot.fingerprint,
        }),
        model_name="qwen2.5-vl:3b",
        gpu_manager=gpu,
        reserved_vram_mb=1024,
    )
    with pytest.raises(VisionSelectionError, match="stale VRAM epoch"):
        selector.select(
            "Click Save",
            _dummy_frame(),
            snapshot,
            observation_vram_epoch=obs_epoch,
        )

    with pytest.raises(GpuStaleEpochError):
        gpu.check_epoch(obs_epoch)


# 8. Cancellation during load, generation, and unload
def test_cancellation_during_load_and_generation_still_releases_lease():
    class _Cancelled(RuntimeError):
        pass

    gpu = GpuLeaseManager(max_reserved_vram_mb=4608)
    unloaded = {"count": 0}

    def cancel_on_probe(model, stop_check=None):
        raise _Cancelled("stopped during load")

    planner = ConstrainedPlanner(
        _make_registry(),
        lambda *a, **kw: _make_valid_plan_json("Echo hello"),
        gpu_manager=gpu,
        model_name="qwen2.5:3b-instruct",
        reserved_vram_mb=1024,
        readiness_probe=cancel_on_probe,
        unloader=lambda model: unloaded.__setitem__("count", unloaded["count"] + 1) or True,
    )
    with pytest.raises(_Cancelled):
        planner.propose("Echo hello", task_id="cancel-load")
    assert unloaded["count"] == 1
    assert gpu.active_lease is None
    assert gpu.lifecycle_state == ModelLifecycleState.UNLOADED

    def cancel_on_generate(prompt, *, task_id=None, stop_check=None, max_tokens=1024):
        raise _Cancelled("stopped during generate")

    planner2 = ConstrainedPlanner(
        _make_registry(),
        cancel_on_generate,
        gpu_manager=gpu,
        model_name="qwen2.5:3b-instruct",
        reserved_vram_mb=1024,
        readiness_probe=lambda model, stop_check=None: True,
        unloader=lambda model: unloaded.__setitem__("count", unloaded["count"] + 1) or True,
    )
    with pytest.raises(_Cancelled):
        planner2.propose("Echo hello", task_id="cancel-gen")
    assert unloaded["count"] == 2
    assert gpu.active_lease is None
    assert gpu.lifecycle_state == ModelLifecycleState.UNLOADED


# 9. VRAM free/total validation and missing nvidia-smi
def test_vram_measurement_validation_and_missing_nvidia_smi():
    m = VramMeasurement(free_mb=4096, total_mb=6144)
    assert m.free_mb == 4096 and m.total_mb == 6144 and m.measured is True

    with pytest.raises(GpuUnavailableError):
        VramMeasurement(free_mb=7000, total_mb=6144)
    with pytest.raises(GpuUnavailableError):
        VramMeasurement(free_mb=-1, total_mb=6144)
    with pytest.raises(GpuUnavailableError):
        VramMeasurement(free_mb=0, total_mb=0)

    with patch("shutil.which", return_value=None):
        assert optional_nvidia_smi_measurement_probe() is None
        with pytest.raises(GpuUnavailableError):
            nvidia_smi_vram_measurement()

    fake_completed = SimpleNamespace(returncode=0, stdout="4200, 6144\n", stderr="")
    with patch("subprocess.run", return_value=fake_completed):
        parsed = nvidia_smi_vram_measurement(executable="/usr/bin/nvidia-smi")
        assert parsed == VramMeasurement(free_mb=4200, total_mb=6144, measured=True)

    gpu = GpuLeaseManager(max_reserved_vram_mb=4608, vram_probe=None)
    with gpu.acquire("no-probe", "planner", requested_vram_mb=1024, model_name="m1"):
        assert gpu.last_vram_measurement is None


# 10. Production composition shares one exact GpuLeaseManager instance
def test_build_v4_session_shares_single_gpu_manager_and_uses_measurement_probe(tmp_path):
    from config import AppConfig
    from orchestrator.app import build_v4_session
    from safety import PrivacyMode

    config = AppConfig(privacy_mode=PrivacyMode.PRIVATE, ollama_model="qwen2.5:3b-instruct")
    fake_probe = lambda: VramMeasurement(free_mb=4096, total_mb=6144, measured=True)

    with patch("orchestrator.app.optional_nvidia_smi_measurement_probe", return_value=fake_probe):
        session = build_v4_session(
            config=config,
            database_path=tmp_path / "test.db",
            workspace_root=tmp_path / "ws",
            ollama_generate=lambda *a, **kw: _make_valid_plan_json("Echo hello"),
            readiness_probe=lambda model, stop_check=None: True,
        )

    assert session.gpu_manager is not None
    assert session.executor.gpu_manager is session.gpu_manager
    assert session.planner.gpu_manager is session.gpu_manager
    assert session.gpu_manager.vram_probe is fake_probe
    session.close()
