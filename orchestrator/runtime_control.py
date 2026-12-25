"""Runtime interruption, takeover, and guarded action dispatch for Skyfall."""
from __future__ import annotations

from dataclasses import dataclass
import ctypes
import hmac
import sys
import threading
import time
from typing import Callable

from .postconditions import (
    ActionBinding, EvaluationPolicy, PostActionObservation, PostconditionResult,
    PostconditionSpec, PostconditionStatus, evaluate_postcondition,
)

from .action_contract import (
    ActionProposal, ActionResult, ApprovalDecision, DesktopObservation,
    ExecutionMode, TaskState, validate_action_proposal,
)
from .contracts import RiskLevel
from .approval_review import classify_proposal_risk
from .policy import PolicyGate
from safety import SafetyGate


AGENT_INPUT_TAG = 0x534B5946414C4C  # "SKYFALL"; supplied as SendInput.dwExtraInfo


class RuntimeControlError(RuntimeError):
    """A task transition or live dispatch is not permitted."""


def send_tagged_inputs(inputs) -> int:
    """Send prebuilt Win32 INPUT structures tagged as Skyfall-generated events.

    The low-level hooks use ``dwExtraInfo`` to distinguish these events from
    physical user input. Only keyboard and mouse INPUT records are accepted.
    This helper is Windows-only and deliberately accepts no raw key strings.
    """
    if sys.platform != "win32":
        raise RuntimeControlError("Tagged Win32 input is available only on Windows.")
    if not isinstance(inputs, (tuple, list)) or not 1 <= len(inputs) <= 64:
        raise RuntimeControlError("SendInput requires 1–64 prebuilt keyboard/mouse INPUT records.")
    input_type = type(inputs[0])
    if not issubclass(input_type, ctypes.Structure) or any(type(item) is not input_type for item in inputs):
        raise RuntimeControlError("All SendInput records must share one ctypes INPUT structure type.")
    array_type = input_type * len(inputs)
    records = array_type(*inputs)
    for index in range(len(records)):
        kind = int(getattr(records[index], "type", -1))
        if kind == 0 and hasattr(records[index], "mi"):
            records[index].mi.dwExtraInfo = AGENT_INPUT_TAG
        elif kind == 1 and hasattr(records[index], "ki"):
            records[index].ki.dwExtraInfo = AGENT_INPUT_TAG
        else:
            raise RuntimeControlError("Only mouse and keyboard SendInput records are allowed.")
    try:
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(input_type), ctypes.c_int]
        user32.SendInput.restype = wintypes.UINT
        sent = int(user32.SendInput(len(records), records, ctypes.sizeof(input_type)))
    except Exception as exc:
        raise RuntimeControlError(f"Tagged SendInput failed ({type(exc).__name__}).") from None
    if sent != len(records):
        raise RuntimeControlError("Windows did not accept the complete tagged input batch.")
    return sent


@dataclass(frozen=True)
class ControlEvent:
    kind: str
    at_monotonic: float
    detail: str = ""


