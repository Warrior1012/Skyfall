"""Offline screen perception: OCR text regions and grounded UIA metadata.

No screenshot is written to disk and no cloud/model-provider call is made here.
"""
from __future__ import annotations

import threading
from uuid import uuid4

import numpy as np

from visual_control_detection import detect_visual_controls
from orchestrator.perception.coordinate_transform import CoordinateTransform, CoordinateTransformError
from orchestrator.perception.frame_gate import FrameGate
from orchestrator.perception.som import GroundingError, build_som_snapshot, render_som_overlay

from desktop_automation import (
    DesktopAutomationError,
    capture_screen,
    observe_active_window,
    observe_active_window_for_hybrid,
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
                   max_ui_elements=120, max_visual_candidates=80,
                   frame_gate: FrameGate | None = None, force_full: bool = False,
                   include_grounding: bool = False, include_som_overlay: bool = False):
    """Capture one privacy-approved window and combine OCR with UIA metadata.

    Frame-change gating is opt-in and session-scoped. When enabled, unchanged
    frames skip OCR/OpenCV work, but UIA is refreshed on every call. Callers
    must reset the gate after input or any event requiring guaranteed re-analysis.
    """
    if frame_gate is not None and not isinstance(frame_gate, FrameGate):
        raise DesktopAutomationError("frame_gate must be a FrameGate instance.")
    if type(force_full) is not bool:
        raise DesktopAutomationError("force_full must be a boolean.")
    if type(include_grounding) is not bool or type(include_som_overlay) is not bool:
        raise DesktopAutomationError("Grounding and overlay options must be booleans.")
    if include_som_overlay and not include_grounding:
        raise DesktopAutomationError("include_som_overlay requires include_grounding=True.")
    if stop_check:
        stop_check()
    frame, capture = capture_screen(
        safety_gate, target=target, stop_check=stop_check
    )
    try:
        if stop_check:
            stop_check()
        window = capture.get("window") or {}
        process_id, hwnd = window.get("process_id"), window.get("hwnd")
        frame_change = None
        if frame_gate is not None:
            if (
                type(process_id) is not int or process_id <= 0
                or type(hwnd) is not int or hwnd <= 0
            ):
                raise DesktopAutomationError(
                    "Frame-gated analysis requires a stable process/window identity."
                )
            if force_full:
                frame_gate.reset()
            frame_change = frame_gate.feed(frame, scope=f"{process_id}:{hwnd}")
        origin = capture.get("frame_origin", (0, 0))
        if frame_change is not None and frame_change.kind == "unchanged":
            # Do not replay cached OCR strings: they may contain sensitive data.
            # A fresh UIA tree is still requested below.
            ocr = {
                "texts": [], "text_count": 0,
                "engine": "RapidOCR/ONNX Runtime CPU", "skipped": True,
            }
            visual = {
                "candidates": [], "candidate_count": 0,
                "engine": "OpenCV geometry heuristic",
                "score_type": "heuristic_not_probability", "skipped": True,
            }
        else:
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
        observed_target = target
        if observed_target is None:
            hwnd_value = window.get("hwnd")
            if type(hwnd_value) is int and hwnd_value > 0:
                observed_target = f"hwnd:{hwnd_value}"

        grounding = None
        som_overlay = None
        if include_grounding:
            try:
                if (
                    type(process_id) is not int or process_id <= 0
                    or type(hwnd) is not int or hwnd <= 0
                ):
                    raise DesktopAutomationError(
                        "Visual grounding requires a stable process/window identity."
                    )
                transform = CoordinateTransform.from_capture(capture)
                hybrid_ui = observe_active_window_for_hybrid(
                    safety_gate, target=observed_target,
                    max_elements=min(max_ui_elements, 80),
                    stop_check=stop_check,
                )
                ui_elements = hybrid_ui["elements"]
                ui = {
                    "elements": ui_elements,
                    "element_count": len(ui_elements),
                    "fingerprint": hybrid_ui["uia_fingerprint"],
                }
                snapshot = build_som_snapshot(
                    observation_id=uuid4().hex,
                    scope=f"{process_id}:{hwnd}",
                    transform=transform,
                    uia_elements=ui_elements,
                    ocr_texts=ocr.get("texts", []),
                    visual_candidates=visual.get("candidates", []),
                )
                grounding = {
                    "transform": transform.as_dict(),
                    "snapshot": snapshot.as_dict(include_labels=False),
                    "prompt_payload": snapshot.prompt_payload(),
                }
                if include_som_overlay:
                    som_overlay = render_som_overlay(frame, snapshot)
            except (CoordinateTransformError, GroundingError) as exc:
                raise DesktopAutomationError(f"Visual grounding failed closed ({type(exc).__name__}).") from None
        else:
            ui = observe_active_window(
                safety_gate, target=observed_target, max_elements=max_ui_elements,
                stop_check=stop_check,
            )
        result = {
            "window": capture["window"],
            "capture": {
                "width": capture["width"],
                "height": capture["height"],
                "stored": False,
                "cropped": True,
            },
            "frame_change": frame_change.as_dict() if frame_change is not None else None,
            "ocr": ocr,
            "visual": visual,
            "ui": {
                "elements": ui["elements"],
                "element_count": ui["element_count"],
                "fingerprint": ui["fingerprint"],
            },
            "grounding": grounding,
            "limitations": [
                "OCR detects visible text, not its meaning.",
                "UIA coverage depends on what the target application exposes.",
                "Visual regions use geometry heuristics; they are not semantic button/icon detections.",
                "Frame gating is a compute optimization, not action evidence or authorization.",
                "No autonomous planner is enabled.",
                "Set-of-Mark candidates are observation-local; OCR/geometry boxes are not semantic controls.",
                "Visual candidate IDs require a matching observation ID and fingerprint; no coordinates are executable permissions.",
            ],
        }
        if som_overlay is not None:
            result["som_overlay"] = som_overlay
        return result
    except Exception:
        # A failed downstream analysis must not make the next request skip it.
        if frame_gate is not None:
            frame_gate.reset()
        raise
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
