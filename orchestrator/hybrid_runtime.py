"""Composition helper joining the hybrid runtime to Skyfall's V4 session.

The desktop observer, proposal generator and OS action backend are injected by
the Windows host. Nothing opens a window, captures a screen or sends input at
import time. DRY_RUN is the default mode.
"""
from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4
from typing import Callable

from safety import SafetyGate

from .action_contract import DesktopObservation, ExecutionMode
from .approval_review import ApprovalReviewManager
from .bounded_loop import BoundedTaskLoop
from .mcp_server import SkyfallMCPService
from .runtime_control import HybridActionDispatcher, TaskController, UserInputMonitor
from .secret_vault import SessionVault
from .postconditions import EvaluationPolicy


class HybridRuntimeError(RuntimeError):
    """The hybrid runtime could not be safely composed with a V4 session."""


@dataclass(frozen=True)
class HybridRuntime:
    safety_gate: SafetyGate
    controller: TaskController
    approvals: ApprovalReviewManager
    dispatcher: HybridActionDispatcher
    loop: BoundedTaskLoop
    input_monitor: UserInputMonitor
    secret_vault: SessionVault | None = None
    observer: Callable[[], DesktopObservation] | None = None

    def start_windows_controls(self, *, timeout: float = 2.0) -> bool:
        """Install listen-only Windows hooks; caller must inspect success before LIVE use."""
        return self.input_monitor.start_windows_hooks(timeout=timeout)

    def clear_secrets(self) -> None:
        """Drop ephemeral sensitive values during task/session cleanup."""
        if self.secret_vault is not None:
            self.secret_vault.clear()

    def stop_windows_controls(self) -> None:
        """Remove native input hooks and clear ephemeral secrets during host shutdown."""
        try:
            self.input_monitor.stop_windows_hooks()
        finally:
            self.clear_secrets()

    def close(self) -> None:
        """Explicitly close task controls and discard every remaining session secret."""
        self.stop_windows_controls()

    def build_mcp_service(
        self, *, status_fn: Callable, observe_summary_fn: Callable,
        propose_fn: Callable, execute_authorized_fn: Callable,
    ):
        """Expose narrow MCP callbacks. Execution must consume host-side human approval."""
        if not callable(execute_authorized_fn) or not callable(propose_fn):
            raise HybridRuntimeError("Host proposal and pre-authorized execution callbacks are required.")
        return SkyfallMCPService(
            status_fn=status_fn, observe_fn=observe_summary_fn,
            propose_fn=propose_fn, execute_authorized_fn=execute_authorized_fn,
        )


def build_v4_hybrid_runtime(
    session,
    *,
    objective: str,
    observer: Callable[[], DesktopObservation],
    proposer: Callable,
    backend: Callable | None = None,
    verifier: Callable | None = None,
    mode: ExecutionMode = ExecutionMode.DRY_RUN,
    approval_prompter: Callable | None = None,
    audit: Callable[[dict], None] | None = None,
    release_key: Callable[[str], None] | None = None,
    release_mouse: Callable[[str, tuple[int, int] | None], None] | None = None,
    max_steps: int | None = None,
    max_replans: int = 1,
    completion_verifier: Callable | None = None,
    safety_gate: SafetyGate | None = None,
    controller: TaskController | None = None,
    secret_vault: SessionVault | None = None,
    postcondition_spec_resolver: Callable | None = None,
    postcondition_evidence_provider: Callable | None = None,
    postcondition_policy: EvaluationPolicy | None = None,
) -> HybridRuntime:
    """Compose the runtime around an existing V4Session without enabling LIVE by default.

    LIVE is rejected unless both an OS backend and postcondition verifier have
    been explicitly supplied. On Windows, UserInputMonitor can be started by the
    host after the user has been shown the active task and stop controls.
    """
    if session is None:
        raise HybridRuntimeError("A configured V4Session is required.")
    if secret_vault is not None and not isinstance(secret_vault, SessionVault):
        raise HybridRuntimeError("secret_vault must be a SessionVault when configured.")
    if not isinstance(mode, ExecutionMode):
        raise HybridRuntimeError("Execution mode must be ExecutionMode.DRY_RUN or ExecutionMode.LIVE.")
    if not hasattr(session, "database") or not hasattr(session, "config"):
        raise HybridRuntimeError("Session does not expose the expected V4 database/config interfaces.")
    if mode == ExecutionMode.LIVE and not callable(backend):
        raise HybridRuntimeError("LIVE mode requires an explicit action backend.")
    if mode == ExecutionMode.LIVE and (not callable(release_key) or not callable(release_mouse)):
        raise HybridRuntimeError("LIVE mode requires real key and mouse emergency-release callbacks.")
    if mode == ExecutionMode.LIVE and (
        not callable(postcondition_spec_resolver)
        or not callable(postcondition_evidence_provider)
        or not isinstance(postcondition_policy, EvaluationPolicy)
    ):
        raise HybridRuntimeError("LIVE mode requires typed postcondition resolver, evidence provider, and policy.")
    if mode == ExecutionMode.LIVE and verifier is not None:
        raise HybridRuntimeError("Legacy boolean verification is not accepted in LIVE mode; typed postconditions are required.")
    if safety_gate is None:
        safety_gate = SafetyGate(session.database, session.config.privacy_mode)
    elif not isinstance(safety_gate, SafetyGate):
        raise HybridRuntimeError("safety_gate must be the configured V4 SafetyGate.")
    elif getattr(safety_gate, "db", None) is not session.database:
        raise HybridRuntimeError("Hybrid runtime SafetyGate must use the same V4 database as the session.")
    if controller is None:
        controller = TaskController(objective)
    elif not isinstance(controller, TaskController) or controller.objective != objective:
        raise HybridRuntimeError("Injected controller must be a TaskController for this exact objective.")
    approvals = ApprovalReviewManager(
        safety_gate=safety_gate,
        state_store=getattr(session, "state_store", None),
        session_id=uuid4().hex,
        policy_gate=getattr(session, "policy", None),
        context_text=objective,
    )
    monitor = UserInputMonitor(controller)
    dispatcher = HybridActionDispatcher(
        mode=mode, controller=controller, backend=backend, verifier=verifier,
        post_action_observer=observer,
        postcondition_spec_resolver=postcondition_spec_resolver,
        postcondition_evidence_provider=postcondition_evidence_provider,
        postcondition_policy=postcondition_policy,
        approval_manager=approvals, audit=audit,
        input_monitor=monitor if mode == ExecutionMode.LIVE else None,
        safety_gate=safety_gate,
        policy_gate=getattr(session, "policy", None),
        release_key=release_key if mode == ExecutionMode.LIVE else (lambda _key: None),
        release_mouse=release_mouse if mode == ExecutionMode.LIVE else (lambda _button, _point: None),
    )
    loop = BoundedTaskLoop(
        controller=controller, dispatcher=dispatcher, approvals=approvals,
        observer=observer, proposer=proposer, approval_prompter=approval_prompter,
        completion_verifier=completion_verifier, safety_gate=safety_gate,
        max_steps=max_steps if max_steps is not None else min(int(session.config.max_steps_per_task), 20),
        max_replans=max_replans,
        max_retries=0,
    )
    return HybridRuntime(
        safety_gate, controller, approvals, dispatcher, loop, monitor,
        secret_vault, observer,
    )


__all__ = ["HybridRuntime", "HybridRuntimeError", "build_v4_hybrid_runtime"]
