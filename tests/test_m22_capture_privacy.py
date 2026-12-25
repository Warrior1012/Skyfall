"""Adversarial M22 capture privacy and identity regression tests."""
import hashlib
from types import SimpleNamespace

import numpy as np
import pytest

import desktop_automation
from safety import SafetyError
from orchestrator.action_contract import WindowIdentity
from orchestrator.perception.capture import (
    CaptureContractError, CaptureRequest, _make_observation, observe_desktop,
)
from orchestrator.perception.coordinate_transform import (
    CoordinateTransform, CoordinateTransformError,
)


SECRET_URL = "https://private.example/app?access_token=URL-SECRET#fragment-secret"
SECRET_TITLE = "Private tab title URL-SECRET"


class _Address:
    def __init__(self, *, automation_id="omnibox", value=SECRET_URL):
        self.element_info = SimpleNamespace(
            automation_id=automation_id, control_type="Edit",
        )
        self.value = value
        self.reads = 0

    def is_visible(self):
        return True

    def is_enabled(self):
        return True

    def get_value(self):
        self.reads += 1
        return self.value


class _BrowserWindow:
    def __init__(self, address):
        self.address = address

    def child_window(self, **_kwargs):
        return self

    def wrapper_object(self):
        return self.address


class _EditControl:
    def __init__(self, *, name="PASSWORD-VALUE-SECRET", automation_id="passwordInput"):
        self.element_info = SimpleNamespace(
            control_type="Edit", name=name, automation_id=automation_id,
        )

    def rectangle(self):
        return SimpleNamespace(left=10, top=20, right=110, bottom=50)

    def is_enabled(self):
        return True

    def is_visible(self):
        return True


def _identity_raw(*, created_at=1000.0):
    return {
        "window": {
            "process_id": 101,
            "hwnd": 202,
            "process_name": "notepad.exe",
            "title_sha256": hashlib.sha256(b"untitled - notepad").hexdigest(),
            "process_created_at": created_at,
        },
        "elements": [{
            "name": "Save",
            "control_type": "Button",
            "automation_id": "save",
            "visible": True,
            "enabled": True,
            "sensitive": False,
        }],
        "uia_fingerprint": "a" * 64,
    }


@pytest.mark.parametrize("process_name", [
    "vivaldi.exe", "thorium.exe", "mybrowser.exe", "com.example.secure-browser.exe",
])
def test_unapproved_browser_families_fail_closed_before_capture(process_name):
    assert desktop_automation._looks_like_browser_process(process_name) is True
    with pytest.raises(desktop_automation.DesktopAutomationError, match="not yet supported"):
        desktop_automation._browser_url(object(), process_name)


def test_browser_address_bar_never_reads_an_edit_marked_password(monkeypatch):
    address = _Address()
    monkeypatch.setattr(desktop_automation, "_is_password_edit_control", lambda *_: True)

    with pytest.raises(desktop_automation.DesktopAutomationError, match="password field"):
        desktop_automation._browser_url(_BrowserWindow(address), "chrome.exe")

    assert address.reads == 0


def test_browser_address_bar_fails_closed_when_password_status_is_unknown(monkeypatch):
    address = _Address()
    def unknown(*_args):
        raise RuntimeError("provider did not expose IsPassword")
    monkeypatch.setattr(desktop_automation, "_is_password_edit_control", unknown)

    with pytest.raises(desktop_automation.DesktopAutomationError, match="sensitivity could not be verified"):
        desktop_automation._browser_url(_BrowserWindow(address), "chrome.exe")

    assert address.reads == 0


def test_browser_context_uses_url_only_for_local_gate_and_redacts_title_and_url(monkeypatch):
    calls = []
    address_url = SECRET_URL

    class Gate:
        def assert_capture_allowed(self, title, process, *, url=""):
            calls.append((title, process, bool(url)))

    monkeypatch.setattr(desktop_automation, "_ensure_per_monitor_dpi_awareness_v2", lambda: None)
    monkeypatch.setattr(
        desktop_automation, "_active_window",
        lambda: (object(), SECRET_TITLE, "chrome.exe", 101),
    )
    monkeypatch.setattr(desktop_automation, "_window_handle", lambda _window: 202)
    monkeypatch.setattr(desktop_automation, "_process_created_at", lambda _pid: 1000.0)
    monkeypatch.setattr(desktop_automation, "_browser_url", lambda _window, _process: address_url)

    _window, context = desktop_automation._context(Gate())

    assert calls == [
        (SECRET_TITLE, "chrome.exe", False),
        (SECRET_TITLE, "chrome.exe", True),
    ]
    assert context["title"] == ""
    assert context["url"] == ""
    assert context["title_sha256"] == hashlib.sha256(SECRET_TITLE.casefold().encode()).hexdigest()
    assert SECRET_TITLE not in repr(context)
    assert "URL-SECRET" not in repr(context)
    assert "fragment-secret" not in repr(context)
    assert context["process_created_at"] == 1000.0


