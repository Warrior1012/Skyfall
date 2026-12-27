"""Regression tests for the first V4 pre-orchestration hardening slice."""
import pytest

from agent import _permission_target
from input_automation import DesktopAutomationError, press_keys
from safety import PermissionLevel, SafetyError, SafetyGate
from voice_input import Transcript
import tools


def test_ocr_click_risk_uses_the_visible_label_not_the_window_name():
    gate = SafetyGate(None, "PRIVATE")
    args = {"text": "Delete account", "app": "Chrome"}
    target = _permission_target("click_ocr_text", args, "Chrome")
    assert target == "Delete account"
    assert gate.classify_permission(
        "click_ocr_text", instruction='click text "Delete account" in Chrome', target=target
    ) == PermissionLevel.L3_EXPLICIT


def test_ocr_click_with_ordinary_label_is_not_escalated_to_l3():
    gate = SafetyGate(None, "PRIVATE")
    args = {"text": "Search", "app": "Chrome"}
    target = _permission_target("click_ocr_text", args, "Chrome")
    assert gate.classify_permission("click_ocr_text", instruction="click text Search", target=target) == PermissionLevel.L2_CONFIRM


@pytest.mark.parametrize("name", ["wt", "wsl", "python", "python3", "py", "cmd", "powershell"])
def test_shells_and_interpreters_are_not_launchable_by_alias(name):
    with pytest.raises(SafetyError) as exc:
        tools.open_app(name)
    assert exc.value.code == "E_SAFE_04"


@pytest.mark.parametrize("keys", ["WIN+R", "WIN+X", "WIN+S", "CTRL+SHIFT+ESC"])
def test_windows_launch_and_task_manager_shortcuts_are_blocked_before_input(keys):
    with pytest.raises(DesktopAutomationError):
        press_keys(keys, None)


def test_launching_apps_and_urls_requires_confirmation():
    gate = SafetyGate(None, "PRIVATE")
    assert gate.classify_permission("open_app", instruction="open notepad", target="notepad") == PermissionLevel.L2_CONFIRM
    assert gate.classify_permission("open_url", instruction="open https://example.com", target="https://example.com") == PermissionLevel.L2_CONFIRM


def test_unknown_asr_confidence_fails_closed():
    assert Transcript("approve 47").confidence == 0.0
