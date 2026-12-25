"""Ephemeral Set-of-Mark candidate grounding for local desktop vision.

Candidate IDs are valid only for one fresh observation. UIA candidates retain
accessibility semantics; OCR and geometry candidates are visual hints only.
This module never dispatches input or turns a visual box into authorization.
"""
from __future__ import annotations

from collections import Counter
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
_UIA_TYPES = _CLICKABLE | _TEXT_ENTRY
_MAX_CANDIDATES = 200
_MAX_FRAME_PIXELS = 16 * 1024 * 1024
_HEX_SHA256_LENGTH = 64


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


@dataclass(frozen=True)
class GroundingMatch:
    """Read-only locate result bound to one exact observation."""

    candidate_id: int
    source: str
    control_type: str | None
    frame_bounds: tuple[int, int, int, int]
    desktop_bounds: tuple[int, int, int, int]
    observation_id: str
    fingerprint: str
    actionable: bool


@dataclass(frozen=True, repr=False)
class SomSnapshot:
    observation_id: str
    scope: str
    observed_monotonic: float
    ttl_seconds: float
    candidates: tuple[GroundedCandidate, ...]
    fingerprint: str
    # A default preserves the historical positional constructor. Snapshots
    # without their transform remain constructible, but fail closed at use.
    transform: CoordinateTransform | None = field(default=None, repr=False, compare=False)

    def __repr__(self) -> str:
        return (
            f"SomSnapshot(observation_id={self.observation_id!r}, "
            f"scope={self.scope!r}, candidates={len(self.candidates)})"
        )

    def is_fresh(self, *, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        if (
            type(current) not in {int, float}
            or not math.isfinite(current)
            or type(self.observed_monotonic) not in {int, float}
            or not math.isfinite(self.observed_monotonic)
            or type(self.ttl_seconds) not in {int, float}
            or not math.isfinite(self.ttl_seconds)
            or self.ttl_seconds <= 0
        ):
            return False
        age = float(current) - float(self.observed_monotonic)
        return 0 <= age < float(self.ttl_seconds)

    def validate(self, *, now: float | None = None) -> None:
        """Validate freshness, candidate identity, coordinate evidence and digest."""
        _validate_snapshot(self, now=now)

    def get_candidate(self, candidate_id: int, *, now: float | None = None) -> GroundedCandidate:
        self.validate(now=now)
        if type(candidate_id) is not int or candidate_id <= 0:
            raise GroundingError("candidate_id must be a positive integer.")
        matches = [item for item in self.candidates if item.candidate_id == candidate_id]
        if len(matches) != 1:
            raise GroundingError("candidate_id is not present exactly once in this observation.")
        return matches[0]

    def prompt_payload(self) -> dict:
        """Return candidate descriptors bound to the observation that produced them."""
        self.validate()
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
        """Resolve only a candidate from the exact, still-fresh observation."""
        self.validate(now=now)
        if observation_id != self.observation_id or fingerprint != self.fingerprint:
            raise GroundingError("Visual candidate selection belongs to a different observation.")
        return self.get_candidate(candidate_id, now=now)

    def as_dict(self, *, include_labels: bool = False) -> dict:
        self.validate()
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


def _normalize_label(value: str, *, max_length: int) -> tuple[str, str] | None:
    """Return a display-safe NFKC label and its whitespace/case-normalized key."""
    if not isinstance(value, str) or not value or len(value) > max_length:
        return None
    normalized = unicodedata.normalize("NFKC", value)
    # Reject control/format/surrogate characters rather than allowing hidden
    # bidi or zero-width content to influence exact target matching.
    if any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in normalized):
        return None
    display = " ".join(normalized.split())
    if not display or len(display) > max_length:
        return None
    return display, display.casefold()


def _bounds(value, name: str) -> tuple[int, int, int, int] | None:
    if not isinstance(value, (tuple, list)) or len(value) != 4:
        return None
    if any(type(part) is not int for part in value):
        return None
    left, top, right, bottom = value
    if right <= left or bottom <= top:
        return None
    if right - left > 32768 or bottom - top > 32768:
        return None
    return (left, top, right, bottom)