def test_browser_tab_title_is_not_returned_by_window_listing(monkeypatch):
    monkeypatch.setattr(
        desktop_automation, "_enumerate_windows",
        lambda: [(202, object(), SECRET_TITLE, "chrome.exe", 101)],
    )

    class Gate:
        def assert_capture_allowed(self, title, process, *, url=""):
            assert title == SECRET_TITLE
            assert process == "chrome.exe"

    monkeypatch.setattr(desktop_automation, "_browser_url", lambda *_args: "https://private.example/")
    result = desktop_automation.list_windows(Gate())

    assert result["windows"] == [{
        "title": "Browser window",
        "process_name": "chrome.exe",
        "process_id": 101,
        "hwnd": 202,
    }]
    assert SECRET_TITLE not in repr(result)


def test_browser_tab_title_is_not_returned_in_target_description_or_ambiguity(monkeypatch):
    original_resolve = desktop_automation._resolve_window_target
    monkeypatch.setattr(
        desktop_automation, "_resolve_window_target",
        lambda _query: (object(), SECRET_TITLE, "chrome.exe", 101, 202),
    )
    description = desktop_automation.describe_target("Chrome")
    assert description == 'window "Browser window" (chrome.exe)'
    assert SECRET_TITLE not in description

    monkeypatch.setattr(desktop_automation, "_resolve_window_target", original_resolve)
    monkeypatch.setattr(
        desktop_automation, "_enumerate_windows",
        lambda: [
            (202, object(), SECRET_TITLE, "chrome.exe", 101),
            (203, object(), "Other private tab", "chrome.exe", 101),
        ],
    )
    with pytest.raises(desktop_automation.DesktopAutomationError) as error:
        desktop_automation._resolve_window_target("chrome.exe")
    assert SECRET_TITLE not in str(error.value)
    assert "Other private tab" not in str(error.value)
    assert "Browser window" in str(error.value)


