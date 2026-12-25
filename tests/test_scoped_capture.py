import hashlib

import numpy as np
import pytest

from orchestrator.perception.capture import (
    CaptureContractError,
    CaptureRequest,
    observe_desktop,
)


def _raw_uia(*, fingerprint="a" * 64, title="Untitled - Notepad"):
    return {
        "window": {
            "process_id": 123,
            "hwnd": 456,
            "process_name": "notepad.exe",
            "title_sha256": hashlib.sha256(title.casefold().encode("utf-8")).hexdigest(),
        },
        "elements": [{
            "name": "Save",
            "control_type": "Button",
            "automation_id": "saveButton",
            "enabled": True,
            "visible": True,
            "sensitive": False,
            "bounds": [110, 110, 150, 140],
        }],
        "uia_fingerprint": fingerprint,
        "source": "uia",
    }


def _capture(*, hwnd=456, pid=123, title="Untitled - Notepad", stored=False):
    return {
        "window": {
            "process_id": pid,
            "hwnd": hwnd,
            "process_name": "notepad.exe",
            "title": title,
        },
        "width": 40,
        "height": 30,
        "stored": stored,
        "cropped": True,
        "frame_origin": [100, 100],
        "window_bounds": [100, 100, 200, 200],
        "virtual_screen_bounds": [0, 0, 1920, 1080],
        "dpi_scale": [1.0, 1.0],
    }


def test_uia_only_observation_does_not_capture_a_screen(monkeypatch):
    import orchestrator.perception.capture as capture

    calls = []
    monkeypatch.setattr(
        capture, "_observe_raw",
        lambda *args, **kwargs: calls.append(kwargs["target"]) or _raw_uia(),
    )
    monkeypatch.setattr(
        capture, "_capture_raw",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("capture must not run")),
    )

    result = observe_desktop(
        object(), CaptureRequest(target="Notepad", include_frame=False),
    )

    assert result.frame is None
    assert result.transform is None
    assert result.observation.window.handle == 456
    assert result.observation.window.pid == 123
    assert result.observation.elements[0].label == "Save"
    assert calls == ["Notepad"]


def test_capture_is_pinned_to_observed_hwnd_and_reverified_after_capture(monkeypatch):
    import orchestrator.perception.capture as capture

    frame = np.zeros((30, 40, 3), dtype=np.uint8)
    observe_calls = []
    capture_calls = []

    def observe(_gate, *, target, max_elements, stop_check):
        observe_calls.append(target)
        return _raw_uia()

    def take_capture(_gate, *, target, stop_check):
        capture_calls.append(target)
        return frame, _capture()

    monkeypatch.setattr(capture, "_observe_raw", observe)
    monkeypatch.setattr(capture, "_capture_raw", take_capture)

    result = observe_desktop(
        object(), CaptureRequest(target="Notepad", include_frame=True),
    )

    assert capture_calls == ["hwnd:456"]
    assert observe_calls == ["Notepad", "hwnd:456"]
    assert result.observation.window.window_id == "123:456"
    assert result.captured_window_id == "123:456"
    assert result.transform.crop_size == (40, 30)
    assert result.frame is frame
    assert result.frame.flags.writeable is False
    assert result.is_fresh()


def test_capture_refuses_changed_hwnd_without_falling_back_to_foreground(monkeypatch):
    import orchestrator.perception.capture as capture

    frame = np.ones((30, 40, 3), dtype=np.uint8)
    observe_calls = []
    capture_calls = []

    monkeypatch.setattr(
        capture, "_observe_raw",
        lambda _gate, **kwargs: observe_calls.append(kwargs["target"]) or _raw_uia(),
    )
    monkeypatch.setattr(
        capture, "_capture_raw",
        lambda _gate, **kwargs: capture_calls.append(kwargs["target"]) or (frame, _capture(hwnd=999)),
    )

    with pytest.raises(CaptureContractError, match="pinned process/window identity"):
        observe_desktop(object(), CaptureRequest(target="Notepad", include_frame=True))

    assert capture_calls == ["hwnd:456"]
    assert observe_calls == ["Notepad"]
    assert np.count_nonzero(frame) == 0


def test_capture_refuses_uia_drift_after_image_and_discards_frame(monkeypatch):
    import orchestrator.perception.capture as capture

    frame = np.ones((30, 40, 3), dtype=np.uint8)
    fingerprints = iter(["a" * 64, "b" * 64])
    monkeypatch.setattr(
        capture, "_observe_raw",
        lambda *_args, **_kwargs: _raw_uia(fingerprint=next(fingerprints)),
    )
    monkeypatch.setattr(
        capture, "_capture_raw",
        lambda *_args, **_kwargs: (frame, _capture()),
    )

    with pytest.raises(CaptureContractError, match="control tree changed during capture"):
        observe_desktop(object(), CaptureRequest(include_frame=True))

    assert np.count_nonzero(frame) == 0


