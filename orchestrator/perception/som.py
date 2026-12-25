"""Observation-bound Set-of-Mark candidates for read-only desktop grounding.

UIA candidates are the only candidates with an accessibility control role.
OCR and OpenCV candidates are typed visual hints and can never authorize input.
This module contains no desktop input or network functionality.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import hashlib
import json
import math
import re
import time
import unicodedata
from typing import Callable, ClassVar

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
_MAX_INPUT_RECORDS = 2000
_MAX_FRAME_PIXELS = 16 * 1024 * 1024
_SCOPE_RE = re.compile(r"([1-9][0-9]{0,9}):([1-9][0-9]{0,19})\Z")


@dataclass(frozen=True)
class GroundedCandidate:
    """Common, non-executable description of one candidate region.

    Use the concrete subclasses below to distinguish trusted UIA controls from
    weak visual hints. The base class remains for source compatibility only.
    """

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
    ambiguous: bool = False

    candidate_kind: ClassVar[str] = "candidate"

    def as_dict(self, *, include_label: bool = False) -> dict:
        """Serialize metadata; labels and automation IDs are redacted by default."""
        item = {
            "candidate_id": self.candidate_id,
            "candidate_kind": self.candidate_kind,
            "source": self.source,
            "control_type": self.control_type,
            "frame_bounds": list(self.frame_bounds),
            "desktop_bounds": list(self.desktop_bounds),
            "quality_score": round(self.quality_score, 4),
            "score_type": self.score_type,
            "actionable": self.actionable,
            "ambiguous": self.ambiguous,
        }
        if include_label:
            item["label"] = self.label
            item["automation_id"] = self.automation_id
        return item


@dataclass(frozen=True)
class GroundedUIAControl(GroundedCandidate):
    """A candidate whose control role and identity came from UI Automation."""

    candidate_kind: ClassVar[str] = "grounded_uia_control"


@dataclass(frozen=True)
class VisualHint(GroundedCandidate):
    """An OCR/OpenCV region hint; it is never an executable control."""

    candidate_kind: ClassVar[str] = "visual_hint"


@dataclass(frozen=True)
class ObservationIdentity:
    """Immutable identity and lifetime for one process/window observation."""

    observation_id: str
    scope: str
    process_id: int
    hwnd: int
    fingerprint: str
    observed_monotonic: float
    ttl_seconds: float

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


@dataclass(frozen=True, repr=False)
class SomSnapshot:
    """One short-lived, process/window-scoped set of candidate evidence."""

    observation_id: str
    scope: str
    observed_monotonic: float
    ttl_seconds: float
    candidates: tuple[GroundedCandidate, ...]
    fingerprint: str
    # Trailing default preserves the old six-argument constructor. Such a
    # manually-created snapshot cannot be used for strict grounding without it.
    transform: CoordinateTransform | None = field(default=None, repr=False, compare=False)

    def __repr__(self) -> str:
        return (
            f"SomSnapshot(observation_id={self.observation_id!r}, "
            f"scope={self.scope!r}, candidates={len(self.candidates)})"
        )

    def is_fresh(self, *, now: float | None = None) -> bool:
        return ObservationIdentity(
            observation_id=self.observation_id,
            scope=self.scope,
            process_id=0,
            hwnd=0,
            fingerprint=self.fingerprint,
            observed_monotonic=self.observed_monotonic,
            ttl_seconds=self.ttl_seconds,
        ).is_fresh(now=now)

    @property
    def identity(self) -> ObservationIdentity:
        """Return a validated observation identity suitable for API hand-offs."""
        _validate_snapshot(self)
        process_id, hwnd = _parse_scope(self.scope)
        return ObservationIdentity(
            observation_id=self.observation_id,
            scope=self.scope,
            process_id=process_id,
            hwnd=hwnd,
            fingerprint=self.fingerprint,
            observed_monotonic=float(self.observed_monotonic),
            ttl_seconds=float(self.ttl_seconds),
        )

    def validate(self, *, now: float | None = None) -> None:
        """Fail closed if freshness, scope, candidate or coordinate evidence changed."""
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
        """Return bounded candidate labels for a caller-controlled local prompt."""
        self.validate()
        return {
            "observation_id": self.observation_id,
            "fingerprint": self.fingerprint,
            "candidates": tuple(
                {
                    "candidate_id": item.candidate_id,
                    "candidate_kind": item.candidate_kind,
                    "source": item.source,
                    "label": item.label,
                    "control_type": item.control_type,
                    "actionable": item.actionable,
                    "ambiguous": item.ambiguous,
                }
                for item in self.candidates
            ),
        }

    def prompt_candidates(self) -> tuple[dict, ...]:
        """Return candidate descriptors without coordinates or raw pixels."""
        return self.prompt_payload()["candidates"]

    def resolve_selection(
        self, candidate_id: int, *, observation_id: str, fingerprint: str,
        now: float | None = None,
    ) -> GroundedCandidate:
        """Resolve an ID only against the exact, fresh observation and fingerprint."""
        self.validate(now=now)
        if observation_id != self.observation_id or fingerprint != self.fingerprint:
            raise GroundingError("Visual candidate selection belongs to a different observation.")
        return self.get_candidate(candidate_id, now=now)

    def as_dict(self, *, include_labels: bool = False) -> dict:
        """Return redacted-by-default observation metadata."""
        self.validate()
        process_id, hwnd = _parse_scope(self.scope)
        return {
            "observation_id": self.observation_id,
            "scope": self.scope,
            "process_id": process_id,
            "hwnd": hwnd,
            "observed_monotonic": self.observed_monotonic,
            "ttl_seconds": self.ttl_seconds,
            "fingerprint": self.fingerprint,
            "transform": self.transform.as_dict(),
            "candidates": tuple(
                item.as_dict(include_label=include_labels) for item in self.candidates
            ),
            "persistence": "memory_only",
        }


def _parse_scope(scope: str) -> tuple[int, int]:
    if not isinstance(scope, str):
        raise GroundingError("Observation scope must be a PID:HWND string.")
    match = _SCOPE_RE.fullmatch(scope)
    if match is None:
        raise GroundingError("Observation scope must contain a positive PID and HWND.")
    process_id, hwnd = int(match.group(1)), int(match.group(2))
    if process_id > 0xFFFFFFFF or hwnd > 0xFFFFFFFFFFFFFFFF:
        raise GroundingError("Observation PID/HWND is outside its supported integer range.")
    return process_id, hwnd


def normalize_label(value: str, *, max_length: int = 200) -> tuple[str, str] | None:
    """Normalize labels consistently for deduplication and exact target lookup."""
    if not isinstance(value, str) or not value or len(value) > max_length:
        return None
    normalized = unicodedata.normalize("NFKC", value)
    # Reject hidden directional/zero-width/control characters: they can make
    # displayed text differ from the string used for exact target matching.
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
    smaller = min(area_a, area_b)
    return intersection / smaller if smaller else 0.0


def _score(value, default: float, label: str) -> float:
    if value is None:
        return default
    if type(value) not in {int, float} or not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise GroundingError(f"{label} score must be finite and between 0 and 1.")
    return float(value)


def _map_candidate_rect(
    rect: tuple[int, int, int, int],
    transform: CoordinateTransform,
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None:
    """Clip a valid desktop rectangle to the captured crop using calibrated mapping."""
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


def _candidate_digest(candidate: GroundedCandidate) -> dict:
    return {
        "candidate_id": candidate.candidate_id,
        "candidate_type": type(candidate).__name__,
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
        "ambiguous": candidate.ambiguous,
    }


def _snapshot_fingerprint(snapshot: SomSnapshot) -> str:
    if not isinstance(snapshot.transform, CoordinateTransform):
        raise GroundingError("Snapshot coordinate transform is missing or invalid.")
    payload = {
        "observation_id": snapshot.observation_id,
        "scope": snapshot.scope,
        "observed_monotonic": float(snapshot.observed_monotonic),
        "ttl_seconds": float(snapshot.ttl_seconds),
        "transform": snapshot.transform.as_dict(),
        "candidates": [_candidate_digest(item) for item in snapshot.candidates],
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
    ):
        raise GroundingError("Snapshot observation ID is invalid.")
    _parse_scope(snapshot.scope)
    if (
        type(snapshot.observed_monotonic) not in {int, float}
        or not math.isfinite(snapshot.observed_monotonic)
        or type(snapshot.ttl_seconds) not in {int, float}
        or not math.isfinite(snapshot.ttl_seconds)
        or not 0.1 <= snapshot.ttl_seconds <= 30
    ):
        raise GroundingError("Snapshot observation time or TTL is invalid.")
    if not isinstance(snapshot.transform, CoordinateTransform):
        raise GroundingError("Snapshot coordinate transform is missing or invalid.")
    if not isinstance(snapshot.candidates, tuple) or len(snapshot.candidates) > _MAX_CANDIDATES:
        raise GroundingError("Snapshot candidate collection is invalid or oversized.")

    width, height = snapshot.transform.crop_size
    seen_ids: set[int] = set()
    for index, candidate in enumerate(snapshot.candidates, start=1):
        if not isinstance(candidate, GroundedCandidate):
            raise GroundingError("Snapshot contains an unknown candidate record.")
        if type(candidate.candidate_id) is not int or candidate.candidate_id <= 0:
            raise GroundingError("Snapshot contains an invalid candidate ID.")
        if candidate.candidate_id in seen_ids:
            raise GroundingError("Snapshot contains duplicate candidate IDs.")
        if candidate.candidate_id != index:
            raise GroundingError("Candidate IDs must be contiguous within one observation.")
        seen_ids.add(candidate.candidate_id)
        if type(candidate.actionable) is not bool or type(candidate.ambiguous) is not bool:
            raise GroundingError("Candidate actionability or ambiguity flags are invalid.")
        if (
            type(candidate.quality_score) not in {int, float}
            or not math.isfinite(candidate.quality_score)
            or not 0.0 <= candidate.quality_score <= 1.0
            or not isinstance(candidate.score_type, str)
        ):
            raise GroundingError("Candidate quality metadata is invalid.")

        frame_rect = _required_bounds(candidate.frame_bounds, "candidate frame bounds")
        desktop_rect = _required_bounds(candidate.desktop_bounds, "candidate desktop bounds")
        if not (
            0 <= frame_rect[0] < frame_rect[2] <= width
            and 0 <= frame_rect[1] < frame_rect[3] <= height
        ):
            raise GroundingError("Candidate frame bounds lie outside the captured image.")
        try:
            expected_desktop = snapshot.transform.frame_rect_to_desktop(frame_rect)
        except CoordinateTransformError:
            raise GroundingError("Candidate bounds do not map through the captured transform.") from None
        if desktop_rect != expected_desktop:
            raise GroundingError("Candidate desktop bounds do not match the calibrated frame coordinates.")
        if not _contained(desktop_rect, snapshot.transform.window_rect):
            raise GroundingError("Candidate lies outside the captured window.")
        if not _contained(desktop_rect, snapshot.transform.virtual_screen_rect):
            raise GroundingError("Candidate lies outside the virtual desktop.")

        if isinstance(candidate, GroundedUIAControl):
            normalized = normalize_label(candidate.label, max_length=160)
            if (
                candidate.source != "uia"
                or not isinstance(candidate.control_type, str)
                or candidate.control_type not in _UIA_TYPES
                or normalized is None
                or not isinstance(candidate.automation_id, str)
                or len(candidate.automation_id) > 100
                or candidate.score_type != "uia_exact"
            ):
                raise GroundingError("Grounded UIA candidate metadata is invalid.")
            if candidate.actionable and candidate.ambiguous:
                raise GroundingError("An ambiguous UIA candidate cannot be actionable.")
        elif isinstance(candidate, VisualHint):
            if candidate.actionable:
                raise GroundingError("OCR and geometry visual hints must remain non-actionable.")
            if candidate.source == "ocr":
                if (
                    candidate.control_type is not None
                    or candidate.automation_id is not None
                    or normalize_label(candidate.label, max_length=200) is None
                    or candidate.score_type != "ocr_confidence"
                ):
                    raise GroundingError("OCR visual hint metadata is invalid.")
            elif candidate.source == "geometry":
                if (
                    candidate.label is not None
                    or candidate.control_type is not None
                    or candidate.automation_id is not None
                    or candidate.score_type != "geometry_heuristic"
                ):
                    raise GroundingError("Geometry visual hint metadata is invalid.")
            else:
                raise GroundingError("Visual hints must originate from OCR or OpenCV geometry.")
        else:
            raise GroundingError("Candidate must be a typed GroundedUIAControl or VisualHint.")

    if (
        not isinstance(snapshot.fingerprint, str)
        or len(snapshot.fingerprint) != 64
        or any(char not in "0123456789abcdef" for char in snapshot.fingerprint)
    ):
        raise GroundingError("Snapshot fingerprint is invalid.")
    if snapshot.fingerprint != _snapshot_fingerprint(snapshot):
        raise GroundingError("Snapshot fingerprint does not match its observation evidence.")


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
    """Build UIA-first candidates with deterministic IDs and typed read-only hints."""
    if not isinstance(observation_id, str) or not observation_id or len(observation_id) > 128:
        raise GroundingError("observation_id must be a non-empty bounded identifier.")
    _parse_scope(scope)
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
    for name, records in (
        ("uia_elements", uia_elements),
        ("ocr_texts", ocr_texts),
        ("visual_candidates", visual_candidates),
    ):
        if not isinstance(records, (list, tuple)) or len(records) > _MAX_INPUT_RECORDS:
            raise GroundingError(f"{name} must be a bounded list or tuple.")

    normalized_uia: list[dict] = []
    protected_regions: list[tuple[int, int, int, int]] = []
    for item in uia_elements:
        if not isinstance(item, dict):
            continue
        # Unknown sensitivity is not sufficient evidence for exposing text.
        # A protected visible/possibly-visible region must have coordinates that
        # map completely through the captured transform. Failing to map it is a
        # capture-integrity failure, not permission to expose overlapping OCR.
        is_password = (
            item.get("is_password") is True
            or item.get("password") is True
        )
        sensitivity_unconfirmed = item.get("sensitive") is not False
        must_mask_region = (
            is_password
            or item.get("sensitive") is True
            or (sensitivity_unconfirmed and item.get("visible") is not False)
        )
        if must_mask_region:
            protected_rect = _bounds(item.get("bounds"), "protected_uia_bounds")
            if protected_rect is None:
                raise GroundingError(
                    "Protected UIA region has missing or invalid bounds; visual hints are suppressed."
                )
            protected_mapped = _map_candidate_rect(protected_rect, transform)
            if protected_mapped is None:
                raise GroundingError(
                    "Protected UIA region cannot be mapped through the captured coordinate transform."
                )
            # Compare intersections in the original desktop-coordinate space
            # shared by UIA/OCR/OpenCV inputs. The mapped result is validation
            # evidence only; round-trip DPI rounding must not shrink the mask.
            protected_regions.append(protected_rect)
        if (
            item.get("visible") is not True
            or item.get("enabled") is not True
            or item.get("sensitive") is not False
            or item.get("is_password") is True
            or item.get("password") is True
        ):
            continue
        control_type = item.get("control_type")
        if not isinstance(control_type, str) or control_type not in _UIA_TYPES:
            continue
        label_pair = normalize_label(item.get("name"), max_length=160)
        rect = _bounds(item.get("bounds"), "uia_bounds")
        if label_pair is None or rect is None:
            continue
        mapped = _map_candidate_rect(rect, transform)
        if mapped is None:
            continue
        automation_id = item.get("automation_id", "")
        if automation_id is None:
            automation_id = ""
        if (
            not isinstance(automation_id, str)
            or len(automation_id) > 100
            or any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in automation_id)
        ):
            continue
        display_label, normalized_label = label_pair
        normalized_uia.append({
            "label": display_label,
            "key": normalized_label,
            "control_type": control_type,
            "automation_id": automation_id,
            "rect": rect,
            "frame": mapped[0],
            "desktop": mapped[1],
        })

    # Preserve all valid UIA candidates, but never make an ambiguous target
    # actionable. Reading order and tie breakers make IDs stable.
    normalized_uia.sort(key=lambda item: (
        item["rect"][1], item["rect"][0], item["rect"][3], item["rect"][2],
        item["key"], item["control_type"], item["automation_id"],
    ))
    label_counts = Counter(item["key"] for item in normalized_uia)
    identity_counts = Counter(
        item["automation_id"].casefold()
        for item in normalized_uia if item["automation_id"]
    )
    ambiguous_uia: set[int] = set()
    for left_index, left_item in enumerate(normalized_uia):
        for right_index in range(left_index + 1, len(normalized_uia)):
            right_item = normalized_uia[right_index]
            same_identity = bool(
                left_item["automation_id"]
                and right_item["automation_id"]
                and left_item["automation_id"].casefold() == right_item["automation_id"].casefold()
            )
            geometric_conflict = (
                _iou(left_item["rect"], right_item["rect"]) >= 0.65
                or _overlap_of_smaller(left_item["rect"], right_item["rect"]) >= 0.90
            )
            if same_identity or geometric_conflict:
                ambiguous_uia.update((left_index, right_index))

    candidates: list[GroundedCandidate] = []

    def append_candidate(candidate_type, source, label, control_type, automation_id,
                         frame_rect, desktop_rect, quality, score_type,
                         actionable, ambiguous=False):
        if len(candidates) >= max_candidates:
            return
        candidates.append(candidate_type(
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
            ambiguous=ambiguous,
        ))

    for index, item in enumerate(normalized_uia):
        ambiguous = (
            label_counts[item["key"]] > 1
            or identity_counts[item["automation_id"].casefold()] > 1
            if item["automation_id"] else label_counts[item["key"]] > 1
        ) or index in ambiguous_uia
        append_candidate(
            GroundedUIAControl, "uia", item["label"], item["control_type"],
            item["automation_id"], item["frame"], item["desktop"],
            1.0, "uia_exact", not ambiguous, ambiguous,
        )

    # OCR candidates overlapping a UIA control are discarded, even when text
    # differs: the higher-trust accessibility record owns that control region.
    normalized_ocr: list[dict] = []
    for item in ocr_texts:
        if not isinstance(item, dict):
            continue
        label_pair = normalize_label(item.get("text"), max_length=200)
        rect = _bounds(item.get("bounds"), "ocr_bounds")
        if label_pair is None or rect is None:
            continue
        mapped = _map_candidate_rect(rect, transform)
        if mapped is None:
            continue
        display_label, key = label_pair
        normalized_ocr.append({
            "label": display_label,
            "key": key,
            "rect": rect,
            "frame": mapped[0],
            "desktop": mapped[1],
            "quality": _score(item.get("confidence"), 0.0, "OCR"),
        })
    normalized_ocr.sort(key=lambda item: (
        item["rect"][1], item["rect"][0], item["rect"][3], item["rect"][2],
        item["key"], -item["quality"],
    ))
    accepted_ocr: list[dict] = []
    for item in normalized_ocr:
        # Any positive-area intersection with protected data is enough to
        # discard the visual hint. IoU/percentage thresholds are inappropriate
        # for privacy boundaries because a tiny overlap can reveal secret text.
        if any(_intersection(item["rect"], protected) > 0 for protected in protected_regions):
            continue
        if any(
            _iou(item["rect"], existing["rect"]) >= 0.65
            or _overlap_of_smaller(item["rect"], existing["rect"]) >= 0.90
            or (
                item["key"] == existing["key"]
                and _overlap_of_smaller(item["rect"], existing["rect"]) >= 0.20
            )
            for existing in normalized_uia
        ):
            continue
        duplicate = any(
            item["key"] == existing["key"]
            and (
                _iou(item["rect"], existing["rect"]) >= 0.65
                or _overlap_of_smaller(item["rect"], existing["rect"]) >= 0.75
            )
            for existing in accepted_ocr
        )
        if duplicate:
            continue
        ambiguous = any(
            item["key"] != existing["key"]
            and (
                _iou(item["rect"], existing["rect"]) >= 0.40
                or _overlap_of_smaller(item["rect"], existing["rect"]) >= 0.55
            )
            for existing in accepted_ocr
        )
        if ambiguous:
            # Mark the already-retained conflicting OCR region ambiguous too.
            accepted_ocr = [
                {**existing, "ambiguous": True}
                if (
                    item["key"] != existing["key"]
                    and (
                        _iou(item["rect"], existing["rect"]) >= 0.40
                        or _overlap_of_smaller(item["rect"], existing["rect"]) >= 0.55
                    )
                ) else existing
                for existing in accepted_ocr
            ]
        item["ambiguous"] = ambiguous
        accepted_ocr.append(item)
    for item in accepted_ocr:
        append_candidate(
            VisualHint, "ocr", item["label"], None, None,
            item["frame"], item["desktop"], item["quality"],
            "ocr_confidence", False, item.get("ambiguous", False),
        )

    # OpenCV regions are unlabelled geometric hints. Remove nested and
    # overlapping duplicates already explained by UIA or OCR evidence.
    normalized_geometry: list[dict] = []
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
            "rect": rect,
            "frame": mapped[0],
            "desktop": mapped[1],
            "quality": _score(item.get("heuristic_score"), 0.0, "Geometry"),
        })
    normalized_geometry.sort(key=lambda item: (
        item["rect"][1], item["rect"][0], item["rect"][3], item["rect"][2],
        -item["quality"],
    ))
    accepted_geometry: list[dict] = []
    for item in normalized_geometry:
        # Protected-region filtering is exact: any non-zero intersection
        # suppresses the geometry candidate.
        overlaps_protected = any(
            _intersection(item["rect"], protected) > 0
            for protected in protected_regions
        )
        overlaps_trusted = any(
            _iou(item["rect"], existing["rect"]) >= 0.65
            or _overlap_of_smaller(item["rect"], existing["rect"]) >= 0.90
            for existing in normalized_uia
        )
        overlaps_ocr = any(
            _iou(item["rect"], existing["rect"]) >= 0.65
            or _overlap_of_smaller(item["rect"], existing["rect"]) >= 0.90
            for existing in accepted_ocr
        )
        overlaps_geometry = any(
            _iou(item["rect"], existing["rect"]) >= 0.65
            or _overlap_of_smaller(item["rect"], existing["rect"]) >= 0.90
            for existing in accepted_geometry
        )
        if overlaps_protected or overlaps_trusted or overlaps_ocr or overlaps_geometry:
            continue
        accepted_geometry.append(item)
    for item in accepted_geometry:
        append_candidate(
            VisualHint, "geometry", None, None, None,
            item["frame"], item["desktop"], item["quality"],
            "geometry_heuristic", False, False,
        )

    observed = now()
    if type(observed) not in {int, float} or not math.isfinite(observed):
        raise GroundingError("Observation clock returned an invalid timestamp.")
    snapshot = SomSnapshot(
        observation_id=observation_id,
        scope=scope,
        observed_monotonic=float(observed),
        ttl_seconds=float(ttl_seconds),
        candidates=tuple(candidates),
        fingerprint="",
        transform=transform,
    )
    object.__setattr__(snapshot, "fingerprint", _snapshot_fingerprint(snapshot))
    snapshot.validate(now=float(observed))
    return snapshot


def render_som_overlay(frame, snapshot: SomSnapshot, *, now: float | None = None):
    """Return a numbered in-memory BGR copy; never mutates or persists the input."""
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
        cv2.rectangle(output, (left, top), (right - 1, bottom - 1), (0, 220, 255), 2)
        cv2.putText(
            output, str(candidate.candidate_id),
            (left, max(16, top - 4)),
            cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 220, 255), 2, cv2.LINE_AA,
        )
    return output


__all__ = [
    "GroundedCandidate", "GroundedUIAControl", "VisualHint",
    "GroundingError", "ObservationIdentity", "SomSnapshot",
    "build_som_snapshot", "normalize_label", "render_som_overlay",
]
