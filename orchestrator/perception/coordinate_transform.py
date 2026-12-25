"""Immutable coordinate mapping between cropped frames and Windows desktop space."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Sequence


class CoordinateTransformError(ValueError):
    """A crop, window, virtual-screen rectangle, or coordinate is invalid."""


Rect = tuple[int, int, int, int]
Point = tuple[int, int]


def _rect(value, name: str) -> Rect:
    if not isinstance(value, (tuple, list)) or len(value) != 4:
        raise CoordinateTransformError(f"{name} must be a four-integer rectangle.")
    if any(type(part) is not int for part in value):
        raise CoordinateTransformError(f"{name} must contain integers.")
    left, top, right, bottom = value
    if right <= left or bottom <= top or right - left > 32768 or bottom - top > 32768:
        raise CoordinateTransformError(f"{name} dimensions are invalid.")
    return (left, top, right, bottom)


@dataclass(frozen=True)
class CoordinateTransform:
    """Map image-frame pixels into physical virtual-desktop coordinates.

    Rectangles use half-open edges: [left, top, right, bottom]. Negative
    desktop origins are allowed because Windows monitors may sit left or above
    the primary display. DPI scale is explicit; callers must not guess it.
    """

    crop_origin: Point
    crop_size: tuple[int, int]
    window_rect: Rect
    virtual_screen_rect: Rect
    dpi_scale: tuple[float, float] = (1.0, 1.0)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.crop_origin, tuple)
            or len(self.crop_origin) != 2
            or any(type(value) is not int for value in self.crop_origin)
        ):
            raise CoordinateTransformError("crop_origin must be an integer (x, y) point.")
        if (
            not isinstance(self.crop_size, tuple)
            or len(self.crop_size) != 2
            or any(type(value) is not int or value <= 0 or value > 32768 for value in self.crop_size)
        ):
            raise CoordinateTransformError("crop_size must contain positive bounded width and height.")
        object.__setattr__(self, "window_rect", _rect(self.window_rect, "window_rect"))
        object.__setattr__(self, "virtual_screen_rect", _rect(self.virtual_screen_rect, "virtual_screen_rect"))
        if (
            not isinstance(self.dpi_scale, tuple)
            or len(self.dpi_scale) != 2
            or any(type(value) not in {int, float} or not math.isfinite(value) or not 0.25 <= value <= 8.0 for value in self.dpi_scale)
        ):
            raise CoordinateTransformError("dpi_scale must contain finite x/y scales between 0.25 and 8.")
        width, height = self.crop_size
        left, top = self.crop_origin
        right = left + int(round(width * float(self.dpi_scale[0])))
        bottom = top + int(round(height * float(self.dpi_scale[1])))
        crop_rect = (left, top, right, bottom)
        if not self._contained(crop_rect, self.window_rect):
            raise CoordinateTransformError("The captured crop must be contained by the target window.")
        if not self._contained(crop_rect, self.virtual_screen_rect):
            raise CoordinateTransformError("The captured crop must be contained by the virtual desktop.")

    @staticmethod
    def _contained(inner: Rect, outer: Rect) -> bool:
        return (
            inner[0] >= outer[0] and inner[1] >= outer[1]
            and inner[2] <= outer[2] and inner[3] <= outer[3]
        )

    @classmethod
    def from_capture(cls, capture: dict) -> "CoordinateTransform":
        if not isinstance(capture, dict):
            raise CoordinateTransformError("Capture metadata must be a mapping.")
        try:
            origin = tuple(capture["frame_origin"])
            width = capture["width"]
            height = capture["height"]
            if type(width) is not int or type(height) is not int:
                raise TypeError("Frame dimensions must be integers.")
            size = (width, height)
            window_rect = tuple(capture["window_bounds"])
            virtual_rect = tuple(capture["virtual_screen_bounds"])
            # No implicit 100% fallback: the capture backend must state the
            # verified physical/logical coordinate scale explicitly.
            dpi = tuple(capture["dpi_scale"])
        except (KeyError, TypeError, ValueError):
            raise CoordinateTransformError("Capture metadata is missing required verified geometry.") from None
        return cls(origin, size, window_rect, virtual_rect, dpi)

    def frame_point_to_desktop(self, point: Point) -> Point:
        if (
            not isinstance(point, tuple) or len(point) != 2
            or any(type(value) is not int for value in point)
        ):
            raise CoordinateTransformError("Frame point must contain two integers.")
        x, y = point
        width, height = self.crop_size
        if not 0 <= x < width or not 0 <= y < height:
            raise CoordinateTransformError("Frame point lies outside the captured crop.")
        return (
            self.crop_origin[0] + int(round(x * float(self.dpi_scale[0]))),
            self.crop_origin[1] + int(round(y * float(self.dpi_scale[1]))),
        )

    def frame_rect_to_desktop(self, rect: Rect) -> Rect:
        left, top, right, bottom = _rect(rect, "frame_rect")
        width, height = self.crop_size
        if left < 0 or top < 0 or right > width or bottom > height:
            raise CoordinateTransformError("Frame rectangle lies outside the captured crop.")
        sx, sy = map(float, self.dpi_scale)
        origin_x, origin_y = self.crop_origin
        mapped = (
            origin_x + int(round(left * sx)),
            origin_y + int(round(top * sy)),
            origin_x + int(round(right * sx)),
            origin_y + int(round(bottom * sy)),
        )
        if not self._contained(mapped, self.window_rect) or not self._contained(mapped, self.virtual_screen_rect):
            raise CoordinateTransformError("Mapped rectangle leaves the target window or virtual desktop.")
        return mapped

    def desktop_rect_to_frame(self, rect: Rect) -> Rect | None:
        left, top, right, bottom = _rect(rect, "desktop_rect")
        sx, sy = map(float, self.dpi_scale)
        ox, oy = self.crop_origin
        width, height = self.crop_size
        mapped = (
            int(math.floor((left - ox) / sx)),
            int(math.floor((top - oy) / sy)),
            int(math.ceil((right - ox) / sx)),
            int(math.ceil((bottom - oy) / sy)),
        )
        clipped = (
            max(0, mapped[0]), max(0, mapped[1]),
            min(width, mapped[2]), min(height, mapped[3]),
        )
        if clipped[2] <= clipped[0] or clipped[3] <= clipped[1]:
            return None
        return clipped

    def as_dict(self) -> dict:
        return {
            "crop_origin": list(self.crop_origin),
            "crop_size": list(self.crop_size),
            "window_rect": list(self.window_rect),
            "virtual_screen_rect": list(self.virtual_screen_rect),
            "dpi_scale": [float(value) for value in self.dpi_scale],
            "coordinate_space": "physical_virtual_desktop",
        }


__all__ = ["CoordinateTransform", "CoordinateTransformError"]