def test_capture_does_not_start_when_privacy_gated_uia_observation_fails(monkeypatch):
    import orchestrator.perception.capture as capture

    calls = []
    def blocked(*_args, **_kwargs):
        raise RuntimeError("privacy blocked")

    monkeypatch.setattr(capture, "_observe_raw", blocked)
    monkeypatch.setattr(
        capture, "_capture_raw",
        lambda *_args, **_kwargs: calls.append(True),
    )

    with pytest.raises(CaptureContractError, match="observation/capture failed"):
        observe_desktop(object(), CaptureRequest(include_frame=True))
    assert calls == []


def test_expected_observation_must_be_fresh_and_match_same_hwnd_and_uia(monkeypatch):
    import time
    import orchestrator.perception.capture as capture
    from orchestrator.perception.capture import _make_observation

    expected = _make_observation(_raw_uia(), ttl_seconds=10.0)
    monkeypatch.setattr(capture, "_observe_raw", lambda *_args, **_kwargs: _raw_uia())
    result = observe_desktop(
        object(),
        CaptureRequest(target="hwnd:456"),
        expected_observation=expected,
    )
    assert result.observation.window.matches(expected.window)

    stale = _make_observation(_raw_uia(), ttl_seconds=0.1)
    object.__setattr__(stale, "observed_monotonic", time.monotonic() - 1.0)
    with pytest.raises(CaptureContractError, match="missing or stale"):
        observe_desktop(object(), CaptureRequest(), expected_observation=stale)


@pytest.mark.parametrize("kwargs", [
    {"include_frame": 1},
    {"max_elements": 0},
    {"max_elements": 81},
    {"ttl_seconds": 0},
    {"ttl_seconds": 31},
    {"target": ""},
])
def test_capture_request_rejects_unbounded_or_invalid_options(kwargs):
    with pytest.raises(CaptureContractError):
        CaptureRequest(**kwargs)


def test_capture_refuses_persisted_or_uncropped_backend_frames(monkeypatch):
    import orchestrator.perception.capture as capture

    frame = np.zeros((30, 40, 3), dtype=np.uint8)
    monkeypatch.setattr(capture, "_observe_raw", lambda *_args, **_kwargs: _raw_uia())
    monkeypatch.setattr(
        capture, "_capture_raw",
        lambda *_args, **_kwargs: (frame, _capture(stored=True)),
    )
    with pytest.raises(CaptureContractError, match="pinned process/window identity"):
        observe_desktop(object(), CaptureRequest(include_frame=True))


def test_scoped_capture_repr_does_not_include_sensitive_labels_or_pixel_data(monkeypatch):
    import orchestrator.perception.capture as capture

    frame = np.full((30, 40, 3), 255, dtype=np.uint8)
    monkeypatch.setattr(capture, "_observe_raw", lambda *_args, **_kwargs: _raw_uia())
    monkeypatch.setattr(capture, "_capture_raw", lambda *_args, **_kwargs: (frame, _capture()))

    result = observe_desktop(object(), CaptureRequest(include_frame=True))
    rendered = repr(result)
    assert "Save" not in rendered
    assert "255" not in rendered
    assert "Notepad" not in rendered


def test_typed_capture_backend_does_not_activate_or_focus_another_window(monkeypatch):
    import desktop_automation
    import orchestrator.perception.capture as capture

    calls = []
    monkeypatch.setattr(
        desktop_automation, "capture_screen",
        lambda gate, **kwargs: calls.append(kwargs) or ("frame", {"stored": False}),
    )
    capture._capture_raw(object(), target="hwnd:456", stop_check=None)
    assert calls[0]["target"] == "hwnd:456"
    assert calls[0]["activate_target"] is False


def test_release_overwrites_the_owned_read_only_frame(monkeypatch):
    import orchestrator.perception.capture as capture

    frame = np.full((30, 40, 3), 91, dtype=np.uint8)
    monkeypatch.setattr(capture, "_observe_raw", lambda *_a, **_k: _raw_uia())
    monkeypatch.setattr(capture, "_capture_raw", lambda *_a, **_k: (frame, _capture()))

    result = observe_desktop(object(), CaptureRequest(include_frame=True))
    assert result.frame.flags.writeable is False
    result.release()
    assert np.count_nonzero(frame) == 0
