"""Cross-platform single-instance lock for the Skyfall desktop runtime."""
from __future__ import annotations

import os
from pathlib import Path
import time


class InstanceAlreadyRunning(RuntimeError):
    """Another process already holds the Skyfall instance lock."""


class SingleInstanceLock:
    """Advisory process lock; use around the desktop agent's top-level session."""

    def __init__(self, lock_path: str | os.PathLike, *, timeout: float = 0.0):
        if isinstance(timeout, bool) or not isinstance(timeout, (int,float)) or timeout < 0:
            raise ValueError("timeout must be a non-negative number of seconds.")
        self.path = Path(lock_path).expanduser().absolute()
        self.timeout = float(timeout)
        self._handle = None
        self._locked = False

    def acquire(self):
        if self._locked:
            return self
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
                    return self
                except (OSError, BlockingIOError):
                    if time.monotonic() >= deadline:
                        raise InstanceAlreadyRunning(
                            "Another Skyfall instance is already running."
                        ) from None
                    time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        except Exception:
            handle.close()
            raise

    def release(self):
        if not self._locked or self._handle is None:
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

    def __enter__(self):
        return self.acquire()

    def __exit__(self, exc_type, exc_value, traceback):
        self.release()
        return False
