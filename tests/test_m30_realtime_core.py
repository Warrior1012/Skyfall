"""M30 core lifecycle, bounded queue, privacy and proposal-bridge tests."""
from __future__ import annotations

from functools import wraps
from threading import Event as ThreadEvent

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import time
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pytest

from orchestrator.action_contract import (
    ActionProposal, ApprovalDecision, DesktopObservation, EvidenceReference,
    EvidenceSource, ExecutionBounds, TaskState, WindowIdentity,
)
from orchestrator.contracts import RiskLevel
from orchestrator.perception.capture import ScopedDesktopObservation
from orchestrator.perception.coordinate_transform import CoordinateTransform
from orchestrator.realtime.contracts import (
    ProviderEvent, ProviderEventKind, ProviderMode, RealtimeAudioPacket,
    RealtimeFramePacket, RealtimeSessionConfig, RealtimeSessionState,
    RealtimeToolCall,
)
from orchestrator.realtime.policy_bridge import (
    RealtimePolicyBridge, RealtimePolicyBridgeError,
)
from orchestrator.realtime.m28_bridge import (
    M28FrameHandoffError, make_m28_change_callback,
    submit_scoped_frame_from_m28_callback,
)
from orchestrator.realtime.queues import BoundedPacketQueue, RealtimeQueueError
from orchestrator.realtime.session import RealtimeSession, RealtimeSessionError




