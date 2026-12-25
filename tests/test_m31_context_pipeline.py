"""M31 same-frame context pipeline integration tests."""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from decimal import Decimal
from uuid import uuid4

import numpy as np
import pytest

from orchestrator.action_contract import (
    DesktopObservation, EvidenceSource, ObservedElement, WindowIdentity,
)
from orchestrator.perception.capture import ScopedDesktopObservation
from orchestrator.perception.coordinate_transform import CoordinateTransform
from orchestrator.perception.som import build_som_snapshot
from orchestrator.realtime.context import (
    RealtimeContextBuilder, RealtimeContextError,
    RealtimeContextCache, build_scoped_som_snapshot,
)
from orchestrator.realtime.contracts import (
    ProviderMode, RealtimeFramePacket, RealtimeSessionConfig,
    RealtimeSessionState,
)
from orchestrator.realtime.session import RealtimeSession
from orchestrator.runtime_control import TaskController


def _window():
    return WindowIdentity(
        pid=123, handle=456, process_name="notepad.exe",
        title_sha256=hashlib.sha256(b"notepad").hexdigest(),
        process_created_at=1700000000.0,
        bounds=(0, 0, 16, 12),
    )


def _scoped(elements=None, *, ttl_seconds=5.0):
    observation = DesktopObservation(
        observation_id=uuid4().hex,
        source=EvidenceSource.UIA,
        window=_window(),
        elements=tuple(elements or (ObservedElement("Save", "Button"),)),
        observed_monotonic=time.monotonic(),
        ttl_seconds=ttl_seconds,
        host_fingerprint=hashlib.sha256(b"same-m22-uia-tree").hexdigest(),
        tree_complete=True,
    )
    frame = np.zeros((12, 16, 3), dtype=np.uint8)
    transform = CoordinateTransform(
        crop_origin=(0, 0),
        crop_size=(16, 12),
        window_rect=(0, 0, 16, 12),
        virtual_screen_rect=(0, 0, 100, 100),
    )
    return ScopedDesktopObservation(
        observation=observation,
        frame=frame,
        transform=transform,
        captured_monotonic=time.monotonic(),
        captured_window_id=observation.window.window_id,
    )


def _build_context(scoped):
    som = build_scoped_som_snapshot(
        scoped,
        ocr_recognizer=lambda frame, **kwargs: {
            "texts": [{
                "text": "Visible heading",
                "confidence": 0.96,
                "bounds": [1, 1, 7, 5],
            }],
        },
        geometry_detector=lambda frame, **kwargs: {
            "candidates": [{
                "bounds": [8, 2, 14, 8],
                "heuristic_score": 0.62,
            }],
        },
    )
    return som, RealtimeContextBuilder().build(scoped.observation, som)


class FakeBudget:
    def reserve_session(self, **_kwargs):
        return True

    def record_usage(self, **_kwargs):
        return True

    def close_session(self, **_kwargs):
        pass


class FakeProvider:
    def __init__(self, *, is_local=True):
        self.is_local = is_local
        self.connected = False
        self.closed = False
        self.frames = []
        self._wake = asyncio.Event()

    async def connect(self, _config):
        self.connected = True

    async def send_frame(self, packet):
        self.frames.append({
            "observation_id": packet.observation_id,
            "window_id": packet.window_id,
            "fingerprint": packet.fingerprint,
            "context_payload": (
                json.loads(json.dumps(packet.context_payload))
                if packet.context_payload is not None else None
            ),
        })

    async def send_audio(self, _packet):
        pass

    async def receive_events(self):
        while not self.closed:
            await self._wake.wait()
            self._wake.clear()
            if self.closed:
                return
            await asyncio.sleep(0)

    async def close(self):
        self.closed = True
        self._wake.set()


def _cloud_config():
    return RealtimeSessionConfig(
        target_window_id="123:456",
        provider_id="test-cloud",
        provider_mode=ProviderMode.CLOUD,
        cloud_opt_in=True,
        monthly_budget_usd=Decimal("1.00"),
        max_session_cost_usd=Decimal("0.20"),
    )