class TaskController:
    """Thread-safe task state machine; uncertain outcomes require reconciliation."""

    def __init__(self, objective: str, *, stop_event: threading.Event | None = None):
        if not isinstance(objective, str) or not objective.strip() or len(objective) > 500:
            raise RuntimeControlError("Objective must contain 1–500 characters.")
        self.objective = objective.strip()
        self.state = TaskState.PENDING
        self._lock = threading.RLock()
        self._stop = stop_event or threading.Event()
        self.last_observation_id: str | None = None
        self.uncertain_proposal_id: str | None = None
        self.events: list[ControlEvent] = []

    def _record(self, state: TaskState, kind: str, detail: str = "") -> None:
        self.state = state
        self.events.append(ControlEvent(kind, time.monotonic(), detail[:200]))
        if len(self.events) > 500:
            del self.events[: len(self.events) - 500]

    def can_dispatch(self) -> bool:
        with self._lock:
            return self.state in {TaskState.PENDING, TaskState.PROPOSED, TaskState.AWAITING_APPROVAL, TaskState.RUNNING} and not self._stop.is_set()

    def check(self) -> None:
        if self._stop.is_set():
            raise RuntimeControlError("Task cancellation requested.")
        with self._lock:
            if self.state in {TaskState.CANCELLED, TaskState.TAKEN_OVER, TaskState.PAUSED, TaskState.OUTCOME_UNKNOWN, TaskState.FAILED, TaskState.COMPLETED}:
                raise RuntimeControlError(f"Task cannot continue from state {self.state.value}.")

    def observed(self, observation: DesktopObservation) -> None:
        if not isinstance(observation, DesktopObservation):
            raise RuntimeControlError("A validated desktop observation is required.")
        with self._lock:
            if self.state in {TaskState.CANCELLED, TaskState.TAKEN_OVER, TaskState.OUTCOME_UNKNOWN, TaskState.COMPLETED}:
                raise RuntimeControlError(f"Cannot observe while task is {self.state.value}.")
            self.last_observation_id = observation.observation_id
            if self.state == TaskState.PENDING:
                self._record(TaskState.PROPOSED, "observed", observation.observation_id)

    def awaiting_approval(self, proposal_id: str) -> None:
        with self._lock:
            self.check()
            self._record(TaskState.AWAITING_APPROVAL, "awaiting_approval", proposal_id)

    def begin_dispatch(self) -> None:
        with self._lock:
            self.check()
            self._record(TaskState.RUNNING, "dispatch_started")

    def verified_step(self, detail: str = "verified") -> None:
        """Record one verified action while keeping a multi-step task dispatchable."""
        with self._lock:
            if self.state != TaskState.RUNNING:
                raise RuntimeControlError("Only a running task can record a verified step.")
            self._record(TaskState.PENDING, "step_verified", detail)

    def complete(self, detail: str = "verified") -> None:
        with self._lock:
            if self.state in {TaskState.CANCELLED, TaskState.TAKEN_OVER, TaskState.OUTCOME_UNKNOWN, TaskState.PAUSED, TaskState.FAILED}:
                raise RuntimeControlError("Cannot complete a cancelled, taken-over, paused, failed, or uncertain task.")
            self._record(TaskState.COMPLETED, "completed", detail)

    def pause(self, reason: str = "user_pause") -> None:
        with self._lock:
            if self.state in {TaskState.CANCELLED, TaskState.COMPLETED, TaskState.OUTCOME_UNKNOWN}:
                raise RuntimeControlError("Task cannot be paused in its current state.")
            self._record(TaskState.PAUSED, "paused", reason)

    def resume(self, *, fresh_observation: DesktopObservation, explicit_continuation: bool) -> None:
        with self._lock:
            if self.uncertain_proposal_id is not None:
                raise RuntimeControlError("An uncertain action must be reconciled before resuming.")
            if self.state not in {TaskState.PAUSED, TaskState.TAKEN_OVER}:
                raise RuntimeControlError("Only a paused or taken-over task can resume.")
            if explicit_continuation is not True:
                raise RuntimeControlError("Resuming requires explicit user continuation.")
            if not isinstance(fresh_observation, DesktopObservation) or not fresh_observation.is_fresh():
                raise RuntimeControlError("Resuming requires a fresh desktop observation.")
            if fresh_observation.observation_id == self.last_observation_id:
                raise RuntimeControlError("Resume observation must be newer than the interrupted observation.")
            if self._stop.is_set():
                raise RuntimeControlError("Cancelled tasks cannot resume.")
            self.last_observation_id = fresh_observation.observation_id
            self._record(TaskState.PENDING, "resumed_with_fresh_observation", fresh_observation.observation_id)

    def cancel(self, reason: str = "user_stop") -> None:
        with self._lock:
            self._stop.set()
            self._record(TaskState.CANCELLED, "cancelled", reason)

    def user_takeover(self, reason: str = "physical_input") -> None:
        with self._lock:
            if self.state not in {TaskState.CANCELLED, TaskState.COMPLETED, TaskState.OUTCOME_UNKNOWN}:
                self._record(TaskState.TAKEN_OVER, "user_takeover", reason)

    def mark_outcome_unknown(self, proposal_id: str, reason: str = "verification_failed") -> None:
        with self._lock:
            self.uncertain_proposal_id = proposal_id
            # Stop and physical takeover are authoritative. Preserve those states
            # while still recording that the already-dispatched action is uncertain.
            if self.state in {TaskState.CANCELLED, TaskState.TAKEN_OVER, TaskState.PAUSED}:
                self._record(self.state, "outcome_unknown_after_interruption", reason)
            else:
                self._record(TaskState.OUTCOME_UNKNOWN, "outcome_unknown", reason)

    def reconcile_uncertain(self, proposal_id: str, *, resolution: str) -> None:
        with self._lock:
            if (
                proposal_id != self.uncertain_proposal_id
                or self.state not in {
                    TaskState.OUTCOME_UNKNOWN, TaskState.CANCELLED,
                    TaskState.TAKEN_OVER, TaskState.PAUSED,
                }
            ):
                raise RuntimeControlError("No matching uncertain proposal exists.")
            if resolution not in {"completed", "not_executed", "safe_to_replan"}:
                raise RuntimeControlError("Resolution must be an explicit human reconciliation.")
            self.uncertain_proposal_id = None
            self._stop.clear()
            next_state = TaskState.COMPLETED if resolution == "completed" else TaskState.PENDING
            self._record(next_state, "uncertain_reconciled", resolution)

    def revise(self, objective: str) -> None:
        with self._lock:
            if self.uncertain_proposal_id is not None or self.state == TaskState.OUTCOME_UNKNOWN:
                raise RuntimeControlError("An uncertain action must be reconciled before revising the task.")
            if not isinstance(objective, str) or not objective.strip() or len(objective) > 500:
                raise RuntimeControlError("Revised objective must contain 1–500 characters.")
            self.objective = objective.strip()
            self.last_observation_id = None
            self._stop.clear()
            self._record(TaskState.PROPOSED, "objective_revised")


