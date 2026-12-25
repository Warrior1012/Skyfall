"""Persistent Skyfall Central Host with typed lifecycle and single-instance ownership.

The Central Host is the sole authoritative process/object owning the V4Session,
PolicyGate, StateStore, SessionVault, approvals, Stop controller, and GPU lease
manager. MCP gateways forward all requests over versioned IPC and never
instantiate their own security or execution authorities.
"""
from __future__ import annotations

from enum import Enum
import threading
from typing import Any, Callable, Mapping

from .host_ipc import (
    HostIPCError,
    IPCResponse,
    IPC_PROTOCOL_VERSION,
    LocalIPCClient,
    ReplayGuard,
    decode_frame,
    encode_frame,
    validate_ipc_request,
)
from .locking import InstanceAlreadyRunning, SingleInstanceLock
from .mcp_host import MCPDesktopHostError, SkyfallMCPDesktopHost
from .mcp_server import MCPSecurityError, _safe_result


class HostLifecycleState(str, Enum):
    """Explicit lifecycle states for the Central Host."""

    STOPPED = "stopped"
    STARTING = "starting"
    READY = "ready"
    DEGRADED = "degraded"
    STOPPING = "stopping"
    FAILED = "failed"


class CentralHostError(RuntimeError):
    """Raised when Central Host startup, transition, or shutdown fails."""