def test_m31_visual_only_som_adds_hints_without_suppressing_m22_uia_controls():
    scoped = _scoped((
        ObservedElement("Save", "Button"),
        ObservedElement("Search", "Edit"),
    ))
    som, context = _build_context(scoped)
    assert som.observation_id == scoped.observation.observation_id
    assert som.scope == scoped.observation.window.window_id
    assert all(type(candidate).__name__ == "VisualHint" for candidate in som.candidates)
    assert {item.label for item in context.controls} == {"Save", "Search"}
    assert context.visual_hints
    payload = context.prompt_payload()
    assert all(item["actionable"] is False for item in payload["visual_hints"])
    assert "Visible heading" not in json.dumps(payload)
    assert payload["observation_id"] == scoped.observation.observation_id


def test_m31_scoped_som_uses_the_same_frame_and_never_recaptures():
    scoped = _scoped()
    calls = []

    def ocr(frame, **kwargs):
        calls.append(("ocr", frame, kwargs["origin"]))
        return {"texts": []}

    def geometry(frame, **kwargs):
        calls.append(("geometry", frame, kwargs["origin"]))
        return {"candidates": []}

    snapshot = build_scoped_som_snapshot(
        scoped, ocr_recognizer=ocr, geometry_detector=geometry,
    )
    assert len(calls) == 2
    assert calls[0][1] is scoped.frame
    assert calls[1][1] is scoped.frame
    assert all(item[2] == scoped.transform.crop_origin for item in calls)
    assert snapshot.observation_id == scoped.observation.observation_id


def test_m31_context_snapshot_detects_mutated_digest_and_rejects_cross_observation():
    scoped = _scoped()
    _som, context = _build_context(scoped)
    payload = context.prompt_payload()
    assert payload["context_digest"] == context.context_digest
    assert context.som_fingerprint is not None

    other = _scoped()
    with pytest.raises(RealtimeContextError, match="different observation"):
        context.validate_against(other.observation)

    # Frozen fields cannot be reassigned through ordinary code; exercise the
    # serialization boundary's invariant re-check against deliberate tampering.
    object.__setattr__(context, "context_digest", "0" * 64)
    with pytest.raises(RealtimeContextError, match="digest"):
        context.prompt_payload()


def test_m31_cache_is_observation_bound_and_supports_conditional_invalidation():
    scoped = _scoped()
    _som, context = _build_context(scoped)
    cache = RealtimeContextCache()
    cache.replace(context)
    assert cache.get(
        window_id=scoped.observation.window.window_id,
        observation_id=scoped.observation.observation_id,
        fingerprint=scoped.observation.fingerprint,
    ) is context
    assert cache.invalidate_if("different-observation") is False
    assert cache.get(window_id=context.window_id) is context
    assert cache.invalidate_if(context.observation_id) is True
    with pytest.raises(RealtimeContextError, match="No fresh"):
        cache.get(window_id=context.window_id)


def test_m31_frame_packet_owns_context_copy_and_wipes_it_with_pixels():
    scoped = _scoped()
    _som, context = _build_context(scoped)
    expires = min(
        scoped.captured_monotonic + 5.0,
        scoped.observation.observed_monotonic + scoped.observation.ttl_seconds,
    )
    packet = RealtimeFramePacket(
        payload=bytearray(16 * 12 * 3),
        width=16,
        height=12,
        observation_id=scoped.observation.observation_id,
        window_id=scoped.observation.window.window_id,
        fingerprint=scoped.observation.fingerprint,
        captured_monotonic=scoped.captured_monotonic,
        expires_monotonic=expires,
        context_payload=context.prompt_payload(),
    )
    assert packet.context_payload is not None
    assert packet.byte_size > len(packet.payload)
    packet.wipe()
    assert packet.payload == bytearray(len(packet.payload))
    assert packet.context_payload is None


