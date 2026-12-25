"""Scoped, privacy-preserving desktop perception and grounding helpers."""

from .coordinate_transform import CoordinateTransform, CoordinateTransformError
from .frame_gate import FrameChange, FrameGate, FrameGateError
from .som import (
    GroundedCandidate,
    GroundedUIAControl,
    GroundingError,
    ObservationIdentity,
    SomSnapshot,
    VisualHint,
    build_som_snapshot,
    render_som_overlay,
)
from .grounding import (
    AnnotatedFrame,
    GroundingMatch,
    annotate_snapshot,
    locate_target,
)

__all__ = [
    "CoordinateTransform", "CoordinateTransformError",
    "FrameChange", "FrameGate", "FrameGateError",
    "GroundedCandidate", "GroundedUIAControl", "VisualHint",
    "GroundingError", "ObservationIdentity", "SomSnapshot",
    "AnnotatedFrame", "GroundingMatch",
    "build_som_snapshot", "render_som_overlay",
    "locate_target", "annotate_snapshot",
]