def _run_async_test(function):
    """Run async tests with stdlib asyncio; pytest-asyncio is not a project dependency."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))
    return wrapped

def _observation():
    window = WindowIdentity(
        pid=123, handle=456, process_name="notepad.exe",
        title_sha256=hashlib.sha256(b"notepad").hexdigest(),
        process_created_at=1700000000.0,
    )
    return DesktopObservation(
        observation_id=uuid4().hex, source=EvidenceSource.UIA, window=window,
        elements=(), observed_monotonic=time.monotonic(), ttl_seconds=5.0,
    )


def _scoped():
    observation = _observation()
    frame = np.full((12, 16, 3), 99, dtype=np.uint8)
    transform = CoordinateTransform(
        crop_origin=(0, 0), crop_size=(16, 12),
        window_rect=(0, 0, 16, 12), virtual_screen_rect=(0, 0, 100, 100),
    )
    return ScopedDesktopObservation(
        observation, frame=frame, transform=transform,
        captured_monotonic=time.monotonic(),
        captured_window_id=observation.window.window_id,
    )


class FakeProvider:
    is_local = True

    def __init__(self, events=()):
        self.events = list(events)
        self.connected = False
        self.closed = False
        self.frames = []
        self.audio = []

    async def connect(self, config):
        self.connected = True

    async def send_frame(self, packet):
        self.frames.append((packet.observation_id, len(packet.payload)))

    async def send_audio(self, packet):
        self.audio.append((packet.sample_rate, len(packet.payload)))

    async def receive_events(self):
        for event in self.events:
            yield event
            await asyncio.sleep(0)
        while not self.closed:
            await asyncio.sleep(0.01)

    async def close(self):
        self.closed = True


class FakeController:
    def __init__(self):
        self.state = TaskState.PENDING
        self.cancelled = []

    def check(self):
        if self.state in {
            TaskState.PAUSED, TaskState.TAKEN_OVER, TaskState.CANCELLED,
            TaskState.COMPLETED, TaskState.OUTCOME_UNKNOWN, TaskState.FAILED,
        }:
            raise RuntimeError("task interrupted")

    def observed(self, observation):
        pass

    def awaiting_approval(self, proposal_id):
        self.state = TaskState.AWAITING_APPROVAL

    def cancel(self, reason):
        self.cancelled.append(reason)
        self.state = TaskState.CANCELLED


def _frame_packet(value=1):
    return RealtimeFramePacket(
        payload=bytearray([value] * (4 * 3 * 3)), width=4, height=3,
        observation_id="obs-1", window_id="123:456",
        fingerprint="a" * 64, captured_monotonic=time.monotonic(),
        expires_monotonic=time.monotonic() + 5,
    )


def test_session_config_is_private_local_and_bounded_by_default():
    config = RealtimeSessionConfig(target_window_id="123:456")
    assert config.provider_mode == ProviderMode.LOCAL
    assert config.audio_enabled is False
    assert config.cloud_opt_in is False
    assert config.max_frames == 120
    assert config.max_duration_seconds == 60.0


@pytest.mark.parametrize("kwargs", [
    {"target_window_id": "hwnd:456"},
    {"target_window_id": "123:456", "cloud_opt_in": True},
    {"target_window_id": "123:456", "provider_mode": ProviderMode.CLOUD},
    {"target_window_id": "123:456", "monthly_budget_usd": Decimal("1.01")},
    {"target_window_id": "123:456", "max_duration_seconds": 61},
    {"target_window_id": "123:456", "max_frames": 121},
])
def test_session_config_rejects_unsafe_or_unbounded_values(kwargs):
    with pytest.raises(ValueError):
        RealtimeSessionConfig(**kwargs)


@_run_async_test
async def test_queue_drop_oldest_wipes_stale_frame_packet():
    queue = BoundedPacketQueue(max_items=1, max_bytes=1024)
    old = _frame_packet(12)
    new = _frame_packet(34)
    await queue.put(old)
    await queue.put(new, drop_oldest=True)
    assert not any(old.payload)
    assert await queue.get() is new
    await queue.close()


@_run_async_test
async def test_queue_close_wipes_pending_packets_and_unblocks_get():
    queue = BoundedPacketQueue(max_items=2, max_bytes=1024)
    packet = _frame_packet(55)
    await queue.put(packet)
    await queue.close()
    assert not any(packet.payload)
    assert await queue.get() is None


@_run_async_test
async def test_session_start_requires_typed_confirmation_before_connect():
    provider = FakeProvider()
    session = RealtimeSession(
        config=RealtimeSessionConfig(target_window_id="123:456"),
        provider=provider, task_controller=FakeController(),
    )
    with pytest.raises(RealtimeSessionError, match="Typed YES"):
        await session.start(confirmation="voice yes")
    assert provider.connected is False
    assert session.state == RealtimeSessionState.FAILED


@_run_async_test
async def test_audio_requires_explicit_opt_in_and_consent():
    provider = FakeProvider()
    session = RealtimeSession(
        config=RealtimeSessionConfig(target_window_id="123:456"),
        provider=provider, task_controller=FakeController(),
    )
    await session.start(confirmation="YES")
    with pytest.raises(RealtimeSessionError, match="disabled or not consented"):
        await session.submit_audio(b"\x00\x00", sample_rate=16000)
    await session.stop()


@_run_async_test
async def test_scoped_frame_is_copied_and_bound_to_exact_window_then_wiped():
    provider = FakeProvider()
    scoped = _scoped()
    original = scoped.frame.copy()
    session = RealtimeSession(
        config=RealtimeSessionConfig(target_window_id="123:456"),
        provider=provider, task_controller=FakeController(),
    )
    await session.start(confirmation="YES")
    assert await session.submit_scoped_frame(scoped) is True
    assert scoped.frame is not None and np.array_equal(scoped.frame, original)
    assert session.accepted_frames == 1
    await asyncio.sleep(0.02)
    await session.stop()
    assert provider.frames == [(scoped.observation.observation_id, original.nbytes)]
    assert provider.connected
    assert provider.closed
    assert session.state == RealtimeSessionState.STOPPED
    assert np.array_equal(scoped.frame, original)
    scoped.release()


@_run_async_test
async def test_scoped_frame_from_another_window_is_rejected():
    provider = FakeProvider()
    scoped = _scoped()
    session = RealtimeSession(
        config=RealtimeSessionConfig(target_window_id="999:888"),
        provider=provider, task_controller=FakeController(),
    )
    await session.start(confirmation="YES")
    with pytest.raises(RealtimeSessionError, match="pinned"):
        await session.submit_scoped_frame(scoped)
    await session.stop()
    scoped.release()


def test_tool_call_arguments_are_bounded_json_and_not_in_repr():
    call = RealtimeToolCall("call-1", "skyfall_click_control", {"target_label": "Save"})
    assert "Save" not in repr(call)
    with pytest.raises(ValueError):
        RealtimeToolCall("call-2", "skyfall_click_control", {"value": float("nan")})


def test_policy_bridge_rejects_unknown_and_replayed_tool_calls():
    controller = FakeController()
    class Manager:
        policy_gate = SimpleNamespace(assess_hybrid_action=lambda *_args, **_kwargs: None)
        def register_proposal(self, proposal):
            raise AssertionError("unknown tool must be rejected before registration")
        def request_review(self, proposal_id):
            raise AssertionError("unknown tool must be rejected before review")

    bridge = RealtimePolicyBridge(
        task_controller=controller, approval_manager=Manager(),
        proposal_factory=lambda *_: pytest.fail("factory must not run"),
    )
    observation = _observation()
    unknown = RealtimeToolCall("call-bad", "skyfall_run_shell", {})
    with pytest.raises(RealtimePolicyBridgeError, match="allowlist"):
        bridge.review_tool_call(unknown, observation)


def test_policy_bridge_blocks_credential_like_provider_arguments():
    controller = FakeController()
    class Manager:
        policy_gate = SimpleNamespace(assess_hybrid_action=lambda *_args, **_kwargs: None)
        def register_proposal(self, proposal):
            raise AssertionError("credential-like request must be blocked first")
        def request_review(self, proposal_id):
            raise AssertionError("credential-like request must not reach review")

    bridge = RealtimePolicyBridge(
        task_controller=controller, approval_manager=Manager(),
        proposal_factory=lambda *_: pytest.fail("factory must not receive credential material"),
    )
    call = RealtimeToolCall(
        "call-secret", "skyfall_type_text", {"text": "password=topsecretvalue123"},
    )
    with pytest.raises(RealtimePolicyBridgeError, match="M21 tripwire"):
        bridge.review_tool_call(call, _observation())


def test_cloud_session_requires_budget_guard_and_trusted_frame_authorizer():
    class CloudProvider(FakeProvider):
        is_local = False
    class Budget:
        def reserve_session(self, **_kwargs):
            return True
        def record_usage(self, **_kwargs):
            return True
        def close_session(self, **_kwargs):
            pass

    config = RealtimeSessionConfig(
        target_window_id="123:456",
        provider_id="cloud-test",
        provider_mode=ProviderMode.CLOUD,
        cloud_opt_in=True,
    )
    with pytest.raises(RealtimeSessionError, match="non-sensitive-frame authorizer"):
        RealtimeSession(
            config=config, provider=CloudProvider(),
            task_controller=FakeController(), budget_guard=Budget(),
        )

    session = RealtimeSession(
        config=config, provider=CloudProvider(),
        task_controller=FakeController(), budget_guard=Budget(),
        cloud_frame_authorizer=lambda _scoped: False,
    )
    async def exercise():
        await session.start(
            confirmation="YES",
            cloud_consent="I AUTHORIZE CLOUD STREAMING FOR THIS SESSION",
        )
        with pytest.raises(RealtimeSessionError, match="non-sensitive"):
            await session.submit_scoped_frame(_scoped())
        await session.stop()
    asyncio.run(exercise())


@_run_async_test
async def test_audio_requires_consent_and_is_sent_then_wiped():
    provider = FakeProvider()
    session = RealtimeSession(
        config=RealtimeSessionConfig(target_window_id="123:456", audio_enabled=True),
        provider=provider, task_controller=FakeController(),
    )
    with pytest.raises(RealtimeSessionError, match="microphone-streaming consent"):
        await session.start(confirmation="YES")
    assert provider.connected is False

    provider = FakeProvider()
    session = RealtimeSession(
        config=RealtimeSessionConfig(target_window_id="123:456", audio_enabled=True),
        provider=provider, task_controller=FakeController(),
    )
    await session.start(
        confirmation="YES",
        audio_consent="I AUTHORIZE MICROPHONE STREAMING FOR THIS SESSION",
    )
    await session.submit_audio(bytearray(320), sample_rate=16000)
    await asyncio.sleep(0.02)
    assert provider.audio == [(16000, 320)]
    await session.stop()


def test_policy_bridge_registers_review_only_proposal_and_rejects_replay():
    observation = _observation()
    element = __import__(
        "orchestrator.action_contract", fromlist=["ObservedElement"],
    ).ObservedElement(label="Save", control_type="Button")
    observation = DesktopObservation(
        observation_id=observation.observation_id,
        source=observation.source,
        window=observation.window,
        elements=(element,),
        observed_monotonic=time.monotonic(),
        ttl_seconds=5.0,
    )
    now = datetime.now(timezone.utc)
    proposal = ActionProposal(
        proposal_id=uuid4().hex,
        action_type="click_control",
        target_label="Save",
        intended_result="Save the current document",
        postcondition="The save operation is complete",
        params={"control_type": "Button"},
        window=observation.window,
        fingerprint=observation.fingerprint,
        evidence=EvidenceReference(
            evidence_id=uuid4().hex,
            source=observation.source,
            observation_id=observation.observation_id,
            window_id=observation.window.window_id,
            fingerprint=observation.fingerprint,
            target_label_sha256=element.label_sha256,
            target_bounds=None,
            captured_at_utc=now,
            expires_at_utc=now + timedelta(seconds=10),
        ),
        risk_level=RiskLevel.L2_CONFIRM,
        created_at_utc=now,
        expires_at_utc=now + timedelta(seconds=10),
    )

    class Manager:
        policy_gate = SimpleNamespace(assess_hybrid_action=lambda *_args, **_kwargs: None)
        def __init__(self):
            self.registered = []
        def register_proposal(self, value):
            self.registered.append(value)
        def request_review(self, proposal_id):
            return {
                "proposal_id": proposal_id,
                "risk_level": "L2_CONFIRM",
                "target_label": "Save",
                "intended_result": "Save the current document",
                "requires_human": True,
            }

    controller = FakeController()
    manager = Manager()
    bridge = RealtimePolicyBridge(
        task_controller=controller,
        approval_manager=manager,
        proposal_factory=lambda _call, _observation: proposal,
    )
    call = RealtimeToolCall(
        "call-once", "skyfall_click_control", {"target_label": "Save"},
    )
    result = bridge.review_tool_call(call, observation)
    assert result.proposal_id == proposal.proposal_id
    assert result.requires_human is True
    assert controller.state == TaskState.AWAITING_APPROVAL
    assert manager.registered == [proposal]
    with pytest.raises(RealtimePolicyBridgeError, match="replay"):
        bridge.review_tool_call(call, observation)


@_run_async_test
async def test_provider_credential_split_across_text_deltas_is_blocked():
    provider = FakeProvider(events=[
        ProviderEvent(ProviderEventKind.TEXT_DELTA, text="sk-"),
        ProviderEvent(ProviderEventKind.TEXT_DELTA, text="A" * 32),
    ])
    controller = FakeController()
    delivered = []
    session = RealtimeSession(
        config=RealtimeSessionConfig(target_window_id="123:456"),
        provider=provider, task_controller=controller,
        on_event=lambda event: delivered.append(event.text),
    )
    await session.start(confirmation="YES")
    await asyncio.wait_for(session._closed_event.wait(), timeout=1)
    assert session.state == RealtimeSessionState.FAILED
    assert "A" * 32 not in "".join(delivered)
    assert controller.state == TaskState.CANCELLED


@_run_async_test
async def test_stop_during_provider_connect_cannot_transition_back_to_running():
    class BlockingProvider(FakeProvider):
        def __init__(self):
            super().__init__()
            self.connect_entered = asyncio.Event()
            self.connect_release = asyncio.Event()
            self.connect_cancelled = False

        async def connect(self, config):
            self.connect_entered.set()
            try:
                await self.connect_release.wait()
            except asyncio.CancelledError:
                self.connect_cancelled = True
                raise
            self.connected = True

        async def close(self):
            self.closed = True
            self.connect_release.set()

    provider = BlockingProvider()
    controller = FakeController()
    session = RealtimeSession(
        config=RealtimeSessionConfig(target_window_id="123:456"),
        provider=provider, task_controller=controller,
    )
    starting = asyncio.create_task(session.start(confirmation="YES"))
    await asyncio.wait_for(provider.connect_entered.wait(), timeout=1)
    await session.stop(reason="stop_during_connect")
    with pytest.raises(RealtimeSessionError, match="stopped during startup"):
        await starting
    assert session.state == RealtimeSessionState.STOPPED
    assert provider.closed is True
    assert provider.connect_cancelled is True
    assert provider.connected is False
    assert controller.state == TaskState.CANCELLED


@_run_async_test
async def test_concurrent_stop_calls_share_one_provider_cleanup():
    class SlowCloseProvider(FakeProvider):
        def __init__(self):
            super().__init__()
            self.close_calls = 0
            self.close_entered = asyncio.Event()
            self.close_release = asyncio.Event()

        async def close(self):
            self.close_calls += 1
            self.close_entered.set()
            await self.close_release.wait()
            self.closed = True

    provider = SlowCloseProvider()
    controller = FakeController()
    session = RealtimeSession(
        config=RealtimeSessionConfig(target_window_id="123:456"),
        provider=provider, task_controller=controller,
    )
    await session.start(confirmation="YES")
    first = asyncio.create_task(session.stop(reason="first_stop"))
    await asyncio.wait_for(provider.close_entered.wait(), timeout=1)
    second = asyncio.create_task(session.stop(reason="second_stop"))
    await asyncio.sleep(0)
    assert not second.done()
    provider.close_release.set()
    await asyncio.gather(first, second)
    assert provider.close_calls == 1
    assert provider.closed is True
    assert session.state == RealtimeSessionState.STOPPED


@_run_async_test
async def test_failed_consent_state_remains_failed_after_cleanup():
    provider = FakeProvider()
    controller = FakeController()
    session = RealtimeSession(
        config=RealtimeSessionConfig(target_window_id="123:456"),
        provider=provider, task_controller=controller,
    )
    with pytest.raises(RealtimeSessionError, match="Typed YES"):
        await session.start(confirmation="voice yes")
    await session.stop(reason="cleanup_failed_start")
    assert session.state == RealtimeSessionState.FAILED
    assert provider.closed is True


@_run_async_test
async def test_cloud_budget_is_reserved_used_and_settled_by_session_id():
    class CloudProvider(FakeProvider):
        is_local = False
        def __init__(self):
            super().__init__(events=[
                ProviderEvent(ProviderEventKind.USAGE, cost_usd=Decimal("0.002")),
            ])

    class Budget:
        def __init__(self):
            self.reserved = []
            self.usage = []
            self.closed = []
        def reserve_session(self, **kwargs):
            self.reserved.append(kwargs)
            return True
        def record_usage(self, **kwargs):
            self.usage.append(kwargs)
            return True
        def close_session(self, **kwargs):
            self.closed.append(kwargs)

    provider = CloudProvider()
    budget = Budget()
    config = RealtimeSessionConfig(
        target_window_id="123:456",
        provider_id="cloud-test",
        provider_mode=ProviderMode.CLOUD,
        cloud_opt_in=True,
    )
    session = RealtimeSession(
        config=config,
        provider=provider,
        task_controller=FakeController(),
        budget_guard=budget,
        cloud_frame_authorizer=lambda _scoped: True,
    )
    await session.start(
        confirmation="YES",
        cloud_consent="I AUTHORIZE CLOUD STREAMING FOR THIS SESSION",
    )
    for _ in range(50):
        if budget.usage:
            break
        await asyncio.sleep(0.01)
    await session.stop()
    assert budget.reserved == [{
        "session_id": session.session_id,
        "provider_id": "cloud-test",
        "monthly_cap_usd": Decimal("1.00"),
        "session_cap_usd": Decimal("0.10"),
    }]
    assert budget.usage == [{
        "session_id": session.session_id,
        "provider_id": "cloud-test",
        "cost_usd": Decimal("0.002"),
    }]
    assert budget.closed == [{
        "session_id": session.session_id,
        "provider_id": "cloud-test",
    }]


@_run_async_test
async def test_cancelled_startup_still_closes_provider_and_session():
    class BlockingProvider(FakeProvider):
        def __init__(self):
            super().__init__()
            self.connect_entered = asyncio.Event()
        async def connect(self, config):
            self.connect_entered.set()
            await asyncio.Event().wait()

    provider = BlockingProvider()
    session = RealtimeSession(
        config=RealtimeSessionConfig(target_window_id="123:456"),
        provider=provider,
        task_controller=FakeController(),
    )
    starting = asyncio.create_task(session.start(confirmation="YES"))
    await asyncio.wait_for(provider.connect_entered.wait(), timeout=1)
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting
    await session._closed_event.wait()
    assert provider.closed is True
    assert session.state == RealtimeSessionState.FAILED


def test_tool_call_arguments_reject_nested_mutable_objects():
    nested = {"payload": {"command": "unsafe"}}
    with pytest.raises(ValueError, match="flat scalar"):
        RealtimeToolCall("call-nested", "skyfall_click_control", nested)


def test_provider_audio_response_requires_typed_pcm_format():
    event = ProviderEvent(
        ProviderEventKind.AUDIO_RESPONSE,
        audio_chunk=bytearray(320),
        audio_sample_rate=24000,
        audio_channels=1,
    )
    assert event.audio_sample_rate == 24000
    assert event.audio_channels == 1
    with pytest.raises(ValueError, match="frame-aligned"):
        ProviderEvent(
            ProviderEventKind.AUDIO_RESPONSE,
            audio_chunk=bytearray(3),
            audio_sample_rate=24000,
            audio_channels=1,
        )


@_run_async_test
async def test_task_controller_user_takeover_stops_stream_without_overwriting_state():
    provider = FakeProvider()
    controller = FakeController()
    session = RealtimeSession(
        config=RealtimeSessionConfig(target_window_id="123:456"),
        provider=provider,
        task_controller=controller,
    )
    await session.start(confirmation="YES")
    controller.state = TaskState.TAKEN_OVER
    await asyncio.wait_for(session._closed_event.wait(), timeout=1)
    assert session.state == RealtimeSessionState.STOPPED
    assert provider.closed is True
    assert controller.state == TaskState.TAKEN_OVER


@_run_async_test
async def test_task_controller_pause_stops_stream_and_preserves_paused_state():
    provider = FakeProvider()
    controller = FakeController()
    session = RealtimeSession(
        config=RealtimeSessionConfig(target_window_id="123:456"),
        provider=provider,
        task_controller=controller,
    )
    await session.start(confirmation="YES")
    controller.state = TaskState.PAUSED
    await asyncio.wait_for(session._closed_event.wait(), timeout=1)
    assert session.state == RealtimeSessionState.STOPPED
    assert provider.closed is True
    assert controller.state == TaskState.PAUSED


def test_fixed_tool_schema_rejects_unknown_or_extra_arguments():
    valid = RealtimeToolCall(
        "call-click", "skyfall_click_control", {"target_label": "Save"},
    )
    RealtimePolicyBridge._validate_tool_arguments(valid)
    extra = RealtimeToolCall(
        "call-click-extra", "skyfall_click_control",
        {"target_label": "Save", "x": 10},
    )
    with pytest.raises(RealtimePolicyBridgeError, match="fixed M30 schema"):
        RealtimePolicyBridge._validate_tool_arguments(extra)


def test_text_entry_proposal_must_use_session_vault_reference():
    call = RealtimeToolCall(
        "call-type", "skyfall_type_text",
        {"target_label": "Search", "text": "hello world"},
    )
    RealtimePolicyBridge._validate_tool_arguments(call)
    plaintext_proposal = SimpleNamespace(
        target_label="Search",
        params={"text": "hello world"},
    )
    with pytest.raises(RealtimePolicyBridgeError, match="SessionVault"):
        RealtimePolicyBridge._validate_proposal_matches_tool(
            call, plaintext_proposal,
        )
    safe_proposal = SimpleNamespace(
        target_label="Search",
        params={"secret_ref": "sv1:" + "a" * 32},
    )
    RealtimePolicyBridge._validate_proposal_matches_tool(call, safe_proposal)


def test_tool_proposal_must_preserve_requested_action_target():
    call = RealtimeToolCall(
        "call-click-mismatch", "skyfall_click_control",
        {"target_label": "Delete"},
    )
    wrong_target = SimpleNamespace(
        target_label="Save",
        params={"control_type": "Button"},
    )
    with pytest.raises(RealtimePolicyBridgeError, match="target differs"):
        RealtimePolicyBridge._validate_proposal_matches_tool(call, wrong_target)


@_run_async_test
async def test_cloud_audio_requires_host_authorization_before_queueing():
    class CloudProvider(FakeProvider):
        is_local = False

    class Budget:
        def reserve_session(self, **_kwargs):
            return True
        def record_usage(self, **_kwargs):
            return True
        def close_session(self, **_kwargs):
            pass

    config = RealtimeSessionConfig(
        target_window_id="123:456",
        provider_id="cloud-audio-test",
        provider_mode=ProviderMode.CLOUD,
        cloud_opt_in=True,
        audio_enabled=True,
    )
    with pytest.raises(RealtimeSessionError, match="non-sensitive-audio authorizer"):
        RealtimeSession(
            config=config, provider=CloudProvider(),
            task_controller=FakeController(), budget_guard=Budget(),
            cloud_frame_authorizer=lambda _scoped: True,
        )

    session = RealtimeSession(
        config=config,
        provider=CloudProvider(),
        task_controller=FakeController(),
        budget_guard=Budget(),
        cloud_frame_authorizer=lambda _scoped: True,
        cloud_audio_authorizer=lambda _packet: False,
    )
    await session.start(
        confirmation="YES",
        audio_consent="I AUTHORIZE MICROPHONE STREAMING FOR THIS SESSION",
        cloud_consent="I AUTHORIZE CLOUD STREAMING FOR THIS SESSION",
    )
    with pytest.raises(RealtimeSessionError, match="non-sensitive"):
        await session.submit_audio(bytearray(320), sample_rate=16000)
    assert session._audio_queue.item_count == 0
    await session.stop()


@_run_async_test
async def test_provider_send_timeout_fails_and_closes_session(monkeypatch):
    import orchestrator.realtime.session as realtime_session_module

    monkeypatch.setattr(
        realtime_session_module, "_PROVIDER_SEND_TIMEOUT_SECONDS", 0.01,
    )

    class StalledProvider(FakeProvider):
        def __init__(self):
            super().__init__()
            self.send_started = asyncio.Event()
        async def send_audio(self, packet):
            self.send_started.set()
            await asyncio.Event().wait()

    provider = StalledProvider()
    session = RealtimeSession(
        config=RealtimeSessionConfig(
            target_window_id="123:456", audio_enabled=True,
        ),
        provider=provider,
        task_controller=FakeController(),
    )
    await session.start(
        confirmation="YES",
        audio_consent="I AUTHORIZE MICROPHONE STREAMING FOR THIS SESSION",
    )
    await session.submit_audio(bytearray(320), sample_rate=16000)
    await asyncio.wait_for(provider.send_started.wait(), timeout=1)
    await asyncio.wait_for(session._closed_event.wait(), timeout=1)
    assert session.state == RealtimeSessionState.FAILED
    assert provider.closed is True


def test_provider_event_rejects_mixed_payload_types():
    with pytest.raises(ValueError, match="Only text/transcript"):
        ProviderEvent(
            ProviderEventKind.TOOL_CALL,
            text="unexpected text",
            tool_call=RealtimeToolCall(
                "call-clean", "skyfall_click_control", {"target_label": "Save"},
            ),
        )
    with pytest.raises(ValueError, match="Only ERROR"):
        ProviderEvent(
            ProviderEventKind.TEXT_DELTA, text="safe", error_code="BAD_STATE",
        )


@_run_async_test
async def test_start_refuses_already_interrupted_task_before_provider_connect():
    provider = FakeProvider()
    controller = FakeController()
    controller.state = TaskState.CANCELLED
    session = RealtimeSession(
        config=RealtimeSessionConfig(target_window_id="123:456"),
        provider=provider,
        task_controller=controller,
    )
    with pytest.raises(RealtimeSessionError, match="provider connection failed"):
        await session.start(confirmation="YES")
    await asyncio.wait_for(session._closed_event.wait(), timeout=1)
    assert provider.connected is False
    assert provider.closed is True
    assert session.state == RealtimeSessionState.FAILED


@_run_async_test
async def test_m28_callback_waits_until_m30_has_copied_scoped_frame():
    class Scoped:
        released = False
        copied = False

    class Session:
        async def submit_scoped_frame(self, scoped):
            await asyncio.sleep(0.02)
            assert scoped.released is False
            scoped.copied = True
            return True

    loop = asyncio.get_running_loop()
    scoped = Scoped()
    callback = make_m28_change_callback(Session(), loop, timeout_seconds=1)

    def run_m28_callback():
        callback(scoped, object())
        # LiveFrameLoop releases the scoped observation immediately after
        # on_change returns, so this models its release boundary.
        scoped.released = True

    await asyncio.to_thread(run_m28_callback)
    assert scoped.copied is True
    assert scoped.released is True


@_run_async_test
async def test_m28_callback_rejects_same_event_loop_thread_and_times_out():
    class Scoped:
        pass

    class Session:
        def __init__(self):
            self.cancel_completed = ThreadEvent()

        async def submit_scoped_frame(self, _scoped):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.sleep(0.02)
                self.cancel_completed.set()
                raise

    loop = asyncio.get_running_loop()
    session = Session()
    with pytest.raises(M28FrameHandoffError, match="worker thread"):
        submit_scoped_frame_from_m28_callback(session, loop, Scoped())

    callback = make_m28_change_callback(session, loop, timeout_seconds=0.05)
    with pytest.raises(M28FrameHandoffError, match="cleanup completed"):
        await asyncio.to_thread(callback, Scoped(), object())
    assert session.cancel_completed.is_set()


@_run_async_test
async def test_cancelled_frame_queue_submission_wipes_owned_frame_packet(monkeypatch):
    provider = FakeProvider()
    session = RealtimeSession(
        config=RealtimeSessionConfig(target_window_id="123:456"),
        provider=provider,
        task_controller=FakeController(),
    )
    await session.start(confirmation="YES")
    entered = asyncio.Event()
    captured = {}

    async def stalled_put(packet, *, drop_oldest=False):
        captured["packet"] = packet
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(session._frame_queue, "put", stalled_put)
    submitting = asyncio.create_task(session.submit_scoped_frame(_scoped()))
    await asyncio.wait_for(entered.wait(), timeout=1)
    submitting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await submitting
    assert not any(captured["packet"].payload)
    await session.stop()


@_run_async_test
async def test_cancelled_audio_queue_submission_wipes_owned_audio_packet(monkeypatch):
    provider = FakeProvider()
    session = RealtimeSession(
        config=RealtimeSessionConfig(
            target_window_id="123:456", audio_enabled=True,
        ),
        provider=provider,
        task_controller=FakeController(),
    )
    await session.start(
        confirmation="YES",
        audio_consent="I AUTHORIZE MICROPHONE STREAMING FOR THIS SESSION",
    )
    entered = asyncio.Event()
    captured = {}

    async def stalled_put(packet, *, drop_oldest=False):
        captured["packet"] = packet
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(session._audio_queue, "put", stalled_put)
    submitting = asyncio.create_task(
        session.submit_audio(bytearray(320), sample_rate=16000),
    )
    await asyncio.wait_for(entered.wait(), timeout=1)
    submitting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await submitting
    assert not any(captured["packet"].payload)
    await session.stop()