def test_m31_frame_packet_rejects_context_from_another_observation():
    scoped = _scoped()
    other = _scoped()
    _som, context = _build_context(other)
    expires = min(
        scoped.captured_monotonic + 5.0,
        scoped.observation.observed_monotonic + scoped.observation.ttl_seconds,
    )
    with pytest.raises(ValueError, match="exact frame provenance"):
        RealtimeFramePacket(
            payload=bytearray(16 * 12 * 3),
            width=16,
            height=12,
            observation_id=scoped.observation.observation_id,
            window_id=scoped.observation.window.window_id,
            fingerprint=scoped.observation.fingerprint,
            captured_monotonic=scoped.captured_monotonic,
            expires_monotonic=expires,
            context_payload=context.prompt_payload(),
        )


@pytest.mark.parametrize("authorized,expect_context", [(False, False), (True, True)])
def test_m31_realtime_session_cloud_context_has_a_separate_privacy_gate(
    authorized, expect_context,
):
    async def scenario():
        scoped = _scoped()
        _som, context = _build_context(scoped)
        provider = FakeProvider(is_local=False)
        session = RealtimeSession(
            config=_cloud_config(),
            provider=provider,
            task_controller=TaskController("Inspect this window"),
            budget_guard=FakeBudget(),
            cloud_frame_authorizer=lambda _scoped: True,
            cloud_context_authorizer=(lambda _snapshot: authorized) if authorized else None,
        )
        await session.start(
            confirmation="YES",
            cloud_consent="I AUTHORIZE CLOUD STREAMING FOR THIS SESSION",
        )
        try:
            await session.submit_scoped_frame(
                scoped, context_snapshot=context,
            )
            for _ in range(100):
                if provider.frames:
                    break
                await asyncio.sleep(0.01)
            assert provider.frames
            carried = provider.frames[0]["context_payload"]
            assert (carried is not None) is expect_context
            if carried is not None:
                assert carried["observation_id"] == scoped.observation.observation_id
                assert carried["persistence"] == "memory_only"
        finally:
            scoped.release()
            await session.stop(reason="test_complete")

    asyncio.run(scenario())


def test_m31_private_session_carries_same_frame_context_without_cloud_authority():
    async def scenario():
        scoped = _scoped()
        _som, context = _build_context(scoped)
        provider = FakeProvider(is_local=True)
        config = RealtimeSessionConfig(target_window_id="123:456")
        session = RealtimeSession(
            config=config,
            provider=provider,
            task_controller=TaskController("Inspect this window"),
        )
        await session.start(confirmation="YES")
        try:
            await session.submit_scoped_frame(scoped, context_snapshot=context)
            for _ in range(100):
                if provider.frames:
                    break
                await asyncio.sleep(0.01)
            assert provider.frames
            payload = provider.frames[0]["context_payload"]
            assert payload["observation_id"] == scoped.observation.observation_id
            assert payload["controls"][0]["label"] == "Save"
        finally:
            scoped.release()
            await session.stop(reason="test_complete")

    asyncio.run(scenario())


def test_m31_m24_uia_candidates_that_do_not_match_never_fall_back_to_m22_controls():
    scoped = _scoped((ObservedElement("Save", "Button"),))
    som = build_som_snapshot(
        observation_id=scoped.observation.observation_id,
        scope=scoped.observation.window.window_id,
        transform=scoped.transform,
        uia_elements=[{
            "name": "Different control",
            "control_type": "Button",
            "automation_id": "different-id",
            "visible": True,
            "enabled": True,
            "sensitive": False,
            "bounds": (1, 1, 5, 5),
        }],
        ocr_texts=[],
        visual_candidates=[],
        ttl_seconds=4.0,
    )
    context = RealtimeContextBuilder().build(scoped.observation, som)
    assert context.controls == ()
    assert context.omitted_sensitive_or_unsafe >= 1
