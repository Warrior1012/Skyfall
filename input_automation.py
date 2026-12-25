"""Generic, privacy-gated Windows input primitives for Skyfall.

All coordinates are desktop coordinates and must be inside the selected window.
Text and key actions target the foreground window only. Every operation is
cooperatively cancellable before and after the underlying OS input call.
"""
from __future__ import annotations

import re
import time

from desktop_automation import (
    DesktopAutomationError,
    _context,
    _window_is_foreground,
    focus_target_window,
)

_KEY_TOKEN = re.compile(r"^[A-Z0-9]+$")
_ALLOWED_KEYS = frozenset({
    "CTRL", "ALT", "SHIFT", "WIN", "ENTER", "TAB", "ESC", "SPACE",
    "BACKSPACE", "DELETE", "HOME", "END", "PAGEUP", "PAGEDOWN",
    "UP", "DOWN", "LEFT", "RIGHT", "INSERT", "F1", "F2", "F3",
    "F4", "F5", "F6", "F7", "F8", "F9", "F10", "F11", "F12",
})


def _check(stop_check):
    if stop_check:
        stop_check()


def _target_window(target, safety_gate, stop_check=None):
    if target:
        focus_target_window(target, safety_gate, stop_check=stop_check)
    window, context = _context(safety_gate, target=target)
    if not _window_is_foreground(window):
        raise DesktopAutomationError("Input refused because the target window is not foregrounded.")
    return window, context


def _bounds(window):
    rect = window.rectangle()
    return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))


def _require_point_inside(x, y, bounds):
    left, top, right, bottom = bounds
    if not (left <= int(x) < right and top <= int(y) < bottom):
        raise DesktopAutomationError("Input coordinate is outside the target window bounds.")


def _escape_send_keys_text(value):
    # pywinauto uses braces and modifier characters as a mini-language. Escape
    # them so user text is emitted literally rather than interpreted as keys.
    replacements = {
        "{": "{{}", "}": "{}}", "+": "{+}", "^": "{^}", "%": "{%}",
        "~": "{~}", "(": "{(}", ")": "{)}", "[": "{[}", "]": "{]}",
    }
    return "".join(replacements.get(char, char) for char in value)


def type_text(text: str, safety_gate, *, target=None, stop_check=None):
    value = str(text)
    if not value:
        raise DesktopAutomationError("Text to type cannot be empty.")
    if len(value) > 10000:
        raise DesktopAutomationError("Text input exceeds the 10,000-character safety limit.")
    _check(stop_check)
    window, context = _target_window(target, safety_gate, stop_check)
    try:
        from pywinauto.keyboard import send_keys
        send_keys(_escape_send_keys_text(value), with_spaces=True, pause=0.001, vk_packet=True)
    except Exception as exc:
        raise DesktopAutomationError(f"Text input failed ({type(exc).__name__}).") from exc
    _check(stop_check)
    return {"typed_characters": len(value), "window": context, "verification": "input_dispatched"}


def press_keys(keys: str, safety_gate, *, target=None, stop_check=None):
    raw = str(keys or "").strip().upper().replace(" ", "")
    tokens = raw.split("+") if raw else []
    if not tokens or any(not _KEY_TOKEN.fullmatch(token) for token in tokens):
        raise DesktopAutomationError("Keys must be a + separated combination such as CTRL+S.")
    if len(tokens) > 4 or any(token not in _ALLOWED_KEYS and len(token) != 1 for token in tokens):
        raise DesktopAutomationError("Unsupported key or key combination.")
    if {"CTRL", "ALT", "DELETE"}.issubset(tokens):
        raise DesktopAutomationError("CTRL+ALT+DELETE is a protected system sequence and is not permitted.")
    if "WIN" in tokens:
        raise DesktopAutomationError("Windows-key shortcuts are disabled because they can open command and launch surfaces.")
    if set(tokens) == {"CTRL", "SHIFT", "ESC"}:
        raise DesktopAutomationError("CTRL+SHIFT+ESC is a protected system shortcut and is not permitted.")
    if len(set(tokens)) != len(tokens):
        raise DesktopAutomationError("Duplicate keys are not allowed.")
    _check(stop_check)
    window, context = _target_window(target, safety_gate, stop_check)
    modifiers = {"CTRL": "^", "ALT": "%", "SHIFT": "+", "WIN": "#"}
    special = {
        "ENTER": "{ENTER}", "TAB": "{TAB}", "ESC": "{ESC}", "SPACE": " ",
        "BACKSPACE": "{BACKSPACE}", "DELETE": "{DELETE}", "HOME": "{HOME}",
        "END": "{END}", "PAGEUP": "{PGUP}", "PAGEDOWN": "{PGDN}",
        "UP": "{UP}", "DOWN": "{DOWN}", "LEFT": "{LEFT}", "RIGHT": "{RIGHT}",
        "INSERT": "{INSERT}",
    }
    sequence = "".join(modifiers.get(token, "") for token in tokens if token in modifiers)
    key = next((token for token in tokens if token not in modifiers), None)
    if key is None:
        raise DesktopAutomationError("A modifier-only key sequence is not permitted.")
    sequence += special.get(key, "{" + key + "}" if key.startswith("F") else key.lower())
    try:
        from pywinauto.keyboard import send_keys
        send_keys(sequence, pause=0.01)
    except Exception as exc:
        raise DesktopAutomationError(f"Keyboard shortcut failed ({type(exc).__name__}).") from exc
    _check(stop_check)
    return {"keys": raw, "window": context, "verification": "input_dispatched"}


