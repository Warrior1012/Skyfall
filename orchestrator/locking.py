"""Cross-platform single-instance ownership for the Skyfall Central Host.

Windows uses a per-user SID-derived named mutex. The file-backed advisory
fallback is retained only for non-Windows development and portable tests.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import threading
import time
import tempfile


class InstanceAlreadyRunning(RuntimeError):
    """Another Skyfall instance already owns the per-user mutex/lock."""


class SingleInstanceLock:
    """Own one per-user instance lock for the lifetime of the Central Host.

    On Windows, lock_path is intentionally ignored: a real kernel mutex is
    derived from the current token SID and protected by a restrictive DACL.
    WAIT_ABANDONED is treated as successful acquisition, which lets the new
    owner recover after the prior process crashed. A process-local registry
    additionally prevents the Windows same-thread recursive mutex behavior
    from allowing two Host objects in one process to own the same instance.
    """

    _process_mutex_names: set[str] = set()
    _process_mutex_lock = threading.RLock()

    def __init__(self, lock_path: str | os.PathLike | None = None, *, timeout: float = 0.0):
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout < 0:
            raise ValueError("timeout must be a non-negative number of seconds.")
        self.timeout = float(timeout)
        self._handle = None
        self._locked = False
        self._owner_thread: int | None = None
        self.abandoned = False
        self._is_windows_mutex = os.name == "nt"
        self.path: Path | None = None
        self.mutex_name: str | None = None
        self._process_mutex_reserved = False
        if self._is_windows_mutex:
            from .windows_security import current_user_sid
            sid = current_user_sid()
            identity = hashlib.sha256(sid.encode("ascii")).hexdigest()[:32]
            self.mutex_name = rf"Global\Skyfall.CentralHost.{identity}"
        else:
            if lock_path is None:
                lock_path = Path(tempfile.gettempdir()) / f"skyfall-central-host-{os.getuid()}.lock"
            self.path = Path(lock_path).expanduser().absolute()

    def acquire(self):
        if self._locked:
            if self._is_windows_mutex and self._owner_thread != threading.get_ident():
                raise RuntimeError("A Windows mutex must be used by the thread that acquired it.")
            return self
        if self._is_windows_mutex:
            self._acquire_windows_mutex()
        else:
            self._acquire_portable_file_lock()
        return self

    def _acquire_windows_mutex(self) -> None:
        import ctypes
        from ctypes import wintypes
        from .windows_security import (
            WindowsSecurityError,
            build_restricted_security_attributes,
            free_security_descriptor,
            current_user_sid,
        )

        sid = current_user_sid()
        mutex_name = rf"Global\Skyfall.CentralHost.{hashlib.sha256(sid.encode('ascii')).hexdigest()[:32]}"
        self.mutex_name = mutex_name
        with self._process_mutex_lock:
            if mutex_name in self._process_mutex_names:
                raise InstanceAlreadyRunning(
                    "Another Skyfall Central Host object in this process owns the Windows user mutex."
                )
            self._process_mutex_names.add(mutex_name)
            self._process_mutex_reserved = True

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = (
            ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR,
        )
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.ReleaseMutex.argtypes = (wintypes.HANDLE,)
        kernel32.ReleaseMutex.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = None
        acquired = False
        try:
            attributes, descriptor, _sddl = build_restricted_security_attributes(sid)
            try:
                handle = kernel32.CreateMutexW(
                    ctypes.byref(attributes), False, mutex_name,
                )
            finally:
                free_security_descriptor(descriptor)
            if not handle:
                raise WindowsSecurityError("Could not create the per-user Skyfall named mutex.")

            wait_ms = min(0xFFFFFFFE, max(0, int(self.timeout * 1000)))
            result = kernel32.WaitForSingleObject(handle, wait_ms)
            if result in (0x00000000, 0x00000080):  # WAIT_OBJECT_0 / WAIT_ABANDONED
                acquired = True
                self._handle = handle
                self._locked = True
                self._owner_thread = threading.get_ident()
                self.abandoned = result == 0x00000080
                return
            if result == 0x00000102:  # WAIT_TIMEOUT
                raise InstanceAlreadyRunning("Another Skyfall Central Host already owns this Windows user mutex.")
            if result == 0xFFFFFFFF:
                raise WindowsSecurityError("Waiting for the per-user Skyfall mutex failed.")
            raise WindowsSecurityError(f"Unexpected Windows mutex wait result: {result}.")
        except Exception:
            if handle and not acquired:
                kernel32.CloseHandle(handle)
            if self._process_mutex_reserved:
                with self._process_mutex_lock:
                    self._process_mutex_names.discard(mutex_name)
                self._process_mutex_reserved = False
            raise

    def _acquire_portable_file_lock(self) -> None:
        assert self.path is not None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        if self.path.stat().st_size == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = time.monotonic() + self.timeout
        try:
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._handle = handle
                    self._locked = True
                    self._owner_thread = threading.get_ident()
                    return
                except (OSError, BlockingIOError):
                    if time.monotonic() >= deadline:
                        raise InstanceAlreadyRunning("Another Skyfall instance already owns the file lock.") from None
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        except Exception:
            handle.close()
            raise

    def release(self):
        if not self._locked or self._handle is None:
            return
        if self._owner_thread != threading.get_ident():
            raise RuntimeError("SingleInstanceLock must be released by the thread that acquired it.")
        if self._is_windows_mutex:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.ReleaseMutex.argtypes = (wintypes.HANDLE,)
            kernel32.ReleaseMutex.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
            kernel32.CloseHandle.restype = wintypes.BOOL
            handle = self._handle
            try:
                if not kernel32.ReleaseMutex(handle):
                    raise RuntimeError("Windows refused to release the Central Host mutex.")
            finally:
                kernel32.CloseHandle(handle)
                self._handle = None
                self._locked = False
                self._owner_thread = None
                if self._process_mutex_reserved:
                    with self._process_mutex_lock:
                        self._process_mutex_names.discard(self.mutex_name)
                    self._process_mutex_reserved = False
            return

        try:
            if os.name == "nt":
                import msvcrt
                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._handle.close()
            self._handle = None
            self._locked = False
            self._owner_thread = None

    def __enter__(self):
        return self.acquire()

    def __exit__(self, exc_type, exc_value, traceback):
        self.release()
        return False
