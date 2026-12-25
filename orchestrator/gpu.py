"""Single-slot GPU lease and model cleanup coordination.

No CUDA, NVML, Ollama or third-party package is required. A platform-specific
VRAM probe and model unloaders are injected by trusted application code.
"""
from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import Callable
from uuid import uuid4


class GpuError(RuntimeError):
    """GPU resource acquisition or cleanup failed."""


class GpuBusyError(GpuError):
    """Another GPU-bound operation already owns the single slot."""


class GpuBudgetError(GpuError):
    """Requested GPU memory exceeds configured or currently free budget."""


class GpuUnavailableError(GpuError):
    """GPU availability could not be established."""


class GpuCleanupPendingError(GpuError):
    """A previous model unload failed; new GPU work is blocked until cleanup succeeds."""


class GpuCleanupError(GpuError):
    """One or more registered model unloaders failed during lease release."""


@dataclass(frozen=True)
class GpuLeaseInfo:
    lease_id: str
    task_id: str
    node_id: str
    reserved_vram_mb: int


class GpuLease:
    def __init__(self, manager: "GpuLeaseManager", info: GpuLeaseInfo):
        self._manager = manager
        self.info = info
        self._released = False
        self._release_lock = threading.Lock()

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        with self._release_lock:
            if self._released:
                return
            try:
                self._manager._release(self.info.lease_id)
            finally:
                # The manager always clears the slot even when an unloader fails.
                self._released = True

    def __enter__(self) -> "GpuLease":
        if self._released:
            raise GpuError("A released GPU lease cannot be re-entered.")
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.release()
        return False


class GpuLeaseManager:
    """One-slot reservation manager; deliberately has no queue or parallel mode."""

    def __init__(
        self,
        *,
        max_reserved_vram_mb: int = 4608,
        vram_probe: Callable[[], int] | None = None,
    ):
        if type(max_reserved_vram_mb) is not int or max_reserved_vram_mb < 128:
            raise ValueError("max_reserved_vram_mb must be an integer of at least 128.")
        if vram_probe is not None and not callable(vram_probe):
            raise ValueError("vram_probe must be callable when supplied.")
        self.max_reserved_vram_mb = max_reserved_vram_mb
        self.vram_probe = vram_probe
        self._guard = threading.RLock()
        self._active: GpuLeaseInfo | None = None
        self._releasing = False
        self._cleanup_callbacks: dict[str, Callable[[], object]] = {}
        self._cleanup_errors: tuple[str, ...] = ()

    @property
    def active_lease(self) -> GpuLeaseInfo | None:
        with self._guard:
            return self._active

    @property
    def cleanup_errors(self) -> tuple[str, ...]:
        with self._guard:
            return self._cleanup_errors

    def register_unloader(self, name: str, callback: Callable[[], object]) -> None:
        if not isinstance(name, str) or not name or len(name) > 80 or not callable(callback):
            raise ValueError("Unloader requires a name (1–80 chars) and a callable.")
        with self._guard:
            if self._active is not None or self._releasing:
                raise GpuBusyError("Unloaders cannot change while a GPU lease is active.")
            if name in self._cleanup_callbacks:
                raise ValueError(f"Duplicate GPU unloader: {name}")
            self._cleanup_callbacks[name] = callback

    def acquire(self, task_id: str, node_id: str, *, requested_vram_mb: int) -> GpuLease:
        if not isinstance(task_id, str) or not task_id or len(task_id) > 128:
            raise GpuError("GPU lease requires a valid task ID.")
        if not isinstance(node_id, str) or not node_id or len(node_id) > 32:
            raise GpuError("GPU lease requires a valid node ID.")
        if type(requested_vram_mb) is not int or requested_vram_mb < 128:
            raise GpuBudgetError("GPU reservation must be an integer of at least 128 MiB.")
        with self._guard:
            if self._cleanup_errors:
                raise GpuCleanupPendingError(
                    "A prior GPU model unload failed; retry cleanup before new GPU work."
                )
            if self._active is not None or self._releasing:
                raise GpuBusyError("The single GPU slot is already in use.")
            if requested_vram_mb > self.max_reserved_vram_mb:
                raise GpuBudgetError("Requested GPU memory exceeds the configured reservation budget.")
            if self.vram_probe is not None:
                try:
                    free_mb = self.vram_probe()
                except Exception as exc:
                    raise GpuUnavailableError(
                        f"GPU memory probe failed ({type(exc).__name__})."
                    ) from None
                if type(free_mb) is not int or free_mb < 0:
                    raise GpuUnavailableError("GPU memory probe returned an invalid free-memory value.")
                if requested_vram_mb > free_mb:
                    raise GpuBudgetError("Requested GPU memory exceeds currently reported free VRAM.")
            info = GpuLeaseInfo(
                lease_id=uuid4().hex,
                task_id=task_id,
                node_id=node_id,
                reserved_vram_mb=requested_vram_mb,
            )
            self._active = info
            return GpuLease(self, info)

    def _run_unloaders(self) -> tuple[str, ...]:
        with self._guard:
            callbacks = tuple(self._cleanup_callbacks.items())
        errors = []
        for name, callback in reversed(callbacks):
            try:
                result = callback()
                if result is False:
                    raise RuntimeError("unloader returned false")
            except Exception as exc:
                errors.append(f"{name}:{type(exc).__name__}")
        return tuple(errors)

    def _release(self, lease_id: str) -> None:
        with self._guard:
            if self._active is None or self._active.lease_id != lease_id:
                raise GpuError("GPU lease is not the active reservation.")
            self._releasing = True
        errors = self._run_unloaders()
        with self._guard:
            self._active = None
            self._releasing = False
            self._cleanup_errors = errors
        if errors:
            raise GpuCleanupError("GPU model cleanup failed: " + ", ".join(errors))

    def retry_cleanup(self) -> None:
        """Retry failed unloaders; GPU work remains blocked until this succeeds."""
        with self._guard:
            if self._active is not None or self._releasing:
                raise GpuBusyError("Cannot retry model cleanup while a GPU lease is active.")
            if not self._cleanup_errors:
                return
            self._releasing = True
        errors = self._run_unloaders()
        with self._guard:
            self._releasing = False
            self._cleanup_errors = errors
        if errors:
            raise GpuCleanupError("GPU model cleanup is still failing: " + ", ".join(errors))