def click_point(x: int, y: int, safety_gate, *, target=None, stop_check=None):
    if isinstance(x, bool) or isinstance(y, bool):
        raise DesktopAutomationError("Coordinates must be integers.")
    try:
        x, y = int(x), int(y)
    except (TypeError, ValueError) as exc:
        raise DesktopAutomationError("Coordinates must be integers.") from exc
    _check(stop_check)
    window, context = _target_window(target, safety_gate, stop_check)
    _require_point_inside(x, y, _bounds(window))
    try:
        from pywinauto.mouse import click
        click(button="left", coords=(x, y))
    except Exception as exc:
        raise DesktopAutomationError(f"Coordinate click failed ({type(exc).__name__}).") from exc
    _check(stop_check)
    return {"x": x, "y": y, "window": context, "verification": "input_dispatched"}


def scroll(direction: str, amount: int, safety_gate, *, target=None, stop_check=None):
    direction = str(direction or "").casefold()
    if direction not in {"up", "down"}:
        raise DesktopAutomationError("Scroll direction must be up or down.")
    if isinstance(amount, bool) or not isinstance(amount, int) or not 1 <= amount <= 20:
        raise DesktopAutomationError("Scroll amount must be an integer from 1 to 20.")
    _check(stop_check)
    window, context = _target_window(target, safety_gate, stop_check)
    left, top, right, bottom = _bounds(window)
    x, y = (left + right) // 2, (top + bottom) // 2
    try:
        from pywinauto.mouse import wheel
        wheel(coords=(x, y), wheel_dist=amount if direction == "up" else -amount)
    except Exception as exc:
        raise DesktopAutomationError(f"Scroll failed ({type(exc).__name__}).") from exc
    _check(stop_check)
    return {"direction": direction, "amount": amount, "window": context, "verification": "input_dispatched"}


def click_ocr_text(text: str, safety_gate, *, target=None, stop_check=None):
    """Click the center of one unique OCR text match in the selected window."""
    wanted = " ".join(str(text or "").casefold().split())
    if not wanted:
        raise DesktopAutomationError("OCR target text cannot be empty.")
    _check(stop_check)
    from desktop_automation import capture_screen
    from visual_perception import recognize_text
    frame, metadata = capture_screen(safety_gate, target=target, stop_check=stop_check)
    try:
        origin = metadata.get("frame_origin", (0, 0))
        observation = recognize_text(frame, origin=origin)
        matches = [
            item for item in observation.get("texts", [])
            if " ".join(str(item.get("text", "")).casefold().split()) == wanted
        ]
    finally:
        del frame
    if not matches:
        raise DesktopAutomationError(f"No OCR text exactly matching '{text}' was found.")
    if len(matches) != 1:
        raise DesktopAutomationError(f"More than one OCR text region matches '{text}'. Refusing an ambiguous click.")
    x, y = matches[0]["center"]
    _check(stop_check)
    result = click_point(x, y, safety_gate, target=target, stop_check=stop_check)
    result["matched_text"] = str(text)
    result["ocr_confidence"] = matches[0].get("confidence")
    result["verification"] = "ocr_grounded_input_dispatched"
    return result
