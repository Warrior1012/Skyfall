from unittest.mock import MagicMock, call
import sys
import pytest

import desktop_automation
from router import route_instruction
from db import Database
from safety import PermissionLevel, SafetyError, SafetyGate


class FakeSafety:
    def __init__(self):
        self.calls = []

    def assert_capture_allowed(self, title, process_name="", url="", task_id=None):
        self.calls.append((title, process_name, url))
        if "bank" in title.casefold():
            raise SafetyError("E_PRIV_02", "blocked")


class FakeControl:
    def __init__(self, name, control_type="Button", automation_id=""):
        self.element_info = MagicMock()
        self.element_info.name = name
        self.element_info.control_type = control_type
        self.element_info.automation_id = automation_id
        self._clicked = False

    def rectangle(self):
        return MagicMock(left=0, top=0, right=100, bottom=30)

    def is_enabled(self):
        return True

    def is_visible(self):
        return True

    def invoke(self):
        self._invoked = True

    def click_input(self):
        self._clicked = True


class FakeWindow:
    def __init__(self, controls, title="Notepad"):
        self._controls = controls
        self._title = title
        self._reads = 0

    def descendants(self):
        self._reads += 1
        return self._controls

    def window_text(self):
        return self._title

    def process_id(self):
        return 1234

    def handle(self):
        return 5678


def patch_process_identity(monkeypatch):
    """Provide deterministic OS process-incarnation metadata for UIA test doubles."""
    monkeypatch.setattr(
        desktop_automation, "_process_created_at", lambda _pid: 1700000000.0,
    )


def patch_window(monkeypatch, window, process="notepad.exe"):
    monkeypatch.setattr(
        desktop_automation, "_active_window",
        lambda: (window, window._title, process, 1234),
    )
    # Deterministic stand-in for the OS process-incarnation timestamp.
    monkeypatch.setattr(
        desktop_automation, "_process_created_at", lambda _pid: 1700000000.0,
    )


def test_v2_router_recognizes_observe_capture_and_exact_click():
    assert route_instruction("inspect window")["action"] == "inspect_window"
    assert route_instruction("capture screen")["action"] == "capture_screen"
    assert route_instruction('click control "Save"') == {
        "action": "click_control", "args": {"target": "Save"}
    }


def test_v2_observation_privacy_check_happens_before_tree_traversal(monkeypatch):
    window = FakeWindow([FakeControl("Save")], title="Online Bank")
    patch_window(monkeypatch, window)
    with pytest.raises(SafetyError) as exc:
        desktop_automation.observe_active_window(FakeSafety())
    assert exc.value.code == "E_PRIV_02"
    assert window._reads == 0


def test_v2_observation_returns_bounded_control_metadata(monkeypatch):
    window = FakeWindow([FakeControl("Save"), FakeControl("Cancel")])
    patch_window(monkeypatch, window)
    result = desktop_automation.observe_active_window(FakeSafety(), max_elements=1)
    assert result["element_count"] == 1
    assert result["elements"][0]["name"] == "Save"
    assert result["window"]["process_name"] == "notepad.exe"


def test_v2_exact_click_observes_before_and_after(monkeypatch):
    control = FakeControl("Subscribe")
    window = FakeWindow([control], title="YouTube")
    patch_window(monkeypatch, window)
    result = desktop_automation.click_control_exact("Subscribe", FakeSafety())
    assert control._invoked is True
    assert result["control_name"] == "Subscribe"
    assert "verified" in result
    assert window._reads >= 3


def test_edit_text_readback_timestamp_is_captured_inside_adapter(monkeypatch):
    import time

    class FakeEdit(FakeControl):
        def __init__(self):
            super().__init__("Name", control_type="Edit", automation_id="nameEdit")
            self.value = ""
        def set_edit_text(self, value):
            self.value = value
        def get_value(self):
            return self.value
        def is_password(self):
            return False

    control = FakeEdit()
    window = FakeWindow([control], title="Notepad")
    context = {
        "title": "Notepad",
        "process_name": "notepad.exe",
        "process_id": 1234,
        "hwnd": 5678,
    }
    monkeypatch.setattr(desktop_automation, "_context", lambda *args, **kwargs: (window, context))
    monkeypatch.setattr(desktop_automation, "_assert_no_password_fields", lambda *args, **kwargs: None)
    monkeypatch.setattr(desktop_automation, "_window_is_foreground", lambda _window: True)
    monkeypatch.setattr(desktop_automation, "_assert_foreground_window", lambda _hwnd: None)
    monkeypatch.setattr(desktop_automation, "_iter_controls", lambda *args, **kwargs: iter([control]))

    result = desktop_automation.set_edit_text_exact(
        "Name", "Tanishq", FakeSafety(),
        expected_process_name="notepad.exe",
        expected_process_id=1234,
    )
    assert result["verified"] is True
    assert isinstance(result["readback_observed_monotonic"], float)
    assert result["readback_observed_monotonic"] <= time.monotonic()
    assert "Tanishq" not in str(result)


def test_v2_ambiguous_click_is_rejected(monkeypatch):
    window = FakeWindow([FakeControl("Save"), FakeControl("Save")])
    patch_window(monkeypatch, window)
    with pytest.raises(desktop_automation.DesktopAutomationError, match="More than one"):
        desktop_automation.click_control_exact("Save", FakeSafety())


