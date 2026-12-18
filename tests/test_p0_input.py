import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import input_automation
from router import route_instruction
from safety import PermissionLevel, SafetyGate
from db import Database


class FakeRect:
    left, top, right, bottom = 100, 100, 500, 400


class FakeWindow:
    def rectangle(self):
        return FakeRect()


def patch_target(monkeypatch, window=None):
    window = window or FakeWindow()
    context = {"title": "Notepad", "process_name": "notepad.exe"}
    monkeypatch.setattr(input_automation, "_target_window", lambda *_a, **_k: (window, context))
    return window


def test_type_text_escapes_key_syntax_and_checks_stop(monkeypatch):
    patch_target(monkeypatch)
    sent = []
    monkeypatch.setitem(
        sys.modules, "pywinauto.keyboard",
        SimpleNamespace(send_keys=lambda value, **kwargs: sent.append((value, kwargs))),
    )
    result = input_automation.type_text("Hello {world} + 50%", object())
    assert result["typed_characters"] == len("Hello {world} + 50%")
    assert sent
    assert "{{}" in sent[0][0]
    assert "{+}" in sent[0][0]
    assert "{%}" in sent[0][0]


def test_type_text_honours_stop_before_input(monkeypatch):
    patch_target(monkeypatch)
    calls = []
    def stopped():
        calls.append(True)
        raise RuntimeError("stopped")
    monkeypatch.setitem(
        sys.modules, "pywinauto.keyboard",
        SimpleNamespace(send_keys=lambda *_a, **_k: pytest.fail("input must not be sent")),
    )
    with pytest.raises(RuntimeError, match="stopped"):
        input_automation.type_text("hello", object(), stop_check=stopped)


def test_press_keys_rejects_unsupported_and_modifier_only_sequences(monkeypatch):
    patch_target(monkeypatch)
    with pytest.raises(input_automation.DesktopAutomationError):
        input_automation.press_keys("CTRL+ALT+DELETE", object())
    with pytest.raises(input_automation.DesktopAutomationError):
        input_automation.press_keys("CTRL+SHIFT", object())


def test_press_keys_dispatches_valid_shortcut(monkeypatch):
    patch_target(monkeypatch)
    sent = []
    monkeypatch.setitem(
        sys.modules, "pywinauto.keyboard",
        SimpleNamespace(send_keys=lambda value, **kwargs: sent.append(value)),
    )
    input_automation.press_keys("CTRL+S", object())
    assert sent == ["^s"]


def test_click_point_rejects_coordinates_outside_target_window(monkeypatch):
    patch_target(monkeypatch)
    mouse = SimpleNamespace(click=MagicMock())
    monkeypatch.setitem(sys.modules, "pywinauto.mouse", mouse)
    with pytest.raises(input_automation.DesktopAutomationError, match="outside"):
        input_automation.click_point(50, 50, object())
    mouse.click.assert_not_called()


def test_click_point_dispatches_only_in_window(monkeypatch):
    patch_target(monkeypatch)
    mouse = SimpleNamespace(click=MagicMock())
    monkeypatch.setitem(sys.modules, "pywinauto.mouse", mouse)
    input_automation.click_point(250, 200, object())
    mouse.click.assert_called_once_with(button="left", coords=(250, 200))


def test_scroll_limits_amount_and_dispatches(monkeypatch):
    patch_target(monkeypatch)
    mouse = SimpleNamespace(wheel=MagicMock())
    monkeypatch.setitem(sys.modules, "pywinauto.mouse", mouse)
    with pytest.raises(input_automation.DesktopAutomationError):
        input_automation.scroll("down", 21, object())
    input_automation.scroll("down", 3, object())
    mouse.wheel.assert_called_once_with(coords=(300, 250), wheel_dist=-3)


def test_router_exposes_generic_input_actions():
    assert route_instruction('type text "hello world" in Notepad') == {
        "action": "type_text", "args": {"text": "hello world", "app": "Notepad"}
    }
    assert route_instruction("press keys CTRL+S in Notepad")["action"] == "press_keys"
    assert route_instruction("scroll down 3 in Brave")["args"]["amount"] == 3
    assert route_instruction("click point 250,200 in Notepad") == {
        "action": "click_point", "args": {"x": 250, "y": 200, "app": "Notepad"}
    }


def test_new_input_actions_default_to_confirmation(tmp_path):
    gate = SafetyGate(Database(tmp_path / "p0.db"), "PRIVATE")
    for action in ("type_text", "press_keys", "scroll", "click_point"):
        assert gate.classify_permission(action) == PermissionLevel.L2_CONFIRM
