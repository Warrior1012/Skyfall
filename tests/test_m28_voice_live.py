"""M28 voice/live-session regression tests; all microphone and desktop I/O is faked."""
from __future__ import annotations

import hashlib
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pytest

import orchestrator.voice_live as voice_live
from orchestrator.action_contract import (
    DesktopObservation,
    EvidenceSource,
    TaskState,
    WindowIdentity,
)
from orchestrator.contracts import RiskLevel
from orchestrator.perception.capture import ScopedDesktopObservation
from orchestrator.perception.coordinate_transform import CoordinateTransform
from orchestrator.voice_live import (
    HybridVoiceSession,
    LiveFrameConfig,
    LiveFrameLoop,
    VoiceLiveConfig,
    VoiceLiveError,
    VoiceRuntimeState,
    VoiceTaskSummary,
)
from voice_input import Transcript, VoiceInputError


class FakeSafetyGate:
    def __init__(self, *, deny=False):
        self.denied = deny
        self.authorizations = []

    def authorize_action(self, *args, **kwargs):
        self.authorizations.append((args, kwargs))
        if self.denied:
            from safety import SafetyError
            raise SafetyError("denied")


class FakeSpeaker:
    def __init__(self):
        self.messages = []
        self.stopped = False

    def speak(self, message, **kwargs):
        self.messages.append(message)
        return True

    def stop(self):
        self.stopped = True


class FakeController:
    def __init__(self):
        self.state = TaskState.PENDING
        self.cancelled = []

    def cancel(self, reason):
        self.cancelled.append(reason)
        self.state = TaskState.CANCELLED

    def check(self):
        if self.state == TaskState.CANCELLED:
            raise RuntimeError("cancelled")


class FakeLoop:
    def __init__(self, result=None):
        self.result = result or SimpleNamespace(status="completed", steps=2, reason="verified")
        self.approval_prompter = None
        self.called = False

    def run(self):
        self.called = True
        return self.result


class FakeApprovals:
    def __init__(self, risk=RiskLevel.L1_AUTO):
        self.risk = risk
        self.recorded = []

    def trusted_risk(self, proposal):
        return self.risk

    def record_decision(self, *args, **kwargs):
        self.recorded.append((args, kwargs))
        return "recorded-decision"


class FakeRuntime:
    def __init__(self, safety_gate, *, loop=None):
        self.controller = FakeController()
        self.loop = loop or FakeLoop()
        self.approvals = FakeApprovals()
        self.dispatcher = SimpleNamespace(mode=voice_live.ExecutionMode.DRY_RUN)
        self.safety_gate = safety_gate
        self.closed = False
        self.windows_controls_started = False

    def close(self):
        self.closed = True

    def start_windows_controls(self):
        self.windows_controls_started = True
        return True


class FakeWatcher:
    def __init__(self, stop_controller, speaker, *, fail_stop=False, **kwargs):
        self.stop_controller = stop_controller
        self.speaker = speaker
        self.fail_stop = fail_stop
        self.kwargs = kwargs
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True
        return self

    def stop(self):
        self.stopped = True
        if self.fail_stop:
            raise VoiceInputError("watcher cleanup failed")


class QueueListener:
    def __init__(self, *items):
        self.items = list(items)
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if not self.items:
            raise VoiceInputError("No speech was detected.")
        value = self.items.pop(0)
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, Transcript) else Transcript(value, 0.95)


def make_session(monkeypatch, *, listener=None, runtime_factory=None, preflight=lambda: None,
                 watcher_factory=None, typed_approval_handler=None):
    gate = FakeSafetyGate()
    monkeypatch.setattr(voice_live, "SafetyGate", FakeSafetyGate)
    speaker = FakeSpeaker()
    listener = listener or QueueListener()
    session = HybridVoiceSession(
        safety_gate=gate,
        runtime_factory=runtime_factory or (lambda _objective: FakeRuntime(gate)),
        listen=listener,
        preflight_fn=preflight,
        speaker=speaker,
        say=lambda *_args: None,
        watcher_factory=watcher_factory or (lambda controller, speaker, **kw: FakeWatcher(controller, speaker, **kw)),
        typed_approval_handler=typed_approval_handler,
    )
    return session, gate, speaker, listener


