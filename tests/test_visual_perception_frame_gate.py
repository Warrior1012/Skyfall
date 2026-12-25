import hashlib

import numpy as np

import visual_perception
from orchestrator.perception.frame_gate import FrameGate


class _Gate:
    def get_blocklist(self):
        return []


def _capture():
    return {
        "window": {
            "process_id": 123, "hwnd": 456, "process_name": "notepad.exe",
            "title": "Untitled - Notepad",
        },
        "width": 160, "height": 120, "stored": False, "cropped": True,
        "frame_origin": [0, 0], "window_bounds": [0, 0, 160, 120],
        "virtual_screen_bounds": [0, 0, 500, 500], "dpi_scale": [1.0, 1.0],
    }


def _install_capture(monkeypatch, frame):
    capture = _capture()
    title_hash = hashlib.sha256(capture["window"]["title"].casefold().encode("utf-8")).hexdigest()
    raw = {
        "window": {
            "process_id": 123, "hwnd": 456, "process_name": "notepad.exe",
            "title_sha256": title_hash,
        },
        "elements": [],
        "uia_fingerprint": "a" * 64,
        "source": "uia",
    }
    monkeypatch.setattr(visual_perception, "_observe_raw", lambda *_a, **_k: raw)
    monkeypatch.setattr(visual_perception, "_capture_raw", lambda *_a, **_k: (frame.copy(), capture))
    monkeypatch.setattr(
        visual_perception, "observe_active_window_for_hybrid",
        lambda *_a, **_k: {
            "window": raw["window"], "elements": raw["elements"],
            "uia_fingerprint": raw["uia_fingerprint"],
        },
    )


def test_unchanged_frame_skips_ocr_and_opencv_but_refreshes_uia(monkeypatch):
    frame = np.zeros((120, 160, 3), dtype=np.uint8)
    _install_capture(monkeypatch, frame)

    calls = {"ocr": 0, "visual": 0, "uia": 0}

    def recognize(*args, **kwargs):
        calls["ocr"] += 1
        return {"texts": [], "text_count": 0}

    def detect(*args, **kwargs):
        calls["visual"] += 1
        return {"candidates": [], "candidate_count": 0}

    def observe(*args, **kwargs):
        calls["uia"] += 1
        return {"elements": [], "element_count": 0, "fingerprint": "fresh"}

    monkeypatch.setattr(visual_perception, "recognize_text", recognize)
    monkeypatch.setattr(visual_perception, "detect_visual_controls", detect)
    monkeypatch.setattr(visual_perception, "observe_active_window", observe)

    gate = FrameGate()
    first = visual_perception.analyze_screen(_Gate(), frame_gate=gate)
    second = visual_perception.analyze_screen(_Gate(), frame_gate=gate)

    assert first["frame_change"]["kind"] == "full"
    assert second["frame_change"]["kind"] == "unchanged"
    assert second["ocr"]["skipped"] is True
    assert second["visual"]["skipped"] is True
    assert calls == {"ocr": 1, "visual": 1, "uia": 2}


def test_force_full_reanalysis_runs_ocr_after_unchanged_frame(monkeypatch):
    frame = np.zeros((120, 160, 3), dtype=np.uint8)
    _install_capture(monkeypatch, frame)
    calls = {"ocr": 0}
    monkeypatch.setattr(
        visual_perception, "recognize_text",
        lambda *args, **kwargs: calls.__setitem__("ocr", calls["ocr"] + 1) or {
            "texts": [], "text_count": 0,
        },
    )
    monkeypatch.setattr(
        visual_perception, "detect_visual_controls",
        lambda *args, **kwargs: {"candidates": [], "candidate_count": 0},
    )
    # UIA revalidation is provided by _install_capture().

    gate = FrameGate()
    visual_perception.analyze_screen(_Gate(), frame_gate=gate)
    skipped = visual_perception.analyze_screen(_Gate(), frame_gate=gate)
    forced = visual_perception.analyze_screen(_Gate(), frame_gate=gate, force_full=True)

    assert skipped["frame_change"]["kind"] == "unchanged"
    assert forced["frame_change"]["kind"] == "full"
    assert calls["ocr"] == 2


def test_failed_analysis_resets_frame_gate_for_next_attempt(monkeypatch):
    frame = np.zeros((120, 160, 3), dtype=np.uint8)
    _install_capture(monkeypatch, frame)
    calls = {"ocr": 0}

    def recognize(*args, **kwargs):
        calls["ocr"] += 1
        if calls["ocr"] == 1:
            raise RuntimeError("synthetic OCR failure")
        return {"texts": [], "text_count": 0}

    monkeypatch.setattr(visual_perception, "recognize_text", recognize)
    monkeypatch.setattr(
        visual_perception, "detect_visual_controls",
        lambda *args, **kwargs: {"candidates": [], "candidate_count": 0},
    )
    # UIA revalidation is provided by _install_capture().

    gate = FrameGate()
    import pytest
    with pytest.raises(RuntimeError, match="synthetic OCR failure"):
        visual_perception.analyze_screen(_Gate(), frame_gate=gate)

    retry = visual_perception.analyze_screen(_Gate(), frame_gate=gate)
    assert retry["frame_change"]["kind"] == "full"
    assert calls["ocr"] == 2
