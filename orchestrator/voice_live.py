"""M28 V4 voice session and bounded change-gated live frame loop."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
import threading
import time
from typing import Callable

from safety import PermissionLevel, SafetyGate, SafetyError
from .action_contract import ApprovalDecision, ExecutionMode, TaskState
from .contracts import RiskLevel
from .perception.capture import CaptureRequest, ScopedDesktopObservation, observe_desktop
from .perception.frame_gate import FrameChange, FrameGate
from voice_confirm import VoiceInteraction
from voice_input import VoiceInputError, listen_detailed
from voice_normalizer import EXIT_VOICE_COMMAND, WAKE_WORD, is_exit_voice, strip_wake_word, to_command
from voice_output import Speaker
from voice_session import StopWatcher, preflight


class VoiceLiveError(RuntimeError):
    """M28 voice or live observation failed closed."""


class VoiceRuntimeState(str, Enum):
    STOPPED = "stopped"
    STARTING = "starting"
    LISTENING = "listening"
    RUNNING_TASK = "running_task"
    STOPPING = "stopping"
    FAILED = "failed"


@dataclass(frozen=True)
class VoiceLiveConfig:
    wake_word: str = WAKE_WORD
    min_command_confidence: float = 0.45
    max_command_chars: int = 500
    max_consecutive_capture_errors: int = 5

    def __post_init__(self):
        if not isinstance(self.wake_word, str) or not self.wake_word.strip() or len(self.wake_word) > 32:
            raise VoiceLiveError("Invalid wake word.")
        if type(self.min_command_confidence) not in {int, float} or not math.isfinite(self.min_command_confidence) or not 0 <= self.min_command_confidence <= 1:
            raise VoiceLiveError("Invalid confidence threshold.")
        if type(self.max_command_chars) is not int or not 1 <= self.max_command_chars <= 500:
            raise VoiceLiveError("Invalid command size.")
        if type(self.max_consecutive_capture_errors) is not int or not 1 <= self.max_consecutive_capture_errors <= 20:
            raise VoiceLiveError("Invalid microphone error limit.")


@dataclass(frozen=True)
class VoiceTaskSummary:
    status: str
    steps: int
    elapsed_ms: int
    reason: str = ""


@dataclass(frozen=True)
class LiveFrameConfig:
    poll_interval_seconds: float = 0.5
    max_frames: int = 120
    max_duration_seconds: float = 60.0

    def __post_init__(self):
        if type(self.poll_interval_seconds) not in {int, float} or not math.isfinite(self.poll_interval_seconds) or not 0.25 <= self.poll_interval_seconds <= 5:
            raise VoiceLiveError("Invalid frame polling interval.")
        if type(self.max_frames) is not int or not 1 <= self.max_frames <= 120:
            raise VoiceLiveError("Invalid frame limit.")
        if type(self.max_duration_seconds) not in {int, float} or not math.isfinite(self.max_duration_seconds) or not 1 <= self.max_duration_seconds <= 60:
            raise VoiceLiveError("Invalid live observation duration.")


@dataclass(frozen=True)
class LiveFrameResult:
    frames_captured: int
    changes_reported: int
    elapsed_ms: int


def make_scoped_frame_capture(safety_gate: SafetyGate, *, target: str, stop_check=None,
                              max_elements: int = 80, ttl_seconds: float = 5.0):
    """Build an exact-HWND capture callback using the existing privacy gate."""
    if not isinstance(safety_gate, SafetyGate):
        raise VoiceLiveError("A configured V4 SafetyGate is required.")
    if not isinstance(target, str) or not target.startswith("hwnd:") or len(target) > 512:
        raise VoiceLiveError("Live capture requires a pinned HWND target.")
    request = CaptureRequest(target=target, include_frame=True,
                              max_elements=max_elements, ttl_seconds=ttl_seconds)
    return lambda: observe_desktop(safety_gate, request, stop_check=stop_check)


class LiveFrameLoop:
    """Bounded change-gated sampling; scoped frames are released before the next poll."""

    def __init__(self, *, capture: Callable[[], ScopedDesktopObservation],
                 on_change: Callable[[ScopedDesktopObservation, FrameChange], None],
                 gate: FrameGate | None = None, config: LiveFrameConfig | None = None):
        if not callable(capture) or not callable(on_change):
            raise VoiceLiveError("Live capture and callback are required.")
        if gate is not None and not isinstance(gate, FrameGate):
            raise VoiceLiveError("The shared FrameGate is required.")
        self.capture, self.on_change = capture, on_change
        self.gate, self.config = gate or FrameGate(), config or LiveFrameConfig()

    @staticmethod
    def _pause(seconds: float, stop_check):
        deadline = time.monotonic() + seconds
        while True:
            if stop_check is not None:
                stop_check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.05, remaining))

    def run(self, *, stop_check=None, max_frames: int | None = None) -> LiveFrameResult:
        limit = self.config.max_frames if max_frames is None else max_frames
        if type(limit) is not int or not 1 <= limit <= self.config.max_frames:
            raise VoiceLiveError("Frame limit exceeds configured bounds.")
        started, frames, changes = time.monotonic(), 0, 0
        try:
            while frames < limit:
                if stop_check is not None:
                    stop_check()
                remaining = self.config.max_duration_seconds - (time.monotonic() - started)
                if remaining <= 0:
                    break
                scoped = self.capture()
                frames += 1
                try:
                    if not isinstance(scoped, ScopedDesktopObservation) or not scoped.is_fresh() or scoped.frame is None:
                        raise VoiceLiveError("Frame capture did not return fresh typed evidence.")
                    change = self.gate.feed(scoped.frame, scope=scoped.observation.window.window_id)
                    if change.kind != "unchanged":
                        self.on_change(scoped, change)
                        changes += 1
                finally:
                    if isinstance(scoped, ScopedDesktopObservation):
                        scoped.release()
                if stop_check is not None:
                    stop_check()
                if frames < limit:
                    remaining = self.config.max_duration_seconds - (time.monotonic() - started)
                    if remaining > 0:
                        self._pause(min(self.config.poll_interval_seconds, remaining), stop_check)
        except Exception:
            self.gate.reset()
            raise
        return LiveFrameResult(frames, changes, int((time.monotonic() - started) * 1000))


class _TaskStopBridge:
    """Forward spoken Stop into the existing TaskController."""

    def __init__(self, controller):
        if not callable(getattr(controller, "cancel", None)):
            raise VoiceLiveError("V4 TaskController is required.")
        self.controller = controller

    def request_stop(self):
        state = getattr(getattr(self.controller, "state", None), "value", None)
        if state not in {TaskState.CANCELLED.value, TaskState.COMPLETED.value,
                         TaskState.OUTCOME_UNKNOWN.value, TaskState.FAILED.value}:
            self.controller.cancel("spoken_stop")


class HybridVoiceSession:
    """Wake-word frontend submitting each command through the normal V4 bounded task loop."""

    def __init__(self, *, safety_gate: SafetyGate, runtime_factory: Callable[[str], object],
                 listen: Callable = listen_detailed, preflight_fn: Callable = preflight,
                 speaker=None, say: Callable[[str], None] = print,
                 config: VoiceLiveConfig | None = None, watcher_factory: Callable = StopWatcher,
                 typed_approval_handler: Callable | None = None):
        if not isinstance(safety_gate, SafetyGate):
            raise VoiceLiveError("The configured V4 SafetyGate is required.")
        if not callable(runtime_factory) or not callable(listen) or not callable(preflight_fn):
            raise VoiceLiveError("Runtime factory, listener and preflight are required.")
        if not callable(say) or not callable(watcher_factory):
            raise VoiceLiveError("Output and StopWatcher factory must be callable.")
        if typed_approval_handler is not None and not callable(typed_approval_handler):
            raise VoiceLiveError("Typed approval handler must be callable.")
        self.safety_gate, self.runtime_factory = safety_gate, runtime_factory
        self.listen, self.preflight_fn = listen, preflight_fn
        self.speaker, self.say = speaker or Speaker(), say
        self.config = config or VoiceLiveConfig()
        self.watcher_factory, self.typed_approval_handler = watcher_factory, typed_approval_handler
        self._state = VoiceRuntimeState.STOPPED
        self._lock = threading.RLock()
        self._shutdown = threading.Event()
        self._awaiting_command = False
        self._active_controller = None
        self._active_watcher = None

    @property
    def state(self):
        with self._lock:
            return self._state

    def _set_state(self, value):
        with self._lock:
            self._state = value

    def start(self, *, confirmation: str) -> bool:
        """Require typed YES through SafetyGate; preflight never opens the microphone."""
        if confirmation != "YES":
            return False
        with self._lock:
            if self._state != VoiceRuntimeState.STOPPED:
                raise VoiceLiveError("Voice session is already active.")
            self._state = VoiceRuntimeState.STARTING
            self._shutdown.clear()
            self._awaiting_command = False
        try:
            self.safety_gate.authorize_action(
                "voice_session", instruction="explicit local microphone session",
                confirmation="YES", target="local microphone",
            )
            self.preflight_fn()
        except SafetyError:
            self._set_state(VoiceRuntimeState.FAILED)
            raise VoiceLiveError("Microphone access was denied by SafetyGate.") from None
        except Exception:
            self._set_state(VoiceRuntimeState.FAILED)
            raise VoiceLiveError("Voice preflight failed; microphone was not opened.") from None
        self._set_state(VoiceRuntimeState.LISTENING)
        return True

    def close(self):
        with self._lock:
            if self._state == VoiceRuntimeState.STOPPED:
                return
            self._state = VoiceRuntimeState.STOPPING
            self._shutdown.set()
            controller = self._active_controller
        if controller is not None:
            _TaskStopBridge(controller).request_stop()
        try:
            self.speaker.stop()
        except Exception:
            pass
        with self._lock:
            if self._active_controller is None:
                self._state = VoiceRuntimeState.STOPPED

    stop = close

    def _check_shutdown(self):
        if self._shutdown.is_set():
            raise VoiceLiveError("Voice session is stopping.")

    def _cpu_listen(self, **kwargs):
        self._check_shutdown()
        kwargs["force_cpu"] = True
        # StopWatcher supplies its own interrupt check. Ordinary command and
        # confirmation capture must still be interruptible by session close.
        kwargs.setdefault("stop_check", self._check_shutdown)
        return self.listen(**kwargs)

    def _live_stop_check(self):
        self._check_shutdown()
        with self._lock:
            controller = self._active_controller
        if controller is not None:
            controller.check()

    def run_live_observation(self, *, target: str, on_change: Callable,
                             config: LiveFrameConfig | None = None) -> LiveFrameResult:
        """Run a bounded exact-HWND live observation loop tied to session Stop/task cancellation.

        Call this from a worker thread when live observation must overlap the voice
        command loop. Frames are released immediately after on_change returns.
        """
        if self.state not in {VoiceRuntimeState.LISTENING, VoiceRuntimeState.RUNNING_TASK}:
            raise VoiceLiveError("Start the voice session before live observation.")
        capture = make_scoped_frame_capture(
            self.safety_gate, target=target, stop_check=self._live_stop_check,
        )
        loop = LiveFrameLoop(capture=capture, on_change=on_change, config=config)
        return loop.run(stop_check=self._live_stop_check)

    def _next_command(self):
        failures = 0
        while not self._shutdown.is_set():
            try:
                item = self._cpu_listen(max_seconds=12.0, silence_seconds=0.9)
                failures = 0
            except VoiceInputError as exc:
                if self._shutdown.is_set():
                    return None
                if "no speech" not in str(exc).casefold():
                    failures += 1
                    if failures >= self.config.max_consecutive_capture_errors:
                        raise VoiceLiveError("Microphone capture failed repeatedly.") from None
                continue
            confidence, raw = getattr(item, "confidence", None), getattr(item, "text", None)
            if (type(confidence) not in {int, float} or not math.isfinite(float(confidence))
                or not self.config.min_command_confidence <= float(confidence) <= 1.0
                or not isinstance(raw, str) or not raw.strip()):
                continue
            raw = " ".join(raw.split())
            if to_command(raw).casefold() == "stop":
                return "stop"
            if self._awaiting_command:
                self._awaiting_command = False
                phrase = raw
            else:
                heard, remainder = strip_wake_word(raw, self.config.wake_word)
                if not heard:
                    continue
                phrase = remainder
                if not phrase:
                    self._awaiting_command = True
                    self.speaker.speak("Yes?")
                    continue
            normalized_phrase = to_command(phrase)
            if normalized_phrase.casefold() == "stop":
                return "stop"
            if is_exit_voice(phrase) or normalized_phrase == EXIT_VOICE_COMMAND:
                return None
            command = normalized_phrase
            if not command:
                continue
            if len(command) > self.config.max_command_chars:
                self.speaker.speak("That voice command is too long. Please try again.")
                continue
            return command
        return None

    def run_once(self):
        if self.state != VoiceRuntimeState.LISTENING:
            if self._shutdown.is_set():
                return None
            raise VoiceLiveError("Start the session with typed microphone consent first.")
        started = time.monotonic()
        try:
            command = self._next_command()
        except VoiceLiveError:
            self.close()
            return VoiceTaskSummary("failed", 0, int((time.monotonic() - started) * 1000), "voice_capture_failed")
        if command is None:
            self.close()
            return None
        if command == "stop":
            self.close()
            return VoiceTaskSummary("stopped", 0, 0, "voice_stop_requested")
        self._set_state(VoiceRuntimeState.RUNNING_TASK)
        summary = self._run_task(command)
        with self._lock:
            self._active_controller = self._active_watcher = None
            self._state = VoiceRuntimeState.STOPPED if self._shutdown.is_set() else VoiceRuntimeState.LISTENING
        return VoiceTaskSummary(summary.status, summary.steps,
                                 int((time.monotonic() - started) * 1000), summary.reason)

    def run_forever(self, *, max_tasks: int = 100):
        if type(max_tasks) is not int or not 1 <= max_tasks <= 1000:
            raise VoiceLiveError("max_tasks must be between 1 and 1000.")
        values = []
        for _ in range(max_tasks):
            if self.state != VoiceRuntimeState.LISTENING:
                break
            value = self.run_once()
            if value is None:
                break
            values.append(value)
        return tuple(values)

    def _approval_prompter(self, runtime, watcher):
        def approve(proposal, observation):
            try:
                level = runtime.approvals.trusted_risk(proposal)
            except Exception:
                return None
            if level in {RiskLevel.L1_AUTO, RiskLevel.L4_NEVER}:
                return None
            if level == RiskLevel.L3_EXPLICIT:
                if self.typed_approval_handler is None:
                    return None
                try:
                    decision = self.typed_approval_handler(proposal, observation, runtime)
                except Exception:
                    return None
                if (not isinstance(decision, ApprovalDecision)
                    or decision.proposal_id != proposal.proposal_id
                    or decision.channel != "typed"
                    or decision.risk_level != RiskLevel.L3_EXPLICIT):
                    return None
                return decision
            if level != RiskLevel.L2_CONFIRM:
                return None
            interaction = VoiceInteraction(self.speaker, listen=self._cpu_listen, say=self.say)
            interaction.watcher = watcher
            answer = interaction.confirm(PermissionLevel.L2_CONFIRM, proposal.action_type, "the selected action")
            try:
                return runtime.approvals.record_decision(
                    proposal.proposal_id, approved=(answer == "YES"), channel="voice",
                    current_observation=observation,
                    reason="voice_l2_confirmed" if answer == "YES" else "voice_l2_denied_or_unclear",
                )
            except Exception:
                return None
        return approve

    def _run_task(self, objective):
        runtime = watcher = None
        summary = None
        started = time.monotonic()
        cleanup_failed = False
        try:
            runtime = self.runtime_factory(objective)
            if any(not hasattr(runtime, n) for n in ("controller", "loop", "approvals", "dispatcher", "safety_gate")):
                raise VoiceLiveError("Runtime factory did not return a complete V4 HybridRuntime.")
            if runtime.safety_gate is not self.safety_gate:
                raise VoiceLiveError("Voice and V4 runtime must share one exact SafetyGate.")
            with self._lock:
                self._active_controller = runtime.controller
            if getattr(runtime.dispatcher, "mode", None) == ExecutionMode.LIVE:
                start_controls = getattr(runtime, "start_windows_controls", None)
                if not callable(start_controls) or start_controls() is not True:
                    raise VoiceLiveError("LIVE input-monitor hooks unavailable; task remains blocked.")
            watcher = self.watcher_factory(
                _TaskStopBridge(runtime.controller), self.speaker, listen=self._cpu_listen,
                force_cpu=True, fail_closed=True,
            ).start()
            with self._lock:
                self._active_watcher = watcher
            runtime.loop.approval_prompter = self._approval_prompter(runtime, watcher)
            result = runtime.loop.run()
            summary = VoiceTaskSummary(
                str(getattr(result, "status", "failed")),
                int(getattr(result, "steps", 0)),
                int((time.monotonic() - started) * 1000),
                str(getattr(result, "reason", ""))[:200],
            )
        except Exception as exc:
            summary = VoiceTaskSummary(
                "failed", 0, int((time.monotonic() - started) * 1000),
                type(exc).__name__ + ": voice task failed closed",
            )
        finally:
            if watcher is not None:
                try:
                    watcher.stop()
                except Exception:
                    cleanup_failed = True
            if runtime is not None and callable(getattr(runtime, "close", None)):
                try:
                    runtime.close()
                except Exception:
                    cleanup_failed = True
            if cleanup_failed and runtime is not None:
                try:
                    runtime.controller.cancel("voice_cleanup_failed")
                except Exception:
                    pass
            with self._lock:
                self._active_controller = self._active_watcher = None

        if cleanup_failed:
            return VoiceTaskSummary(
                "failed",
                summary.steps if summary is not None else 0,
                int((time.monotonic() - started) * 1000),
                "voice_cleanup_failed",
            )
        if summary is None:
            return VoiceTaskSummary("failed", 0, int((time.monotonic() - started) * 1000), "voice_task_failed")
        return summary


__all__ = [
    "HybridVoiceSession", "LiveFrameConfig", "LiveFrameLoop", "LiveFrameResult",
    "VoiceLiveConfig", "VoiceLiveError", "VoiceRuntimeState", "VoiceTaskSummary",
    "make_scoped_frame_capture",
]