def scoped_frame(value: int = 0) -> ScopedDesktopObservation:
    frame = np.full((24, 32, 3), value, dtype=np.uint8)
    window = WindowIdentity(
        pid=123,
        handle=456,
        process_name="notepad.exe",
        title_sha256=hashlib.sha256(b"untitled").hexdigest(),
    )
    observation = DesktopObservation(
        observation_id=uuid4().hex,
        source=EvidenceSource.UIA,
        window=window,
        elements=(),
        observed_monotonic=time.monotonic(),
        ttl_seconds=5.0,
    )
    transform = CoordinateTransform(
        crop_origin=(0, 0),
        crop_size=(32, 24),
        window_rect=(0, 0, 32, 24),
        virtual_screen_rect=(0, 0, 100, 100),
    )
    return ScopedDesktopObservation(
        observation,
        frame=frame,
        transform=transform,
        captured_monotonic=time.monotonic(),
        captured_window_id=window.window_id,
    )


@pytest.mark.parametrize("kwargs", [
    {"wake_word": ""},
    {"wake_word": "x" * 33},
    {"min_command_confidence": float("nan")},
    {"min_command_confidence": 1.1},
    {"max_command_chars": 0},
    {"max_consecutive_capture_errors": 21},
])
def test_voice_live_config_rejects_invalid_limits(kwargs):
    with pytest.raises(VoiceLiveError):
        VoiceLiveConfig(**kwargs)


@pytest.mark.parametrize("kwargs", [
    {"poll_interval_seconds": 0.1},
    {"poll_interval_seconds": 6},
    {"max_frames": 0},
    {"max_frames": 121},
    {"max_duration_seconds": 0.5},
    {"max_duration_seconds": 61},
])
def test_live_frame_config_rejects_invalid_limits(kwargs):
    with pytest.raises(VoiceLiveError):
        LiveFrameConfig(**kwargs)


def test_live_frame_loop_reports_changes_and_zeroes_each_scoped_frame():
    frames = [scoped_frame(0), scoped_frame(100)]
    owned_frames = list(frames)
    delivered = []

    def capture():
        return frames.pop(0)

    def on_change(scoped, change):
        delivered.append((change.kind, int(scoped.frame[0, 0, 0])))

    loop = LiveFrameLoop(
        capture=capture,
        on_change=on_change,
        config=LiveFrameConfig(poll_interval_seconds=0.25, max_frames=2, max_duration_seconds=2),
    )
    result = loop.run()

    assert result.frames_captured == 2
    assert result.changes_reported == 2
    assert delivered == [("full", 0), ("full", 100)]
    assert all(not np.any(frame.frame) for frame in owned_frames)


def test_live_frame_loop_releases_frame_when_change_callback_fails():
    scoped = scoped_frame(90)
    loop = LiveFrameLoop(
        capture=lambda: scoped,
        on_change=lambda *_: (_ for _ in ()).throw(RuntimeError("callback failed")),
        config=LiveFrameConfig(max_frames=1, max_duration_seconds=1),
    )
    with pytest.raises(RuntimeError, match="callback failed"):
        loop.run()
    assert not np.any(scoped.frame)


def test_live_frame_loop_checks_stop_before_capture():
    captured = []
    loop = LiveFrameLoop(
        capture=lambda: captured.append(True),
        on_change=lambda *_: None,
        config=LiveFrameConfig(max_frames=1, max_duration_seconds=1),
    )

    def stop():
        raise VoiceLiveError("stop requested")

    with pytest.raises(VoiceLiveError, match="stop requested"):
        loop.run(stop_check=stop)
    assert captured == []


def test_scoped_capture_factory_requires_a_pinned_hwnd_and_preserves_gate(monkeypatch):
    monkeypatch.setattr(voice_live, "SafetyGate", FakeSafetyGate)
    gate = FakeSafetyGate()
    calls = []
    marker = object()
    monkeypatch.setattr(voice_live, "observe_desktop", lambda actual_gate, request, **kw:
                        calls.append((actual_gate, request, kw)) or marker)
    with pytest.raises(VoiceLiveError):
        voice_live.make_scoped_frame_capture(gate, target="foreground")
    capture = voice_live.make_scoped_frame_capture(gate, target="hwnd:456")
    assert capture() is marker
    assert calls[0][0] is gate
    assert calls[0][1].target == "hwnd:456"
    assert calls[0][1].include_frame is True


