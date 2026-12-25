"""Typed, privacy-gated desktop observation and exact-window capture.

This module composes the existing SafetyGate-backed Windows UIA/capture
primitives. It never stores screenshots and never falls back to another
foreground window when an explicit HWND target changes or disappears.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import math
import time
from typing import Callable
from uuid import uuid4

import numpy as np

from ..action_contract import (
    DesktopObservation,
    EvidenceSource,
    ObservedElement,
    WindowIdentity,
)
from .coordinate_transform import CoordinateTransform, CoordinateTransformError


class CaptureContractError(RuntimeError):
    """A scoped observation/capture could not be verified safely."""


@dataclass(frozen=True)
class CaptureRequest:
    """A bounded request for one UIA observation and optional window crop."""

    target: str | None = None
    include_frame: bool = False
    max_elements: int = 80
    ttl_seconds: float = 5.0

    def __post_init__(self) -> None:
        if self.target is not None and (
            not isinstance(self.target, str) or not self.target.strip() or len(self.target) > 512
        ):
            raise CaptureContractError("Capture target must be a non-empty bounded selector.")
        if type(self.include_frame) is not bool:
            raise CaptureContractError("include_frame must be a boolean.")
        if type(self.max_elements) is not int or not 1 <= self.max_elements <= 80:
            raise CaptureContractError("UIA observation is limited to 1–80 controls.")
        if (
            isinstance(self.ttl_seconds, bool)
            or not isinstance(self.ttl_seconds, (int, float))
            or not 0.1 <= float(self.ttl_seconds) <= 30.0
        ):
            raise CaptureContractError("Observation TTL must be between 0.1 and 30 seconds.")


@dataclass(frozen=True, repr=False)
class ScopedDesktopObservation:
    """A privacy-filtered UIA observation optionally paired with one verified crop.

    The frame is held in memory only and hidden from repr/equality. Callers
    must treat it as sensitive and release it promptly after local processing.
    """

    observation: DesktopObservation = field(repr=False)
    frame: np.ndarray | None = field(default=None, repr=False, compare=False)
    transform: CoordinateTransform | None = None
    captured_monotonic: float | None = None
    captured_window_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.observation, DesktopObservation):
            raise CaptureContractError("A validated DesktopObservation is required.")
        has_frame = self.frame is not None
        if has_frame:
            if (
                not isinstance(self.frame, np.ndarray)
                or self.frame.ndim != 3
                or self.frame.shape[2] != 3
                or self.frame.dtype != np.uint8
                or self.frame.size == 0
            ):
                raise CaptureContractError("Captured frame must be a non-empty uint8 BGR array.")
            if not isinstance(self.transform, CoordinateTransform):
                raise CaptureContractError("Captured frame requires a validated CoordinateTransform.")
            if self.frame.shape[1::-1] != self.transform.crop_size:
                raise CaptureContractError("Captured frame dimensions do not match the coordinate transform.")
            if not isinstance(self.captured_monotonic, (int, float)):
                raise CaptureContractError("Capture timestamp is missing.")
            if self.captured_window_id != self.observation.window.window_id:
                raise CaptureContractError("Captured frame is not bound to the observed HWND/PID.")
            try:
                self.frame.setflags(write=False)
            except Exception:
                raise CaptureContractError("Captured frame could not be made read-only.") from None
        elif (
            self.transform is not None
            or self.captured_monotonic is not None
            or self.captured_window_id is not None
        ):
            raise CaptureContractError("Capture metadata cannot be supplied without a frame.")

    def __repr__(self) -> str:
        return (
            "ScopedDesktopObservation("
            f"window_id={self.observation.window.window_id!r}, "
            f"elements={len(self.observation.elements)}, "
            f"has_frame={self.frame is not None})"
        )

    def is_fresh(self, *, now_monotonic: float | None = None) -> bool:
        return self.observation.is_fresh(now_monotonic)

    def release(self) -> None:
        """Best-effort overwrite of the owned in-memory frame and drop its pixels."""
        if self.frame is None:
            return
        try:
            self.frame.setflags(write=True)
            self.frame.fill(0)
        except Exception:
            # The frame remains short-lived and is never persisted by this API.
            pass


def _observe_raw(safety_gate, *, target, max_elements, stop_check):
    from desktop_automation import observe_active_window_for_hybrid

    return observe_active_window_for_hybrid(
        safety_gate,
        target=target,
        max_elements=max_elements,
        stop_check=stop_check,
    )


def _capture_raw(safety_gate, *, target, stop_check):
    from desktop_automation import capture_screen

    # This read-only contract refuses to activate another window. The selected
    # HWND must already be foreground or the capture backend fails closed.
    return capture_screen(
        safety_gate, target=target, stop_check=stop_check, activate_target=False,
    )


def _check_stop(stop_check: Callable[[], None] | None) -> None:
    if stop_check is not None:
        stop_check()


def _title_hash(title: str) -> str:
    return hashlib.sha256(title.casefold().encode("utf-8")).hexdigest()


def _make_observation(raw: dict, *, ttl_seconds: float) -> DesktopObservation:
    if not isinstance(raw, dict):
        raise CaptureContractError("UIA observer returned an invalid result.")
    window = raw.get("window")
    if not isinstance(window, dict):
        raise CaptureContractError("UIA observer did not return a window identity.")
    pid = window.get("process_id")
    hwnd = window.get("hwnd")
    process_name = window.get("process_name")
    process_created_at = window.get("process_created_at")
    title_sha256 = window.get("title_sha256")
    fingerprint = raw.get("uia_fingerprint")
    if (
        type(pid) is not int or pid <= 0
        or type(hwnd) is not int or hwnd <= 0
        or not isinstance(process_name, str) or not process_name.strip()
        or (
            process_created_at is not None and (
                isinstance(process_created_at, bool)
                or not isinstance(process_created_at, (int, float))
                or not math.isfinite(process_created_at)
                or process_created_at <= 0
            )
        )
        or not isinstance(title_sha256, str) or len(title_sha256) != 64
        or not isinstance(fingerprint, str) or len(fingerprint) != 64
    ):
        raise CaptureContractError("UIA observer returned incomplete or invalid window identity.")
    elements_raw = raw.get("elements")
    if not isinstance(elements_raw, list) or len(elements_raw) > 80:
        raise CaptureContractError("UIA observer returned an invalid control list.")
    elements = []
    for item in elements_raw:
        if not isinstance(item, dict):
            raise CaptureContractError("UIA observer returned an invalid control record.")
        try:
            elements.append(ObservedElement(
                label=item.get("name"),
                control_type=item.get("control_type"),
                automation_id=item.get("automation_id") or "",
                visible=item.get("visible"),
                enabled=item.get("enabled"),
                # UIA labels are semantic anchors. Geometry is carried separately
                # by CoordinateTransform; do not force negative secondary-monitor
                # desktop coordinates through the older non-negative bounds contract.
                bounds=None,
                sensitive=item.get("sensitive"),
            ))
        except Exception as exc:
            raise CaptureContractError(
                f"UIA observer returned an invalid control record ({type(exc).__name__})."
            ) from None
    return DesktopObservation(
        observation_id=uuid4().hex,
        source=EvidenceSource.UIA,
        window=WindowIdentity(
            pid=pid,
            handle=hwnd,
            process_name=process_name,
            title_sha256=title_sha256,
            process_created_at=process_created_at,
        ),
        elements=tuple(elements),
        observed_monotonic=time.monotonic(),
        ttl_seconds=float(ttl_seconds),
        host_fingerprint=fingerprint,
    )


def _capture_matches_window(capture: dict, expected: WindowIdentity) -> bool:
    if not isinstance(capture, dict) or capture.get("stored") is not False or capture.get("cropped") is not True:
        return False
    window = capture.get("window")
    if not isinstance(window, dict):
        return False
    return (
        window.get("process_id") == expected.pid
        and window.get("hwnd") == expected.handle
        and isinstance(window.get("process_name"), str)
        and window["process_name"].casefold() == expected.process_name.casefold()
        and (
            window.get("title_sha256")
            if isinstance(window.get("title_sha256"), str)
            else (
                hashlib.sha256(window["title"].casefold().encode("utf-8")).hexdigest()
                if isinstance(window.get("title"), str) else None
            )
        ) == expected.title_sha256
        and window.get("process_created_at") == expected.process_created_at
    )


def observe_desktop(
    safety_gate,
    request: CaptureRequest | None = None,
    *,
    expected_observation: DesktopObservation | None = None,
    stop_check: Callable[[], None] | None = None,
) -> ScopedDesktopObservation:
    """Return a fresh UIA observation and optionally its exact-HWND screen crop.

    For frame capture, UIA is read before and after the capture. The capture is
    pinned to the observed HWND, then checked against PID, process name,
    title hash, and UIA fingerprint. Any drift fails closed without fallback.
    """
    request = request or CaptureRequest()
    if not isinstance(request, CaptureRequest):
        raise CaptureContractError("request must be a CaptureRequest.")
    if expected_observation is not None:
        if not isinstance(expected_observation, DesktopObservation) or not expected_observation.is_fresh():
            raise CaptureContractError("Expected observation is missing or stale.")
        pinned_target = f"hwnd:{expected_observation.window.handle}"
        if request.target not in (None, pinned_target):
            raise CaptureContractError("Requested target does not match the expected observation HWND.")
        first_target = pinned_target
    else:
        first_target = request.target

    _check_stop(stop_check)
    try:
        first_raw = _observe_raw(
            safety_gate,
            target=first_target,
            max_elements=request.max_elements,
            stop_check=stop_check,
        )
        first = _make_observation(first_raw, ttl_seconds=request.ttl_seconds)
        if expected_observation is not None and (
            not expected_observation.window.matches(first.window)
            or expected_observation.host_fingerprint != first.host_fingerprint
        ):
            raise CaptureContractError("Expected UIA identity or fingerprint changed; a new observation is required.")
        if not request.include_frame:
            return ScopedDesktopObservation(first)

        _check_stop(stop_check)
        pinned_target = f"hwnd:{first.window.handle}"
        frame = None
        try:
            frame, capture = _capture_raw(
                safety_gate, target=pinned_target, stop_check=stop_check,
            )
            _check_stop(stop_check)
            if not _capture_matches_window(capture, first.window):
                raise CaptureContractError("Captured frame does not match the pinned process/window identity.")
            if (
                not isinstance(frame, np.ndarray)
                or frame.ndim != 3
                or frame.shape[2] != 3
                or frame.dtype != np.uint8
                or frame.size == 0
                or capture.get("width") != frame.shape[1]
                or capture.get("height") != frame.shape[0]
            ):
                raise CaptureContractError("Capture backend returned invalid frame dimensions or pixels.")
            transform = CoordinateTransform.from_capture(capture)
            if transform.crop_size != (frame.shape[1], frame.shape[0]):
                raise CaptureContractError("Capture geometry does not match the cropped frame.")

            _check_stop(stop_check)
            final_raw = _observe_raw(
                safety_gate,
                target=pinned_target,
                max_elements=request.max_elements,
                stop_check=stop_check,
            )
            final_observation = _make_observation(final_raw, ttl_seconds=request.ttl_seconds)
            if (
                not first.window.matches(final_observation.window)
                or first.host_fingerprint != final_observation.host_fingerprint
            ):
                raise CaptureContractError("UIA identity or control tree changed during capture; evidence discarded.")
            _check_stop(stop_check)
            return ScopedDesktopObservation(
                final_observation,
                frame=frame,
                transform=transform,
                captured_monotonic=time.monotonic(),
                captured_window_id=final_observation.window.window_id,
            )
        except Exception:
            # Do not keep a rejected screenshot alive after identity/drift failure.
            if isinstance(frame, np.ndarray):
                try:
                    frame.fill(0)
                except Exception:
                    pass
            raise
    except CaptureContractError:
        raise
    except Exception as exc:
        raise CaptureContractError(
            f"Privacy-gated desktop observation/capture failed ({type(exc).__name__})."
        ) from None


__all__ = [
    "CaptureContractError",
    "CaptureRequest",
    "ScopedDesktopObservation",
    "observe_desktop",
]
