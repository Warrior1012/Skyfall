"""Central-Host-owned desktop service backing the official M27 MCP Gateway.

This object exists only inside the persistent Central Host process. The
separate MCP Gateway owns no V4Session, desktop runtime, secret vault or
approval authority. Clients can propose and request execution, but cannot
self-approve, send coordinates, or bypass the PolicyGate.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import sys
import threading
from typing import Callable

from .action_contract import ExecutionMode, RiskLevel, TaskState, validate_action_proposal
from .approval_review import classify_proposal_risk
from .windows_host import (
    VisibleStopControl,
    WindowsHostError,
    build_windows_hybrid_runtime,
    observation_from_uia_snapshot,
)


class MCPDesktopHostError(RuntimeError):
    """A local MCP desktop-host operation could not safely proceed."""


@dataclass
class _PendingDesktopTask:
    runtime: object
    stop_control: object
    observation: object
    proposal: object
    decision: object | None
    executing: bool = False
    cleanup_started: bool = False


_TERMINAL_STATES = {
    TaskState.CANCELLED,
    TaskState.TAKEN_OVER,
    TaskState.OUTCOME_UNKNOWN,
    TaskState.FAILED,
    TaskState.COMPLETED,
}


class SkyfallMCPDesktopHost:
    """Own at most one pending desktop proposal and its interactive approvals."""

    def __init__(
        self,
        session,
        *,
        runtime_builder: Callable = build_windows_hybrid_runtime,
        stop_control_factory: Callable = VisibleStopControl,
        target_observer: Callable | None = None,
    ):
        if session is None or not hasattr(session, "database") or not hasattr(session, "config"):
            raise MCPDesktopHostError("A configured V4Session is required.")
        if not callable(runtime_builder) or not callable(stop_control_factory):
            raise MCPDesktopHostError("Host factories must be callable.")
        if target_observer is not None and not callable(target_observer):
            raise MCPDesktopHostError("target_observer must be callable when configured.")
        self.session = session
        self.runtime_builder = runtime_builder
        self.stop_control_factory = stop_control_factory
        self.target_observer = target_observer
        self._lock = threading.RLock()
        self._execute_lock = threading.Lock()
        self._pending: _PendingDesktopTask | None = None
        self._closed = False
        self._stop_epoch = 0
        self._cleanup_threads: set[threading.Thread] = set()


        from .mcp_server import SkyfallMCPService
        self.service = SkyfallMCPService(
            status_fn=self.status,
            observe_fn=self.observe_summary,
            propose_fn=self.propose,
            execute_authorized_fn=self.execute_authorized,
        )

    def status(self) -> dict:
        with self._lock:
            self._expire_pending_locked()
            pending = self._pending
            return {
                "host": "ready" if not self._closed else "closed",
                "privacy_mode": str(self.session.config.privacy_mode),
                "pending_action": pending is not None,
                "pending_proposal_id": pending.proposal.proposal_id if pending else None,
                "pending_risk": pending.proposal.risk_level.name if pending else None,
                "execution_in_progress": bool(pending and pending.executing),
            }

    def observe_summary(self) -> dict:
        """Return only safe metadata; never send labels, text values or screenshots."""
        self._ensure_open()
        from safety import SafetyGate
        from desktop_automation import observe_active_window_for_hybrid

        gate = SafetyGate(self.session.database, self.session.config.privacy_mode)
        try:
            snapshot = observe_active_window_for_hybrid(gate, max_elements=80)
        except Exception as exc:
            raise MCPDesktopHostError(
                f"Privacy-filtered desktop observation failed ({type(exc).__name__})."
            ) from None
        window = snapshot.get("window") or {}
        elements = snapshot.get("elements") or []
        return {
            "observed": True,
            "process_name": window.get("process_name"),
            "process_id": window.get("process_id"),
            "element_count": len(elements),
            "uia_fingerprint": snapshot.get("uia_fingerprint"),
            "raw_values_returned": False,
        }

    def propose(self, objective: str):
        """Build exactly one bounded proposal; no input is dispatched here."""
        self._ensure_open()
        if not isinstance(objective, str) or not objective.strip() or len(objective) > 500:
            raise MCPDesktopHostError("Task objective must contain 1–500 characters.")
        with self._lock:
            self._expire_pending_locked()
            self._cleanup_threads = {
                thread for thread in self._cleanup_threads if thread.is_alive()
            }
            if self._pending is not None or self._execute_lock.locked() or self._cleanup_threads:
                raise MCPDesktopHostError(
                    "Another desktop action is pending or Host cleanup is still in progress."
                )
            proposal_epoch = self._stop_epoch

        runtime = None
        stop_control = None
        try:
            runtime = self.runtime_builder(
                self.session,
                objective=objective.strip(),
                mode=ExecutionMode.LIVE,
                max_steps=1,
            )
            # Take the initial target snapshot before the always-on-top Stop UI
            # becomes foreground. No action is possible until the Stop UI exists.
            observation = runtime.loop.observer()
            if not observation.is_fresh():
                raise MCPDesktopHostError("Initial desktop evidence is stale.")
            runtime.controller.observed(observation)

            if not runtime.start_windows_controls():
                raise MCPDesktopHostError("Native emergency input hooks could not be installed.")
            stop_control = self.stop_control_factory(runtime.controller)
            if not stop_control.start():
                raise MCPDesktopHostError("Visible STOP SKYFALL window could not be created.")

            runtime.controller.check()
            proposal = runtime.loop.proposer(objective.strip(), observation, ())
            runtime.controller.check()
            if proposal is None:
                raise MCPDesktopHostError("Local planner could not identify a safe next action.")
            contract_errors = validate_action_proposal(
                proposal,
                current_observation=observation,
                require_approval=False,
            )
            if contract_errors:
                raise MCPDesktopHostError(
                    "The proposed action did not match the current desktop evidence: "
                    + ",".join(contract_errors)
                )
            trusted_risk = classify_proposal_risk(proposal, safety_gate=runtime.safety_gate)
            if trusted_risk == RiskLevel.L4_NEVER or proposal.risk_level == RiskLevel.L4_NEVER:
                raise MCPDesktopHostError("The proposed action is prohibited by Skyfall policy.")
            if proposal.risk_level < trusted_risk:
                raise MCPDesktopHostError("The proposed action is under-classified by the trusted policy.")

            runtime.approvals.register_proposal(proposal)
            # MCP execution is stricter than generic L1 automation: every
            # tool-triggered dispatch requires a fresh visible human receipt.
            runtime.approvals.request_review(proposal.proposal_id)
            decision = None
            runtime.controller.awaiting_approval(proposal.proposal_id)

            task = _PendingDesktopTask(runtime, stop_control, observation, proposal, decision)
            with self._lock:
                self._expire_pending_locked()
                if self._closed or self._pending is not None or self._stop_epoch != proposal_epoch:
                    raise MCPDesktopHostError("A concurrent Stop or desktop proposal interrupted proposal creation.")
                self._pending = task
            return proposal
        except Exception:
            self._cleanup(runtime, stop_control, "mcp_proposal_failed")
            raise

    def execute_authorized(self, proposal_id: str) -> dict:
        """Require a fresh typed human receipt at every risk level, then dispatch once."""
        if not isinstance(proposal_id, str) or not proposal_id:
            raise MCPDesktopHostError("Proposal ID is required.")
        if not self._execute_lock.acquire(blocking=False):
            raise MCPDesktopHostError("A desktop action is already being approved or executed.")
        task = None
        try:
            self._ensure_open()
            with self._lock:
                self._expire_pending_locked()
                pending = self._pending
                if pending is None or pending.proposal.proposal_id != proposal_id:
                    raise MCPDesktopHostError("No matching live proposal is pending in this Host.")
                if pending.executing:
                    raise MCPDesktopHostError("This proposal is already being executed.")
                task = pending
                task.executing = True

            runtime, proposal = task.runtime, task.proposal
            runtime.controller.check()
            remaining = (
                proposal.expires_at_utc - datetime.now(timezone.utc)
            ).total_seconds()
            if remaining <= 0:
                raise MCPDesktopHostError("Proposal evidence expired; create a new proposal.")

            # Every MCP dispatch, including L1_AUTO, requires an explicit
            # Host-visible human decision and a single-use ApprovalDecision.
            confirmation = "APPROVE" if proposal.risk_level == RiskLevel.L3_EXPLICIT else "YES"
            preview_text = None
            if proposal.action_type == "type_text":
                # Never reveal a sensitive value in the approval UI. The
                # user sees the destination and a redacted summary; the
                # one-time value remains available only to the local sink.
                preview_text = "[REDACTED: text will be entered into the selected field]"
            answer = task.stop_control.request_approval(
                proposal,
                confirmation_word=confirmation,
                preview_text=preview_text,
                timeout=max(0.1, min(remaining, 120.0)),
            )
            runtime.controller.check()
            if not isinstance(answer, str) or answer.strip().upper() != confirmation:
                current = self._observe_target(task)
                runtime.controller.observed(current)
                runtime.approvals.record_decision(
                    proposal.proposal_id,
                    approved=False,
                    channel="typed",
                    current_observation=current,
                    reason="mcp_user_denied_or_cancelled",
                )
                return {
                    "status": "denied",
                    "executed": False,
                    "verified": False,
                    "error_code": "E_USER_DENIED",
                }

            current = self._observe_target(task)
            runtime.controller.observed(current)
            decision = runtime.approvals.record_decision(
                proposal.proposal_id,
                approved=True,
                channel="typed",
                current_observation=current,
                reason="mcp_visible_host_typed_approval",
            )

            runtime.controller.check()
            result = runtime.dispatcher.dispatch(
                proposal,
                approval=decision,
                current_observation=current,
            )
            if result.status == "executed" and result.verified is True:
                runtime.controller.complete("mcp_action_verified")
            return {
                "status": result.status,
                "executed": bool(result.executed),
                "verified": bool(result.verified),
                "error_code": result.error_code,
            }
        except Exception as exc:
            state = getattr(getattr(task, "runtime", None), "controller", None)
            state = getattr(state, "state", None)
            if state in {TaskState.CANCELLED, TaskState.TAKEN_OVER}:
                return {
                    "status": "stopped",
                    "executed": False,
                    "verified": False,
                    "error_code": "E_HOST_STOPPED",
                }
            return {
                "status": "failed",
                "executed": False,
                "verified": False,
                "error_code": f"E_MCP_HOST_{type(exc).__name__.upper()[:40]}",
            }
        finally:
            if task is not None:
                self._clear_pending(task, "mcp_action_finished")
            self._execute_lock.release()

    def request_stop(self, reason: str = "mcp_stop_request") -> dict:
        """Cancel the active desktop task without permanently closing the Host.

        This method deliberately does not acquire the Central Host's ordinary
        request lock. The controller cancellation is signalled before cleanup.
        """
        clean_reason = str(reason or "mcp_stop_request").strip()[:120]
        with self._lock:
            self._stop_epoch += 1
            task, self._pending = self._pending, None
        if task is not None:
            try:
                # Signal the controller synchronously; native UI cleanup is
                # deferred so Stop never waits behind an ordinary request.
                task.runtime.controller.cancel(clean_reason)
            except Exception:
                pass
            self._schedule_cleanup(task, clean_reason)
        return {
            "stop_requested": True,
            "active_task_cancelled": task is not None,
            "cleanup_scheduled": task is not None,
            "host_closed": self._closed,
        }

    def _schedule_cleanup(self, task: _PendingDesktopTask, reason: str) -> None:
        with self._lock:
            if task.cleanup_started:
                return
            task.cleanup_started = True

            def cleanup_worker():
                try:
                    self._cleanup(task.runtime, task.stop_control, reason)
                finally:
                    with self._lock:
                        self._cleanup_threads.discard(threading.current_thread())

            thread = threading.Thread(
                target=cleanup_worker,
                name="SkyfallHostStopCleanup",
                daemon=True,
            )
            self._cleanup_threads.add(thread)
        thread.start()

    def _observe_target(self, task: _PendingDesktopTask):
        runtime, proposal = task.runtime, task.proposal
        if self.target_observer is not None:
            observation = self.target_observer(runtime, proposal)
        else:
            from desktop_automation import observe_active_window_for_hybrid
            runtime.controller.check()
            snapshot = observe_active_window_for_hybrid(
                runtime.safety_gate,
                target=f"hwnd:{proposal.window.handle}",
                max_elements=80,
                stop_check=runtime.controller.check,
            )
            observation = observation_from_uia_snapshot(snapshot, ttl_seconds=45.0)
        if not observation.is_fresh():
            raise MCPDesktopHostError("Fresh target-window UIA evidence is unavailable.")
        if not proposal.window.matches(observation.window):
            raise MCPDesktopHostError("Target window identity changed while approval was pending.")
        return observation

    def _expire_pending_locked(self) -> None:
        task = self._pending
        if task is None or task.executing:
            return
        if datetime.now(timezone.utc) < task.proposal.expires_at_utc:
            return
        self._pending = None
        self._schedule_cleanup(task, "mcp_proposal_expired")

    def _clear_pending(self, task: _PendingDesktopTask, reason: str) -> None:
        with self._lock:
            if self._pending is task:
                self._pending = None
        self._schedule_cleanup(task, reason)

    @staticmethod
    def _cleanup(runtime, stop_control, reason: str) -> None:
        if runtime is None:
            return
        try:
            state = runtime.controller.state
            if state not in _TERMINAL_STATES:
                runtime.controller.cancel(reason)
        except Exception:
            pass
        if stop_control is not None:
            try:
                stop_control.stop()
            except Exception:
                pass
        try:
            runtime.stop_windows_controls()
        except Exception:
            try:
                runtime.clear_secrets()
            except Exception:
                pass

    def _ensure_open(self) -> None:
        with self._lock:
            if self._closed:
                raise MCPDesktopHostError("Skyfall MCP Host has been closed.")

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            task, self._pending = self._pending, None
        if task is not None:
            try:
                task.runtime.controller.cancel("mcp_host_shutdown")
            except Exception:
                pass
            self._schedule_cleanup(task, "mcp_host_shutdown")
        with self._lock:
            cleanup_threads = tuple(self._cleanup_threads)
        for thread in cleanup_threads:
            if thread is not threading.current_thread():
                thread.join(2.0)


# Short public name for tests and integrations; both names refer to the same host class.
MCPDesktopHost = SkyfallMCPDesktopHost

__all__ = ["MCPDesktopHost", "MCPDesktopHostError", "SkyfallMCPDesktopHost"]