def test_microphone_requires_explicit_typed_safetygate_consent(monkeypatch):
    session, gate, _speaker, _listener = make_session(monkeypatch)
    assert session.start(confirmation="NO") is False
    assert gate.authorizations == []
    assert session.state == VoiceRuntimeState.STOPPED

    assert session.start(confirmation="YES") is True
    assert len(gate.authorizations) == 1
    args, kwargs = gate.authorizations[0]
    assert args[0] == "voice_session"
    assert kwargs["confirmation"] == "YES"
    assert session.state == VoiceRuntimeState.LISTENING
    session.close()
    assert session.state == VoiceRuntimeState.STOPPED


def test_microphone_preflight_failure_fails_closed(monkeypatch):
    session, gate, _speaker, _listener = make_session(
        monkeypatch, preflight=lambda: (_ for _ in ()).throw(RuntimeError("missing mic dependency")),
    )
    with pytest.raises(VoiceLiveError, match="preflight failed"):
        session.start(confirmation="YES")
    assert len(gate.authorizations) == 1
    assert session.state == VoiceRuntimeState.FAILED


def test_wake_word_ignores_ambient_speech_and_routes_command_through_v4(monkeypatch):
    listener = QueueListener(
        Transcript("ambient conversation without wake word", 0.99),
        Transcript("Skyfall open notepad", 0.99),
    )
    runtimes = []
    watchers = []

    def watcher_factory(controller, speaker, **kwargs):
        watcher = FakeWatcher(controller, speaker, **kwargs)
        watchers.append(watcher)
        return watcher

    monkeypatch.setattr(voice_live, "SafetyGate", FakeSafetyGate)
    session, gate, _speaker, _ = make_session(
        monkeypatch, listener=listener, runtime_factory=lambda _objective: None,
        watcher_factory=watcher_factory,
    )

    def runtime_factory(objective):
        runtime = FakeRuntime(gate)
        runtimes.append((objective, runtime))
        return runtime

    session.runtime_factory = runtime_factory
    assert session.start(confirmation="YES")
    summary = session.run_once()

    assert isinstance(summary, VoiceTaskSummary)
    assert summary.status == "completed"
    assert runtimes[0][0] == "open notepad"
    assert runtimes[0][1].loop.called is True
    assert runtimes[0][1].closed is True
    assert runtimes[0][1].loop.approval_prompter is not None
    assert len(watchers) == 1 and watchers[0].started and watchers[0].stopped
    assert watchers[0].kwargs["fail_closed"] is True
    assert len(listener.calls) == 2
    assert all(call["force_cpu"] is True for call in listener.calls)
    assert all(callable(call["stop_check"]) for call in listener.calls)
    assert session.state == VoiceRuntimeState.LISTENING
    session.close()


def test_wake_word_prefixed_stop_closes_session_without_constructing_runtime(monkeypatch):
    listener = QueueListener(Transcript("Skyfall ruko", 0.99))
    created = []
    session, _gate, speaker, _ = make_session(
        monkeypatch,
        listener=listener,
        runtime_factory=lambda objective: created.append(objective),
    )
    assert session.start(confirmation="YES")
    result = session.run_once()
    assert result.status == "stopped"
    assert result.reason == "voice_stop_requested"
    assert created == []
    assert session.state == VoiceRuntimeState.STOPPED
    assert speaker.stopped is True


def test_spoken_hindi_stop_closes_session_without_constructing_runtime(monkeypatch):
    listener = QueueListener(Transcript("रुको", 0.99))
    created = []
    session, _gate, speaker, _ = make_session(
        monkeypatch,
        listener=listener,
        runtime_factory=lambda objective: created.append(objective),
    )
    assert session.start(confirmation="YES")
    result = session.run_once()
    assert result.status == "stopped"
    assert result.reason == "voice_stop_requested"
    assert created == []
    assert session.state == VoiceRuntimeState.STOPPED
    assert speaker.stopped is True