class HeldInputTracker:
    """Tracks held inputs so a cancelled action can release them in reverse order."""

    def __init__(self):
        self._lock = threading.RLock()
        self._held: list[tuple[str, str, tuple[int, int] | None]] = []
        self.last_release_errors: tuple[str, ...] = ()

    def key_down(self, key: str) -> None:
        with self._lock:
            item = ("key", str(key), None)
            if item not in self._held:
                self._held.append(item)

    def mouse_down(self, button: str, point: tuple[int, int] | None = None) -> None:
        with self._lock:
            item = ("mouse", str(button), point)
            if item not in self._held:
                self._held.append(item)

    def key_up(self, key: str) -> None:
        with self._lock:
            self._held = [item for item in self._held if not (item[0] == "key" and item[1] == str(key))]

    def mouse_up(self, button: str) -> None:
        with self._lock:
            self._held = [item for item in self._held if not (item[0] == "mouse" and item[1] == str(button))]

    def release_all(
        self,
        *,
        release_key: Callable[[str], None],
        release_mouse: Callable[[str, tuple[int, int] | None], None],
    ) -> tuple[str, ...]:
        with self._lock:
            original = list(self._held)
            held = list(reversed(original))
        released = []
        released_items = set()
        failed = []
        for item in held:
            kind, name, point = item
            try:
                if kind == "mouse":
                    release_mouse(name, point)
                    released.append(f"mouse:{name}")
                else:
                    release_key(name)
                    released.append(f"key:{name}")
                # Keep the exact identity (including the mouse point) separate
                # from the human-readable event label. Two held records can have
                # the same label while representing different cleanup attempts.
                released_items.add(item)
            except Exception as exc:
                # Continue releasing remaining inputs, and retain failed entries
                # so an explicit host cleanup can make another release attempt.
                failed.append(f"{kind}:{type(exc).__name__}")
                continue
        with self._lock:
            self._held = [item for item in self._held if item not in released_items]
            self.last_release_errors = tuple(failed)
        return tuple(released)


