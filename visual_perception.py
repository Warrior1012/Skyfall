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

from desktop_automation import DesktopAutomationError, observe_active_window_for_hybrid
from orchestrator.perception.capture import CaptureRequest, observe_desktop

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
    """Capture one pinned, privacy-gated window and combine OCR with fresh UIA metadata.

    The typed capture contract performs UIA -> exact-HWND crop -> UIA verification.
    OCR/OpenCV remain read-only hints. No frame or OCR data is persisted here.
    """
    if frame_gate is not None and not isinstance(frame_gate, FrameGate):
        raise DesktopAutomationError("frame_gate must be a FrameGate instance.")
    if type(force_full) is not bool:
        raise DesktopAutomationError("force_full must be a boolean.")
    if type(include_grounding) is not bool or type(include_som_overlay) is not bool:
        raise DesktopAutomationError("Grounding and overlay options must be booleans.")
    if include_som_overlay and not include_grounding:
        raise DesktopAutomationError("include_som_overlay requires include_grounding=True.")
    if type(max_ui_elements) is not int or not 1 <= max_ui_elements <= 120:
        raise DesktopAutomationError("UIA element limit must be between 1 and 120.")
    if stop_check:
        stop_check()

    scoped = None
    try:
        scoped = observe_desktop(
            safety_gate,
            CaptureRequest(
                target=target,
                include_frame=True,
                max_elements=min(max_ui_elements, 80),
                ttl_seconds=5.0,
            ),
            stop_check=stop_check,
        )
        observation = scoped.observation
        frame = scoped.frame
        transform = scoped.transform
        if frame is None or transform is None:
            raise DesktopAutomationError("Typed capture did not return a verified in-memory frame.")
        if not scoped.is_fresh():
            raise DesktopAutomationError("Scoped desktop observation expired before analysis.")

        window = {
            "process_id": observation.window.pid,
            "hwnd": observation.window.handle,
            "process_name": observation.window.process_name,
            "title_sha256": observation.window.title_sha256,
        }
        frame_change = None
        if frame_gate is not None:
            if force_full:
                frame_gate.reset()
            frame_change = frame_gate.feed(frame, scope=observation.window.window_id)
        origin = transform.crop_origin
        if frame_change is not None and frame_change.kind == "unchanged":
            # Do not replay cached OCR strings: they may contain sensitive data.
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

        # Re-read the bounded, password-aware UIA tree after OCR/OpenCV work.
        # Any scope/fingerprint drift means the crop and hints no longer refer
        # to the same desktop state, so reject the complete analysis.
        observed_target = f"hwnd:{observation.window.handle}"
        hybrid_ui = observe_active_window_for_hybrid(
            safety_gate,
            target=observed_target,
            max_elements=min(max_ui_elements, 80),
            stop_check=stop_check,
        )
        fresh_window = hybrid_ui.get("window") or {}
        if (
            fresh_window.get("process_id") != observation.window.pid
            or fresh_window.get("hwnd") != observation.window.handle
            or str(fresh_window.get("process_name") or "").casefold()
               != observation.window.process_name.casefold()
            or hybrid_ui.get("uia_fingerprint") != observation.host_fingerprint
        ):
            raise DesktopAutomationError(
                "UIA identity or control tree changed during visual analysis; evidence discarded."
            )
        if not scoped.is_fresh():
            raise DesktopAutomationError("Scoped desktop observation expired during visual analysis.")

        ui_elements = hybrid_ui.get("elements", [])
        ui = {
            "elements": ui_elements,
            "element_count": len(ui_elements),
            "fingerprint": hybrid_ui["uia_fingerprint"],
        }
        grounding = None
        som_overlay = None
        if include_grounding:
            try:
                snapshot = build_som_snapshot(
                    observation_id=observation.observation_id,
                    scope=observation.window.window_id,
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
                raise DesktopAutomationError(
                    f"Visual grounding failed closed ({type(exc).__name__})."
                ) from None

        result = {
            "window": window,
            "capture": {
                "width": int(frame.shape[1]),
                "height": int(frame.shape[0]),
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
        if scoped is not None:
            scoped.release()
            scoped = None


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
