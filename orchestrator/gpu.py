"""Single-slot GPU lease and model lifecycle coordination.

No CUDA, NVML, Ollama or third-party package is required. A platform-specific
VRAM probe and model unloaders are injected by trusted application code.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import threading
from typing import Callable
from uuid import uuid4


MAX_SUPPORTED_VRAM_MB = 1024 * 1024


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


class GpuLifecycleError(GpuError):
    """Invalid or unauthorized model lifecycle state transition."""


class GpuStaleEpochError(GpuError):
    """An observation or selection was captured under a superseded VRAM epoch."""


class ModelLifecycleState(str, Enum):
    """Explicit lifecycle states for the single resident local model slot."""

    UNLOADED = "unloaded"
    INSTALLED = "installed"
    LOADING = "loading"
    READY = "ready"
    UNLOADING = "unloading"
    FAILED = "failed"


class ModelReadinessLevel(str, Enum):
    """Distinguishes installed metadata from verified generation readiness."""

    UNKNOWN = "unknown"
    INSTALLED = "installed"
    LOAD_REQUEST_ACCEPTED = "load_request_accepted"
    GENERATION_READY = "generation_ready"


@dataclass(frozen=True)
class VramMeasurement:
    """Validated free and total VRAM measurement reported by a live probe."""

    free_mb: int
    total_mb: int
    measured: bool = True

    def __post_init__(self) -> None:
        if type(self.total_mb) is not int or self.total_mb <= 0 or self.total_mb > MAX_SUPPORTED_VRAM_MB:
            raise GpuUnavailableError("GPU memory probe returned an invalid total-VRAM value.")
        if type(self.free_mb) is not int or self.free_mb < 0 or self.free_mb > self.total_mb:
            raise GpuUnavailableError("GPU memory probe returned an invalid free-VRAM value.")


@dataclass(frozen=True)
class GpuLeaseInfo:
    lease_id: str
    task_id: str
    node_id: str
    reserved_vram_mb: int
    model_name: str | None = None
    vram_epoch: int = 0


class GpuLease:
    def __init__(self, manager: "GpuLeaseManager", info: GpuLeaseInfo):
        self._manager = manager
        self.info = info
        self._released = False
        self._release_lock = threading.Lock()
        self._lease_unloaders: list[tuple[str, Callable[[], object]]] = []

    @property
    def released(self) -> bool:
        return self._released

    def register_unloader(self, name: str, callback: Callable[[], object]) -> None:
        """Register an unloader that MUST run inside release before the slot clears."""
        if not isinstance(name, str) or not name or len(name) > 80 or not callable(callback):
            raise ValueError("Unloader requires a name (1–80 chars) and a callable.")
        with self._release_lock:
            if self._released:
                raise GpuError("Cannot register an unloader on a released GPU lease.")
            self._lease_unloaders.append((name, callback))

    def release(self) -> None:
        with self._release_lock:
            if self._released:
                return
            lease_unloaders = tuple(self._lease_unloaders)
            try:
                self._manager._release(self.info.lease_id, lease_unloaders=lease_unloaders)
            finally:
                # The manager clears the slot after unloaders complete; failed
                # unloaders leave the manager in FAILED/cleanup-pending state.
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
        vram_probe: Callable[[], int | VramMeasurement] | None = None,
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
        self._pending_lease_unloaders: tuple[tuple[str, Callable[[], object]], ...] = ()
        self._lifecycle_state: ModelLifecycleState = ModelLifecycleState.UNLOADED
        self._readiness_level: ModelReadinessLevel = ModelReadinessLevel.UNKNOWN
        self._active_model: str | None = None
        self._vram_epoch: int = 0
        self._last_vram_measurement: VramMeasurement | None = None

    @property
    def active_lease(self) -> GpuLeaseInfo | None:
        with self._guard:
            return self._active

    @property
    def cleanup_errors(self) -> tuple[str, ...]:
        with self._guard:
            return self._cleanup_errors

    @property
    def lifecycle_state(self) -> ModelLifecycleState:
        with self._guard:
            return self._lifecycle_state

    @property
    def readiness_level(self) -> ModelReadinessLevel:
        with self._guard:
            return self._readiness_level

    @property
    def active_model(self) -> str | None:
        with self._guard:
            return self._active_model

    @property
    def vram_epoch(self) -> int:
        with self._guard:
            return self._vram_epoch

    @property
    def last_vram_measurement(self) -> VramMeasurement | None:
        with self._guard:
            return self._last_vram_measurement

    def check_epoch(self, expected_epoch: int) -> None:
        """Raise GpuStaleEpochError if the VRAM epoch changed since observation."""
        with self._guard:
            if type(expected_epoch) is not int or expected_epoch != self._vram_epoch:
                raise GpuStaleEpochError(
                    f"Stale VRAM epoch (expected {expected_epoch}, current {self._vram_epoch})."
                )

    def _assert_lease_owner(self, lease: GpuLease | None) -> None:
        """Require the caller to hold the active lease when transitioning."""
        if self._cleanup_errors or self._lifecycle_state == ModelLifecycleState.FAILED:
            raise GpuCleanupPendingError(
                "A prior GPU model unload failed; retry cleanup before new GPU work."
            )
        if lease is not None:
            if (
                not isinstance(lease, GpuLease)
                or lease.released
                or self._active is None
                or self._active.lease_id != lease.info.lease_id
            ):
                raise GpuBusyError("Caller does not own the active GPU lease.")
        elif self._active is not None or self._releasing:
            raise GpuBusyError("Cannot change model lifecycle while another GPU lease is active.")

    def transition_to_loading(self, model_name: str, *, lease: GpuLease | None = None) -> int:
        """Atomically transition to LOADING while respecting single-slot lease ownership.

        Never allows loading while another GPU lease is active or cleanup is pending.
        Increments vram_epoch to invalidate prior observations.
        """
        model = str(model_name or "").strip()
        if not model:
            raise GpuLifecycleError("Model name is required to transition to LOADING.")
        with self._guard:
            self._assert_lease_owner(lease)
            if self._releasing:
                raise GpuBusyError("Cannot transition to LOADING while a GPU lease is releasing.")
            self._active_model = model
            self._lifecycle_state = ModelLifecycleState.LOADING
            self._readiness_level = ModelReadinessLevel.LOAD_REQUEST_ACCEPTED
            self._vram_epoch += 1
            return self._vram_epoch

    def mark_model_ready(
        self,
        model_name: str,
        *,
        lease: GpuLease | None = None,
        readiness_level: ModelReadinessLevel = ModelReadinessLevel.GENERATION_READY,
    ) -> int:
        """Mark the loaded model as ready after a real readiness probe."""
        model = str(model_name or "").strip()
        if not model:
            raise GpuLifecycleError("Model name is required to mark model READY.")
        if readiness_level != ModelReadinessLevel.GENERATION_READY:
            raise GpuLifecycleError(
                "Only verified GENERATION_READY status may transition the lifecycle to READY."
            )
        with self._guard:
            self._assert_lease_owner(lease)
            if self._lifecycle_state != ModelLifecycleState.LOADING or self._active_model != model:
                raise GpuLifecycleError(
                    f"Cannot mark {model!r} READY from state {self._lifecycle_state.value}."
                )
            self._lifecycle_state = ModelLifecycleState.READY
            self._readiness_level = readiness_level
            return self._vram_epoch

    def transition_to_unloading(self, *, lease: GpuLease | None = None) -> int:
        """Atomically enter UNLOADING and advance vram_epoch."""
        with self._guard:
            self._assert_lease_owner(lease)
            self._lifecycle_state = ModelLifecycleState.UNLOADING
            self._readiness_level = ModelReadinessLevel.UNKNOWN
            self._vram_epoch += 1
            return self._vram_epoch

    def fail_lifecycle(self, reason: str) -> None:
        """Force the manager into FAILED/cleanup-pending state and block new work."""
        detail = str(reason or "lifecycle_failure").strip() or "lifecycle_failure"
        with self._guard:
            self._cleanup_errors = self._cleanup_errors + (detail,)
            self._lifecycle_state = ModelLifecycleState.FAILED
            self._readiness_level = ModelReadinessLevel.UNKNOWN
            self._vram_epoch += 1

    def register_unloader(self, name: str, callback: Callable[[], object]) -> None:
        if not isinstance(name, str) or not name or len(name) > 80 or not callable(callback):
            raise ValueError("Unloader requires a name (1–80 chars) and a callable.")
        with self._guard:
            if self._active is not None or self._releasing:
                raise GpuBusyError("Unloaders cannot change while a GPU lease is active.")
            if name in self._cleanup_callbacks:
                raise ValueError(f"Duplicate GPU unloader: {name}")
            self._cleanup_callbacks[name] = callback

    def acquire(
        self,
        task_id: str,
        node_id: str,
        *,
        requested_vram_mb: int,
        model_name: str | None = None,
    ) -> GpuLease:
        if not isinstance(task_id, str) or not task_id or len(task_id) > 128:
            raise GpuError("GPU lease requires a valid task ID.")
        if not isinstance(node_id, str) or not node_id or len(node_id) > 32:
            raise GpuError("GPU lease requires a valid node ID.")
        if type(requested_vram_mb) is not int or requested_vram_mb < 128:
            raise GpuBudgetError("GPU reservation must be an integer of at least 128 MiB.")
        with self._guard:
            if self._cleanup_errors or self._lifecycle_state == ModelLifecycleState.FAILED:
                raise GpuCleanupPendingError(
                    "A prior GPU model unload failed; retry cleanup before new GPU work."
                )
            if self._active is not None or self._releasing:
                raise GpuBusyError("The single GPU slot is already in use.")
            if requested_vram_mb > self.max_reserved_vram_mb:
                raise GpuBudgetError("Requested GPU memory exceeds the configured reservation budget.")
            if self.vram_probe is not None:
                try:
                    probe_result = self.vram_probe()
                except GpuUnavailableError:
                    raise
                except Exception as exc:
                    raise GpuUnavailableError(
                        f"GPU memory probe failed ({type(exc).__name__})."
                    ) from None
                if isinstance(probe_result, VramMeasurement):
                    free_mb = probe_result.free_mb
                    self._last_vram_measurement = probe_result
                elif type(probe_result) is int and 0 <= probe_result <= MAX_SUPPORTED_VRAM_MB:
                    free_mb = probe_result
                    self._last_vram_measurement = None
                else:
                    raise GpuUnavailableError("GPU memory probe returned an invalid free-memory value.")
                if requested_vram_mb > free_mb:
                    raise GpuBudgetError("Requested GPU memory exceeds currently reported free VRAM.")
            else:
                self._last_vram_measurement = None
            info = GpuLeaseInfo(
                lease_id=uuid4().hex,
                task_id=task_id,
                node_id=node_id,
                reserved_vram_mb=requested_vram_mb,
                model_name=model_name,
                vram_epoch=self._vram_epoch,
            )
            self._active = info
            return GpuLease(self, info)

    def _run_unloaders(
        self,
        extra_callbacks: tuple[tuple[str, Callable[[], object]], ...] = (),
    ) -> tuple[str, ...]:
        with self._guard:
            callbacks = tuple(self._cleanup_callbacks.items()) + extra_callbacks
        errors = []
        for name, callback in reversed(callbacks):
            try:
                result = callback()
                if result is False:
                    raise RuntimeError("unloader returned false")
            except Exception as exc:
                errors.append(f"{name}:{type(exc).__name__}")
        return tuple(errors)

    def _release(
        self,
        lease_id: str,
        *,
        lease_unloaders: tuple[tuple[str, Callable[[], object]], ...] = (),
    ) -> None:
        with self._guard:
            if self._active is None or self._active.lease_id != lease_id:
                raise GpuError("GPU lease is not the active reservation.")
            self._releasing = True
            self._lifecycle_state = ModelLifecycleState.UNLOADING
            self._readiness_level = ModelReadinessLevel.UNKNOWN
            self._vram_epoch += 1
            extra = lease_unloaders or self._pending_lease_unloaders
        # Run unloaders BEFORE clearing self._active so ownership is held
        # continuously until unload completes or fails.
        errors = self._run_unloaders(extra)
        with self._guard:
            self._active = None
            self._releasing = False
            self._cleanup_errors = errors
            if errors:
                self._lifecycle_state = ModelLifecycleState.FAILED
                self._pending_lease_unloaders = extra
            else:
                self._lifecycle_state = ModelLifecycleState.UNLOADED
                self._active_model = None
                self._pending_lease_unloaders = ()
        if errors:
            raise GpuCleanupError("GPU model cleanup failed: " + ", ".join(errors))

    def retry_cleanup(self) -> None:
        """Retry failed unloaders; GPU work remains blocked until this succeeds."""
        with self._guard:
            if self._active is not None or self._releasing:
                raise GpuBusyError("Cannot retry model cleanup while a GPU lease is active.")
            if not self._cleanup_errors and self._lifecycle_state != ModelLifecycleState.FAILED:
                return
            self._releasing = True
            self._lifecycle_state = ModelLifecycleState.UNLOADING
            extra = self._pending_lease_unloaders
        errors = self._run_unloaders(extra)
        with self._guard:
            self._releasing = False
            self._cleanup_errors = errors
            self._vram_epoch += 1
            if errors:
                self._lifecycle_state = ModelLifecycleState.FAILED
            else:
                self._lifecycle_state = ModelLifecycleState.UNLOADED
                self._readiness_level = ModelReadinessLevel.UNKNOWN
                self._active_model = None
                self._pending_lease_unloaders = ()
        if errors:
            raise GpuCleanupError("GPU model cleanup is still failing: " + ", ".join(errors))
