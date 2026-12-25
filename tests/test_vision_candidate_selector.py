import json

import numpy as np
import pytest

from orchestrator.gpu import GpuLeaseManager
from orchestrator.perception.coordinate_transform import CoordinateTransform
from orchestrator.perception.som import build_som_snapshot
from orchestrator.vision import (
    LocalVisionCandidateSelector,
    VisionSelectionError,
)


def _snapshot(*, control_type="Button", label="Save", sensitive=False, now=None):
    transform = CoordinateTransform(
        crop_origin=(0, 0),
        crop_size=(100, 100),
        window_rect=(0, 0, 100, 100),
        virtual_screen_rect=(0, 0, 500, 500),
    )
    return build_som_snapshot(
        observation_id="obs-vision-1",
        scope="123:456",
        transform=transform,
        uia_elements=[{
            "name": label,
            "control_type": control_type,
            "automation_id": "control-1",
            "visible": True,
            "enabled": True,
            "sensitive": sensitive,
            "bounds": [10, 10, 60, 40],
        }],
        ttl_seconds=30,
        now=now or __import__("time").monotonic,
    )


def _response(snapshot, action, candidate_id=1, **extra):
    return json.dumps({
        "action": action,
        "candidate_id": candidate_id,
        "observation_id": snapshot.observation_id,
        "fingerprint": snapshot.fingerprint,
        **extra,
    })


def test_selector_uses_one_gpu_lease_and_returns_observation_bound_click():
    snapshot = _snapshot()
    calls = []
    manager = GpuLeaseManager(max_reserved_vram_mb=4608)

    def generate(prompt, image_bytes, **kwargs):
        calls.append((prompt, image_bytes, kwargs))
        return _response(snapshot, "click_control")

    selector = LocalVisionCandidateSelector(
        generate, model_name="qwen2.5vl:3b", gpu_manager=manager,
        reserved_vram_mb=4096,
    )
    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    selection = selector.select("Click Save", frame, snapshot)

    assert selection is not None
    assert selection.action_type == "click_control"
    assert selection.candidate.label == "Save"
    assert selection.candidate.automation_id == "control-1"
    assert selection.candidate.actionable is True
    assert len(calls) == 1
    assert calls[0][1].startswith(b"\xff\xd8\xff")
    assert calls[0][2]["model"] == "qwen2.5vl:3b"
    assert manager.active_lease is None


def test_selector_only_allows_exact_objective_text_into_an_edit_candidate():
    snapshot = _snapshot(control_type="Edit", label="Search")
    selector = LocalVisionCandidateSelector(
        lambda prompt, image, **kwargs: _response(
            snapshot, "type_text", text="hello",
        ),
        model_name="vision-model",
        gpu_manager=GpuLeaseManager(),
    )
    selection = selector.select(
        "Enter hello in Search",
        np.zeros((100, 100, 3), dtype=np.uint8),
        snapshot,
    )
    assert selection.action_type == "type_text"
    assert selection.text_value == "hello"
    assert "hello" not in repr(selection)


def test_selector_rejects_model_text_not_present_in_user_objective():
    snapshot = _snapshot(control_type="Edit", label="Search")
    selector = LocalVisionCandidateSelector(
        lambda prompt, image, **kwargs: _response(
            snapshot, "type_text", text="invented password",
        ),
        model_name="vision-model",
        gpu_manager=GpuLeaseManager(),
    )
    with pytest.raises(VisionSelectionError, match="exact substring"):
        selector.select(
            "Enter the user's name in Search",
            np.zeros((100, 100, 3), dtype=np.uint8),
            snapshot,
        )


def test_selector_rejects_ambiguous_duplicate_label_uia_candidates():
    transform = CoordinateTransform(
        crop_origin=(0, 0),
        crop_size=(100, 100),
        window_rect=(0, 0, 100, 100),
        virtual_screen_rect=(0, 0, 500, 500),
    )
    snapshot = build_som_snapshot(
        observation_id="obs-duplicates",
        scope="123:456",
        transform=transform,
        uia_elements=[
            {"name":"Save","control_type":"Button","automation_id":"save-a",
             "visible":True,"enabled":True,"sensitive":False,"bounds":[1,1,30,30]},
            {"name":"Save","control_type":"Button","automation_id":"save-b",
             "visible":True,"enabled":True,"sensitive":False,"bounds":[40,40,80,80]},
        ],
    )
    assert len(snapshot.candidates) == 2
    assert all(candidate.actionable is False for candidate in snapshot.candidates)

    selector = LocalVisionCandidateSelector(
        lambda prompt, image, **kwargs: _response(snapshot, "click_control", 1),
        model_name="vision-model", gpu_manager=GpuLeaseManager(),
    )
    with pytest.raises(VisionSelectionError, match="not actionable"):
        selector.select("Click Save",np.zeros((100,100,3),dtype=np.uint8),snapshot)


def test_selector_rejects_cross_observation_and_duplicate_json_keys():
    snapshot = _snapshot()
    invalid = [
        json.dumps({
            "action":"click_control","candidate_id":1,
            "observation_id":"other","fingerprint":snapshot.fingerprint,
        }),
        '{"action":"click_control","action":"type_text","candidate_id":1,'
        f'"observation_id":"{snapshot.observation_id}","fingerprint":"{snapshot.fingerprint}"'+'}',
    ]
    for result in invalid:
        selector=LocalVisionCandidateSelector(
            lambda prompt,image,**kwargs:result,
            model_name="vision-model",gpu_manager=GpuLeaseManager(),
        )
        with pytest.raises(VisionSelectionError):
            selector.select("Click Save",np.zeros((100,100,3),dtype=np.uint8),snapshot)


def test_selector_rejects_bad_image_and_requires_explicit_model_name():
    snapshot=_snapshot()
    selector=LocalVisionCandidateSelector(
        lambda *args,**kwargs:"{}",
        model_name="vision-model",gpu_manager=GpuLeaseManager(),
    )
    with pytest.raises(VisionSelectionError,match="BGR crop"):
        selector.select("Click Save",b"bad-image",snapshot)
    with pytest.raises(VisionSelectionError,match="OLLAMA_VISION_MODEL"):
        LocalVisionCandidateSelector(
            lambda *args,**kwargs:"{}",
            model_name="",gpu_manager=GpuLeaseManager(),
        )



def test_selector_propagates_task_cancellation_during_local_generation():
    from orchestrator.runtime_control import RuntimeControlError, TaskController

    snapshot = _snapshot()
    controller = TaskController("Click Save")

    def generate(prompt, image, **kwargs):
        controller.cancel("stop_during_vision")
        kwargs["stop_check"]()
        raise AssertionError("cancelled generation must not continue")

    selector = LocalVisionCandidateSelector(
        generate,
        model_name="vision-model",
        gpu_manager=GpuLeaseManager(),
        stop_check=controller.check,
    )
    with pytest.raises(RuntimeControlError, match="cancellation requested"):
        selector.select(
            "Click Save",
            np.zeros((100, 100, 3), dtype=np.uint8),
            snapshot,
        )
