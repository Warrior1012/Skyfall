import hashlib

import numpy as np
import pytest

import visual_perception
from desktop_automation import DesktopAutomationError


class _Gate:
    def get_blocklist(self):
        return []


def _grounding_capture():
    return {
        "window": {
            "process_id": 123, "hwnd": 456,
            "process_name": "notepad.exe", "title": "Untitled - Notepad",
        },
        "width": 160,
        "height": 120,
        "stored": False,
        "cropped": True,
        "frame_origin": [0, 0],
        "window_bounds": [0, 0, 160, 120],
        "virtual_screen_bounds": [0, 0, 500, 500],
        "dpi_scale": [1.0, 1.0],
    }


def _install_capture(monkeypatch, frame):
    capture = _grounding_capture()
    capture["width"] = int(frame.shape[1])
    capture["height"] = int(frame.shape[0])
    capture["window_bounds"] = [0, 0, max(160, int(frame.shape[1])), max(120, int(frame.shape[0]))]
    title_hash = hashlib.sha256(capture["window"]["title"].casefold().encode("utf-8")).hexdigest()
    raw_window = {
        "process_id": 123, "hwnd": 456, "process_name": "notepad.exe",
        "title_sha256": title_hash,
    }
    import orchestrator.perception.capture as capture_module
    monkeypatch.setattr(
        capture_module, "_observe_raw",
        lambda *_a, **_k: {
            "window": raw_window, "elements": [], "uia_fingerprint": "a" * 64,
            "source": "uia",
        },
    )
    monkeypatch.setattr(
        capture_module, "_capture_raw",
        lambda *_a, **_k: (frame.copy(), capture),
    )
    return raw_window


def test_analyze_screen_can_return_som_prompt_payload_and_overlay(monkeypatch):
    frame = np.zeros((120, 160, 3), dtype=np.uint8)
    raw_window = _install_capture(monkeypatch, frame)
    monkeypatch.setattr(
        visual_perception, "recognize_text",
        lambda *args, **kwargs: {
            "texts": [{"text": "Save", "confidence": 0.99, "bounds": [10, 10, 50, 40]}],
            "text_count": 1,
        },
    )
    monkeypatch.setattr(
        visual_perception, "detect_visual_controls",
        lambda *args, **kwargs: {
            "candidates": [{"kind": "button_shape", "heuristic_score": 0.8,
                            "bounds": [60, 60, 110, 95]}],
            "candidate_count": 1,
        },
    )
    monkeypatch.setattr(
        visual_perception, "observe_active_window_for_hybrid",
        lambda *args, **kwargs: {
            "window": raw_window,
            "elements": [{
                "name": "Save", "control_type": "Button", "automation_id": "save",
                "visible": True, "enabled": True, "sensitive": False,
                "bounds": [10, 10, 50, 40],
            }],
            "uia_fingerprint": "a" * 64,
        },
    )

    result = visual_perception.analyze_screen(
        _Gate(), include_grounding=True, include_som_overlay=True,
    )

    assert result["grounding"]["snapshot"]["persistence"] == "memory_only"
    candidates = result["grounding"]["prompt_payload"]["candidates"]
    assert candidates[0]["candidate_id"] == 1
    assert candidates[0]["source"] == "uia"
    assert candidates[0]["actionable"] is True
    assert "frame_bounds" not in candidates[0]
    assert result["som_overlay"].shape == frame.shape
    assert np.array_equal(frame, np.zeros_like(frame))


def test_analyze_screen_refuses_invalid_capture_geometry_before_ocr(monkeypatch):
    from orchestrator.perception.capture import CaptureContractError

    frame = np.zeros((10, 10, 3), dtype=np.uint8)
    raw_window = _install_capture(monkeypatch, frame)
    invalid_capture = _grounding_capture()
    invalid_capture["width"] = int(frame.shape[1])
    invalid_capture["height"] = int(frame.shape[0])
    invalid_capture["window_bounds"] = [0, 0, 10, 10]
    invalid_capture.pop("window_bounds")
    import orchestrator.perception.capture as capture_module
    monkeypatch.setattr(
        capture_module, "_capture_raw",
        lambda *_a, **_k: (frame.copy(), invalid_capture),
    )
    ocr_calls = []
    monkeypatch.setattr(
        visual_perception, "recognize_text",
        lambda *_a, **_k: ocr_calls.append(True) or {"texts": [], "text_count": 0},
    )

    with pytest.raises(CaptureContractError, match="observation/capture failed"):
        visual_perception.analyze_screen(_Gate(), include_grounding=True)
    assert ocr_calls == []


def test_analyze_screen_rejects_uia_drift_after_ocr(monkeypatch):
    frame = np.zeros((10, 10, 3), dtype=np.uint8)
    raw_window = _install_capture(monkeypatch, frame)
    monkeypatch.setattr(
        visual_perception, "observe_active_window_for_hybrid",
        lambda *_a, **_k: {
            "window": raw_window,
            "elements": [],
            "uia_fingerprint": "b" * 64,
        },
    )
    with pytest.raises(DesktopAutomationError, match="control tree changed during visual analysis"):
        visual_perception.analyze_screen(_Gate())


def test_som_overlay_option_requires_grounding():
    with pytest.raises(DesktopAutomationError, match="requires include_grounding"):
        visual_perception.analyze_screen(_Gate(), include_som_overlay=True)
