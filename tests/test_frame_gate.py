import numpy as np
import pytest

from orchestrator.perception.frame_gate import FrameGate, FrameGateError


def test_first_frame_is_full_and_identical_frame_is_unchanged():
    gate = FrameGate()
    frame = np.zeros((240, 320, 3), dtype=np.uint8)

    first = gate.feed(frame, scope="123:456")
    second = gate.feed(frame.copy(), scope="123:456")

    assert first.kind == "full"
    assert first.bounds == (0, 0, 320, 240)
    assert second.kind == "unchanged"
    assert second.bounds is None
    assert second.changed_cells == 0


def test_localized_change_returns_frame_local_bounding_box():
    gate = FrameGate()
    baseline = np.zeros((480, 640, 3), dtype=np.uint8)
    changed = baseline.copy()
    changed[100:220, 180:340] = 255

    gate.feed(baseline, scope="123:456")
    result = gate.feed(changed, scope="123:456")

    assert result.kind == "delta"
    assert result.bounds is not None
    left, top, right, bottom = result.bounds
    assert left <= 180 and top <= 100
    assert right >= 340 and bottom >= 220
    assert result.changed_cells > 0


def test_subthreshold_changes_accumulate_against_last_reported_baseline():
    gate = FrameGate(threshold=6)
    baseline = np.zeros((240, 320, 3), dtype=np.uint8)
    slight = baseline.copy()
    meaningful = baseline.copy()
    slight[40:80, 50:100] = 3
    meaningful[40:80, 50:100] = 8

    gate.feed(baseline, scope="123:456")
    assert gate.feed(slight, scope="123:456").kind == "unchanged"
    assert gate.feed(meaningful, scope="123:456").kind == "delta"


def test_window_scope_or_geometry_change_forces_full_observation():
    gate = FrameGate()
    frame = np.zeros((240, 320, 3), dtype=np.uint8)
    gate.feed(frame, scope="123:456")

    new_window = gate.feed(frame, scope="123:789")
    new_size = gate.feed(np.zeros((300, 400, 3), dtype=np.uint8), scope="123:789")

    assert new_window.kind == "full"
    assert new_window.reason == "scope_changed"
    assert new_size.kind == "full"
    assert new_size.reason == "geometry_changed"
    assert new_size.bounds == (0, 0, 400, 300)


def test_large_scene_change_forces_full_frame():
    gate = FrameGate()
    baseline = np.zeros((240, 320, 3), dtype=np.uint8)
    gate.feed(baseline, scope="123:456")

    changed = np.full_like(baseline, 255)
    result = gate.feed(changed, scope="123:456")

    assert result.kind == "full"
    assert result.reason == "large_scene_change"


@pytest.mark.parametrize(
    "frame",
    [
        None,
        np.zeros((10, 10), dtype=np.uint8),
        np.zeros((10, 10, 3), dtype=np.float32),
    ],
)
def test_invalid_frame_is_rejected(frame):
    with pytest.raises(FrameGateError):
        FrameGate().feed(frame, scope="123:456")


def test_invalid_scope_is_rejected():
    with pytest.raises(FrameGateError):
        FrameGate().feed(np.zeros((10, 10, 3), dtype=np.uint8), scope="")