class SkyfallCentralHost:
    """Single authoritative host wrapping V4Session and SkyfallMCPDesktopHost."""

    def __init__(
        self,
        session=None,
        *,
        session_factory: Callable | None = None,
        lock_path: str | None = None,
        desktop_host_factory: Callable | None = None,
        stop_handler: Callable[[str], None] | None = None,
    ):
        if session is not None and (not hasattr(session, "database") or not hasattr(session, "config")):
            raise CentralHostError("A configured V4Session is required.")
        if session is None and not callable(session_factory):
            raise CentralHostError("Provide an existing V4Session or a session_factory.")
        if session is not None and session_factory is not None:
            raise CentralHostError("Provide either session or session_factory, not both.")
        self.session = session
        self._session_factory = session_factory
        self._lock_path = lock_path
        # Always own one per-user lock. On Windows this is a SID-derived
        # named mutex; non-Windows development retains a file-lock fallback.
        self._instance_lock = SingleInstanceLock(lock_path)
        self._lock_acquired = False
        self._desktop_host_factory = desktop_host_factory or SkyfallMCPDesktopHost
        self._stop_handler = stop_handler
        self._desktop_host: SkyfallMCPDesktopHost | None = None

        self._state_lock = threading.RLock()
        self._request_lock = threading.Lock()
        self._state: HostLifecycleState = HostLifecycleState.STOPPED
        self._last_error: str | None = None
        self._stop_requested = threading.Event()
        self._shutdown_requested = threading.Event()
        self._stop_reason: str | None = None
        self._replay_guard = ReplayGuard()
        self._startup_recovery = None

    @property
    def state(self) -> HostLifecycleState:
        with self._state_lock:
            return self._state

    @property
    def desktop_host(self) -> SkyfallMCPDesktopHost | None:
        with self._state_lock:
            return self._desktop_host

    @property
    def stop_requested(self) -> bool:
        return self._stop_requested.is_set()

    def start(self) -> None:
        """Acquire single-instance ownership and initialize the authoritative host."""
        with self._state_lock:
            if self._state == HostLifecycleState.READY:
                return
            if self._state not in {HostLifecycleState.STOPPED, HostLifecycleState.FAILED}:
                raise CentralHostError(f"Cannot start Central Host from state {self._state.value}.")
            self._state = HostLifecycleState.STARTING
            self._last_error = None
            self._stop_requested.clear()
            self._shutdown_requested.clear()
            self._stop_reason = None

        try:
            if self._instance_lock is not None:
                self._instance_lock.acquire()
                self._lock_acquired = True
            if self.session is None:
                self.session = self._session_factory()
            if self.session is None or not hasattr(self.session, "database") or not hasattr(self.session, "config"):
                raise CentralHostError("Session factory did not return a configured V4Session.")
            # Reclassify durable in-flight work as interrupted/unknown before
            # accepting requests. RecoveryManager.scan_startup is inspection
            # only; it never resumes or dispatches a task.
            recovery_scan = getattr(self.session, "scan_recovery", None)
            self._startup_recovery = recovery_scan() if callable(recovery_scan) else None
            host = self._desktop_host_factory(self.session)
            with self._state_lock:
                self._desktop_host = host
                self._state = HostLifecycleState.READY
        except InstanceAlreadyRunning:
            with self._state_lock:
                self._state = HostLifecycleState.STOPPED
                self._last_error = "instance_already_running"
            raise
        except Exception as exc:
            self._release_instance_lock()
            failed_session = self.session
            if failed_session is not None and hasattr(failed_session, "close"):
                try:
                    failed_session.close()
                except Exception:
                    pass
            with self._state_lock:
                self._state = HostLifecycleState.FAILED
                self._last_error = type(exc).__name__
            raise CentralHostError(
                f"Central Host startup failed ({type(exc).__name__})."
            ) from None

    def mark_degraded(self, reason: str) -> None:
        with self._state_lock:
            if self._state == HostLifecycleState.READY:
                self._state = HostLifecycleState.DEGRADED
                self._last_error = str(reason or "degraded")[:120]

    def request_stop(self, reason: str = "ipc_stop_request") -> dict[str, Any]:
        """High-priority Stop path: bypasses ordinary request lock completely."""
        clean_reason = str(reason or "ipc_stop_request").strip()[:120]
        self._stop_requested.set()
        with self._state_lock:
            self._stop_reason = clean_reason
            host = self._desktop_host
        if self._stop_handler is not None:
            def notify_stop_handler():
                try:
                    self._stop_handler(clean_reason)
                except Exception:
                    pass
            threading.Thread(
                target=notify_stop_handler,
                name="SkyfallCentralHostStopSignal",
                daemon=True,
            ).start()
        if host is not None:
            try:
                stop_task = getattr(host, "request_stop", None)
                if callable(stop_task):
                    stop_task(clean_reason)
                else:
                    host.close()
            except Exception:
                pass
        return {
            "stop_requested": True,
            "reason": clean_reason,
            "host_state": self.state.value,
        }

    @property
    def shutdown_requested(self) -> bool:
        return self._shutdown_requested.is_set()

    def request_shutdown(self, reason: str = "host_shutdown_request") -> dict[str, Any]:
        """High-priority process shutdown command, separate from task Stop."""
        result = self.request_stop(reason)
        self._shutdown_requested.set()
        return {
            "shutdown_requested": True,
            "stop": result,
            "host_state": self.state.value,
        }

    def wait_for_shutdown(self, *, poll_seconds: float = 0.25) -> None:
        """Block the persistent Host main thread until a shutdown request arrives."""
        if isinstance(poll_seconds, bool) or not isinstance(poll_seconds, (int, float)) or poll_seconds <= 0:
            raise CentralHostError("poll_seconds must be positive.")
        self._shutdown_requested.wait(float(poll_seconds))

    def health(self) -> dict[str, Any]:
        """Return non-sensitive host health metadata."""
        with self._state_lock:
            state = self._state.value
            last_error = self._last_error
            stop_req = self._stop_requested.is_set()
        gpu = getattr(self.session, "gpu_manager", None)
        return {
            "host_state": state,
            "privacy_mode": str(self.session.config.privacy_mode),
            "stop_requested": stop_req,
            "has_gpu_manager": gpu is not None,
            "vram_epoch": gpu.vram_epoch if gpu is not None else None,
            "last_error": last_error,
        }

    def stop(self) -> None:
        """Gracefully shut down the host, clear transient state, and release the lock."""
        with self._state_lock:
            if self._state == HostLifecycleState.STOPPED:
                return
            self._state = HostLifecycleState.STOPPING
            host = self._desktop_host
            self._desktop_host = None
        try:
            if host is not None:
                try:
                    host.close()
                except Exception:
                    pass
            if self.session is not None and hasattr(self.session, "close"):
                self.session.close()
        finally:
            self._release_instance_lock()
            with self._state_lock:
                self._state = HostLifecycleState.STOPPED

    def _release_instance_lock(self) -> None:
        if self._instance_lock is not None and self._lock_acquired:
            try:
                self._instance_lock.release()
            except Exception:
                pass
            finally:
                self._lock_acquired = False

    def create_local_client(self, *, timeout_seconds: float = 30.0) -> LocalIPCClient:
        """Return a LocalIPCClient bound to this authoritative Central Host."""
        return LocalIPCClient(self.handle_ipc_frame, timeout_seconds=timeout_seconds)

    def handle_ipc_frame(self, raw_frame: bytes) -> bytes:
        """Decode, validate, replay-check, dispatch, and encode one IPC request."""
        request_id = "unknown"
        try:
            raw_data = decode_frame(raw_frame)
            if isinstance(raw_data.get("request_id"), str) and raw_data["request_id"]:
                request_id = raw_data["request_id"][:128]
            req = validate_ipc_request(raw_data)
            request_id = req.request_id
            if not self._replay_guard.accept(req.request_id):
                raise HostIPCError("E_IPC_REPLAY", "Duplicate IPC request_id rejected.")

            # High-priority Stop path: NEVER waits on _request_lock.
            if req.operation in {"skyfall_stop", "host_shutdown"}:
                reason = str(req.payload.get("reason", "ipc_stop_request"))
                result = (
                    self.request_shutdown(reason)
                    if req.operation == "host_shutdown"
                    else self.request_stop(reason)
                )
                return encode_frame(
                    IPCResponse(
                        protocol_version=IPC_PROTOCOL_VERSION,
                        message_type="response",
                        request_id=req.request_id,
                        status="ok",
                        payload=result,
                    ).to_dict()
                )

            if req.operation == "host_health":
                return encode_frame(
                    IPCResponse(
                        protocol_version=IPC_PROTOCOL_VERSION,
                        message_type="response",
                        request_id=req.request_id,
                        status="ok",
                        payload=self.health(),
                    ).to_dict()
                )

            with self._state_lock:
                host = self._desktop_host
                state = self._state
            if host is None or state not in {HostLifecycleState.READY, HostLifecycleState.DEGRADED}:
                raise HostIPCError("E_HOST_NOT_READY", "Central Host is not ready to handle requests.")

            acquired = self._request_lock.acquire(timeout=30.0)
            if not acquired:
                raise HostIPCError("E_HOST_BUSY", "Central Host ordinary request queue is busy.")
            try:
                # A fresh proposal may reset task-level Stop only after it
                # owns the ordinary serialization lock. This lets every
                # already-running request observe the Stop event before a
                # subsequent proposal clears it.
                if req.operation == "skyfall_propose" and not self._shutdown_requested.is_set():
                    self._stop_requested.clear()
                if self._stop_requested.is_set() or self._shutdown_requested.is_set():
                    raise HostIPCError("E_HOST_STOPPED", "Central Host is stopping or has received Stop.")
                result = self._dispatch_tool(host, req.operation, req.payload)
                if self._stop_requested.is_set() or self._shutdown_requested.is_set():
                    raise HostIPCError(
                        "E_HOST_STOPPED",
                        "Central Host Stop interrupted this ordinary request.",
                    )
            finally:
                self._request_lock.release()
            safe = _safe_result(result)
            return encode_frame(
                IPCResponse(
                    protocol_version=IPC_PROTOCOL_VERSION,
                    message_type="response",
                    request_id=req.request_id,
                    status="ok",
                    payload=safe if isinstance(safe, dict) else {"result": safe},
                ).to_dict()
            )
        except HostIPCError as exc:
            return encode_frame(
                IPCResponse(
                    protocol_version=IPC_PROTOCOL_VERSION,
                    message_type="response",
                    request_id=request_id,
                    status="error",
                    payload={},
                    error_code=exc.code,
                    error_message=str(exc),
                ).to_dict()
            )
        except (MCPDesktopHostError, MCPSecurityError) as exc:
            return encode_frame(
                IPCResponse(
                    protocol_version=IPC_PROTOCOL_VERSION,
                    message_type="response",
                    request_id=request_id,
                    status="error",
                    payload={},
                    error_code="E_HOST_POLICY",
                    error_message=str(exc),
                ).to_dict()
            )
        except Exception as exc:
            return encode_frame(
                IPCResponse(
                    protocol_version=IPC_PROTOCOL_VERSION,
                    message_type="response",
                    request_id=request_id,
                    status="error",
                    payload={},
                    error_code="E_HOST_INTERNAL",
                    error_message=f"Central Host error ({type(exc).__name__}).",
                ).to_dict()
            )

    @staticmethod
    def _dispatch_tool(
        host: SkyfallMCPDesktopHost,
        operation: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        return dict(host.service.call_tool(operation, payload))


__all__ = [
    "CentralHostError",
    "HostLifecycleState",
    "SkyfallCentralHost",
]