def _required_bounds(value, name: str) -> tuple[int, int, int, int]:
    rect = _bounds(value, name)
    if rect is None:
        raise GroundingError(f"{name} must be a valid bounded four-integer rectangle.")
    return rect


def _contained(inner, outer) -> bool:
    return (
        inner[0] >= outer[0] and inner[1] >= outer[1]
        and inner[2] <= outer[2] and inner[3] <= outer[3]
    )


def _score(value, default: float, label: str) -> float:
    if value is None:
        return default
    if type(value) not in {int, float} or not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise GroundingError(f"{label} score must be finite and between 0 and 1.")
    return float(value)


def _intersection(a, b) -> int:
    left, top = max(a[0], b[0]), max(a[1], b[1])
    right, bottom = min(a[2], b[2]), min(a[3], b[3])
    return max(0, right - left) * max(0, bottom - top)


def _iou(a, b) -> float:
    intersection = _intersection(a, b)
    if not intersection:
        return 0.0
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    union = area_a + area_b - intersection
    return intersection / union if union else 0.0


def _overlap_of_smaller(a, b) -> float:
    intersection = _intersection(a, b)
    if not intersection:
        return 0.0
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    return intersection / min(area_a, area_b) if min(area_a, area_b) else 0.0


def _map_candidate_rect(
    rect: tuple[int, int, int, int],
    transform: CoordinateTransform,
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None:
    # Source bounds must describe a region inside the captured window and the
    # virtual desktop. A valid region may extend beyond the crop and is clipped
    # to the actual image, never extrapolated beyond it.
    if not _contained(rect, transform.window_rect):
        return None
    if not _contained(rect, transform.virtual_screen_rect):
        return None
    try:
        frame_rect = transform.desktop_rect_to_frame(rect)
        if frame_rect is None:
            return None
        desktop_rect = transform.frame_rect_to_desktop(frame_rect)
    except CoordinateTransformError:
        return None
    if not _contained(desktop_rect, transform.window_rect):
        return None
    if not _contained(desktop_rect, transform.virtual_screen_rect):
        return None
    return frame_rect, desktop_rect


def _candidate_digest_payload(candidate: GroundedCandidate) -> dict:
    return {
        "id": candidate.candidate_id,
        "source": candidate.source,
        "label_sha256": hashlib.sha256((candidate.label or "").encode("utf-8")).hexdigest(),
        "control_type": candidate.control_type,
        "automation_id_sha256": hashlib.sha256(
            (candidate.automation_id or "").encode("utf-8")
        ).hexdigest(),
        "frame_bounds": candidate.frame_bounds,
        "desktop_bounds": candidate.desktop_bounds,
        "quality_score": float(candidate.quality_score),
        "score_type": candidate.score_type,
        "actionable": candidate.actionable,
    }


def _snapshot_fingerprint(
    observation_id: str,
    scope: str,
    observed_monotonic: float,
    ttl_seconds: float,
    transform: CoordinateTransform,
    candidates: tuple[GroundedCandidate, ...] | list[GroundedCandidate],
) -> str:
    payload = {
        "observation_id": observation_id,
        "scope": scope,
        "observed_monotonic": observed_monotonic,
        "ttl_seconds": ttl_seconds,
        "transform": transform.as_dict(),
        "candidates": [_candidate_digest_payload(item) for item in candidates],
    }
    return hashlib.sha256(
        json.dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()


def _validate_snapshot(snapshot: SomSnapshot, *, now: float | None = None) -> None:
    if not isinstance(snapshot, SomSnapshot):
        raise GroundingError("A valid SomSnapshot is required.")
    if not snapshot.is_fresh(now=now):
        raise GroundingError("Set-of-Mark candidate snapshot has expired or has an invalid clock.")
    if (
        not isinstance(snapshot.observation_id, str)
        or not snapshot.observation_id
        or len(snapshot.observation_id) > 128
        or not isinstance(snapshot.scope, str)
        or not snapshot.scope.strip()
        or len(snapshot.scope) > 256
    ):
        raise GroundingError("Snapshot observation identity or scope is invalid.")
    if not isinstance(snapshot.transform, CoordinateTransform):
        raise GroundingError("Snapshot coordinate transform is missing or invalid.")
    if not isinstance(snapshot.candidates, tuple) or len(snapshot.candidates) > _MAX_CANDIDATES:
        raise GroundingError("Snapshot candidate collection is invalid or oversized.")

    seen_ids: set[int] = set()
    for index, candidate in enumerate(snapshot.candidates, start=1):
        if not isinstance(candidate, GroundedCandidate):
            raise GroundingError("Snapshot contains an unknown candidate record.")
        if type(candidate.candidate_id) is not int or candidate.candidate_id <= 0:
            raise GroundingError("Snapshot contains an invalid candidate ID.")
        if candidate.candidate_id in seen_ids:
            raise GroundingError("Snapshot contains duplicate candidate IDs.")
        if candidate.candidate_id != index:
            raise GroundingError("Candidate IDs must be ordered and contiguous within an observation.")
        seen_ids.add(candidate.candidate_id)
        if type(candidate.actionable) is not bool:
            raise GroundingError("Candidate actionability flag is invalid.")
        if (
            type(candidate.quality_score) not in {int, float}
            or not math.isfinite(candidate.quality_score)
            or not 0.0 <= candidate.quality_score <= 1.0
        ):
            raise GroundingError("Candidate quality score is invalid.")
        if not isinstance(candidate.score_type, str):
            raise GroundingError("Candidate score type is invalid.")

        frame_rect = _required_bounds(candidate.frame_bounds, "candidate frame bounds")
        desktop_rect = _required_bounds(candidate.desktop_bounds, "candidate desktop bounds")
        width, height = snapshot.transform.crop_size
        if not (0 <= frame_rect[0] < frame_rect[2] <= width
                and 0 <= frame_rect[1] < frame_rect[3] <= height):
            raise GroundingError("Candidate frame bounds lie outside the captured image.")
        try:
            expected_desktop = snapshot.transform.frame_rect_to_desktop(frame_rect)
        except CoordinateTransformError:
            raise GroundingError("Candidate coordinates do not map to the captured window.") from None
        if desktop_rect != expected_desktop:
            raise GroundingError("Candidate desktop bounds do not match the captured image coordinates.")
        if not _contained(desktop_rect, snapshot.transform.window_rect):
            raise GroundingError("Candidate lies outside the captured window.")
        if not _contained(desktop_rect, snapshot.transform.virtual_screen_rect):
            raise GroundingError("Candidate lies outside the virtual desktop.")

        if candidate.source == "uia":
            if (
                candidate.control_type not in _UIA_TYPES
                or _normalize_label(candidate.label, max_length=160) is None
                or not isinstance(candidate.automation_id, str)
                or len(candidate.automation_id) > 100
                or candidate.score_type != "uia_exact"
            ):
                raise GroundingError("UIA candidate metadata is invalid.")
            if candidate.actionable and candidate.control_type not in _UIA_TYPES:
                raise GroundingError("Unsupported UIA control cannot be actionable.")
        elif candidate.source == "ocr":
            if (
                candidate.control_type is not None
                or candidate.automation_id is not None
                or _normalize_label(candidate.label, max_length=200) is None
                or candidate.actionable
                or candidate.score_type != "ocr_confidence"
            ):
                raise GroundingError("OCR candidates must remain non-actionable visual hints.")
        elif candidate.source == "geometry":
            if (
                candidate.label is not None
                or candidate.control_type is not None
                or candidate.automation_id is not None
                or candidate.actionable
                or candidate.score_type != "geometry_heuristic"
            ):
                raise GroundingError("Geometry candidates must remain non-actionable visual hints.")
        else:
            raise GroundingError("Snapshot contains an unsupported candidate source.")

    if (
        not isinstance(snapshot.fingerprint, str)
        or len(snapshot.fingerprint) != _HEX_SHA256_LENGTH
        or any(char not in "0123456789abcdef" for char in snapshot.fingerprint)
    ):
        raise GroundingError("Snapshot fingerprint is invalid.")
    expected_fingerprint = _snapshot_fingerprint(
        snapshot.observation_id, snapshot.scope, snapshot.observed_monotonic,
        snapshot.ttl_seconds, snapshot.transform, snapshot.candidates,
    )
    if snapshot.fingerprint != expected_fingerprint:
        raise GroundingError("Snapshot fingerprint does not match its candidate evidence.")


def _check_expected_identity(
    snapshot: SomSnapshot,
    expected_observation_id: str | None,
    expected_fingerprint: str | None,
) -> None:
    if (expected_observation_id is None) != (expected_fingerprint is None):
        raise GroundingError("Both expected observation_id and fingerprint must be supplied together.")
    if expected_observation_id is not None and (
        expected_observation_id != snapshot.observation_id
        or expected_fingerprint != snapshot.fingerprint
    ):
        raise GroundingError("Grounding request belongs to a different observation or fingerprint.")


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
    """Build UIA-first numbered candidates; visual detections stay read-only hints."""
    if not isinstance(observation_id, str) or not observation_id or len(observation_id) > 128:
        raise GroundingError("observation_id must be a non-empty bounded identifier.")
    if not isinstance(scope, str) or not scope.strip() or len(scope) > 256:
        raise GroundingError("A bounded process/window scope is required.")
    if not isinstance(transform, CoordinateTransform):
        raise GroundingError("A validated CoordinateTransform is required.")
    if (
        type(ttl_seconds) not in {int, float}
        or not math.isfinite(ttl_seconds)
        or not 0.1 <= ttl_seconds <= 30
    ):
        raise GroundingError("ttl_seconds must be between 0.1 and 30.")
    if type(max_candidates) is not int or not 1 <= max_candidates <= _MAX_CANDIDATES:
        raise GroundingError("max_candidates must be an integer from 1 to 200.")
    if not callable(now):
        raise GroundingError("Observation clock must be callable.")
    for name, collection in (
        ("uia_elements", uia_elements), ("ocr_texts", ocr_texts),
        ("visual_candidates", visual_candidates),
    ):
        if not isinstance(collection, (list, tuple)) or len(collection) > 2000:
            raise GroundingError(f"{name} must be a bounded list or tuple.")

    normalized_uia = []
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
        if control_type not in _UIA_TYPES:
            continue
        normalized = _normalize_label(item.get("name"), max_length=160)
        rect = _bounds(item.get("bounds"), "uia_bounds")
        if normalized is None or rect is None:
            continue
        mapped = _map_candidate_rect(rect, transform)
        if mapped is None:
            continue
        automation_id = item.get("automation_id", "")
        if automation_id is None:
            automation_id = ""
        if not isinstance(automation_id, str) or len(automation_id) > 100:
            continue
        display_label, normalized_label = normalized
        normalized_uia.append({
            "label": display_label,
            "normalized_label": normalized_label,
            "control_type": control_type,
            "automation_id": automation_id,
            "desktop_rect": rect,
            "frame_rect": mapped[0],
            "mapped_desktop": mapped[1],
        })

    # Stable reading-order IDs are independent of UIA tree enumeration order.
    normalized_uia.sort(key=lambda item: (
        item["desktop_rect"][1], item["desktop_rect"][0],
        item["desktop_rect"][3], item["desktop_rect"][2],
        item["normalized_label"], item["control_type"], item["automation_id"],
    ))
    label_counts = Counter(item["normalized_label"] for item in normalized_uia)
    automation_counts = Counter(
        item["automation_id"]
        for item in normalized_uia if item["automation_id"]
    )
    ambiguous_spatial = set()
    for left_index, left_item in enumerate(normalized_uia):
        for right_index in range(left_index + 1, len(normalized_uia)):
            right_item = normalized_uia[right_index]
            a, b = left_item["desktop_rect"], right_item["desktop_rect"]
            if _iou(a, b) >= 0.80 or _overlap_of_smaller(a, b) >= 0.98:
                ambiguous_spatial.add(left_index)
                ambiguous_spatial.add(right_index)

    candidates: list[GroundedCandidate] = []

    def append_candidate(
        source, label, control_type, frame_rect, desktop_rect,
        quality, score_type, actionable, automation_id=None,
    ):
        if len(candidates) >= max_candidates:
            return
        candidates.append(GroundedCandidate(
            candidate_id=len(candidates) + 1,
            source=source,
            label=label,
            control_type=control_type,
            automation_id=automation_id,
            frame_bounds=frame_rect,
            desktop_bounds=desktop_rect,
            quality_score=quality,
            score_type=score_type,
            actionable=actionable,
        ))

    for index, item in enumerate(normalized_uia):
        actionable = (
            label_counts[item["normalized_label"]] == 1
            and (
                not item["automation_id"]
                or automation_counts[item["automation_id"]] == 1
            )
            and index not in ambiguous_spatial
        )
        append_candidate(
            "uia", item["label"], item["control_type"],
            item["frame_rect"], item["mapped_desktop"],
            1.0, "uia_exact", actionable,
            automation_id=item["automation_id"],
        )

    # Existing high-trust UIA targets suppress matching OCR text. The same
    # overlap test also removes repeated OCR regions without hiding a distinct
    # occurrence of identical text elsewhere in the window.
    accepted_ocr: list[dict] = []
    normalized_ocr = []
    for item in ocr_texts:
        if not isinstance(item, dict):
            continue
        rect = _bounds(item.get("bounds"), "ocr_bounds")
        normalized = _normalize_label(item.get("text"), max_length=200)
        if rect is None or normalized is None:
            continue
        mapped = _map_candidate_rect(rect, transform)
        if mapped is None:
            continue
        display_label, normalized_label = normalized
        normalized_ocr.append({
            "label": display_label,
            "normalized_label": normalized_label,
            "desktop_rect": rect,
            "frame_rect": mapped[0],
            "mapped_desktop": mapped[1],
            "quality": _score(item.get("confidence"), 0.0, "OCR"),
        })
    normalized_ocr.sort(key=lambda item: (
        item["desktop_rect"][1], item["desktop_rect"][0],
        item["desktop_rect"][3], item["desktop_rect"][2],
        item["normalized_label"],
    ))
    for item in normalized_ocr:
        duplicate = False
        for existing in normalized_uia:
            overlap = _overlap_of_smaller(item["desktop_rect"], existing["desktop_rect"])
            if (
                overlap >= 0.98
                or (
                    item["normalized_label"] == existing["normalized_label"]
                    and overlap >= 0.20
                )
            ):
                duplicate = True
                break
        if not duplicate:
            for existing in accepted_ocr:
                overlap = _overlap_of_smaller(item["desktop_rect"], existing["desktop_rect"])
                if (
                    item["normalized_label"] == existing["normalized_label"]
                    and overlap >= 0.80
                ):
                    duplicate = True
                    break
        if not duplicate:
            accepted_ocr.append(item)
            append_candidate(
                "ocr", item["label"], None,
                item["frame_rect"], item["mapped_desktop"],
                item["quality"], "ocr_confidence", False,
            )

    # OpenCV regions are last, unlabelled geometry hints. Nested/overlapping
    # detections already represented by UIA or OCR are not emitted twice.
    normalized_geometry = []
    for item in visual_candidates:
        if not isinstance(item, dict):
            continue
        rect = _bounds(item.get("bounds"), "visual_bounds")
        if rect is None:
            continue
        mapped = _map_candidate_rect(rect, transform)
        if mapped is None:
            continue
        normalized_geometry.append({
            "desktop_rect": rect,
            "frame_rect": mapped[0],
            "mapped_desktop": mapped[1],
            "quality": _score(item.get("heuristic_score"), 0.0, "Geometry"),
        })
    normalized_geometry.sort(key=lambda item: (
        item["desktop_rect"][1], item["desktop_rect"][0],
        item["desktop_rect"][3], item["desktop_rect"][2],
    ))
    accepted_geometry: list[dict] = []
    for item in normalized_geometry:
        duplicate = any(
            _iou(item["desktop_rect"], existing["desktop_rect"]) >= 0.65
            or _overlap_of_smaller(item["desktop_rect"], existing["desktop_rect"]) >= 0.90
            for existing in (*normalized_uia, *accepted_ocr, *accepted_geometry)
        )
        if duplicate:
            continue
        accepted_geometry.append(item)
        append_candidate(
            "geometry", None, None,
            item["frame_rect"], item["mapped_desktop"],
            item["quality"], "geometry_heuristic", False,
        )

    observed = now()
    if type(observed) not in {int, float} or not math.isfinite(observed):
        raise GroundingError("Observation clock returned an invalid timestamp.")
    candidate_tuple = tuple(candidates)
    observed_value = float(observed)
    ttl_value = float(ttl_seconds)
    fingerprint = _snapshot_fingerprint(
        observation_id, scope, observed_value, ttl_value, transform, candidate_tuple,
    )
    snapshot = SomSnapshot(
        observation_id, scope, observed_value, ttl_value,
        candidate_tuple, fingerprint, transform,
    )
    snapshot.validate(now=observed)
    return snapshot


def locate_target(
    snapshot: SomSnapshot,
    target_description: str,
    *,
    expected_observation_id: str | None = None,
    expected_fingerprint: str | None = None,
    now: float | None = None,
) -> GroundingMatch:
    """Locate one exact normalized label in a fresh snapshot, without dispatching input.

    The returned record is descriptive only. In particular, an OCR match is
    still a visual hint and does not grant permission to perform an action.
    """
    _validate_snapshot(snapshot, now=now)
    _check_expected_identity(snapshot, expected_observation_id, expected_fingerprint)
    normalized = _normalize_label(target_description, max_length=200)
    if normalized is None:
        raise GroundingError("Target description must contain 1–200 safe characters.")
    _, target_key = normalized
    matches = [
        item for item in snapshot.candidates
        if _normalize_label(item.label, max_length=200) is not None
        and _normalize_label(item.label, max_length=200)[1] == target_key
    ]
    if not matches:
        raise GroundingError("No exact candidate label matches the requested target.")
    if len(matches) != 1:
        raise GroundingError("Target description is ambiguous in this observation.")
    candidate = matches[0]
    if candidate.source == "uia" and not candidate.actionable:
        raise GroundingError("UIA target is ambiguous because its control identity is duplicated.")
    return GroundingMatch(
        candidate_id=candidate.candidate_id,
        source=candidate.source,
        control_type=candidate.control_type,
        frame_bounds=candidate.frame_bounds,
        desktop_bounds=candidate.desktop_bounds,
        observation_id=snapshot.observation_id,
        fingerprint=snapshot.fingerprint,
        actionable=candidate.actionable,
    )


def annotate_snapshot(
    frame,
    snapshot: SomSnapshot,
    *,
    expected_observation_id: str | None = None,
    expected_fingerprint: str | None = None,
    now: float | None = None,
):
    """Return numbered Set-of-Mark badges on an in-memory image copy only."""
    _validate_snapshot(snapshot, now=now)
    _check_expected_identity(snapshot, expected_observation_id, expected_fingerprint)
    return render_som_overlay(frame, snapshot, now=now)


def render_som_overlay(frame, snapshot: SomSnapshot, *, now: float | None = None):
    """Return an annotated in-memory BGR copy; the source frame is never modified."""
    if (
        not isinstance(frame, np.ndarray)
        or frame.ndim != 3
        or frame.shape[2] != 3
        or frame.dtype != np.uint8
        or frame.size == 0
    ):
        raise GroundingError("Overlay rendering expects a non-empty uint8 BGR frame.")
    if (
        frame.shape[0] > 32768
        or frame.shape[1] > 32768
        or frame.shape[0] * frame.shape[1] > _MAX_FRAME_PIXELS
    ):
        raise GroundingError("Overlay image dimensions exceed the in-memory rendering limit.")
    _validate_snapshot(snapshot, now=now)
    width, height = snapshot.transform.crop_size
    if frame.shape[1] != width or frame.shape[0] != height:
        raise GroundingError("Overlay image dimensions do not match the captured coordinate space.")

    output = frame.copy()
    for candidate in snapshot.candidates:
        left, top, right, bottom = candidate.frame_bounds
        # Snapshot validation guarantees these bounds are inside the frame.
        cv2.rectangle(output, (left, top), (right - 1, bottom - 1), (0, 220, 255), 2)
        cv2.putText(
            output, str(candidate.candidate_id),
            (left, max(16, top - 4)),
            cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 220, 255), 2, cv2.LINE_AA,
        )
    return output


__all__ = [
    "GroundedCandidate", "GroundingError", "GroundingMatch", "SomSnapshot",
    "annotate_snapshot", "build_som_snapshot", "locate_target",
    "render_som_overlay",
]
