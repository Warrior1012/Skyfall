import ctypes

import pytest

import desktop_automation
from desktop_automation import DesktopAutomationError


class _Proc:
    def __init__(self, callback):
        self.callback = callback
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        return self.callback(*args)


class _FakeUser32:
    def __init__(self, *, set_ok=True, equal=True):
        self.calls = []
        self.previous = ctypes.c_void_p(-3)
        self.set_ok = set_ok
        self.equal = equal
        self.SetThreadDpiAwarenessContext = _Proc(self.set_context)
        self.GetThreadDpiAwarenessContext = _Proc(self.get_context)
        self.AreDpiAwarenessContextsEqual = _Proc(self.are_equal)

    def set_context(self, context):
        self.calls.append(("set", context.value))
        return self.previous if self.set_ok else None

    def get_context(self):
        return ctypes.c_void_p(-4)

    def are_equal(self, current, expected):
        return self.equal and current.value == expected.value


def test_thread_dpi_context_is_set_and_verified_as_per_monitor_v2(monkeypatch):
    fake = _FakeUser32()
    monkeypatch.setattr(desktop_automation, "_require_windows", lambda: None)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: fake)

    desktop_automation._ensure_per_monitor_dpi_awareness_v2()

    assert fake.calls == [("set", ctypes.c_void_p(-4).value)]
    assert fake.SetThreadDpiAwarenessContext.argtypes == [ctypes.c_void_p]
    assert fake.AreDpiAwarenessContextsEqual.restype is ctypes.c_bool


def test_thread_dpi_context_failure_is_fail_closed(monkeypatch):
    fake = _FakeUser32(set_ok=False)
    monkeypatch.setattr(desktop_automation, "_require_windows", lambda: None)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: fake)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5)

    with pytest.raises(DesktopAutomationError, match="could not set Per-Monitor DPI Awareness v2"):
        desktop_automation._ensure_per_monitor_dpi_awareness_v2()


def test_unexpected_dpi_context_is_restored_and_rejected(monkeypatch):
    fake = _FakeUser32(equal=False)
    monkeypatch.setattr(desktop_automation, "_require_windows", lambda: None)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: fake)

    with pytest.raises(DesktopAutomationError, match="did not activate"):
        desktop_automation._ensure_per_monitor_dpi_awareness_v2()

    assert fake.calls == [
        ("set", ctypes.c_void_p(-4).value),
        ("set", fake.previous.value),
    ]