def test_v2_browser_capture_fails_closed_when_url_cannot_be_read(monkeypatch):
    window = FakeWindow([], title="New Tab")
    patch_window(monkeypatch, window, process="chrome.exe")
    with pytest.raises(desktop_automation.DesktopAutomationError, match="current URL"):
        desktop_automation.observe_active_window(FakeSafety())


def test_browser_url_is_used_only_for_local_privacy_gate_and_not_returned(monkeypatch):
    window = FakeWindow([], title="Skyfall Local Registration Test")
    monkeypatch.setattr(
        desktop_automation,
        "_resolve_window_target",
        lambda _target: (
            window, "Skyfall Local Registration Test", "chrome.exe", 1234, 5678
        ),
    )
    monkeypatch.setattr(
        desktop_automation,
        "_browser_url",
        lambda *_args: "https://user:secret@127.0.0.1:8765/unfamiliar_registration.html",
    )
    safety = FakeSafety()
    monkeypatch.setattr(
        desktop_automation, "_process_created_at", lambda _pid: 1700000000.0,
    )

    _resolved, context = desktop_automation._context(
        safety, target="Skyfall Local Registration Test"
    )

    assert context["url"] == ""
    assert safety.calls[-1][2] == (
        "https://user:secret@127.0.0.1:8765/unfamiliar_registration.html"
    )


def test_v2_capture_never_writes_a_screenshot(monkeypatch):
    import numpy as np
    from types import SimpleNamespace
    window = FakeWindow([], title="Notepad")
    patch_window(monkeypatch, window)
    # Simulate a sensitive full-monitor source frame. The target crop must
    # be independent, and the temporary source copy must be overwritten.
    frame = np.full((720, 1280, 3), 117, dtype=np.uint8)
    fake_camera = MagicMock()
    fake_camera.is_capturing = False
    fake_camera.start.side_effect = lambda **_kwargs: setattr(fake_camera, "is_capturing", True)
    fake_camera.stop.side_effect = lambda: setattr(fake_camera, "is_capturing", False)
    fake_camera.get_latest_frame.return_value = frame
    monkeypatch.setattr(desktop_automation, "_monitor_for_window", lambda _hwnd: (0, 0, (0, 0, 1280, 720)))
    monkeypatch.setattr(desktop_automation, "_get_camera", lambda _device, _output: fake_camera)
    monkeypatch.setitem(sys.modules, "win32gui", SimpleNamespace(GetWindowRect=lambda _hwnd: (0, 0, 1280, 720)))
    desktop_automation._CAMERA_CACHE.clear()
    captured, metadata = desktop_automation.capture_screen(FakeSafety())
    assert captured.shape == (720, 1280, 3)
    assert np.count_nonzero(frame) == 0
    assert np.count_nonzero(captured) > 0
    assert not np.shares_memory(captured, frame)
    assert metadata["stored"] is False
    assert metadata["cropped"] is True
    fake_camera.start.assert_called_once_with(target_fps=60, video_mode=False)
    fake_camera.get_latest_frame.assert_called_once_with(copy=True)
    fake_camera.stop.assert_called_once_with()



def test_capture_rejects_cached_frame_when_no_fresh_frame_is_available(monkeypatch):
    from types import SimpleNamespace

    window = FakeWindow([], title="Notepad")
    patch_window(monkeypatch, window)
    fake_camera = MagicMock()
    fake_camera.is_capturing = False
    fake_camera.start.side_effect = lambda **_kwargs: setattr(fake_camera, "is_capturing", True)
    fake_camera.stop.side_effect = lambda: setattr(fake_camera, "is_capturing", False)
    fake_camera.get_latest_frame.return_value = None
    monkeypatch.setattr(
        desktop_automation,
        "_monitor_for_window",
        lambda _hwnd: (0, 0, (0, 0, 1280, 720)),
    )
    monkeypatch.setattr(desktop_automation, "_get_camera", lambda _device, _output: fake_camera)
    monkeypatch.setitem(
        sys.modules,
        "win32gui",
        SimpleNamespace(GetWindowRect=lambda _hwnd: (0, 0, 1280, 720)),
    )
    desktop_automation._CAMERA_CACHE.clear()

    with pytest.raises(desktop_automation.DesktopAutomationError, match="Refusing to use a cached frame"):
        desktop_automation.capture_screen(FakeSafety())

    fake_camera.start.assert_called_once_with(target_fps=60, video_mode=False)
    fake_camera.get_latest_frame.assert_called_once_with(copy=True)
    fake_camera.stop.assert_called_once_with()