class UserInputMonitor:
    """Listen-only user input monitor; agent-tagged SendInput events are ignored."""
    def __init__(self, controller: TaskController, *, on_cancel: Callable[[], None] | None = None):
        self.controller = controller
        self.on_cancel = on_cancel
        self._armed = threading.Event()
        self._last_esc = 0.0
        self._pressed_keys: set[int] = set()
        self._key_lock = threading.RLock()
        self._hook_thread: threading.Thread | None = None
        self._hook_thread_id: int | None = None
        self._hooks: list[int] = []
        self._callbacks: list[object] = []
        self._ready = threading.Event()
        self._error: str | None = None

    def arm(self) -> None:
        """Monitor physical input only while a LIVE OS action is in progress."""
        self._armed.set()

    def disarm(self) -> None:
        self._armed.clear()

    @property
    def hooks_active(self) -> bool:
        """True only after both native hooks were installed and their thread is alive."""
        return bool(
            self._hook_thread and self._hook_thread.is_alive() and len(self._hooks) == 2
        )

    def handle_event(self, kind: str, key_code: int | None = None, *, tagged: bool = False, now_monotonic: float | None = None) -> bool:
        if tagged:
            return False
        now = time.monotonic() if now_monotonic is None else now_monotonic
        active_states = {
            TaskState.PENDING, TaskState.PROPOSED, TaskState.AWAITING_APPROVAL,
            TaskState.RUNNING, TaskState.PAUSED, TaskState.TAKEN_OVER,
        }
        if kind == "key_up" and key_code is not None:
            with self._key_lock:
                self._pressed_keys.discard(int(key_code))
            return False
        if kind == "key_down" and key_code is not None:
            with self._key_lock:
                self._pressed_keys.add(int(key_code))
                control_down = bool(self._pressed_keys & {0x11, 0xA2, 0xA3})
                alt_down = bool(self._pressed_keys & {0x12, 0xA4, 0xA5})
            if key_code == 0x1B and control_down and alt_down:
                self._last_esc = 0.0
                if self.controller.state in active_states:
                    self.controller.cancel("global_hotkey_ctrl_alt_escape")
                    if self.on_cancel:
                        try:
                            self.on_cancel()
                        except Exception:
                            pass
                return True
        if kind == "key_down" and key_code == 0x1B:
            if self._last_esc and 0 <= now - self._last_esc <= 0.55:
                self._last_esc = 0.0
                if self.controller.state in active_states:
                    self.controller.cancel("double_escape")
                    if self.on_cancel:
                        try:
                            self.on_cancel()
                        except Exception:
                            pass
                return True
            self._last_esc = now
            if self._armed.is_set():
                self.controller.user_takeover("escape")
                return True
            return False
        if not self._armed.is_set():
            return False
        self.controller.user_takeover(kind)
        return True

    def start_windows_hooks(self, *, timeout: float = 2.0) -> bool:
        if sys.platform != "win32":
            return False
        if self._hook_thread and self._hook_thread.is_alive():
            return True
        self._ready.clear()
        self._error = None
        self._hook_thread = threading.Thread(target=self._windows_hook_loop, name="SkyfallUserInputMonitor", daemon=True)
        self._hook_thread.start()
        self._ready.wait(timeout)
        return self._error is None and bool(self._hooks)

    def _windows_hook_loop(self) -> None:  # pragma: no cover - requires interactive Windows desktop
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
            WM_QUIT, WM_KEYDOWN, WM_SYSKEYDOWN, WM_KEYUP, WM_SYSKEYUP = 0x0012, 0x0100, 0x0104, 0x0101, 0x0105
            WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN = 0x0201, 0x0204, 0x0207
            ULONG_PTR = ctypes.c_size_t

            class KBDLLHOOKSTRUCT(ctypes.Structure):
                _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]
            class MSLLHOOKSTRUCT(ctypes.Structure):
                _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

            HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
            user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, ctypes.c_void_p, wintypes.DWORD]
            user32.SetWindowsHookExW.restype = ctypes.c_void_p
            user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
            user32.CallNextHookEx.restype = ctypes.c_ssize_t
            user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
            user32.UnhookWindowsHookEx.restype = wintypes.BOOL
            user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), ctypes.c_void_p, wintypes.UINT, wintypes.UINT]
            user32.GetMessageW.restype = ctypes.c_int
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = ctypes.c_void_p
            thread_id = kernel32.GetCurrentThreadId()
            self._hook_thread_id = int(thread_id)

            def keyboard_proc(code, message, data):
                if code >= 0 and message in (WM_KEYDOWN, WM_SYSKEYDOWN, WM_KEYUP, WM_SYSKEYUP):
                    event = ctypes.cast(data, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    tagged = int(event.dwExtraInfo) == AGENT_INPUT_TAG
                    kind = "key_up" if message in (WM_KEYUP, WM_SYSKEYUP) else "key_down"
                    self.handle_event(kind, int(event.vkCode), tagged=tagged)
                return user32.CallNextHookEx(None, code, message, data)

            def mouse_proc(code, message, data):
                if code >= 0 and message in (WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN):
                    event = ctypes.cast(data, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    tagged = int(event.dwExtraInfo) == AGENT_INPUT_TAG
                    self.handle_event("mouse_down", None, tagged=tagged)
                return user32.CallNextHookEx(None, code, message, data)

            key_cb, mouse_cb = HOOKPROC(keyboard_proc), HOOKPROC(mouse_proc)
            self._callbacks = [key_cb, mouse_cb]
            module = kernel32.GetModuleHandleW(None)
            key_hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, key_cb, module, 0)
            mouse_hook = user32.SetWindowsHookExW(WH_MOUSE_LL, mouse_cb, module, 0)
            self._hooks = [int(x) for x in (key_hook, mouse_hook) if x]
            if len(self._hooks) != 2:
                raise OSError(ctypes.get_last_error(), "SetWindowsHookExW failed")
            self._ready.set()
            message = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(message))
                user32.DispatchMessageW(ctypes.byref(message))
        except Exception as exc:
            self._error = f"{type(exc).__name__}: {exc}"
            self._ready.set()
        finally:
            try:
                for hook in self._hooks:
                    user32.UnhookWindowsHookEx(ctypes.c_void_p(hook))
            except Exception:
                pass
            self._hooks.clear()
            self._callbacks.clear()
            with self._key_lock:
                self._pressed_keys.clear()

    def stop_windows_hooks(self) -> None:
        if sys.platform != "win32" or not self._hook_thread_id:
            return
        try:
            import ctypes
            ctypes.WinDLL("user32", use_last_error=True).PostThreadMessageW(self._hook_thread_id, 0x0012, 0, 0)
        except Exception:
            pass
        if self._hook_thread:
            self._hook_thread.join(timeout=2.0)
        self._hook_thread_id = None