def test_l3_approval_is_not_granted_by_voice_without_typed_handler(monkeypatch):
    session, _gate, _speaker, _listener = make_session(monkeypatch)
    runtime = SimpleNamespace(approvals=FakeApprovals(RiskLevel.L3_EXPLICIT))
    proposal = SimpleNamespace(proposal_id="proposal-1", action_type="open_path")
    decision = session._approval_prompter(runtime, watcher=None)(proposal, object())
    assert decision is None
    assert runtime.approvals.recorded == []


def test_l2_voice_confirmation_is_recorded_as_voice_channel(monkeypatch):
    session, _gate, _speaker, _listener = make_session(monkeypatch)
    runtime = SimpleNamespace(approvals=FakeApprovals(RiskLevel.L2_CONFIRM))

    class ApprovedBySpeech:
        def __init__(self, *args, **kwargs):
            self.watcher = None

        def confirm(self, *args, **kwargs):
            return "YES"

    monkeypatch.setattr(voice_live, "VoiceInteraction", ApprovedBySpeech)
    proposal = SimpleNamespace(proposal_id="proposal-2", action_type="click_control")
    assert session._approval_prompter(runtime, watcher=object())(proposal, object()) == "recorded-decision"
    assert runtime.approvals.recorded[0][1]["channel"] == "voice"
    assert runtime.approvals.recorded[0][1]["approved"] is True


def test_close_interrupts_an_in_progress_microphone_read(monkeypatch):
    entered = threading.Event()

    def blocking_listener(**kwargs):
        entered.set()
        while True:
            try:
                kwargs["stop_check"]()
            except VoiceLiveError:
                raise VoiceInputError("Microphone capture interrupted.") from None
            time.sleep(0.01)

    session, _gate, _speaker, _listener = make_session(monkeypatch, listener=blocking_listener)
    assert session.start(confirmation="YES")
    result = []
    worker = threading.Thread(target=lambda: result.append(session.run_once()))
    worker.start()
    assert entered.wait(timeout=2)
    session.close()
    worker.join(timeout=2)

    assert not worker.is_alive()
    assert result == [None]
    assert session.state == VoiceRuntimeState.STOPPED


def test_cleanup_failure_cannot_return_a_completed_task(monkeypatch):
    listener = QueueListener(Transcript("Skyfall open notepad", 0.99))
    def watcher_factory(controller, speaker, **kwargs):
        return FakeWatcher(controller, speaker, fail_stop=True, **kwargs)

    session, gate, _speaker, _ = make_session(
        monkeypatch, listener=listener, runtime_factory=lambda _objective: None,
        watcher_factory=watcher_factory,
    )
    runtime = FakeRuntime(gate)
    session.runtime_factory = lambda _objective: runtime
    assert session.start(confirmation="YES")
    summary = session.run_once()

    assert summary.status == "failed"
    assert summary.reason == "voice_cleanup_failed"
    assert "voice_cleanup_failed" in runtime.controller.cancelled
    assert runtime.closed is True
    session.close()


def test_live_observation_is_bound_to_session_stop_and_releases_frame(monkeypatch):
    scoped = scoped_frame(25)
    session, _gate, _speaker, _listener = make_session(monkeypatch)
    assert session.start(confirmation="YES")
    captured_checks = []

    def fake_capture(_gate, *, target, stop_check, **_kwargs):
        captured_checks.append((target, stop_check))
        return lambda: scoped

    monkeypatch.setattr(voice_live, "make_scoped_frame_capture", fake_capture)
    changes = []
    result = session.run_live_observation(
        target="hwnd:456",
        on_change=lambda _scoped, change: changes.append(change.kind),
        config=LiveFrameConfig(max_frames=1, max_duration_seconds=1),
    )

    assert result.frames_captured == 1
    assert result.changes_reported == 1
    assert changes == ["full"]
    assert captured_checks[0][0] == "hwnd:456"
    assert callable(captured_checks[0][1])
    session.close()
    with pytest.raises(VoiceLiveError, match="stopping"):
        session._check_shutdown()


def test_live_observation_requires_an_active_session(monkeypatch):
    session, _gate, _speaker, _listener = make_session(monkeypatch)
    with pytest.raises(VoiceLiveError, match="Start the voice session"):
        session.run_live_observation(target="hwnd:456", on_change=lambda *_: None)
