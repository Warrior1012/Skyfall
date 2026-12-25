"""Ephemeral Set-of-Mark candidate grounding for local desktop vision.

Candidate IDs are valid only for one fresh observation. UIA candidates retain
accessibility semantics; OCR and geometry candidates are visual hints only.
This module never dispatches input or turns a visual box into authorization.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
import time
import unicodedata
from typing import Callable

import cv2
import numpy as np

from .coordinate_transform import CoordinateTransform, CoordinateTransformError


class GroundingError(RuntimeError):
    """A Set-of-Mark snapshot or candidate is invalid, stale, or ambiguous."""


_CLICKABLE = frozenset({
    "Button", "Hyperlink", "TabItem", "MenuItem", "CheckBox", "RadioButton",
})
_TEXT_ENTRY = frozenset({"Edit"})


@dataclass(frozen=True)
class GroundedCandidate:
    candidate_id: int
    source: str
    label: str | None = field(repr=False)
    control_type: str | None
    automation_id: str | None = field(repr=False)
    frame_bounds: tuple[int, int, int, int]
    desktop_bounds: tuple[int, int, int, int]
    quality_score: float
    score_type: str
    actionable: bool

    def as_dict(self, *, include_label: bool = True) -> dict:
        item = {
            "candidate_id": self.candidate_id,
            "source": self.source,
            "control_type": self.control_type,
            "frame_bounds": list(self.frame_bounds),
            "desktop_bounds": list(self.desktop_bounds),
            "quality_score": round(self.quality_score, 4),
            "score_type": self.score_type,
            "actionable": self.actionable,
        }
        if include_label:
            item["label"] = self.label
            item["automation_id"] = self.automation_id
        return item


@dataclass(frozen=True, repr=False)
class SomSnapshot:
    observation_id: str
    scope: str
    observed_monotonic: float
    ttl_seconds: float
    candidates: tuple[GroundedCandidate, ...]
    fingerprint: str

    def __repr__(self) -> str:
        return (
            f"SomSnapshot(observation_id={self.observation_id!r}, "
            f"scope={self.scope!r}, candidates={len(self.candidates)})"
        )

    def is_fresh(self, *, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        age = current - self.observed_monotonic
        return 0 <= age < self.ttl_seconds

    def get_candidate(self, candidate_id: int, *, now: float | None = None) -> GroundedCandidate:
        if not self.is_fresh(now=now):
            raise GroundingError("Set-of-Mark candidate snapshot has expired.")
        if type(candidate_id) is not int:
            raise GroundingError("candidate_id must be an integer.")
        matches = [item for item in self.candidates if item.candidate_id == candidate_id]
        if len(matches) != 1:
            raise GroundingError("candidate_id is not present in this observation.")
        return matches[0]

    def prompt_payload(self) -> dict:
        """Return candidate descriptors bound to the observation that produced them."""
        return {
            "observation_id": self.observation_id,
            "fingerprint": self.fingerprint,
            "candidates": tuple(
                {
                    "candidate_id": item.candidate_id,
                    "source": item.source,
                    "label": item.label,
                    "control_type": item.control_type,
                    "actionable": item.actionable,
                }
                for item in self.candidates
            ),
        }

    def prompt_candidates(self) -> tuple[dict, ...]:
        """Return concise candidate descriptors without coordinates or raw pixels."""
        return self.prompt_payload()["candidates"]

    def resolve_selection(
        self, candidate_id: int, *, observation_id: str, fingerprint: str,
        now: float | None = None,
    ) -> GroundedCandidate:
        """Resolve only a candidate from the exact observation shown to the model."""
        if observation_id != self.observation_id or fingerprint != self.fingerprint:
            raise GroundingError("Visual candidate selection belongs to a different observation.")
        return self.get_candidate(candidate_id, now=now)

    def as_dict(self, *, include_labels: bool = False) -> dict:
        return {
            "observation_id": self.observation_id,
            "scope": self.scope,
            "observed_monotonic": self.observed_monotonic,
            "ttl_seconds": self.ttl_seconds,
            "fingerprint": self.fingerprint,
            "candidates": tuple(
                item.as_dict(include_label=include_labels) for item in self.candidates
            ),
            "persistence": "memory_only",
        }


def _bounds(value, name: str) -> tuple[int, int, int, int] | None:
    if not isinstance(value, (tuple, list)) or len(value) != 4:
        return None
    if any(type(part) is not int for part in value):
        return None
    left, top, right, bottom = value
    if right <= left or bottom <= top:
        return None
    return (left, top, right, bottom)


def _score(value, default: float, label: str) -> float:
    if value is None:
        return default
    if type(value) not in {int, float} or not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise GroundingError(f"{label} score must be finite and between 0 and 1.")
    return float(value)


def _iou(a, b) -> float:
    left, top = max(a[0], b[0]), max(a[1], b[1])
    right, bottom = min(a[2], b[2]), min(a[3], b[3])
    intersection = max(0, right - left) * max(0, bottom - top)
    if not intersection:
        return 0.0
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    union = area_a + area_b - intersection
    return intersection / union if union else 0.0


def build_som_snapshot(
    *,
    observation_id: str,
    scope: str,
    transform: CoordinateTransform,
    uia_elements: list[dict] | tuple[dict, ...] = (),
    ocr_texts: list[dict] | tuple[dict, ...] = (),
    visual_candidates: list[dict] | tuple[dict, ...] = (),
    ttl_seconds: float = 5.0,
    max_candidates: int = 80,
    now: Callable[[], float] = time.monotonic,
) -> SomSnapshot:
    """Build numbered candidates from UIA first, then OCR, then geometry hints."""
    if not isinstance(observation_id, str) or not observation_id or len(observation_id) > 128:
        raise GroundingError("observation_id must be a non-empty bounded identifier.")
    if not isinstance(scope, str) or not scope.strip() or len(scope) > 256:
        raise GroundingError("A bounded process/window scope is required.")
    if not isinstance(transform, CoordinateTransform):
        raise GroundingError("A validated CoordinateTransform is required.")
    if not isinstance(ttl_seconds, (int, float)) or not math.isfinite(ttl_seconds) or not 0.1 <= ttl_seconds <= 30:
        raise GroundingError("ttl_seconds must be between 0.1 and 30.")
    if type(max_candidates) is not int or not 1 <= max_candidates <= 200:
        raise GroundingError("max_candidates must be an integer from 1 to 200.")

    candidates: list[GroundedCandidate] = []

    def add(source, label, control_type, desktop_rect, quality, score_type, actionable, automation_id=None):
        if len(candidates) >= max_candidates:
            return
        frame_rect = transform.desktop_rect_to_frame(desktop_rect)
        if frame_rect is None:
            return
        try:
            mapped_desktop = transform.frame_rect_to_desktop(frame_rect)
        except CoordinateTransformError:
            return
        candidate_id = len(candidates) + 1
        candidates.append(GroundedCandidate(
            candidate_id=candidate_id,
            source=source,
            label=label,
            control_type=control_type,
            automation_id=automation_id,
            frame_bounds=frame_rect,
            desktop_bounds=mapped_desktop,
            quality_score=quality,
            score_type=score_type,
            actionable=bool(actionable),
        ))

    # Accessibility candidates are the only candidates with a trusted role.
    # Duplicate normalized labels are still displayed, but are not actionable:
    # build_evidence_proposal and human approval use unique UIA labels.
    normalized_counts = {}
    for item in uia_elements:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            key = " ".join(unicodedata.normalize("NFKC", item["name"]).split()).casefold()
            if key:
                normalized_counts[key] = normalized_counts.get(key, 0) + 1

    for item in uia_elements:
        if not isinstance(item, dict):
            continue
        if (
            item.get("visible") is not True
            or item.get("enabled") is not True
            or item.get("sensitive") is not False
        ):
            continue
        control_type = item.get("control_type")
        if control_type not in _CLICKABLE and control_type not in _TEXT_ENTRY:
            continue
        rect = _bounds(item.get("bounds"), "uia_bounds")
        if rect is None:
            continue
        label = item.get("name")
        if not isinstance(label, str) or not label.strip() or len(label) > 160:
            continue
        key = " ".join(unicodedata.normalize("NFKC", label).split()).casefold()
        automation_id = item.get("automation_id", "")
        if automation_id is None:
            automation_id = ""
        if not isinstance(automation_id, str) or len(automation_id) > 100:
            continue
        actionable = normalized_counts.get(key) == 1
        add(
            "uia", label, control_type, rect, 1.0, "uia_exact",
            actionable, automation_id=automation_id,
        )

    # OCR labels are useful for visual grounding but never establish a control role.
    for item in ocr_texts:
        if not isinstance(item, dict):
            continue
        rect = _bounds(item.get("bounds"), "ocr_bounds")
        label = item.get("text")
        if rect is None or not isinstance(label, str) or not label.strip() or len(label) > 200:
            continue
        if any(_iou(rect, entry.desktop_bounds) >= 0.80 for entry in candidates):
            continue
        add("ocr", label, None, rect, _score(item.get("confidence"), 0.0, "OCR"), "ocr_confidence", False)

    # OpenCV regions are geometric hints only. Do not call them semantic buttons.
    for item in visual_candidates:
        if not isinstance(item, dict):
            continue
        rect = _bounds(item.get("bounds"), "visual_bounds")
        if rect is None or any(_iou(rect, entry.desktop_bounds) >= 0.80 for entry in candidates):
            continue
        add(
            "geometry", None, None, rect,
            _score(item.get("heuristic_score"), 0.0, "Geometry"),
            "geometry_heuristic", False,
        )

    payload = [
        {
            "id": item.candidate_id,
            "source": item.source,
            "label_sha256": hashlib.sha256((item.label or "").encode("utf-8")).hexdigest(),
            "control_type": item.control_type,
            "automation_id_sha256": hashlib.sha256((item.automation_id or "").encode("utf-8")).hexdigest(),
            "frame_bounds": item.frame_bounds,
            "desktop_bounds": item.desktop_bounds,
            "actionable": item.actionable,
        }
        for item in candidates
    ]
    fingerprint = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    observed = now()
    if type(observed) not in {int, float} or not math.isfinite(observed):
        raise GroundingError("Observation clock returned an invalid timestamp.")
    return SomSnapshot(
        observation_id, scope, float(observed), float(ttl_seconds),
        tuple(candidates), fingerprint,
    )


def render_som_overlay(frame, snapshot: SomSnapshot):
    """Return an annotated in-memory BGR copy; the source frame is never modified."""
    if (
        not isinstance(frame, np.ndarray) or frame.ndim != 3
        or frame.shape[2] != 3 or frame.dtype != np.uint8 or frame.size == 0
    ):
        raise GroundingError("Overlay rendering expects a non-empty uint8 BGR frame.")
    if not isinstance(snapshot, SomSnapshot) or not snapshot.is_fresh():
        raise GroundingError("A fresh Set-of-Mark snapshot is required for overlay rendering.")
    output = frame.copy()
    height, width = output.shape[:2]
    for candidate in snapshot.candidates:
        left, top, right, bottom = candidate.frame_bounds
        if not (0 <= left < right <= width and 0 <= top < bottom <= height):
            continue
        cv2.rectangle(output, (left, top), (right - 1, bottom - 1), (0, 220, 255), 2)
        cv2.putText(
            output, str(candidate.candidate_id),
            (left, max(16, top - 4)),
            cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 220, 255), 2, cv2.LINE_AA,
        )
    return output


__all__ = [
    "GroundedCandidate", "GroundingError", "SomSnapshot",
    "build_som_snapshot", "render_som_overlay",
]
