"""Local, heuristic visual candidate detection for desktop controls.

This is geometry/edge analysis, not a trained object detector. Results are
candidate regions with heuristic scores, never semantic button/icon labels.
Frames are processed in memory and are not persisted or sent to a provider.
"""
from __future__ import annotations

import cv2
import numpy as np

from desktop_automation import DesktopAutomationError


def detect_visual_controls(frame, *, origin=(0, 0), max_candidates=80):
    """Find plausible bordered controls and compact icon regions in a BGR frame."""
    if frame is None or not isinstance(frame, np.ndarray) or frame.size == 0:
        raise DesktopAutomationError("A non-empty frame is required for visual detection.")
    if frame.ndim != 3 or frame.shape[2] != 3:
        raise DesktopAutomationError("Visual detection expects a three-channel BGR frame.")
    if isinstance(max_candidates, bool) or not isinstance(max_candidates, int) or not 1 <= max_candidates <= 200:
        raise DesktopAutomationError("max_candidates must be an integer from 1 to 200.")

    height, width = frame.shape[:2]
    if width < 24 or height < 24:
        return {"candidates": [], "candidate_count": 0,
                "engine": "OpenCV geometry heuristic",
                "score_type": "heuristic_not_probability"}

    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    gray = cv2.GaussianBlur(gray, (3, 3), 0)
    edges = cv2.Canny(gray, 45, 135)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    closed = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel, iterations=2)
    contours, _ = cv2.findContours(closed, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)

    ox, oy = int(origin[0]), int(origin[1])
    image_area = float(width * height)
    raw = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        area = w * h
        if w < 16 or h < 14 or area > image_area * 0.22:
            continue
        if w > width * 0.92 or h > height * 0.92:
            continue
        aspect = w / float(h)
        if not 0.45 <= aspect <= 9.0:
            continue
        contour_area = abs(float(cv2.contourArea(contour)))
        rectangularity = min(1.0, contour_area / max(1.0, float(area)))
        if rectangularity < 0.18:
            continue
        roi_edges = edges[y:y + h, x:x + w]
        edge_density = float(np.count_nonzero(roi_edges)) / max(1, area)
        if edge_density < 0.025:
            continue

        compact = 0.65 <= aspect <= 1.55 and 16 <= w <= 100 and 14 <= h <= 100
        kind = "compact_icon_region_candidate" if compact else "rectangular_control_region_candidate"
        # A ranking heuristic only; explicitly not a calibrated probability.
        score = min(0.95, 0.30 + 0.38 * rectangularity + 0.32 * min(1.0, edge_density * 3.0))
        raw.append({
            "kind": kind,
            "bounds": [x + ox, y + oy, x + w + ox, y + h + oy],
            "center": [x + w // 2 + ox, y + h // 2 + oy],
            "width": w,
            "height": h,
            "heuristic_score": round(score, 3),
        })

    # Prefer the best-scoring region when nested contours describe the same control.
    raw.sort(key=lambda item: (item["heuristic_score"], item["width"] * item["height"]), reverse=True)
    selected = []
    for candidate in raw:
        x1, y1, x2, y2 = candidate["bounds"]
        duplicate = False
        for existing in selected:
            a1, b1, a2, b2 = existing["bounds"]
            ix1, iy1, ix2, iy2 = max(x1, a1), max(y1, b1), min(x2, a2), min(y2, b2)
            intersection = max(0, ix2 - ix1) * max(0, iy2 - iy1)
            union = (x2 - x1) * (y2 - y1) + (a2 - a1) * (b2 - b1) - intersection
            if union and intersection / union >= 0.78:
                duplicate = True
                break
        if not duplicate:
            selected.append(candidate)
        if len(selected) >= max_candidates:
            break

    return {
        "candidates": selected,
        "candidate_count": len(selected),
        "engine": "OpenCV geometry heuristic",
        "score_type": "heuristic_not_probability",
        "limitations": [
            "Candidates are geometric regions, not confirmed buttons or icons.",
            "Text, borders, cards, and decorative shapes can produce false positives.",
            "Icon meaning and control actionability are not inferred.",
        ],
    }
