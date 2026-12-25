"""Scoped, privacy-preserving desktop perception helpers."""

from .coordinate_transform import CoordinateTransform, CoordinateTransformError
from .frame_gate import FrameChange, FrameGate, FrameGateError
from .som import GroundedCandidate, GroundingError, SomSnapshot, build_som_snapshot, render_som_overlay

__all__ = [
    "CoordinateTransform", "CoordinateTransformError",
    "FrameChange", "FrameGate", "FrameGateError",
    "GroundedCandidate", "GroundingError", "SomSnapshot",
    "build_som_snapshot", "render_som_overlay",
]
