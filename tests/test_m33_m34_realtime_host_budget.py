"""M33 host composition and M34 durable realtime budget regression tests."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from dataclasses import replace
from types import SimpleNamespace
import hashlib
import threading
import time
from uuid import uuid4

import pytest

from safety import SafetyGate

from orchestrator.action_contract import (
    DesktopObservation, EvidenceSource, WindowIdentity,
    ExecutionMode,
)
from orchestrator.approval_review import ApprovalReviewManager
from orchestrator.hybrid_runtime import HybridRuntime
from orchestrator.policy import HybridPolicyDecision
from orchestrator.realtime.budget import (
    RealtimeBudgetError, SQLiteRealtimeBudgetGuard,
)
from orchestrator.realtime.contracts import (
    ProviderEvent, ProviderEventKind, ProviderMode,
    RealtimeSessionConfig, RealtimeSessionState,
)
from orchestrator.realtime.session import RealtimeSession
from orchestrator.realtime.windows_host import (
    WindowsRealtimeHost, WindowsRealtimeHostError,
)
from orchestrator.runtime_control import (
    HybridActionDispatcher, TaskController, UserInputMonitor,
)
from orchestrator.secret_vault import SessionVault


def _window():
    return WindowIdentity(
        pid=123, handle=456, process_name="notepad.exe",
        title_sha256=hashlib.sha256(b"notepad").hexdigest(),
        process_created_at=1700000000.0,
        bounds=(0, 0, 16, 12),
    )


def _observation():
    return DesktopObservation(
        observation_id=uuid4().hex,
        source=EvidenceSource.UIA,
        window=_window(),
        elements=(),
        observed_monotonic=time.monotonic(),
        ttl_seconds=5.0,
        host_fingerprint=hashlib.sha256(b"host-uia").hexdigest(),
        tree_complete=True,
    )


def _policy():
    class Policy:
        def assess_hybrid_action(self, proposal, *, context_text=""):
            return HybridPolicyDecision(
                action_type=proposal.action_type,
                risk_level=proposal.risk_level,
                requires_approval=False,
                blocked=False,
                reasons=(),
                target_pid=proposal.window.pid,
                target_hwnd=proposal.window.handle,
            )
    return Policy()


def _runtime(objective="Inspect this window"):
    safety = SafetyGate(None, "PRIVATE")
    controller = TaskController(objective)
    policy = _policy()
    approvals = ApprovalReviewManager(
        safety_gate=safety,
        policy_gate=policy,
        context_text=objective,
    )
    dispatcher = HybridActionDispatcher(
        mode=ExecutionMode.DRY_RUN,
        controller=controller,
        approval_manager=approvals,
        safety_gate=safety,
        policy_gate=policy,
    )
    return HybridRuntime(
        safety_gate=safety,
        controller=controller,
        approvals=approvals,
        dispatcher=dispatcher,
        loop=object(),
        input_monitor=UserInputMonitor(controller),
        secret_vault=SessionVault(),
        observer=_observation,
    )


class FakeLocalProvider:
    is_local = True

    def __init__(self):
        self.connected = False
        self.closed = False
        self.events = asyncio.Queue()

    async def connect(self, config):
        self.connected = True

    async def send_frame(self, packet):
        if not self.connected:
            raise RuntimeError("not connected")

    async def send_audio(self, packet):
        if not self.connected:
            raise RuntimeError("not connected")

    async def receive_events(self):
        while True:
            event = await self.events.get()
            if event is None:
                return
            yield event

    async def close(self):
        self.closed = True
        if self.connected:
            await self.events.put(None)
        self.connected = False


class FakeToolResultProvider(FakeLocalProvider):
    def __init__(self):
        super().__init__()
        self.tool_results = []

    async def send_tool_result(self, result):
        self.tool_results.append(dict(result))


class FakeMicrophone:
    def __init__(self, provider):
        self.provider = provider
        self.active = False
        self.stopped = asyncio.Event()
        self.started_after_provider = False

    async def start(self, *, confirmed=False):
        self.started_after_provider = self.provider.connected
        assert confirmed is True
        self.active = True

    async def forward_to_session(self, session):
        await self.stopped.wait()

    async def close(self):
        self.active = False
        self.stopped.set()


class FakePlayback:
    def __init__(self):
        self.active = False
        self.chunks = []

    async def start(self, *, sample_rate, channels):
        self.active = True
        self.sample_rate, self.channels = sample_rate, channels

    async def play_chunk(self, payload, *, sample_rate, channels):
        self.chunks.append((bytes(payload), sample_rate, channels))

    async def close(self):
        self.active = False


class FakeSpeech:
    def __init__(self):
        self.spoken = []

    def speak(self, text, *, interrupt=False):
        self.spoken.append((text, interrupt))

    def stop(self):
        pass


class MutableClock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


def test_m34_budget_reservations_are_atomic_and_settle_unused_allowance(tmp_path):
    guard = SQLiteRealtimeBudgetGuard(tmp_path / "cloud-budget.sqlite3")
    assert guard.reserve_session(
        session_id="session-1", provider_id="provider-x",
        monthly_cap_usd=Decimal("1.00"), session_cap_usd=Decimal("0.75"),
    )
    assert not guard.reserve_session(
        session_id="session-2", provider_id="provider-x",
        monthly_cap_usd=Decimal("1.00"), session_cap_usd=Decimal("0.30"),
    )
    assert guard.record_usage(
        session_id="session-1", provider_id="provider-x",
        cost_usd=Decimal("0.02"),
    )
    before_close = guard.month_summary()
    assert before_close.spent_usd == Decimal("0.02")
    assert before_close.reserved_usd == Decimal("0.73")
    assert before_close.committed_usd == Decimal("0.75")

    guard.close_session(session_id="session-1", provider_id="provider-x")
    guard.close_session(session_id="session-1", provider_id="provider-x")
    after_close = guard.month_summary()
    assert after_close.spent_usd == Decimal("0.02")
    assert after_close.reserved_usd == Decimal("0")
    assert after_close.committed_usd == Decimal("0.02")
    assert guard.reserve_session(
        session_id="session-3", provider_id="provider-x",
        monthly_cap_usd=Decimal("1.00"), session_cap_usd=Decimal("0.98"),
    )


def test_m34_concurrent_reservations_cannot_overbook_monthly_cap(tmp_path):
    path = tmp_path / "concurrent.sqlite3"
    guards = [SQLiteRealtimeBudgetGuard(path) for _ in range(4)]

    def reserve(index):
        return guards[index].reserve_session(
            session_id=f"concurrent-{index}",
            provider_id="provider-local-test",
            monthly_cap_usd=Decimal("1.00"),
            session_cap_usd=Decimal("0.40"),
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(reserve, range(4)))
    assert sum(results) == 2
    summary = SQLiteRealtimeBudgetGuard(path).month_summary()
    assert summary.reserved_usd == Decimal("0.80")
    assert summary.committed_usd <= Decimal("1.00")
    assert summary.active_sessions == 2


def test_m34_monthly_cap_can_be_tightened_but_never_raised_mid_month(tmp_path):
    guard = SQLiteRealtimeBudgetGuard(tmp_path / "tighten.sqlite3")
    assert guard.reserve_session(
        session_id="first", provider_id="provider-x",
        monthly_cap_usd=Decimal("0.60"), session_cap_usd=Decimal("0.30"),
    )
    assert not guard.reserve_session(
        session_id="second", provider_id="provider-x",
        monthly_cap_usd=Decimal("1.00"), session_cap_usd=Decimal("0.40"),
    )
    summary = guard.month_summary()
    assert summary.monthly_cap_usd == Decimal("0.60")
    assert summary.reserved_usd == Decimal("0.30")


def test_m34_usage_overrun_is_recorded_and_blocks_future_reservations(tmp_path):
    guard = SQLiteRealtimeBudgetGuard(tmp_path / "overrun.sqlite3")
    assert guard.reserve_session(
        session_id="overrun", provider_id="provider-x",
        monthly_cap_usd=Decimal("1.00"), session_cap_usd=Decimal("0.10"),
    )
    assert not guard.record_usage(
        session_id="overrun", provider_id="provider-x",
        cost_usd=Decimal("0.11"),
    )
    summary = guard.session_summary("overrun")
    assert summary.status == "limit_exceeded"
    assert summary.spent_usd == Decimal("0.11")
    assert summary.reserved_usd == Decimal("0")
    assert guard.month_summary().spent_usd == Decimal("0.11")
    assert not guard.reserve_session(
        session_id="after-overrun", provider_id="provider-x",
        monthly_cap_usd=Decimal("1.00"), session_cap_usd=Decimal("0.90"),
    )


def test_m34_active_reservation_survives_reopen_and_requires_explicit_recovery(tmp_path):
    path = tmp_path / "restart.sqlite3"
    first_process = SQLiteRealtimeBudgetGuard(path)
    assert first_process.reserve_session(
        session_id="orphan", provider_id="provider-x",
        monthly_cap_usd=Decimal("1.00"), session_cap_usd=Decimal("0.40"),
    )
    restarted = SQLiteRealtimeBudgetGuard(path)
    assert restarted.month_summary().reserved_usd == Decimal("0.40")
    with pytest.raises(RealtimeBudgetError, match="confirmed provider Stop"):
        restarted.release_abandoned_session(
            session_id="orphan", provider_id="provider-x",
            confirmed_stopped=False,
        )
    assert restarted.month_summary().reserved_usd == Decimal("0.40")
    restarted.release_abandoned_session(
        session_id="orphan", provider_id="provider-x",
        confirmed_stopped=True,
    )
    summary = restarted.month_summary()
    assert summary.reserved_usd == Decimal("0")
    assert summary.closed_sessions == 1
    assert restarted.session_summary("orphan").status == "abandoned"


def test_m34_month_rollover_does_not_mix_reservations_between_utc_months(tmp_path):
    clock = MutableClock(datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc))
    guard = SQLiteRealtimeBudgetGuard(tmp_path / "rollover.sqlite3", clock=clock)
    assert guard.reserve_session(
        session_id="dec-session", provider_id="provider-x",
        monthly_cap_usd=Decimal("1.00"), session_cap_usd=Decimal("0.70"),
    )
    clock.value = datetime(2027, 1, 1, 0, 1, tzinfo=timezone.utc)
    assert guard.reserve_session(
        session_id="jan-session", provider_id="provider-x",
        monthly_cap_usd=Decimal("1.00"), session_cap_usd=Decimal("0.70"),
    )
    assert guard.month_summary("2026-12").reserved_usd == Decimal("0.70")
    assert guard.month_summary("2027-01").reserved_usd == Decimal("0.70")


def test_m34_invalid_amounts_and_naive_clock_fail_closed(tmp_path):
    guard = SQLiteRealtimeBudgetGuard(tmp_path / "invalid.sqlite3")
    with pytest.raises(RealtimeBudgetError):
        guard.reserve_session(
            session_id="too-large", provider_id="provider-x",
            monthly_cap_usd=Decimal("1.01"), session_cap_usd=Decimal("0.10"),
        )
    with pytest.raises(RealtimeBudgetError):
        guard.reserve_session(
            session_id="float-cap", provider_id="provider-x",
            monthly_cap_usd=1.00, session_cap_usd=Decimal("0.10"),
        )
    naive = SQLiteRealtimeBudgetGuard(
        tmp_path / "naive.sqlite3",
        clock=lambda: datetime(2026, 12, 1),
    )
    with pytest.raises(RealtimeBudgetError, match="aware datetime"):
        naive.reserve_session(
            session_id="naive-clock", provider_id="provider-x",
            monthly_cap_usd=Decimal("1.00"), session_cap_usd=Decimal("0.10"),
        )


def test_m34_unknown_session_and_provider_mismatch_never_mutate_other_accounts(tmp_path):
    guard = SQLiteRealtimeBudgetGuard(tmp_path / "identity.sqlite3")
    assert guard.reserve_session(
        session_id="owned", provider_id="provider-one",
        monthly_cap_usd=Decimal("1.00"), session_cap_usd=Decimal("0.40"),
    )
    assert not guard.record_usage(
        session_id="owned", provider_id="provider-two",
        cost_usd=Decimal("0.01"),
    )
    with pytest.raises(RealtimeBudgetError, match="does not own"):
        guard.close_session(session_id="owned", provider_id="provider-two")
    with pytest.raises(RealtimeBudgetError, match="unknown"):
        guard.close_session(session_id="missing", provider_id="provider-one")
    assert guard.month_summary().reserved_usd == Decimal("0.40")


def test_m33_windows_host_starts_provider_before_microphone_and_cleans_up(tmp_path):
    async def scenario():
        runtime = _runtime("Inspect this window")
        provider = FakeLocalProvider()
        microphone = FakeMicrophone(provider)
        results = []
        config = RealtimeSessionConfig(
            target_window_id="123:456",
            audio_enabled=True,
            max_frames=1,
            max_duration_seconds=1.0,
        )
        host = WindowsRealtimeHost(
            runtime=runtime,
            config=config,
            provider=provider,
            result_sink=results.append,
            microphone=microphone,
            live_frames_enabled=False,
        )
        await host.start(
            confirmation="YES",
            audio_consent="I AUTHORIZE MICROPHONE STREAMING FOR THIS SESSION",
        )
        assert provider.connected is True
        assert microphone.active is True
        assert microphone.started_after_provider is True
        assert host.started is True
        await host.stop()
        assert provider.closed is True
        assert microphone.active is False
        assert len(runtime.secret_vault) == 0
        assert host.state == RealtimeSessionState.STOPPED
    asyncio.run(scenario())


def test_m33_host_requires_same_controller_and_explicit_tool_result_sink():
    runtime = _runtime()
    provider = FakeLocalProvider()
    config = RealtimeSessionConfig(target_window_id="123:456")
    with pytest.raises(WindowsRealtimeHostError, match="result-sink"):
        WindowsRealtimeHost(
            runtime=runtime, config=config, provider=provider,
            observer=_observation, result_sink=None, live_frames_enabled=False,
        )


def test_m33_host_tool_feedback_is_allowlisted_before_provider_transport():
    async def scenario():
        runtime = _runtime()
        provider = FakeLocalProvider()
        received = []
        host = WindowsRealtimeHost(
            runtime=runtime,
            config=RealtimeSessionConfig(target_window_id="123:456"),
            provider=provider,
            observer=_observation,
            result_sink=received.append,
            live_frames_enabled=False,
        )
        await host._deliver_tool_result({
            "call_id": "call-1",
            "proposal_id": "proposal-1",
            "status": "verified",
            "verified": True,
            "error_code": None,
            "duration_ms": 12,
        })
        assert received[0]["status"] == "verified"
        assert "text" not in received[0]
        with pytest.raises(WindowsRealtimeHostError, match="unsupported fields"):
            await host._deliver_tool_result({
                "call_id": "call-2",
                "proposal_id": "proposal-2",
                "status": "failed",
                "verified": False,
                "duration_ms": 3,
                "raw_text": "must-not-pass",
            })
    asyncio.run(scenario())


def test_m33_host_routes_provider_audio_to_bounded_speaker_and_text_to_callback():
    async def scenario():
        runtime = _runtime()
        provider = FakeLocalProvider()
        playback = FakePlayback()
        speech = FakeSpeech()
        text_events = []
        host = WindowsRealtimeHost(
            runtime=runtime,
            config=RealtimeSessionConfig(target_window_id="123:456"),
            provider=provider,
            observer=_observation,
            result_sink=lambda _payload: None,
            playback=playback,
            speech_output=speech,
            on_text=lambda kind, text: text_events.append((kind, text)),
            live_frames_enabled=False,
        )
        audio = ProviderEvent(
            kind=ProviderEventKind.AUDIO_RESPONSE,
            audio_chunk=bytearray(b"\x01\x00\x02\x00"),
            audio_sample_rate=24_000,
            audio_channels=1,
        )
        await host._handle_provider_event(audio)
        await host._handle_provider_event(
            ProviderEvent(kind=ProviderEventKind.TEXT_DELTA, text="Safe local response")
        )
        assert playback.chunks == [(b"\x01\x00\x02\x00", 24_000, 1)]
        assert text_events == [("text_delta", "Safe local response")]
        assert speech.spoken == [("Safe local response", False)]
    asyncio.run(scenario())


def test_m34_sqlite_guard_satisfies_m30_cloud_session_reservation_and_settlement(tmp_path):
    class FakeCloudProvider(FakeLocalProvider):
        is_local = False

    async def scenario():
        guard = SQLiteRealtimeBudgetGuard(tmp_path / "m30-cloud.sqlite3")
        provider = FakeCloudProvider()
        controller = TaskController("Cloud test session")
        config = RealtimeSessionConfig(
            target_window_id="123:456",
            provider_id="cloud-test",
            provider_mode=ProviderMode.CLOUD,
            cloud_opt_in=True,
            monthly_budget_usd=Decimal("1.00"),
            max_session_cost_usd=Decimal("0.20"),
        )
        session = RealtimeSession(
            config=config,
            provider=provider,
            task_controller=controller,
            budget_guard=guard,
            cloud_frame_authorizer=lambda _scoped: True,
        )
        await session.start(
            confirmation="YES",
            cloud_consent="I AUTHORIZE CLOUD STREAMING FOR THIS SESSION",
        )
        session_id = session.session_id
        assert guard.session_summary(session_id).reserved_usd == Decimal("0.20")
        await session.stop(reason="test_complete")
        summary = guard.session_summary(session_id)
        assert summary.status == "closed"
        assert summary.reserved_usd == Decimal("0")
        assert guard.month_summary().active_sessions == 0
    asyncio.run(scenario())


def test_m34_tightened_cap_blocks_new_sessions_and_stops_existing_overcommit(tmp_path):
    guard = SQLiteRealtimeBudgetGuard(tmp_path / "committed-cap.sqlite3")
    assert guard.reserve_session(
        session_id="active-a", provider_id="provider-x",
        monthly_cap_usd=Decimal("1.00"), session_cap_usd=Decimal("0.70"),
    )
    # Persist the tighter $0.50 policy even though this live provider already
    # holds $0.70. No new session may reserve against the older $1.00 cap.
    assert not guard.reserve_session(
        session_id="active-b", provider_id="provider-x",
        monthly_cap_usd=Decimal("0.50"), session_cap_usd=Decimal("0.10"),
    )
    summary = guard.month_summary()
    assert summary.monthly_cap_usd == Decimal("0.50")
    assert summary.reserved_usd == Decimal("0.70")
    assert summary.active_sessions == 1

    # The active session's next usage report is evaluated against the tightened
    # cap. The real spend is retained and the remainder is released to stop it.
    assert not guard.record_usage(
        session_id="active-a", provider_id="provider-x",
        cost_usd=Decimal("0.01"),
    )
    ended = guard.session_summary("active-a")
    assert ended.status == "limit_exceeded"
    assert ended.spent_usd == Decimal("0.01")
    assert ended.reserved_usd == Decimal("0")
    assert guard.month_summary().committed_usd == Decimal("0.01")


def test_m34_m30_usage_event_is_persisted_before_session_continues(tmp_path):
    class FakeCloudProvider(FakeLocalProvider):
        is_local = False

    async def scenario():
        guard = SQLiteRealtimeBudgetGuard(tmp_path / "m30-usage.sqlite3")
        provider = FakeCloudProvider()
        controller = TaskController("Cloud test session")
        config = RealtimeSessionConfig(
            target_window_id="123:456",
            provider_id="cloud-test",
            provider_mode=ProviderMode.CLOUD,
            cloud_opt_in=True,
            monthly_budget_usd=Decimal("1.00"),
            max_session_cost_usd=Decimal("0.20"),
        )
        session = RealtimeSession(
            config=config,
            provider=provider,
            task_controller=controller,
            budget_guard=guard,
            cloud_frame_authorizer=lambda _scoped: True,
        )
        await session.start(
            confirmation="YES",
            cloud_consent="I AUTHORIZE CLOUD STREAMING FOR THIS SESSION",
        )
        session_id = session.session_id
        await provider.events.put(ProviderEvent(
            kind=ProviderEventKind.USAGE,
            cost_usd=Decimal("0.03"),
        ))
        for _ in range(100):
            summary = guard.session_summary(session_id)
            if summary is not None and summary.spent_usd == Decimal("0.03"):
                break
            await asyncio.sleep(0.01)
        summary = guard.session_summary(session_id)
        assert summary.spent_usd == Decimal("0.03")
        assert summary.reserved_usd == Decimal("0.17")
        assert session.state == RealtimeSessionState.RUNNING
        await session.stop(reason="test_complete")
        assert guard.session_summary(session_id).status == "closed"
    asyncio.run(scenario())


def test_m34_m30_session_stops_when_provider_usage_exceeds_authorized_cap(tmp_path):
    class FakeCloudProvider(FakeLocalProvider):
        is_local = False

    async def scenario():
        guard = SQLiteRealtimeBudgetGuard(tmp_path / "m30-overrun.sqlite3")
        provider = FakeCloudProvider()
        controller = TaskController("Cloud test session")
        config = RealtimeSessionConfig(
            target_window_id="123:456",
            provider_id="cloud-test",
            provider_mode=ProviderMode.CLOUD,
            cloud_opt_in=True,
            monthly_budget_usd=Decimal("1.00"),
            max_session_cost_usd=Decimal("0.02"),
        )
        session = RealtimeSession(
            config=config,
            provider=provider,
            task_controller=controller,
            budget_guard=guard,
            cloud_frame_authorizer=lambda _scoped: True,
        )
        await session.start(
            confirmation="YES",
            cloud_consent="I AUTHORIZE CLOUD STREAMING FOR THIS SESSION",
        )
        session_id = session.session_id
        await provider.events.put(ProviderEvent(
            kind=ProviderEventKind.USAGE,
            cost_usd=Decimal("0.03"),
        ))
        for _ in range(100):
            if session.state in {RealtimeSessionState.FAILED, RealtimeSessionState.STOPPED}:
                break
            await asyncio.sleep(0.01)
        summary = guard.session_summary(session_id)
        assert session.state == RealtimeSessionState.FAILED
        assert summary.status == "limit_exceeded"
        assert summary.spent_usd == Decimal("0.03")
        assert summary.reserved_usd == Decimal("0")
        assert provider.closed is True
    asyncio.run(scenario())


def test_m33_host_rejects_runtime_without_an_active_v4_policy_authority():
    safety = SafetyGate(None, "PRIVATE")
    controller = TaskController("Inspect this window")
    approvals = ApprovalReviewManager(
        safety_gate=safety, policy_gate=None, context_text="Inspect this window",
    )
    dispatcher = HybridActionDispatcher(
        mode=ExecutionMode.DRY_RUN,
        controller=controller,
        approval_manager=approvals,
        safety_gate=safety,
        policy_gate=None,
    )
    runtime = HybridRuntime(
        safety_gate=safety,
        controller=controller,
        approvals=approvals,
        dispatcher=dispatcher,
        loop=object(),
        input_monitor=UserInputMonitor(controller),
        secret_vault=SessionVault(),
        observer=_observation,
    )
    with pytest.raises(WindowsRealtimeHostError, match="active V4 PolicyGate"):
        WindowsRealtimeHost(
            runtime=runtime,
            config=RealtimeSessionConfig(target_window_id="123:456"),
            provider=FakeLocalProvider(),
            result_sink=lambda _payload: None,
        )


def test_m33_live_host_requires_real_v4_input_takeover_monitor():
    runtime = replace(_runtime(), input_monitor=object())
    runtime.dispatcher.mode = ExecutionMode.LIVE
    with pytest.raises(WindowsRealtimeHostError, match="UserInputMonitor"):
        WindowsRealtimeHost(
            runtime=runtime,
            config=RealtimeSessionConfig(target_window_id="123:456"),
            provider=FakeLocalProvider(),
            result_sink=lambda _payload: None,
        )


def test_m33_host_rejects_split_capture_and_dispatch_safety_gates():
    runtime = _runtime()
    runtime.dispatcher.safety_gate = SafetyGate(None, "PRIVATE")
    with pytest.raises(WindowsRealtimeHostError, match="exact V4 SafetyGate"):
        WindowsRealtimeHost(
            runtime=runtime,
            config=RealtimeSessionConfig(target_window_id="123:456"),
            provider=FakeLocalProvider(),
            result_sink=lambda _payload: None,
        )


def test_m33_live_host_rejects_a_different_dispatcher_input_monitor():
    runtime = _runtime()
    runtime.dispatcher.mode = ExecutionMode.LIVE
    runtime.dispatcher.input_monitor = UserInputMonitor(runtime.controller)
    with pytest.raises(WindowsRealtimeHostError, match="exact UserInputMonitor"):
        WindowsRealtimeHost(
            runtime=runtime,
            config=RealtimeSessionConfig(target_window_id="123:456"),
            provider=FakeLocalProvider(),
            result_sink=lambda _payload: None,
            visible_stop=SimpleNamespace(controller=runtime.controller),
        )


def test_m33_host_cannot_replace_the_retained_v4_privacy_observer():
    runtime = _runtime()
    with pytest.raises(WindowsRealtimeHostError, match="cannot replace"):
        WindowsRealtimeHost(
            runtime=runtime,
            config=RealtimeSessionConfig(target_window_id="123:456"),
            provider=FakeLocalProvider(),
            observer=lambda: _observation(),
            result_sink=lambda _payload: None,
        )


def test_m33_host_defaults_to_provider_owned_bounded_tool_result_sink():
    async def scenario():
        runtime = _runtime()
        provider = FakeToolResultProvider()
        host = WindowsRealtimeHost(
            runtime=runtime,
            config=RealtimeSessionConfig(target_window_id="123:456"),
            provider=provider,
            result_sink=None,
            live_frames_enabled=False,
        )
        await host._deliver_tool_result({
            "call_id": "call-host-default",
            "proposal_id": "proposal-host-default",
            "status": "verified",
            "verified": True,
            "error_code": None,
            "duration_ms": 14,
        })
        assert provider.tool_results == [{
            "call_id": "call-host-default",
            "proposal_id": "proposal-host-default",
            "status": "verified",
            "verified": True,
            "error_code": None,
            "duration_ms": 14,
        }]
    asyncio.run(scenario())


def test_m33_live_frame_loop_publishes_m31_context_from_the_same_m22_observation(monkeypatch):
    async def scenario():
        import orchestrator.voice_live as voice_live
        import orchestrator.realtime.context as context_module
        import orchestrator.realtime.m28_bridge as bridge_module

        runtime = _runtime()
        provider = FakeToolResultProvider()
        host = WindowsRealtimeHost(
            runtime=runtime,
            config=RealtimeSessionConfig(target_window_id="123:456", max_frames=1),
            provider=provider,
            result_sink=None,
            live_frames_enabled=True,
        )
        scoped = SimpleNamespace(observation=_observation())
        captured = {}

        class FakeLiveLoop:
            def __init__(self, *, capture, on_change, config):
                captured["on_change"] = on_change

            def run(self, *, stop_check, max_frames):
                captured["max_frames"] = max_frames
                captured["on_change"](scoped, object())

        def fake_make_callback(session, event_loop, *, context_provider, context_publisher, timeout_seconds=5.0):
            captured["context_provider"] = context_provider
            captured["context_publisher"] = context_publisher

            def callback(_scoped, _change):
                snapshot = context_provider(_scoped)
                context_publisher(snapshot, _scoped.observation)
                captured["snapshot"] = snapshot
            return callback

        monkeypatch.setattr(
            voice_live, "make_scoped_frame_capture",
            lambda *args, **kwargs: lambda: scoped,
        )
        monkeypatch.setattr(voice_live, "LiveFrameLoop", FakeLiveLoop)
        monkeypatch.setattr(
            context_module, "build_scoped_som_snapshot",
            lambda _scoped: None,
        )
        monkeypatch.setattr(bridge_module, "make_m28_change_callback", fake_make_callback)

        await host._run_frame_loop()
        snapshot = host.operator.coordinator.context_cache.get(
            window_id=scoped.observation.window.window_id,
            observation_id=scoped.observation.observation_id,
            fingerprint=scoped.observation.fingerprint,
        )
        assert snapshot is captured["snapshot"]
        assert snapshot.observation_id == scoped.observation.observation_id
        assert captured["max_frames"] == 1
    asyncio.run(scenario())


def test_m33_cloud_host_passes_separate_ui_context_authorizer(tmp_path):
    class FakeCloudProvider(FakeToolResultProvider):
        is_local = False

    async def scenario():
        runtime = _runtime("Inspect this window")
        authorizer = lambda _context: True
        guard = SQLiteRealtimeBudgetGuard(tmp_path / "host-context-cloud.sqlite3")
        config = RealtimeSessionConfig(
            target_window_id="123:456",
            provider_id="host-context-cloud",
            provider_mode=ProviderMode.CLOUD,
            cloud_opt_in=True,
            monthly_budget_usd=Decimal("1.00"),
            max_session_cost_usd=Decimal("0.20"),
        )
        host = WindowsRealtimeHost(
            runtime=runtime,
            config=config,
            provider=FakeCloudProvider(),
            result_sink=None,
            budget_guard=guard,
            cloud_frame_authorizer=lambda _scoped: True,
            external_context_authorizer=authorizer,
            live_frames_enabled=False,
        )
        assert host.operator.session.cloud_frame_authorizer is not None
        assert host.operator.session.cloud_context_authorizer is authorizer
    asyncio.run(scenario())