def test_capture_prefers_fresh_frame_when_available_without_using_cached_fallback(monkeypatch):
    import numpy as np
    from types import SimpleNamespace

    window = FakeWindow([], title="Notepad")
    patch_window(monkeypatch, window)
    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    fake_camera = MagicMock()
    fake_camera.is_capturing = False
    fake_camera.start.side_effect = lambda **_kwargs: setattr(fake_camera, "is_capturing", True)
    fake_camera.stop.side_effect = lambda: setattr(fake_camera, "is_capturing", False)
    fake_camera.get_latest_frame.return_value = frame
    monkeypatch.setattr(
        desktop_automation,
        "_monitor_for_window",
        lambda _hwnd: (0, 0, (0, 0, 1280, 720)),
    )
    monkeypatch.setattr(desktop_automation, "_get_camera", lambda _device, _output: fake_camera)
    monkeypatch.setitem(
        sys.modules,
        "win32gui",
        SimpleNamespace(GetWindowRect=lambda _hwnd: (0, 0, 1280, 720)),
    )
    desktop_automation._CAMERA_CACHE.clear()

    desktop_automation.capture_screen(FakeSafety())

    fake_camera.start.assert_called_once_with(target_fps=60, video_mode=False)
    fake_camera.get_latest_frame.assert_called_once_with(copy=True)
    fake_camera.stop.assert_called_once_with()

def test_v2_capture_privacy_gate_runs_before_dxcam(monkeypatch):
    window = FakeWindow([], title="Online Bank")
    patch_window(monkeypatch, window)
    fake_dxcam = MagicMock()
    monkeypatch.setitem(sys.modules, "dxcam", fake_dxcam)
    with pytest.raises(SafetyError):
        desktop_automation.capture_screen(FakeSafety())
    fake_dxcam.create.assert_not_called()


def test_v2_password_edit_field_blocks_capture_before_dxcam(monkeypatch):
    password = FakeControl("Password", control_type="Edit")
    password.element_info.is_password = True
    window = FakeWindow([password], title="Local sign-in form")
    patch_window(monkeypatch, window)
    monitor_lookup = MagicMock()
    monkeypatch.setattr(desktop_automation, "_monitor_for_window", monitor_lookup)

    with pytest.raises(SafetyError, match="password field"):
        desktop_automation.capture_screen(FakeSafety())

    monitor_lookup.assert_not_called()


def test_v2_password_field_uses_standard_uia_property_id():
    from types import SimpleNamespace

    element = MagicMock()
    element.GetCurrentPropertyValue.return_value = True
    info = SimpleNamespace(control_type="Edit", element=element)
    control = SimpleNamespace(element_info=info)

    assert desktop_automation._is_password_edit_control(control, info) is True
    element.GetCurrentPropertyValue.assert_called_once_with(30019)


def test_v2_non_password_edit_uses_standard_uia_property_id():
    from types import SimpleNamespace

    element = MagicMock()
    element.GetCurrentPropertyValue.return_value = False
    info = SimpleNamespace(control_type="Edit", element=element)
    control = SimpleNamespace(element_info=info)

    assert desktop_automation._is_password_edit_control(control, info) is False
    element.GetCurrentPropertyValue.assert_called_once_with(30019)


def test_v2_password_guard_allows_edit_when_uia_reports_non_password():
    from types import SimpleNamespace

    element = MagicMock()
    element.GetCurrentPropertyValue.return_value = False
    control = SimpleNamespace(
        element_info=SimpleNamespace(control_type="Edit", element=element)
    )
    window = FakeWindow([control])

    desktop_automation._assert_no_password_fields(window)

    element.GetCurrentPropertyValue.assert_called_once_with(30019)


def test_v2_unknown_password_metadata_fails_closed(monkeypatch):
    from types import SimpleNamespace

    class EditWithoutPasswordMetadata:
        element_info = SimpleNamespace(name="Password", control_type="Edit")

    window = FakeWindow([EditWithoutPasswordMetadata()], title="Local sign-in form")
    patch_window(monkeypatch, window)

    with pytest.raises(SafetyError, match="password-field status"):
        desktop_automation.capture_screen(FakeSafety())


def test_v2_compare_frames_reports_changed_pixels():
    import numpy as np
    before = np.zeros((20, 20, 3), dtype=np.uint8)
    after = before.copy()
    after[0:10, 0:10] = 255
    result = desktop_automation.compare_frames(before, after)
    assert result["changed"] is True
    assert result["changed_ratio"] > 0.2
    assert result["same_dimensions"] is True


def test_v2_observation_is_read_only_but_capture_and_click_require_confirmation(tmp_path):
    gate = SafetyGate(Database(tmp_path / "v2_permissions.db"), "PRIVATE")
    assert gate.classify_permission("inspect_window") == PermissionLevel.L1_AUTO
    assert gate.classify_permission("capture_screen") == PermissionLevel.L2_CONFIRM
    assert gate.classify_permission("click_control") == PermissionLevel.L2_CONFIRM
    assert gate.classify_permission("analyze_screen") == PermissionLevel.L2_CONFIRM
    assert gate.classify_permission("analyze_screen_for_app") == PermissionLevel.L2_CONFIRM


