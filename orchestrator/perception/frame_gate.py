"""Bounded in-memory frame-change gate for Skyfall's Windows perception path.

The gate retains only a small luma grid, never a screenshot. It is a compute
optimization, not action evidence, target authorization, or a replacement for
fresh UIA inspection.
"""
from __future__ import annotations

from dataclasses import dataclass
from threading import RLock
from typing import Literal

import cv2
import numpy as np


class FrameGateError(ValueError):
    """A frame, scope, or frame-gate configuration is malformed."""


@dataclass(frozen=True)
class FrameChange:
    kind: Literal["full", "delta", "unchanged"]
    bounds: tuple[int, int, int, int] | None
    changed_ratio: float
    changed_cells: int
    reason: str

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "bounds": list(self.bounds) if self.bounds is not None else None,
            "changed_ratio": round(self.changed_ratio, 6),
            "changed_cells": self.changed_cells,
            "reason": self.reason,
        }


class FrameGate:
    """Compare scoped BGR frames through a coarse luma grid.

    Defaults match the conservative Freefall-style sampling dimensions:
    256x160 cells, with a six-level luma threshold. Below-threshold updates do
    not move the baseline, so gradual small changes can accumulate.
    """

    def __init__(
        self,
        *,
        threshold: int = 6,
        grid_width: int = 256,
        grid_height: int = 160,
        max_changed_ratio: float = 0.40,
        max_frame_pixels: int = 16 * 1024 * 1024,
    ):
        if type(threshold) is not int or not 0 <= threshold <= 255:
            raise FrameGateError("threshold must be an integer from 0 to 255.")
        if type(grid_width) is not int or not 16 <= grid_width <= 512:
            raise FrameGateError("grid_width must be an integer from 16 to 512.")
        if type(grid_height) is not int or not 16 <= grid_height <= 512:
            raise FrameGateError("grid_height must be an integer from 16 to 512.")
        if (
            isinstance(max_changed_ratio, bool)
            or not isinstance(max_changed_ratio, (int, float))
            or not 0 < max_changed_ratio <= 1
        ):
            raise FrameGateError("max_changed_ratio must be in (0, 1].")
        if type(max_frame_pixels) is not int or not 1 <= max_frame_pixels <= 64 * 1024 * 1024:
            raise FrameGateError("max_frame_pixels is outside the supported range.")

        self.threshold = threshold
        self.grid_width = grid_width
        self.grid_height = grid_height
        self.max_changed_ratio = float(max_changed_ratio)
        self.max_frame_pixels = max_frame_pixels
        self._last_grid = None
        self._scope = None
        self._frame_size = None
        self._lock = RLock()

    def reset(self) -> None:
        """Discard the coarse baseline and its process/window identity."""
        with self._lock:
            self._last_grid = None
            self._scope = None
            self._frame_size = None

    def feed(self, frame, *, scope: str) -> FrameChange:
        """Classify one BGR frame within a caller-provided process/window scope."""
        if not isinstance(scope, str) or not scope.strip() or len(scope) > 256:
            raise FrameGateError("A non-empty, bounded process/window scope is required.")
        if (
            not isinstance(frame, np.ndarray)
            or frame.ndim != 3
            or frame.shape[2] != 3
            or frame.dtype != np.uint8
            or frame.size == 0
        ):
            raise FrameGateError("FrameGate expects a non-empty uint8 BGR image.")

        height, width = frame.shape[:2]
        if width < 1 or height < 1 or width * height > self.max_frame_pixels:
            raise FrameGateError("Frame dimensions exceed the configured pixel limit.")

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        sampled = cv2.resize(
            gray,
            (self.grid_width, self.grid_height),
            interpolation=cv2.INTER_AREA,
        )
        current_scope = scope.strip()
        frame_size = (width, height)

        with self._lock:
            if self._last_grid is None:
                self._store_baseline(sampled, current_scope, frame_size)
                return FrameChange(
                    "full", (0, 0, width, height), 1.0,
                    self.grid_width * self.grid_height, "no_base",
                )

            if self._scope != current_scope or self._frame_size != frame_size:
                reason = "scope_changed" if self._scope != current_scope else "geometry_changed"
                self._store_baseline(sampled, current_scope, frame_size)
                return FrameChange(
                    "full", (0, 0, width, height), 1.0,
                    self.grid_width * self.grid_height, reason,
                )

            difference = np.abs(sampled.astype(np.int16) - self._last_grid.astype(np.int16))
            changed = difference > self.threshold
            changed_cells = int(np.count_nonzero(changed))
            if changed_cells == 0:
                # Deliberately retain the old baseline so subtle changes add up.
                return FrameChange("unchanged", None, 0.0, 0, "below_threshold")

            changed_ratio = changed_cells / float(self.grid_width * self.grid_height)
            self._store_baseline(sampled, current_scope, frame_size)

            if changed_ratio > self.max_changed_ratio:
                return FrameChange(
                    "full", (0, 0, width, height), changed_ratio,
                    changed_cells, "large_scene_change",
                )

            ys, xs = np.nonzero(changed)
            left = int((int(xs.min()) * width) // self.grid_width)
            top = int((int(ys.min()) * height) // self.grid_height)
            right = min(width, int(np.ceil((int(xs.max()) + 1) * width / self.grid_width)))
            bottom = min(height, int(np.ceil((int(ys.max()) + 1) * height / self.grid_height)))
            return FrameChange(
                "delta", (left, top, right, bottom), changed_ratio,
                changed_cells, "pixel_change",
            )

    def _store_baseline(self, sampled, scope: str, frame_size: tuple[int, int]) -> None:
        self._last_grid = sampled.copy()
        self._scope = scope
        self._frame_size = frame_size


__all__ = ["FrameChange", "FrameGate", "FrameGateError"]