_SAFE_VERIFICATION_REASONS = frozenset({
    "ok", "verified", "postcondition_ok", "exact_match", "text_mismatch",
    "postcondition_not_observed", "postcondition_failed", "control_not_found",
    "window_changed", "timeout", "not_verified", "verification_failed",
})

def _safe_verification_reason(reason: object, *, verified: bool) -> str:
    """Keep verifier output to known codes; never surface OCR or field contents."""
    if isinstance(reason, str) and reason in _SAFE_VERIFICATION_REASONS:
        return reason
    return "verified" if verified else "verifier_reported_failure"


class HybridActionDispatcher:
    """One-proposal dispatcher. LIVE requires explicit capability injection."""
    def __init__(
        self,
        *,
        mode: ExecutionMode = ExecutionMode.DRY_RUN,
        controller: TaskController,
        backend: Callable[[ActionProposal, HeldInputTracker, Callable[[], None]], object] | None = None,
        verifier: Callable[[ActionProposal, object], tuple[bool, str]] | None = None,
        approval_manager=None,
        audit: Callable[[dict], None] | None = None,
        tracker: HeldInputTracker | None = None,
        release_key: Callable[[str], None] | None = None,
        release_mouse: Callable[[str, tuple[int, int] | None], None] | None = None,
        input_monitor: UserInputMonitor | None = None,
        safety_gate: SafetyGate | None = None,
        policy_gate: PolicyGate | None = None,
        post_action_observer: Callable[[], DesktopObservation] | None = None,
        postcondition_spec_resolver: Callable[[ActionProposal], PostconditionSpec] | None = None,
        postcondition_evidence_provider: Callable[[ActionProposal, PostconditionSpec, DesktopObservation, object], object] | None = None,
        postcondition_policy: EvaluationPolicy | None = None,
    ):
        if not isinstance(mode, ExecutionMode):
            raise RuntimeControlError("Execution mode must be ExecutionMode.")
        if mode == ExecutionMode.LIVE and not callable(backend):
            raise RuntimeControlError("LIVE mode requires an action backend.")
        if mode == ExecutionMode.LIVE and (
            not callable(post_action_observer)
            or not callable(postcondition_spec_resolver)
            or not callable(postcondition_evidence_provider)
            or not isinstance(postcondition_policy, EvaluationPolicy)
        ):
            raise RuntimeControlError(
                "LIVE mode requires a typed postcondition resolver, fresh observer, "
                "trusted evidence provider, and EvaluationPolicy."
            )
        if mode == ExecutionMode.LIVE and verifier is not None:
            raise RuntimeControlError(
                "The legacy boolean verifier is not accepted in LIVE mode; use typed postcondition evidence."
            )
        if mode == ExecutionMode.LIVE and not (
            postcondition_policy.trusted_uia_adapters or postcondition_policy.trusted_readback_adapters
        ):
            raise RuntimeControlError("LIVE postcondition policy must trust at least one audited host adapter.")
        if mode == ExecutionMode.LIVE and (not callable(release_key) or not callable(release_mouse)):
            raise RuntimeControlError("LIVE mode requires input-release callbacks for keys and mouse buttons.")
        if mode == ExecutionMode.LIVE and not isinstance(input_monitor, UserInputMonitor):
            raise RuntimeControlError("LIVE mode requires an armed physical-input takeover monitor.")
        if mode == ExecutionMode.LIVE and not isinstance(safety_gate, SafetyGate):
            raise RuntimeControlError("LIVE mode requires the configured V4 SafetyGate; a default policy is insufficient.")
        if mode == ExecutionMode.LIVE and not callable(getattr(policy_gate, "assess_hybrid_action", None)):
            raise RuntimeControlError("LIVE mode requires the session's V4 PolicyGate as the single action authority.")
        if mode == ExecutionMode.LIVE and getattr(approval_manager, "policy_gate", None) is not policy_gate:
            raise RuntimeControlError("LIVE dispatcher and approval manager must share the exact V4 PolicyGate instance.")
        if mode == ExecutionMode.LIVE and not callable(getattr(approval_manager, "consume_decision", None)):
            raise RuntimeControlError("LIVE mode requires an ApprovalReviewManager-backed approval ledger.")
        if mode == ExecutionMode.LIVE and getattr(approval_manager, "safety_gate", None) is not safety_gate:
            raise RuntimeControlError("LIVE approval manager and dispatcher must share the same V4 SafetyGate instance.")
        self.mode, self.controller = mode, controller
        self.backend, self.verifier = backend, verifier
        self.post_action_observer = post_action_observer
        self.postcondition_spec_resolver = postcondition_spec_resolver
        self.postcondition_evidence_provider = postcondition_evidence_provider
        self.postcondition_policy = postcondition_policy
        self.approval_manager = approval_manager
        self.policy_gate = policy_gate
        self.safety_gate = safety_gate if safety_gate is not None else SafetyGate(None, "PRIVATE")
        self.audit = audit
        self.tracker = tracker or HeldInputTracker()
        self.release_key = release_key or (lambda _key: None)
        self.release_mouse = release_mouse or (lambda _button, _point: None)
        self.input_monitor = input_monitor

    def _emit_audit(self, proposal: ActionProposal, result: ActionResult) -> None:
        if self.audit:
            try:
                self.audit({"proposal_id": proposal.proposal_id, "action_type": proposal.action_type,
                            "mode": result.mode.value, "status": result.status,
                            "verified": result.verified, "error_code": result.error_code,
                            "duration_ms": result.duration_ms})
            except Exception:
                pass

    def dispatch(self, proposal: ActionProposal, *, approval: ApprovalDecision | None = None,
                 current_observation: DesktopObservation | None = None) -> ActionResult:
        started = time.monotonic()
        if not self.controller.can_dispatch():
            return ActionResult(proposal.proposal_id, self.mode, "cancelled", False, False,
                                "controller_not_dispatchable", error_code="E_TASK_NOT_DISPATCHABLE")
        if current_observation is None:
            return ActionResult(proposal.proposal_id, self.mode, "rejected", False, False,
                                "fresh_observation_required", error_code="E_OBSERVATION_MISSING")
        if self.mode == ExecutionMode.LIVE and sys.platform == "win32" and not self.input_monitor.hooks_active:
            return ActionResult(proposal.proposal_id, self.mode, "rejected", False, False,
                                "physical_input_monitor_not_ready", error_code="E_INPUT_MONITOR_NOT_READY")
        try:
            if self.policy_gate is not None:
                policy_decision = self.policy_gate.assess_hybrid_action(
                    proposal, context_text=self.controller.objective,
                )
                if policy_decision.blocked:
                    return ActionResult(
                        proposal.proposal_id, self.mode, "rejected", False, False,
                        "blocked_by_v4_policygate", error_code="E_POLICY_HARD_BLOCK",
                    )
                trusted_risk = max(policy_decision.risk_level, proposal.risk_level)
            else:
                # DRY_RUN/test compatibility only. LIVE refuses construction
                # without the configured V4 PolicyGate.
                trusted_risk = classify_proposal_risk(proposal, safety_gate=self.safety_gate)
        except Exception:
            return ActionResult(proposal.proposal_id, self.mode, "rejected", False, False,
                                "risk_policy_failed_closed", error_code="E_RISK_POLICY_FAILED")
        if trusted_risk == RiskLevel.L4_NEVER or proposal.risk_level == RiskLevel.L4_NEVER:
            return ActionResult(proposal.proposal_id, self.mode, "rejected", False, False,
                                "hard_blocked_by_policy", error_code="E_ACTION_HARD_BLOCKED")
        if proposal.risk_level < trusted_risk:
            return ActionResult(proposal.proposal_id, self.mode, "rejected", False, False,
                                "risk_underclassified", error_code="E_RISK_UNDERCLASSIFIED")
        errors = validate_action_proposal(
            proposal, current_observation=current_observation,
            approval=approval if self.mode == ExecutionMode.LIVE else None,
            require_approval=self.mode == ExecutionMode.LIVE,
        )
        if errors:
            result = ActionResult(proposal.proposal_id, self.mode, "rejected", False, False,
                                  ",".join(errors), error_code=errors[0],
                                  duration_ms=int((time.monotonic() - started) * 1000))
            self._emit_audit(proposal, result)
            return result
        if self.mode == ExecutionMode.DRY_RUN:
            result = ActionResult(proposal.proposal_id, self.mode, "simulated", False, False,
                                  "dry_run_no_input_dispatched", summary="Proposal validated; no desktop input was sent.",
                                  duration_ms=int((time.monotonic() - started) * 1000))
            self._emit_audit(proposal, result)
            return result
        postcondition_spec = None
        if self.mode == ExecutionMode.LIVE:
            try:
                postcondition_spec = self.postcondition_spec_resolver(proposal)
                if not isinstance(postcondition_spec, PostconditionSpec):
                    raise RuntimeControlError("Postcondition resolver returned an invalid typed specification.")
            except Exception:
                result = ActionResult(
                    proposal.proposal_id, self.mode, "rejected", False, False,
                    "postcondition_spec_invalid", error_code="E_POSTCONDITION_SPEC_INVALID",
                    summary="The host could not map this action to a trusted postcondition.",
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
                self._emit_audit(proposal, result)
                return result
        if self.approval_manager is None:
            return ActionResult(proposal.proposal_id, self.mode, "rejected", False, False,
                                "approval_manager_missing", error_code="E_APPROVAL_MANAGER_MISSING")
        try:
            consumed = self.approval_manager.consume_decision(proposal.proposal_id)
        except Exception:
            return ActionResult(proposal.proposal_id, self.mode, "rejected", False, False,
                                "approval_not_consumable", error_code="E_APPROVAL_INVALID")
        if consumed.decision_id != approval.decision_id:
            return ActionResult(proposal.proposal_id, self.mode, "rejected", False, False,
                                "approval_identity_mismatch", error_code="E_APPROVAL_MISMATCH")
        # The V4 PolicyGate has already re-evaluated the exact action and
        # target. SafetyGate remains the pre-capture privacy authority; it is
        # not a second action-risk or approval authority in the dispatcher.

        entered_backend = False
        action_binding = None
        result = None
        try:
            self.controller.begin_dispatch()
            self.controller.check()
            if self.input_monitor is not None:
                self.input_monitor.arm()
            action_binding = ActionBinding.from_proposal(
                proposal, dispatched_monotonic=time.monotonic(),
            )
            entered_backend = True
            output = self.backend(proposal, self.tracker, self.controller.check)
            self.controller.check()
        except Exception as exc:
            # Once the backend has been entered, an exception may follow a partial OS action.
            if entered_backend:
                try:
                    self.controller.mark_outcome_unknown(proposal.proposal_id, type(exc).__name__)
                except Exception:
                    pass
                result = ActionResult(proposal.proposal_id, self.mode, "outcome_unknown", True, False,
                                      "backend_error; inspect desktop before continuing",
                                      error_code="E_ACTION_OUTCOME_UNKNOWN",
                                      summary="The action may have partially executed; automatic retry is blocked.",
                                      duration_ms=int((time.monotonic() - started) * 1000))
            else:
                result = ActionResult(proposal.proposal_id, self.mode, "cancelled", False, False,
                                      "dispatch_blocked_before_backend", error_code="E_DISPATCH_BLOCKED",
                                      summary="No desktop action was dispatched.",
                                      duration_ms=int((time.monotonic() - started) * 1000))
        finally:
            released = self.tracker.release_all(release_key=self.release_key, release_mouse=self.release_mouse)

        if self.tracker.last_release_errors:
            try:
                self.controller.mark_outcome_unknown(proposal.proposal_id, "input_release_failed")
            except Exception:
                pass
            result = ActionResult(
                proposal.proposal_id, self.mode, "outcome_unknown", entered_backend, False,
                "input_release_failed", released, "E_INPUT_RELEASE_FAILED",
                "Input release could not be verified; inspect the desktop before continuing.",
                int((time.monotonic() - started) * 1000),
            )
        elif entered_backend and result is None:
            # Verification deliberately happens only after all injected inputs have
            # been released. It is bound to a new observation of the same PID/HWND.
            try:
                self.controller.check()
                post_observed = self.post_action_observer()
                if not isinstance(post_observed, DesktopObservation) or not post_observed.is_fresh():
                    raise RuntimeControlError("The host returned an invalid or stale post-action observation.")
                post_observation = PostActionObservation.from_desktop_observation(post_observed)
                evidence = self.postcondition_evidence_provider(
                    proposal, postcondition_spec, post_observed, output,
                )
                evaluated = evaluate_postcondition(
                    postcondition_spec, action_binding, post_observation, evidence,
                    policy=self.postcondition_policy,
                )
                if not isinstance(evaluated, PostconditionResult):
                    raise RuntimeControlError("Postcondition evaluator returned an invalid result.")
                if (
                    evaluated.proposal_id != proposal.proposal_id
                    or evaluated.condition_id != postcondition_spec.condition_id
                    or evaluated.observation_id != post_observation.observation_id
                ):
                    raise RuntimeControlError("Postcondition result identity did not match the dispatched action.")
                if evaluated.status == PostconditionStatus.VERIFIED and evaluated.verified:
                    self.controller.verified_step("verified")
                    result = ActionResult(
                        proposal.proposal_id, self.mode, "executed", True, True,
                        evaluated.reason_code.value, released_inputs=released,
                        summary="Action executed and its typed postcondition was verified.",
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                else:
                    reason_code = evaluated.reason_code.value
                    try:
                        self.controller.mark_outcome_unknown(proposal.proposal_id, reason_code)
                    except Exception:
                        pass
                    failed = evaluated.status == PostconditionStatus.FAILED
                    result = ActionResult(
                        proposal.proposal_id, self.mode, "outcome_unknown", True, False,
                        reason_code,
                        released_inputs=released,
                        error_code="E_POSTCONDITION_FAILED" if failed else "E_POSTCONDITION_UNKNOWN",
                        summary=(
                            "The action was dispatched, but trusted evidence shows its postcondition was not met."
                            if failed else
                            "The action was dispatched, but its postcondition could not be safely verified."
                        ),
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
            except Exception as exc:
                try:
                    self.controller.mark_outcome_unknown(proposal.proposal_id, type(exc).__name__)
                except Exception:
                    pass
                result = ActionResult(
                    proposal.proposal_id, self.mode, "outcome_unknown", True, False,
                    "postcondition_evaluation_unavailable",
                    released_inputs=released, error_code="E_POSTCONDITION_UNKNOWN",
                    summary="The action may have executed; fresh trusted verification failed. Automatic retry is blocked.",
                    duration_ms=int((time.monotonic() - started) * 1000),
                )

        if result is None:
            result = ActionResult(
                proposal.proposal_id, self.mode, "cancelled", False, False,
                "dispatch_blocked_before_backend", error_code="E_DISPATCH_BLOCKED",
                summary="No desktop action was dispatched.",
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        if self.input_monitor is not None:
            self.input_monitor.disarm()
        self._emit_audit(proposal, result)
        return result


__all__ = [
    "AGENT_INPUT_TAG", "ControlEvent", "HeldInputTracker", "HybridActionDispatcher",
    "RuntimeControlError", "TaskController", "UserInputMonitor", "send_tagged_inputs",
]
