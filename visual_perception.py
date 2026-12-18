"""Offline screen perception: OCR text regions and grounded UIA metadata.

No screenshot is written to disk and no cloud/model-provider call is made here.
"""
from __future__ import annotations

import threading

import numpy as np

from visual_control_detection import detect_visual_controls

from desktop_automation import (
    DesktopAutomationError,
    capture_screen,
    observe_active_window,
)

_OCR_ENGINE = None
_OCR_LOCK = threading.RLock()


def _get_ocr_engine():
    """Load the bundled RapidOCR models lazily; ONNX Runtime CPU stays local."""
    global _OCR_ENGINE
    with _OCR_LOCK:
        if _OCR_ENGINE is None:
            try:
                from rapidocr import RapidOCR
                _OCR_ENGINE = RapidOCR()
            except Exception as exc:
                raise DesktopAutomationError(
                    "Offline OCR is unavailable. Install requirements.txt, including "
                    "rapidocr and onnxruntime, then retry."
                ) from exc
        return _OCR_ENGINE


def recognize_text(frame, *, origin=(0, 0), min_confidence=0.45, max_regions=120):
    """Recognize text in an in-memory BGR frame and return desktop-coordinate boxes."""
    if frame is None or not isinstance(frame, np.ndarray) or frame.size == 0:
        raise DesktopAutomationError("A non-empty captured frame is required for OCR.")
    if frame.ndim != 3 or frame.shape[2] != 3:
        raise DesktopAutomationError("OCR expects a three-channel BGR frame.")

    try:
        result = _get_ocr_engine()(frame)
    except DesktopAutomationError:
        raise
    except Exception as exc:
        raise DesktopAutomationError(f"Offline OCR failed ({type(exc).__name__}).") from exc

    boxes = getattr(result, "boxes", None)
    texts = getattr(result, "txts", None)
    scores = getattr(result, "scores", None)
    if boxes is None or texts is None or scores is None:
        return {"texts": [], "text_count": 0, "engine": "RapidOCR/ONNX Runtime CPU"}

    ox, oy = int(origin[0]), int(origin[1])
    items = []
    for polygon, text, score in zip(boxes, texts, scores):
        cleaned = str(text or "").strip()
        confidence = float(score)
        if not cleaned or confidence < float(min_confidence):
            continue
        points = np.asarray(polygon, dtype=float).reshape(-1, 2)
        if points.size == 0:
            continue
        left = int(np.floor(points[:, 0].min())) + ox
        top = int(np.floor(points[:, 1].min())) + oy
        right = int(np.ceil(points[:, 0].max())) + ox
        bottom = int(np.ceil(points[:, 1].max())) + oy
        items.append({
            "text": cleaned,
            "confidence": round(confidence, 4),
            "bounds": [left, top, right, bottom],
            "center": [(left + right) // 2, (top + bottom) // 2],
        })
        if len(items) >= max(1, min(int(max_regions), 300)):
            break

    return {
        "texts": items,
        "text_count": len(items),
        "engine": "RapidOCR/ONNX Runtime CPU",
    }


def analyze_screen(safety_gate, *, target=None, stop_check=None,
                   min_confidence=0.45, max_text_regions=120,
                   max_ui_elements=120, max_visual_candidates=80):
    """Capture one privacy-approved window and combine OCR with UIA metadata.

    The image remains in memory only. OCR text is returned to the CLI but should
    not be persisted in task logs because it may contain sensitive user content.
    """
    if stop_check:
        stop_check()
    frame, capture = capture_screen(
        safety_gate, target=target, stop_check=stop_check
    )
    try:
        if stop_check:
            stop_check()
        origin = capture.get("frame_origin", (0, 0))
        ocr = recognize_text(
            frame, origin=origin, min_confidence=min_confidence,
            max_regions=max_text_regions,
        )
        if stop_check:
            stop_check()
        visual = detect_visual_controls(
            frame, origin=origin, max_candidates=max_visual_candidates
        )
        if stop_check:
            stop_check()
        observed_target = target or f"hwnd:{capture['window']['hwnd']}"
        ui = observe_active_window(
            safety_gate, target=observed_target, max_elements=max_ui_elements,
            stop_check=stop_check,
        )
        return {
            "window": capture["window"],
            "capture": {
                "width": capture["width"],
                "height": capture["height"],
                "stored": False,
                "cropped": True,
            },
            "ocr": ocr,
            "visual": visual,
            "ui": {
                "elements": ui["elements"],
                "element_count": ui["element_count"],
                "fingerprint": ui["fingerprint"],
            },
            "limitations": [
                "OCR detects visible text, not its meaning.",
                "UIA coverage depends on what the target application exposes.",
                "Visual regions use geometry heuristics; they are not semantic button/icon detections.",
                "No autonomous planner is enabled.",
            ],
        }
    finally:
        del frame



def expected_text_present(observation, expected_text):
    """Check an explicit postcondition against OCR output without persisting the text."""
    expected = " ".join(str(expected_text or "").casefold().split())
    if not expected:
        return False
    lines = observation.get("ocr", {}).get("texts", [])
    observed = " ".join(
        " ".join(str(item.get("text", "")).casefold().split())
        for item in lines
    )
    return expected in observed
