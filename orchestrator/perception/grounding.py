"""Typed, read-only locate and annotation APIs for fresh SOM observations.

These APIs return descriptive evidence only. They do not dispatch input, grant
permission, persist images, or perform network/model calls.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .som import (
    GroundedUIAControl,
    GroundingError,
    ObservationIdentity,
    SomSnapshot,
    VisualHint,
    _parse_scope,
    normalize_label,
    render_som_overlay,
)


@dataclass(frozen=True, repr=False)
class GroundingMatch:
    """One unambiguous exact-label match with its trusted candidate type."""

    candidate: GroundedUIAControl | VisualHint = field(repr=False)
    identity: ObservationIdentity

    @property
    def candidate_id(self) -> int:
        return self.candidate.candidate_id

    @property
    def source(self) -> str:
        return self.candidate.source

    @property
    def control_type(self) -> str | None:
        return self.candidate.control_type

    @property
    def frame_bounds(self) -> tuple[int, int, int, int]:
        return self.candidate.frame_bounds

    @property
    def desktop_bounds(self) -> tuple[int, int, int, int]:
        return self.candidate.desktop_bounds

    @property
    def observation_id(self) -> str:
        return self.identity.observation_id

    @property
    def fingerprint(self) -> str:
        return self.identity.fingerprint


@dataclass(frozen=True, repr=False)
class AnnotatedFrame:
    """Read-only in-memory annotated BGR frame bound to its source observation."""

    image: np.ndarray = field(repr=False, compare=False)
    identity: ObservationIdentity

    @property
    def shape(self) -> tuple[int, ...]:
        return self.image.shape


def _validated_identity(
    snapshot: SomSnapshot,
    *,
    now: float | None = None,
) -> ObservationIdentity:
    snapshot.validate(now=now)
    process_id, hwnd = _parse_scope(snapshot.scope)
    identity = ObservationIdentity(
        observation_id=snapshot.observation_id,
        scope=snapshot.scope,
        process_id=process_id,
        hwnd=hwnd,
        fingerprint=snapshot.fingerprint,
        observed_monotonic=float(snapshot.observed_monotonic),
        ttl_seconds=float(snapshot.ttl_seconds),
    )
    if not identity.is_fresh(now=now):
        raise GroundingError("Grounding observation identity is stale.")
    return identity


def _check_expected_identity(
    actual: ObservationIdentity,
    expected: ObservationIdentity | None,
) -> None:
    if expected is None:
        return
    if not isinstance(expected, ObservationIdentity):
        raise GroundingError("expected_identity must be an ObservationIdentity.")
    if expected != actual:
        raise GroundingError(
            "Grounding request belongs to a different observation, fingerprint, PID/HWND scope, or TTL."
        )


def locate_target(
    snapshot: SomSnapshot,
    target_description: str,
    *,
    expected_identity: ObservationIdentity | None = None,
    now: float | None = None,
) -> GroundingMatch:
    """Locate one exact normalized UIA label or OCR label without performing input.

    A UIA match is returned as `GroundedUIAControl`. An OCR match is returned
    as `VisualHint` and remains read-only. Ambiguous matches are rejected.
    OpenCV geometry hints have no labels and therefore cannot match a string.
    """
    identity = _validated_identity(snapshot, now=now)
    _check_expected_identity(identity, expected_identity)

    normalized = normalize_label(target_description, max_length=200)
    if normalized is None:
        raise GroundingError("Target description must contain 1–200 safe characters.")
    _, target_key = normalized

    matches = []
    for candidate in snapshot.candidates:
        candidate_label = normalize_label(candidate.label, max_length=200)
        if candidate_label is not None and candidate_label[1] == target_key:
            matches.append(candidate)

    if not matches:
        raise GroundingError("No exact candidate label matches the requested target.")
    if len(matches) != 1:
        raise GroundingError("Target description is ambiguous in this observation.")

    candidate = matches[0]
    if candidate.ambiguous:
        raise GroundingError("Target candidate overlaps conflicting evidence and is ambiguous.")
    if isinstance(candidate, GroundedUIAControl):
        if not candidate.actionable:
            raise GroundingError("UIA target is ambiguous and is not actionable.")
    elif not isinstance(candidate, VisualHint):
        raise GroundingError("Target candidate has an unsupported grounding type.")

    return GroundingMatch(candidate=candidate, identity=identity)


def annotate_snapshot(
    frame: np.ndarray,
    snapshot: SomSnapshot,
    *,
    expected_identity: ObservationIdentity | None = None,
    now: float | None = None,
) -> AnnotatedFrame:
    """Render numbered candidate badges onto a validated in-memory BGR copy.

    The result is read-only and carries the exact source observation identity.
    No screenshot or annotation bytes are written to disk or transmitted.
    """
    identity = _validated_identity(snapshot, now=now)
    _check_expected_identity(identity, expected_identity)
    annotated = render_som_overlay(frame, snapshot, now=now)
    # Back the public array with immutable bytes. Merely clearing NumPy's
    # WRITEABLE flag on an owning array can be reversed by the recipient.
    immutable_pixels = annotated.tobytes(order="C")
    read_only = np.frombuffer(immutable_pixels, dtype=np.uint8).reshape(annotated.shape)
    del annotated
    return AnnotatedFrame(image=read_only, identity=identity)


__all__ = [
    "AnnotatedFrame",
    "GroundingMatch",
    "annotate_snapshot",
    "locate_target",
]
