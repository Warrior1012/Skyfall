"""Generic Windows host adapter for M26 exact-window switching.

The adapter identifies a running application by a host-derived executable
identity fingerprint, and binds all operations to a live PID/HWND pair. It
does not choose windows by title or expose full titles in M26 contracts.
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import sys
from typing import Callable

from .action_contract import DesktopObservation
from .cross_app import (
    AllowedWindowRegistry,
    ApplicationIdentity,
    ApplicationSwitchController,
    WindowBinding,
    WindowCandidate,
    WindowIdentityError,
)


class WindowsWindowBackendError(RuntimeError):
    """A Windows window could not be inspected, activated or observed safely."""


class WindowsWindowBackend:
    """Host-owned, generic top-level window backend for allowlisted applications.

    The identity resolver may be replaced by a trusted host implementation that
    also checks Authenticode/package publisher policy. The default uses the
    canonical executable path plus an on-disk SHA-256 content hash; process name
    is a secondary filter, not the security identity.
    """

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    SW_RESTORE = 9
    MAX_WINDOWS = 512

    def __init__(
        self,
        safety_gate,
        *,
        stop_check: Callable[[], None] | None = None,
        identity_resolver: Callable[[int], tuple[str, str]] | None = None,
    ):
        if sys.platform != "win32":
            raise WindowsWindowBackendError("The native window backend is available only on Windows.")
        if safety_gate is None:
            raise WindowsWindowBackendError("A configured V4 SafetyGate is required.")
        if stop_check is not None and not callable(stop_check):
            raise WindowsWindowBackendError("stop_check must be callable.")
        if identity_resolver is not None and not callable(identity_resolver):
            raise WindowsWindowBackendError("identity_resolver must be callable.")
        self.safety_gate = safety_gate
        self.stop_check = stop_check
        self.identity_resolver = identity_resolver or self._default_identity_resolver
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._configure_apis()

    def _configure_apis(self) -> None:
        from ctypes import wintypes

        self.user32.IsWindow.argtypes = (wintypes.HWND,)
        self.user32.IsWindow.restype = wintypes.BOOL
        self.user32.IsWindowVisible.argtypes = (wintypes.HWND,)
        self.user32.IsWindowVisible.restype = wintypes.BOOL
        self.user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        self.user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        self.user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
        self.user32.GetWindowTextLengthW.restype = ctypes.c_int
        self.user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
        self.user32.GetWindowTextW.restype = ctypes.c_int
        self.user32.GetForegroundWindow.restype = wintypes.HWND
        self.user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
        self.user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
        self.user32.SetForegroundWindow.restype = wintypes.BOOL
        self.kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        self.kernel32.OpenProcess.restype = wintypes.HANDLE
        self.kernel32.QueryFullProcessImageNameW.argtypes = (
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
        )
        self.kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        self.kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.kernel32.CloseHandle.restype = wintypes.BOOL
        self._enum_callback_type = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HWND, wintypes.LPARAM,
        )
        self.user32.EnumWindows.argtypes = (self._enum_callback_type, wintypes.LPARAM)
        self.user32.EnumWindows.restype = wintypes.BOOL

    def _check_stop(self) -> None:
        if self.stop_check is not None:
            self.stop_check()

    def _process_path(self, pid: int) -> str:
        from ctypes import wintypes

        handle = self.kernel32.OpenProcess(
            self.PROCESS_QUERY_LIMITED_INFORMATION, False, pid,
        )
        if not handle:
            raise WindowsWindowBackendError("Could not open the target process for identity inspection.")
        try:
            buffer = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buffer))
            if not self.kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                raise WindowsWindowBackendError("Could not resolve the target process executable identity.")
            path = buffer.value
            if not path or len(path) > 32767:
                raise WindowsWindowBackendError("Target process executable path is invalid.")
            return path
        finally:
            self.kernel32.CloseHandle(handle)

    def _default_identity_resolver(self, pid: int) -> tuple[str, str]:
        path = self._process_path(pid)
        try:
            canonical_path = os.path.normcase(os.path.realpath(path)).casefold()
            digest = hashlib.sha256()
            with open(path, "rb") as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(chunk)
            file_digest = digest.hexdigest()
        except OSError:
            raise WindowsWindowBackendError("Could not fingerprint the target executable.") from None
        identity = hashlib.sha256(
            (canonical_path + "\0" + file_digest).encode("utf-8")
        ).hexdigest()
        process_name = os.path.basename(path)
        if not process_name:
            raise WindowsWindowBackendError("Target process name is unavailable.")
        return identity, process_name

    def application_identity(self, application_id: str, pid: int) -> ApplicationIdentity:
        """Create a host-approved identity for the currently running process.

        The caller must independently decide that this executable/package is
        trusted before adding the returned identity to a TaskScope.
        """
        try:
            fingerprint, process_name = self.identity_resolver(pid)
            return ApplicationIdentity(application_id, fingerprint, (process_name,))
        except Exception as exc:
            raise WindowsWindowBackendError(
                f"Could not construct application identity ({type(exc).__name__})."
            ) from None

    def _read_title_hash(self, hwnd: int) -> str:
        length = self.user32.GetWindowTextLengthW(hwnd)
        if length < 0 or length > 2048:
            raise WindowsWindowBackendError("Window title exceeds the supported inspection limit.")
        buffer = ctypes.create_unicode_buffer(min(length + 1, 2049))
        self.user32.GetWindowTextW(hwnd, buffer, len(buffer))
        return hashlib.sha256(buffer.value.casefold().encode("utf-8")).hexdigest()

    def _inspect_hwnd(self, hwnd: int) -> WindowCandidate | None:
        from ctypes import wintypes

        if type(hwnd) is not int or hwnd <= 0 or not self.user32.IsWindow(hwnd):
            return None
        if not self.user32.IsWindowVisible(hwnd):
            return None
        pid = wintypes.DWORD(0)
        if not self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) or pid.value <= 0:
            return None
        try:
            identity, process_name = self.identity_resolver(int(pid.value))
            title_hash = self._read_title_hash(hwnd)
            return WindowCandidate(
                pid=int(pid.value), hwnd=int(hwnd),
                application_identity_sha256=identity,
                process_name=process_name,
                title_sha256=title_hash,
                visible=True,
                top_level=True,
            )
        except Exception:
            # Inaccessible/unresolvable windows are never eligible.
            return None

    def enumerate_windows(self) -> tuple[WindowCandidate, ...]:
        """Enumerate visible top-level windows; unresolvable processes are excluded."""
        from ctypes import wintypes

        self._check_stop()
        candidates: list[WindowCandidate] = []
        callback_type = self._enum_callback_type
        callback_errors = []
        limit_exceeded = []

        def callback(hwnd, _lparam):
            try:
                self._check_stop()
                if len(candidates) >= self.MAX_WINDOWS:
                    limit_exceeded.append(True)
                    return False
                candidate = self._inspect_hwnd(int(hwnd))
                if candidate is not None:
                    candidates.append(candidate)
                return True
            except Exception as exc:
                # Exceptions must never escape a ctypes callback boundary.
                callback_errors.append(exc)
                return False

        callback_fn = callback_type(callback)
        if not self.user32.EnumWindows(callback_fn, 0):
            if callback_errors:
                raise callback_errors[0]
            if limit_exceeded:
                raise WindowsWindowBackendError("Top-level window enumeration exceeded its safety limit.")
            error = ctypes.get_last_error()
            if error:
                raise WindowsWindowBackendError("Windows top-level window enumeration failed.")
        return tuple(candidates)

    def foreground_window(self) -> WindowCandidate | None:
        self._check_stop()
        hwnd = int(self.user32.GetForegroundWindow() or 0)
        return self._inspect_hwnd(hwnd) if hwnd else None

    def activate_exact(self, binding: WindowBinding) -> bool:
        """Request activation only after rechecking the exact PID/HWND/app tuple."""
        self._check_stop()
        if not isinstance(binding, WindowBinding):
            raise WindowIdentityError("Exact window binding is required.")
        current = self._inspect_hwnd(binding.candidate.hwnd)
        if current is None or not binding.candidate.matches(current):
            raise WindowIdentityError("Requested PID/HWND no longer identifies the bound application window.")
        self.user32.ShowWindow(binding.candidate.hwnd, self.SW_RESTORE)
        self._check_stop()
        return bool(self.user32.SetForegroundWindow(binding.candidate.hwnd))

    def observe_window(self, binding: WindowBinding) -> DesktopObservation:
        """Capture fresh UIA evidence for the already-foreground exact HWND."""
        self._check_stop()
        if not isinstance(binding, WindowBinding):
            raise WindowIdentityError("Exact window binding is required.")
        current = self.foreground_window()
        if current is None or not binding.candidate.matches(current):
            raise WindowIdentityError("Refusing to observe a window that is not the exact foreground binding.")
        try:
            from desktop_automation import observe_active_window_for_hybrid
            from .windows_host import observation_from_uia_snapshot

            snapshot = observe_active_window_for_hybrid(
                self.safety_gate,
                target=f"hwnd:{binding.candidate.hwnd}",
                max_elements=80,
                stop_check=self.stop_check,
            )
            observation = observation_from_uia_snapshot(snapshot, ttl_seconds=5.0)
        except Exception as exc:
            raise WindowsWindowBackendError(
                f"Fresh privacy-filtered UIA observation failed ({type(exc).__name__})."
            ) from None
        self._check_stop()
        after = self.foreground_window()
        if (
            after is None
            or not binding.candidate.matches(after)
            or not observation.window.matches(binding.identity)
            or not observation.is_fresh()
        ):
            raise WindowIdentityError("Window identity changed while obtaining post-switch observation.")
        return observation

    def build_switch_controller(
        self,
        registry: AllowedWindowRegistry,
        *,
        stop_check: Callable[[], None] | None = None,
    ) -> ApplicationSwitchController:
        """Compose the exact-window backend with the M26 switching contract."""
        selected_stop = stop_check or self.stop_check
        return ApplicationSwitchController(
            registry,
            activate_exact=self.activate_exact,
            foreground_window=self.foreground_window,
            observe_window=self.observe_window,
            stop_check=selected_stop,
        )


__all__ = ["WindowsWindowBackend", "WindowsWindowBackendError"]