def test_foreground_drift_during_capture_discards_and_wipes_temporary_frame(monkeypatch):
    import sys

    frame = np.full((80, 100, 3), 177, dtype=np.uint8)
    camera = SimpleNamespace(is_capturing=False)

    def start(**_kwargs):
        camera.is_capturing = True

    def stop():
        camera.is_capturing = False

    camera.start = start
    camera.stop = stop
    camera.get_latest_frame = lambda **_kwargs: frame
    context = {
        "title": "Notepad",
        "title_sha256": hashlib.sha256(b"notepad").hexdigest(),
        "process_name": "notepad.exe",
        "process_id": 101,
        "process_created_at": 1000.0,
        "hwnd": 202,
    }
    monkeypatch.setattr(desktop_automation, "_context", lambda *_args, **_kwargs: (object(), context))
    monkeypatch.setattr(desktop_automation, "_assert_no_password_fields", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(desktop_automation, "_monitor_for_window", lambda _hwnd: (0, 0, (0, 0, 100, 80)))
    monkeypatch.setattr(desktop_automation, "_get_camera", lambda *_args: camera)
    checks = []

    def foreground_check(_hwnd):
        checks.append("checked")
        if len(checks) == 3:
            raise desktop_automation.DesktopAutomationError("Foreground window changed during capture.")

    monkeypatch.setattr(desktop_automation, "_assert_foreground_window", foreground_check)
    monkeypatch.setitem(sys.modules, "win32gui", SimpleNamespace(GetWindowRect=lambda _hwnd: (0, 0, 100, 80)))
    monkeypatch.setitem(sys.modules, "win32api", SimpleNamespace(
        GetSystemMetrics=lambda metric: {
            76: 0, 77: 0, 78: 100, 79: 80,
        }[metric],
    ))
    monkeypatch.setitem(sys.modules, "win32con", SimpleNamespace(
        SM_XVIRTUALSCREEN=76, SM_YVIRTUALSCREEN=77,
        SM_CXVIRTUALSCREEN=78, SM_CYVIRTUALSCREEN=79,
    ))

    with pytest.raises(desktop_automation.DesktopAutomationError, match="Foreground window changed"):
        desktop_automation.capture_screen(
            object(), target="hwnd:202", activate_target=False,
        )

    assert len(checks) == 3
    assert camera.is_capturing is False
    assert np.count_nonzero(frame) == 0


def test_browser_screenshot_is_rejected_before_any_camera_or_pixel_acquisition(monkeypatch):
    calls = []
    monkeypatch.setattr(
        desktop_automation, "_context",
        lambda _gate, target=None: (object(), {
            "process_name": "msedge.exe", "process_id": 12,
            "process_created_at": 50.0, "hwnd": 34,
        }),
    )
    monkeypatch.setattr(
        desktop_automation, "_get_camera",
        lambda *_args: calls.append("camera") or object(),
    )
    monkeypatch.setattr(
        desktop_automation, "_assert_no_password_fields",
        lambda *_args, **_kwargs: calls.append("password_scan"),
    )

    with pytest.raises(desktop_automation.DesktopAutomationError, match="Browser screenshot capture is disabled"):
        desktop_automation.capture_screen(object(), target="hwnd:34", activate_target=False)

    assert calls == []


class _BrowserAddressControl:
    def __init__(self):
        self.element_info = SimpleNamespace(
            control_type="Edit",
            name=SECRET_URL,
            automation_id="omnibox",
        )

    def rectangle(self):
        return SimpleNamespace(left=10, top=10, right=310, bottom=40)

    def is_enabled(self):
        return True

    def is_visible(self):
        return True


def test_browser_address_bar_url_is_redacted_from_ordinary_and_hybrid_uia(monkeypatch):
    address = _BrowserAddressControl()
    monkeypatch.setattr(desktop_automation, "_is_password_edit_control", lambda *_: False)
    monkeypatch.setattr(desktop_automation, "_context", lambda *_args, **_kwargs: (
        object(), {
            "title": "",
            "title_sha256": hashlib.sha256(SECRET_TITLE.casefold().encode()).hexdigest(),
            "process_name": "chrome.exe",
            "process_id": 101,
            "process_created_at": 1000.0,
            "hwnd": 202,
        },
    ))
    monkeypatch.setattr(
        desktop_automation, "_iter_controls",
        lambda *_args, **_kwargs: iter([address]),
    )

    ordinary = desktop_automation.observe_active_window(object())
    hybrid = desktop_automation.observe_active_window_for_hybrid(object())

    for result in (ordinary, hybrid):
        assert SECRET_URL not in repr(result)
        assert "access_token" not in repr(result)
        assert result["elements"][0]["name"] == "[protected]"
        assert result["elements"][0]["automation_id"] == ""
        assert result["elements"][0]["sensitive"] is True


class _TabControl:
    def __init__(self):
        self.element_info = SimpleNamespace(
            control_type="TabItem",
            name=SECRET_TITLE,
            automation_id="tab-" + SECRET_TITLE,
        )

    def rectangle(self):
        return SimpleNamespace(left=0, top=0, right=100, bottom=30)

    def is_enabled(self):
        return True

    def is_visible(self):
        return True


def test_browser_tab_labels_are_redacted_from_ordinary_and_hybrid_uia(monkeypatch):
    tab = _TabControl()
    monkeypatch.setattr(desktop_automation, "_context", lambda *_args, **_kwargs: (
        object(), {
            "title": "",
            "title_sha256": hashlib.sha256(SECRET_TITLE.casefold().encode()).hexdigest(),
            "process_name": "chrome.exe",
            "process_id": 101,
            "process_created_at": 1000.0,
            "hwnd": 202,
        },
    ))
    monkeypatch.setattr(
        desktop_automation, "_iter_controls",
        lambda *_args, **_kwargs: iter([tab]),
    )

    ordinary = desktop_automation.observe_active_window(object())
    hybrid = desktop_automation.observe_active_window_for_hybrid(object())

    for result in (ordinary, hybrid):
        assert SECRET_TITLE not in repr(result)
        assert ("tab-" + SECRET_TITLE) not in repr(result)
        assert result["elements"][0]["name"] == "[browser tab]"
        assert result["elements"][0]["automation_id"] == ""


def test_password_edit_name_and_automation_id_are_redacted_at_uia_source(monkeypatch):
    control = _EditControl()
    monkeypatch.setattr(desktop_automation, "_is_password_edit_control", lambda *_: True)

    record = desktop_automation._element_record(control)

    assert record["sensitive"] is True
    assert record["name"] == "[protected]"
    assert record["automation_id"] == ""
    assert record["control_type"] == "Edit"
    assert "PASSWORD-VALUE-SECRET" not in repr(record)
    assert "passwordInput" not in repr(record)


def test_observation_backends_do_not_return_password_edit_labels(monkeypatch):
    control = _EditControl()
    monkeypatch.setattr(desktop_automation, "_is_password_edit_control", lambda *_: True)
    monkeypatch.setattr(desktop_automation, "_context", lambda *_args, **_kwargs: (
        object(), {
            "title": "Notepad",
            "title_sha256": hashlib.sha256(b"notepad").hexdigest(),
            "process_name": "notepad.exe",
            "process_id": 101,
            "process_created_at": 1000.0,
            "hwnd": 202,
        },
    ))
    monkeypatch.setattr(
        desktop_automation, "_iter_controls",
        lambda *_args, **_kwargs: iter([control]),
    )

    ordinary = desktop_automation.observe_active_window(object())
    hybrid = desktop_automation.observe_active_window_for_hybrid(object())

    for result in (ordinary, hybrid):
        rendered = repr(result)
        assert "PASSWORD-VALUE-SECRET" not in rendered
        assert "passwordInput" not in rendered
        assert result["elements"][0]["sensitive"] is True
        assert result["elements"][0]["name"] == "[protected]"


def test_typed_capture_retains_only_a_redacted_password_region(monkeypatch):
    raw = _identity_raw()
    raw["elements"].append({
        "name": "[protected]",
        "control_type": "Edit",
        "automation_id": "",
        "visible": True,
        "enabled": True,
        "sensitive": True,
        "bounds": None,
    })
    observation = _make_observation(raw, ttl_seconds=5.0)

    protected = observation.elements[-1]
    assert protected.label == "[protected]"
    assert protected.sensitive is True
    assert protected.automation_id == ""
    assert "PASSWORD-VALUE-SECRET" not in repr(observation)


def test_unknown_edit_sensitivity_blocks_observation_instead_of_dropping_the_field(monkeypatch):
    control = _EditControl()
    def unknown(*_args):
        raise RuntimeError("IsPassword unavailable")
    monkeypatch.setattr(desktop_automation, "_is_password_edit_control", unknown)
    with pytest.raises(SafetyError, match="sensitivity could not be verified"):
        desktop_automation._element_record(control)


def test_process_restart_with_reused_pid_hwnd_and_title_invalidates_observation(monkeypatch):
    first = _make_observation(_identity_raw(created_at=1000.0), ttl_seconds=5.0)
    restarted = _identity_raw(created_at=1001.0)
    monkeypatch.setattr(
        "orchestrator.perception.capture._observe_raw",
        lambda *_args, **_kwargs: restarted,
    )
    monkeypatch.setattr(
        "orchestrator.perception.capture._capture_raw",
        lambda *_args, **_kwargs: pytest.fail("UIA-only identity check must not capture pixels"),
    )

    with pytest.raises(CaptureContractError, match="identity or fingerprint changed"):
        observe_desktop(
            object(), CaptureRequest(include_frame=False),
            expected_observation=first,
        )


def test_window_identity_matches_only_the_same_process_incarnation():
    first = WindowIdentity(
        101, 202, "notepad.exe", "a" * 64, process_created_at=1000.0,
    )
    reused = WindowIdentity(
        101, 202, "notepad.exe", "a" * 64, process_created_at=1001.0,
    )
    assert not first.matches(reused)


def test_mixed_dpi_transform_supports_negative_monitor_coordinates():
    transform = CoordinateTransform(
        crop_origin=(-1600, -200),
        crop_size=(800, 600),
        window_rect=(-1600, -200, -400, 700),
        virtual_screen_rect=(-1920, -200, 1920, 1080),
        dpi_scale=(1.5, 1.5),
    )
    assert transform.frame_point_to_desktop((10, 10)) == (-1585, -185)
    mapped = transform.frame_rect_to_desktop((10, 20, 110, 120))
    assert mapped == (-1585, -170, -1435, -20)
    assert transform.desktop_rect_to_frame(mapped) == (10, 20, 110, 120)


def test_capture_metadata_requires_explicit_verified_dpi_scale():
    capture = {
        "frame_origin": [0, 0],
        "width": 40,
        "height": 30,
        "window_bounds": [0, 0, 40, 30],
        "virtual_screen_bounds": [0, 0, 1920, 1080],
    }
    with pytest.raises(CoordinateTransformError, match="verified geometry"):
        CoordinateTransform.from_capture(capture)

    capture["dpi_scale"] = [1.0, 1.0]
    capture["width"] = 40.5
    with pytest.raises(CoordinateTransformError, match="verified geometry"):
        CoordinateTransform.from_capture(capture)


def test_monitor_topology_change_that_excludes_mapped_region_is_rejected():
    transform = CoordinateTransform(
        crop_origin=(-1920, 0),
        crop_size=(800, 600),
        window_rect=(-1920, 0, -1120, 600),
        virtual_screen_rect=(-1920, 0, 1920, 1080),
        dpi_scale=(1.0, 1.0),
    )
    with pytest.raises(CoordinateTransformError):
        transform.frame_rect_to_desktop((700, 500, 810, 590))