def test_active_window_uses_windows_foreground_handle(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(desktop_automation, "_require_windows", lambda: None)  # run on any OS

    expected_window = FakeWindow([], title="Notepad")
    desktop = MagicMock()
    desktop.window.return_value.wrapper_object.return_value = expected_window
    monkeypatch.setitem(sys.modules, "pywinauto", SimpleNamespace(Desktop=MagicMock(return_value=desktop)))
    monkeypatch.setitem(sys.modules, "win32gui", SimpleNamespace(GetForegroundWindow=lambda: 5678))
    monkeypatch.setitem(sys.modules, "psutil", SimpleNamespace(
        Process=lambda pid: SimpleNamespace(name=lambda: "notepad.exe")
    ))

    window, title, process_name, pid = desktop_automation._active_window()

    assert window is expected_window
    assert title == "Notepad"
    assert process_name == "notepad.exe"
    assert pid == 1234
    desktop.window.assert_called_once_with(handle=5678)


def test_active_window_rejects_missing_foreground_handle(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(desktop_automation, "_require_windows", lambda: None)  # run on any OS

    monkeypatch.setitem(sys.modules, "pywinauto", SimpleNamespace(Desktop=MagicMock()))
    monkeypatch.setitem(sys.modules, "win32gui", SimpleNamespace(GetForegroundWindow=lambda: 0))

    with pytest.raises(desktop_automation.DesktopAutomationError, match="No active desktop window"):
        desktop_automation._active_window()


def test_router_supports_universal_window_target_commands():
    assert route_instruction("list windows")["action"] == "list_windows"
    assert route_instruction('inspect app "Notepad"') == {
        "action": "inspect_app", "args": {"app": "Notepad"}
    }
    assert route_instruction("focus app Chrome")["args"]["app"] == "Chrome"
    assert route_instruction("capture screen for Blender")["args"]["app"] == "Blender"
    assert route_instruction('click control "Save" in "Visual Studio Code"') == {
        "action": "click_control_in_app",
        "args": {"target": "Save", "app": "Visual Studio Code"},
    }


def test_router_parses_quoted_control_names_containing_in():
    assert route_instruction('click control "New chat in aiml" in Brave') == {
        "action": "click_control_in_app",
        "args": {"target": "New chat in aiml", "app": "Brave"},
    }
    assert route_instruction(
        'click control "Preview registration" in Brave expect text "Preview ready. Nothing was submitted."'
    ) == {
        "action": "click_control_expect_text",
        "args": {
            "target": "Preview registration",
            "app": "Brave",
            "expected_text": "Preview ready. Nothing was submitted.",
        },
    }


def test_target_resolution_is_generic_and_supports_process_name(monkeypatch):
    window = FakeWindow([FakeControl("Save")], title="Untitled - Notepad")
    monkeypatch.setattr(
        desktop_automation, "_enumerate_windows",
        lambda: [(5678, window, "Untitled - Notepad", "Notepad.exe", 1234)],
    )
    resolved = desktop_automation._resolve_window_target("Notepad")
    assert resolved == (window, "Untitled - Notepad", "Notepad.exe", 1234, 5678)


def test_target_resolution_supports_pid_and_rejects_ambiguous_windows(monkeypatch):
    first = FakeWindow([], title="Document A")
    second = FakeWindow([], title="Document B")
    windows = [
        (100, first, "Document A", "Code.exe", 111),
        (200, second, "Document B", "Code.exe", 222),
    ]
    monkeypatch.setattr(desktop_automation, "_enumerate_windows", lambda: windows)
    assert desktop_automation._resolve_window_target("pid:222")[0] is second
    with pytest.raises(desktop_automation.DesktopAutomationError, match="ambiguous"):
        desktop_automation._resolve_window_target("Code")


def test_inspect_target_app_applies_privacy_before_tree_read(monkeypatch):
    window = FakeWindow([FakeControl("Save")], title="Online Bank")
    monkeypatch.setattr(
        desktop_automation, "_resolve_window_target",
        lambda _target: (window, "Online Bank", "bank.exe", 1234, 5678),
    )
    patch_process_identity(monkeypatch)
    with pytest.raises(SafetyError):
        desktop_automation.observe_active_window(FakeSafety(), target="Online Bank")
    assert window._reads == 0


def test_target_resolution_supports_exact_hwnd_selector(monkeypatch):
    first = FakeWindow([], title="Document A")
    second = FakeWindow([], title="Document B")
    windows = [
        (100, first, "Document A", "Code.exe", 111),
        (200, second, "Document B", "Code.exe", 111),
    ]
    monkeypatch.setattr(desktop_automation, "_enumerate_windows", lambda: windows)
    assert desktop_automation._resolve_window_target("hwnd:200")[0] is second
    with pytest.raises(desktop_automation.DesktopAutomationError, match="ambiguous"):
        desktop_automation._resolve_window_target("Code")


def test_crop_to_window_clamps_bounds_to_monitor_and_frame(monkeypatch):
    import numpy as np
    frame = np.arange(100 * 100 * 3, dtype=np.uint8).reshape((100, 100, 3))
    cropped = desktop_automation._crop_to_window(
        frame,
        window_bounds=(-20, 10, 80, 140),
        monitor_bounds=(0, 0, 100, 100),
    )
    assert cropped.shape == (90, 80, 3)
    assert np.array_equal(cropped, frame[10:100, 0:80])


def test_release_cameras_releases_and_clears_cache():
    first, second = MagicMock(), MagicMock()
    desktop_automation._CAMERA_CACHE.clear()
    desktop_automation._CAMERA_CACHE[(0, 0)] = first
    desktop_automation._CAMERA_CACHE[(0, 1)] = second
    desktop_automation.release_cameras()
    first.release.assert_called_once_with()
    second.release.assert_called_once_with()
    assert desktop_automation._CAMERA_CACHE == {}


def test_click_prefers_uia_invoke_pattern(monkeypatch):
    control = FakeControl("Save")
    window = FakeWindow([control])
    patch_window(monkeypatch, window)
    result = desktop_automation.click_control_exact("Save", FakeSafety())
    assert control._invoked is True
    assert not control._clicked
    assert "verified" in result


def test_click_input_fallback_requires_foreground_window(monkeypatch):
    class ClickOnlyControl(FakeControl):
        invoke = None
    control = ClickOnlyControl("Save")
    window = FakeWindow([control])
    patch_window(monkeypatch, window)
    monkeypatch.setattr(desktop_automation, "_window_is_foreground", lambda _window: True)
    desktop_automation.click_control_exact("Save", FakeSafety())
    assert control._clicked is True


def test_click_input_fallback_refuses_background_window(monkeypatch):
    class ClickOnlyControl(FakeControl):
        invoke = None
    window = FakeWindow([ClickOnlyControl("Save")])
    patch_window(monkeypatch, window)
    monkeypatch.setattr(desktop_automation, "_window_is_foreground", lambda _window: False)
    with pytest.raises(desktop_automation.DesktopAutomationError, match="not foregrounded"):
        desktop_automation.click_control_exact("Save", FakeSafety())



def test_click_falls_back_when_invoke_pattern_raises(monkeypatch):
    class BrokenInvokeControl(FakeControl):
        def invoke(self):
            raise RuntimeError("InvokePattern unavailable")
    control = BrokenInvokeControl("Save")
    window = FakeWindow([control])
    patch_window(monkeypatch, window)
    monkeypatch.setattr(desktop_automation, "_window_is_foreground", lambda _window: True)
    desktop_automation.click_control_exact("Save", FakeSafety())
    assert control._clicked is True



def test_browser_url_does_not_trust_generic_dom_edit_controls():
    class AddressEdit:
        def __init__(self, value):
            self.element_info = MagicMock()
            self.element_info.name = "Address and search bar"
            self.element_info.automation_id = "localized-address-control"
            self.element_info.control_type = "Edit"
            self._value = value
        def is_visible(self):
            return True
        def is_enabled(self):
            return True
        def get_value(self):
            return self._value
    window = FakeWindow([AddressEdit("evil.example/secret")])
    with pytest.raises(desktop_automation.DesktopAutomationError):
        desktop_automation._browser_url(window, "chrome.exe")


def test_browser_url_supports_localhost_and_ipv6_hosts():
    assert desktop_automation._looks_like_web_address("http://localhost:3000") == "http://localhost:3000"
    assert desktop_automation._looks_like_web_address("http://[::1]:8080") == "http://[::1]:8080"
    assert desktop_automation._looks_like_web_address("https://192.168.1.5") == "https://192.168.1.5"


def test_unknown_browser_family_fails_closed():
    with pytest.raises(desktop_automation.DesktopAutomationError, match="not yet supported"):
        desktop_automation._browser_url(FakeWindow([]), "vivaldi.exe")


def test_list_windows_reports_privacy_skips_without_leaking_blocked_window(monkeypatch):
    blocked = FakeWindow([], title="Online Bank - Private Account")
    allowed = FakeWindow([], title="Notepad")
    monkeypatch.setattr(
        desktop_automation, "_enumerate_windows",
        lambda: [
            (1, blocked, blocked._title, "browser.exe", 111),
            (2, allowed, allowed._title, "notepad.exe", 222),
        ],
    )
    result = desktop_automation.list_windows(FakeSafety())
    assert result["window_count"] == 1
    assert result["skipped_count"] == 1
    assert result["skipped_by_reason"]["privacy_blocked"] == 1
    assert result["skipped_by_reason"]["browser_url_unconfirmed"] == 0
    assert result["windows"][0]["title"] == "Notepad"
    assert "Online Bank" not in str(result["skipped_by_reason"])


def test_list_windows_reports_unconfirmed_browser_url(monkeypatch):
    browser = FakeWindow([], title="New Tab")
    monkeypatch.setattr(
        desktop_automation, "_enumerate_windows",
        lambda: [(3, browser, browser._title, "chrome.exe", 333)],
    )
    result = desktop_automation.list_windows(FakeSafety())
    assert result["windows"] == []
    assert result["window_count"] == 0
    assert result["skipped_count"] == 1
    assert result["skipped_by_reason"]["browser_url_unconfirmed"] == 1



def test_analyze_screen_router_routes():
    assert route_instruction("analyze screen") == {
        "action": "analyze_screen", "args": {}
    }
    assert route_instruction("analyze screen for Chrome") == {
        "action": "analyze_screen_for_app", "args": {"app": "Chrome"}
    }


def test_offline_ocr_returns_desktop_coordinate_boxes(monkeypatch):
    import numpy as np
    from types import SimpleNamespace
    import visual_perception

    fake_result = SimpleNamespace(
        boxes=np.asarray([[[1, 2], [11, 2], [11, 8], [1, 8]]], dtype=float),
        txts=("Save",),
        scores=(0.96,),
    )
    monkeypatch.setattr(
        visual_perception, "_get_ocr_engine",
        lambda: (lambda _frame: fake_result),
    )
    frame = np.zeros((20, 30, 3), dtype=np.uint8)
    result = visual_perception.recognize_text(frame, origin=(100, 200))
    assert result["text_count"] == 1
    assert result["texts"][0]["text"] == "Save"
    assert result["texts"][0]["bounds"] == [101, 202, 111, 208]
    assert result["texts"][0]["center"] == [106, 205]


def test_offline_ocr_filters_low_confidence_and_caps_regions(monkeypatch):
    import numpy as np
    from types import SimpleNamespace
    import visual_perception

    boxes = np.asarray([
        [[0, 0], [5, 0], [5, 5], [0, 5]],
        [[10, 0], [15, 0], [15, 5], [10, 5]],
    ], dtype=float)
    fake_result = SimpleNamespace(boxes=boxes, txts=("weak", "strong"), scores=(0.2, 0.9))
    monkeypatch.setattr(
        visual_perception, "_get_ocr_engine",
        lambda: (lambda _frame: fake_result),
    )
    frame = np.zeros((20, 30, 3), dtype=np.uint8)
    result = visual_perception.recognize_text(frame, min_confidence=0.5, max_regions=1)
    assert result["text_count"] == 1
    assert result["texts"][0]["text"] == "strong"


def test_analyze_screen_combines_ocr_and_uia_without_persisting_text(monkeypatch):
    import hashlib
    import numpy as np
    import visual_perception
    import orchestrator.perception.capture as capture_module

    frame = np.zeros((10, 10, 3), dtype=np.uint8)
    title = "Notepad"
    window = {
        "process_id": 123, "hwnd": 5678, "process_name": "notepad.exe",
        "title_sha256": hashlib.sha256(title.casefold().encode("utf-8")).hexdigest(),
    }
    raw = {
        "window": window,
        "elements": [{
            "name": "Save", "control_type": "Button", "automation_id": "save",
            "visible": True, "enabled": True, "sensitive": False,
            "bounds": [50, 60, 55, 65],
        }],
        "uia_fingerprint": "a" * 64, "source": "uia",
    }
    capture = {
        "window": {**window, "title": title},
        "width": 10, "height": 10, "stored": False, "cropped": True,
        "frame_origin": [50, 60], "window_bounds": [50, 60, 60, 70],
        "virtual_screen_bounds": [0, 0, 1920, 1080], "dpi_scale": [1.0, 1.0],
    }
    monkeypatch.setattr(capture_module, "_observe_raw", lambda *_a, **_k: raw)
    monkeypatch.setattr(capture_module, "_capture_raw", lambda *_a, **_k: (frame.copy(), capture))
    monkeypatch.setattr(visual_perception, "observe_active_window_for_hybrid", lambda *_a, **_k: raw)
    monkeypatch.setattr(
        visual_perception, "recognize_text",
        lambda *_a, **_k: {"texts": [{"text": "hello", "confidence": 0.99,
                                      "bounds": [50, 60, 55, 65]}],
                             "text_count": 1, "engine": "test"},
    )
    monkeypatch.setattr(
        visual_perception, "detect_visual_controls",
        lambda *_a, **_k: {"candidates": [], "candidate_count": 0},
    )
    result = visual_perception.analyze_screen(object())
    assert result["ocr"]["texts"][0]["text"] == "hello"
    assert result["ui"]["elements"][0]["name"] == "Save"
    assert result["capture"]["stored"] is False
    assert result["window"]["hwnd"] == 5678
    assert any("meaning" in item for item in result["limitations"])



def test_click_uses_frame_diff_when_uia_tree_is_unchanged(monkeypatch):
    import numpy as np

    control = FakeControl("Preview registration")
    window = FakeWindow([control], title="Local registration demo")
    patch_window(monkeypatch, window)
    frames = iter([
        np.zeros((20, 20, 3), dtype=np.uint8),
        np.full((20, 20, 3), 255, dtype=np.uint8),
    ])
    monkeypatch.setattr(
        desktop_automation, "capture_screen",
        lambda *_args, **_kwargs: (next(frames), {"stored": False}),
    )
    result = desktop_automation.click_control_exact("Preview registration", FakeSafety())
    assert control._invoked is True
    assert result["uia_changed"] is False
    assert result["visual_verification"]["available"] is True
    assert result["visual_verification"]["changed"] is True
    assert result["verified"] is True



def test_click_expect_text_router_route():
    assert route_instruction(
        'click control "Preview registration" in Chrome expect text "Preview ready. Nothing was submitted."'
    ) == {
        "action": "click_control_expect_text",
        "args": {
            "target": "Preview registration",
            "app": "Chrome",
            "expected_text": "Preview ready. Nothing was submitted.",
        },
    }


def test_expected_text_postcondition_is_case_insensitive_and_whitespace_tolerant():
    import visual_perception

    observation = {
        "ocr": {
            "texts": [
                {"text": "Preview ready."},
                {"text": "Nothing was submitted."},
            ]
        }
    }
    assert visual_perception.expected_text_present(
        observation, "preview ready. nothing was submitted."
    )
    assert not visual_perception.expected_text_present(
        observation, "Registration completed."
    )


def test_click_expect_text_is_confirmation_gated(tmp_path):
    gate = SafetyGate(Database(tmp_path / "expected_text_permissions.db"), "PRIVATE")
    assert gate.classify_permission("click_control_expect_text") == PermissionLevel.L2_CONFIRM


def test_active_window_context_accepts_integer_handle_attribute(monkeypatch):
    window = FakeWindow([], title="Notepad")
    window.handle = 5678
    patch_window(monkeypatch, window)
    resolved, context = desktop_automation._context(FakeSafety())
    assert resolved is window
    assert context["hwnd"] == 5678


@pytest.mark.parametrize("instruction", [
    "open file explorer",
    "open the file explorer",
    "launch file explorer",
])
def test_router_resolves_file_explorer_as_application(instruction):
    assert route_instruction(instruction) == {
        "action": "open_app", "args": {"target": "file explorer"}
    }


def test_router_still_accepts_explicit_file_named_explorer():
    assert route_instruction("open a file named explorer") == {
        "action": "open_path",
        "args": {"target": "explorer", "expected_kind": "file"},
    }

def test_focus_target_skips_redundant_foreground_request(monkeypatch):
    from types import SimpleNamespace

    window = FakeWindow([], title="Notepad")
    hwnd = 5678
    monkeypatch.setattr(
        desktop_automation,
        "_resolve_window_target",
        lambda _target: (window, "Notepad", "notepad.exe", 1234, hwnd),
    )
    patch_process_identity(monkeypatch)
    set_foreground = MagicMock(side_effect=AssertionError("must not be called"))
    monkeypatch.setitem(
        sys.modules,
        "win32gui",
        SimpleNamespace(
            IsIconic=lambda _hwnd: False,
            ShowWindow=MagicMock(),
            GetForegroundWindow=lambda: hwnd,
            SetForegroundWindow=set_foreground,
        ),
    )

    result = desktop_automation.focus_target_window("Notepad", FakeSafety())

    assert result["focused"] is True
    set_foreground.assert_not_called()


def test_focus_target_uses_uia_fallback_when_set_foreground_raises_pywintypes_error(monkeypatch):
    from types import SimpleNamespace

    class FakePyWinError(Exception):
        pass

    patch_process_identity(monkeypatch)
    window = FakeWindow([], title="Notepad")
    hwnd = 5678
    foreground_hwnd = 9999
    # Only three reads are expected: initial state, after UIA fallback,
    # and the final fail-closed assertion. No intermediate Win32 recheck.
    foreground_reads = iter([foreground_hwnd, hwnd, hwnd])
    window.set_focus = MagicMock()
    window.set_focus.side_effect = lambda: None
    monkeypatch.setattr(
        desktop_automation,
        "_resolve_window_target",
        lambda _target: (window, "Notepad", "notepad.exe", 1234, hwnd),
    )
    attach_thread_input = MagicMock()
    bring_to_top = MagicMock()
    set_foreground = MagicMock(side_effect=FakePyWinError(158, "The segment is already unlocked."))
    monkeypatch.setitem(
        sys.modules,
        "pywintypes",
        SimpleNamespace(error=FakePyWinError),
    )
    monkeypatch.setitem(
        sys.modules,
        "win32api",
        SimpleNamespace(GetCurrentThreadId=lambda: 100),
    )
    monkeypatch.setitem(
        sys.modules,
        "win32process",
        SimpleNamespace(
            GetWindowThreadProcessId=lambda _hwnd: (200, 300),
            AttachThreadInput=attach_thread_input,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "win32gui",
        SimpleNamespace(
            IsIconic=lambda _hwnd: False,
            ShowWindow=MagicMock(),
            GetForegroundWindow=lambda: next(foreground_reads),
            BringWindowToTop=bring_to_top,
            SetForegroundWindow=set_foreground,
        ),
    )
    monkeypatch.setattr(desktop_automation.time, "sleep", lambda _seconds: None)

    result = desktop_automation.focus_target_window("Notepad", FakeSafety())

    assert result["focused"] is True
    window.set_focus.assert_called_once_with()
    bring_to_top.assert_called_once_with(hwnd)
    set_foreground.assert_called_once_with(hwnd)
    assert attach_thread_input.call_args_list == [
        call(100, 200, True),
        call(100, 200, False),
    ]


def test_focus_target_fails_clearly_when_windows_keeps_other_window_foreground(monkeypatch):
    from types import SimpleNamespace

    class FakePyWinError(Exception):
        pass

    patch_process_identity(monkeypatch)
    window = FakeWindow([], title="Notepad")
    hwnd = 5678
    window.set_focus = MagicMock()
    monkeypatch.setattr(
        desktop_automation,
        "_resolve_window_target",
        lambda _target: (window, "Notepad", "notepad.exe", 1234, hwnd),
    )
    monkeypatch.setitem(sys.modules, "pywintypes", SimpleNamespace(error=FakePyWinError))
    monkeypatch.setitem(sys.modules, "win32api", SimpleNamespace(GetCurrentThreadId=lambda: 100))
    monkeypatch.setitem(
        sys.modules,
        "win32process",
        SimpleNamespace(
            GetWindowThreadProcessId=lambda _hwnd: (200, 300),
            AttachThreadInput=MagicMock(),
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "win32gui",
        SimpleNamespace(
            IsIconic=lambda _hwnd: False,
            ShowWindow=MagicMock(),
            GetForegroundWindow=lambda: 9999,
            BringWindowToTop=MagicMock(),
            SetForegroundWindow=MagicMock(return_value=False),
        ),
    )
    monkeypatch.setattr(desktop_automation.time, "sleep", lambda _seconds: None)

    with pytest.raises(desktop_automation.DesktopAutomationError, match="Bring that window to the front"):
        desktop_automation.focus_target_window("Notepad", FakeSafety())


def test_capture_refuses_when_target_is_not_the_foreground_window(monkeypatch):
    from types import SimpleNamespace

    window = FakeWindow([], title="Notepad")
    hwnd = 5678
    monkeypatch.setattr(
        desktop_automation,
        "_resolve_window_target",
        lambda _target: (window, "Notepad", "notepad.exe", 1234, hwnd),
    )
    monkeypatch.setattr(desktop_automation, "focus_target_window", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(desktop_automation, "_assert_no_password_fields", lambda *_args, **_kwargs: None)
    monitor_lookup = MagicMock()
    monkeypatch.setattr(desktop_automation, "_monitor_for_window", monitor_lookup)
    monkeypatch.setitem(
        sys.modules,
        "win32gui",
        SimpleNamespace(
            GetForegroundWindow=lambda: 9999,
            GetWindowRect=MagicMock(),
        ),
    )

    patch_process_identity(monkeypatch)
    with pytest.raises(
        desktop_automation.DesktopAutomationError,
        match="refused to capture another application's visible content",
    ):
        desktop_automation.capture_screen(FakeSafety(), target="Notepad")

    monitor_lookup.assert_not_called()




def test_targeted_capture_reuses_prevalidated_context_and_checks_password_before_focus(monkeypatch):
    import numpy as np
    from types import SimpleNamespace

    patch_process_identity(monkeypatch)
    hwnd = 5678
    window = FakeWindow([], title="Notepad")
    resolve_calls = []
    focus_calls = []
    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    fake_camera = MagicMock()
    fake_camera.is_capturing = False
    fake_camera.start.side_effect = lambda **_kwargs: setattr(fake_camera, "is_capturing", True)
    fake_camera.stop.side_effect = lambda: setattr(fake_camera, "is_capturing", False)
    fake_camera.get_latest_frame.return_value = frame

    def resolve(_target):
        resolve_calls.append(_target)
        return window, "Notepad", "notepad.exe", 1234, hwnd

    original_focus = desktop_automation.focus_target_window

    def focus(target, safety_gate, *, stop_check=None, _prevalidated=None):
        focus_calls.append(_prevalidated)
        return original_focus(
            target, safety_gate, stop_check=stop_check,
            _prevalidated=_prevalidated,
        )

    monkeypatch.setattr(desktop_automation, "_resolve_window_target", resolve)
    monkeypatch.setattr(desktop_automation, "focus_target_window", focus)
    monkeypatch.setattr(
        desktop_automation, "_monitor_for_window",
        lambda _hwnd: (0, 0, (0, 0, 1280, 720)),
    )
    monkeypatch.setattr(desktop_automation, "_get_camera", lambda _d, _o: fake_camera)
    monkeypatch.setitem(
        sys.modules, "win32gui",
        SimpleNamespace(
            GetForegroundWindow=lambda: hwnd,
            GetWindowRect=lambda _hwnd: (0, 0, 1280, 720),
            IsIconic=lambda _hwnd: False,
        ),
    )
    desktop_automation._CAMERA_CACHE.clear()

    captured, metadata = desktop_automation.capture_screen(
        FakeSafety(), target="Notepad"
    )

    assert captured.shape == (720, 1280, 3)
    assert metadata["window"]["hwnd"] == hwnd
    assert resolve_calls == ["Notepad"]
    assert len(focus_calls) == 1
    assert focus_calls[0][0] is window
    assert focus_calls[0][1]["hwnd"] == hwnd
    fake_camera.start.assert_called_once_with(target_fps=60, video_mode=False)
    fake_camera.get_latest_frame.assert_called_once_with(copy=True)
    fake_camera.stop.assert_called_once_with()


def test_targeted_capture_blocks_password_window_before_focus(monkeypatch):
    password = FakeControl("Password", control_type="Edit")
    password.element_info.is_password = True
    window = FakeWindow([password], title="Local sign-in form")
    monkeypatch.setattr(
        desktop_automation, "_resolve_window_target",
        lambda _target: (window, "Local sign-in form", "notepad.exe", 1234, 5678),
    )
    focus_spy = MagicMock(side_effect=AssertionError("sensitive target must not be focused"))
    monkeypatch.setattr(desktop_automation, "focus_target_window", focus_spy)

    patch_process_identity(monkeypatch)
    with pytest.raises(SafetyError, match="password field"):
        desktop_automation.capture_screen(FakeSafety(), target="Local sign-in form")

    focus_spy.assert_not_called()


