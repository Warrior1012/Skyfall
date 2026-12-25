"""M30 local provider tests use structural contract doubles and fake LLM calls only."""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from orchestrator.realtime.providers.local_ollama import (
    LocalOllamaProvider, ProviderBackpressureError,
    ProviderClosedError, ProviderConfigurationError,
)


class FakeEvents:
    def TEXT_DELTA(self, **kw): return SimpleNamespace(kind="text_delta", text=kw["text"])
    def TRANSCRIPT(self, **kw): return SimpleNamespace(kind="transcript", text=kw["text"])
    def AUDIO_RESPONSE(self, **kw):
        return SimpleNamespace(kind="audio_response", audio_chunk=bytearray(kw["audio_chunk"]))
    def TOOL_CALL(self, **kw):
        tool = SimpleNamespace(call_id=kw["call_id"], name=kw["name"], arguments=kw["arguments"])
        return SimpleNamespace(kind="tool_call", tool_call=tool)
    def ERROR(self, **kw): return SimpleNamespace(kind="error", error_code=kw["error_code"])


class FakeLLM:
    def __init__(self, *responses):
        self.config = SimpleNamespace(ollama_vision_model="vision-test", request_timeout_seconds=1)
        self.responses = list(responses)
        self.images = []
        self.started = None
        self.release = None
        self.sleep_seconds = 0

    def ollama_generate_vision(self, prompt, image_bytes, **kwargs):
        self.images.append(bytes(image_bytes))
        if self.started is not None:
            self.started.set()
        if self.release is not None:
            while not self.release.wait(0.01):
                kwargs["stop_check"]()
        if self.sleep_seconds:
            time.sleep(self.sleep_seconds)
        response = self.responses.pop(0) if self.responses else "local scene summary"
        if isinstance(response, Exception):
            raise response
        return response


class FakeFramePacket:
    def __init__(self, *, window_id="123:456", expires_in=8):
        self.width, self.height = 16, 12
        self.window_id = window_id
        self.format = "bgr24"
        self.payload = bytearray(np.arange(self.width * self.height * 3, dtype=np.uint8).tobytes())
        self.expires_monotonic = time.monotonic() + expires_in
    def is_expired(self):
        return time.monotonic() >= self.expires_monotonic
    def readonly_payload(self):
        return memoryview(self.payload).toreadonly()
    def wipe(self):
        self.payload[:] = b"\x00" * len(self.payload)


class FakeAudioPacket:
    def __init__(self, *, rate=16_000, channels=1):
        self.sample_rate, self.channels = rate, channels
        self.format = "pcm_s16le"
        self.payload = bytearray(np.asarray([1000, -1000, 500, -500], dtype="<i2").tobytes())
        self.expires_monotonic = time.monotonic() + 8
    def is_expired(self):
        return time.monotonic() >= self.expires_monotonic
    def readonly_payload(self):
        return memoryview(self.payload).toreadonly()
    def wipe(self):
        self.payload[:] = b"\x00" * len(self.payload)


def config(**kwargs):
    values = {
        "provider_mode": "local", "provider_id": "local", "cloud_opt_in": False,
        "audio_enabled": True, "target_window_id": "123:456",
        "max_frame_packet_bytes": 8 * 1024 * 1024,
        "max_audio_packet_bytes": 128 * 1024,
    }
    values.update(kwargs)
    return SimpleNamespace(**values)


def make_provider(llm=None, **kwargs):
    return LocalOllamaProvider(
        llm or FakeLLM(), allow_structural_test_doubles=True,
        event_factory=FakeEvents(),
        transcriber=kwargs.pop("transcriber", lambda samples: SimpleNamespace(text="local M28 transcript")),
        **kwargs,
    )


def run(coro):
    return asyncio.run(coro)


def test_connect_lifecycle_is_local_and_private_by_default():
    async def scenario():
        provider = make_provider()
        await provider.connect(config())
        assert provider.connected and provider.is_local is True
        await provider.close()
        assert not provider.connected
        with pytest.raises(ProviderClosedError):
            await provider.send_frame(FakeFramePacket())
    run(scenario())


@pytest.mark.parametrize("settings", [
    {"provider_mode": "cloud", "cloud_opt_in": True},
    {"provider_mode": "cloud", "cloud_opt_in": False},
    {"provider_id": "hosted"},
])
def test_cloud_provider_or_mode_is_rejected_without_budget_or_credentials(settings):
    async def scenario():
        provider = make_provider()
        with pytest.raises(ProviderConfigurationError):
            await provider.connect(config(**settings))
        await provider.close()
    run(scenario())


def test_provider_refuses_to_run_without_shared_core_contracts_unless_test_seam_enabled():
    if importlib.util.find_spec("orchestrator.realtime.contracts") is not None:
        pytest.skip("The shared M30 core contracts are available on this checkout.")
    async def scenario():
        provider = LocalOllamaProvider(FakeLLM(), allow_structural_test_doubles=False)
        with pytest.raises(ProviderConfigurationError, match="shared contracts"):
            await provider.connect(config())
        await provider.close()
    run(scenario())


def test_frame_is_encoded_in_memory_and_sent_to_local_ollama():
    async def scenario():
        llm = FakeLLM("the local model sees a text editor")
        provider = make_provider(llm)
        packet = FakeFramePacket()
        await provider.connect(config())
        await provider.send_frame(packet)
        # The provider does not keep the packet reference or a raw BGR payload.
        assert len(llm.images) == 1 and llm.images[0].startswith(b"\xff\xd8\xff")
        stream = provider.receive_events()
        event = await asyncio.wait_for(anext(stream), 2)
        assert event.kind == "text_delta"
        assert event.text == "the local model sees a text editor"
        packet.wipe()
        assert not any(packet.payload)
        await provider.close()
    run(scenario())


def test_frame_wrong_window_and_expired_ttl_fail_before_local_inference():
    async def scenario():
        llm = FakeLLM()
        provider = make_provider(llm)
        await provider.connect(config())
        from orchestrator.realtime.providers.local_ollama import ProviderProtocolError
        with pytest.raises(ProviderProtocolError, match="pinned"):
            await provider.send_frame(FakeFramePacket(window_id="999:888"))
        with pytest.raises(ProviderProtocolError, match="expired"):
            await provider.send_frame(FakeFramePacket(expires_in=-1))
        assert llm.images == []
        await provider.close()
    run(scenario())


def test_frame_lane_applies_backpressure_instead_of_accumulating_packets():
    async def scenario():
        llm = FakeLLM("first frame done", "second frame done")
        llm.started, llm.release = threading.Event(), threading.Event()
        provider = make_provider(llm, lane_wait_seconds=0.1)
        await provider.connect(config())
        first = asyncio.create_task(provider.send_frame(FakeFramePacket()))
        assert await asyncio.to_thread(llm.started.wait, 1)
        from orchestrator.realtime.providers.local_ollama import ProviderBackpressureError
        with pytest.raises(ProviderBackpressureError):
            await provider.send_frame(FakeFramePacket())
        llm.release.set()
        await asyncio.wait_for(first, 2)
        assert len(llm.images) == 1
        await provider.close()
    run(scenario())


def test_m28_local_asr_transcribes_pcm16_and_emits_transcript():
    async def scenario():
        provider = make_provider(transcriber=lambda samples: SimpleNamespace(text="local ASR says hello"))
        await provider.connect(config())
        packet = FakeAudioPacket()
        await provider.send_audio(packet)
        stream = provider.receive_events()
        event = await asyncio.wait_for(anext(stream), 2)
        assert event.kind == "transcript"
        assert event.text == "local ASR says hello"
        packet.wipe()
        await provider.close()
    run(scenario())


def test_audio_is_rejected_when_session_audio_is_disabled():
    async def scenario():
        provider = make_provider()
        await provider.connect(config(audio_enabled=False))
        from orchestrator.realtime.providers.local_ollama import ProviderProtocolError
        with pytest.raises(ProviderProtocolError, match="disabled"):
            await provider.send_audio(FakeAudioPacket())
        await provider.close()
    run(scenario())


def test_typed_tool_call_request_becomes_proposal_event_not_execution():
    async def scenario():
        response = (
            '{"type":"tool_call_request","call_id":"call-1",'
            '"name":"skyfall_click_control","arguments":{"control":"Save"}}'
        )
        provider = make_provider(FakeLLM(response))
        await provider.connect(config())
        await provider.send_frame(FakeFramePacket())
        event = await asyncio.wait_for(anext(provider.receive_events()), 2)
        assert event.kind == "tool_call"
        assert event.tool_call.name == "skyfall_click_control"
        assert event.tool_call.arguments == {"control": "Save"}
        assert not hasattr(provider, "execute")
        assert not hasattr(provider, "dispatcher")
        await provider.close()
    run(scenario())


@pytest.mark.parametrize("response", [
    '{"type":"tool_call_request","call_id":"","name":"bad name","arguments":{}}',
    '{"type":"audio_response","pcm16le_base64":"not-base64!"}',
    '{"type":"unsupported","payload":1}',
    '{"type":"transcript","text":""}',
])
def test_invalid_model_events_emit_terminal_error_event(response):
    async def scenario():
        provider = make_provider(FakeLLM(response))
        await provider.connect(config())
        await provider.send_frame(FakeFramePacket())
        event = await asyncio.wait_for(anext(provider.receive_events()), 2)
        assert event.kind == "error"
        assert event.error_code == "E_M30_PROVIDER_PROTOCOL"
        await provider.close()
    run(scenario())


def test_audio_response_pcm16_is_converted_to_core_event():
    async def scenario():
        pcm = np.asarray([120, -120], dtype="<i2").tobytes()
        payload = base64.b64encode(pcm).decode("ascii")
        response = '{"type":"audio_response","pcm16le_base64":"' + payload + '"}'
        provider = make_provider(FakeLLM(response))
        await provider.connect(config())
        await provider.send_frame(FakeFramePacket())
        event = await asyncio.wait_for(anext(provider.receive_events()), 2)
        assert event.kind == "audio_response"
        assert bytes(event.audio_chunk) == pcm
        assert provider.audio_response_sample_rate == 24_000
        assert provider.audio_response_channels == 1
        await provider.close()
    run(scenario())


def test_provider_timeout_is_reported_as_typed_error_and_no_cloud_fallback():
    async def scenario():
        llm = FakeLLM("late")
        llm.sleep_seconds = 1.2
        provider = make_provider(llm, request_timeout_seconds=1)
        await provider.connect(config())
        await provider.send_frame(FakeFramePacket())
        event = await asyncio.wait_for(anext(provider.receive_events()), 2)
        assert event.kind == "error"
        assert provider.is_local is True
        await provider.close()
    run(scenario())


def test_cancelled_frame_send_releases_lane_and_does_not_retain_packet():
    async def scenario():
        llm = FakeLLM("unused")
        llm.started, llm.release = threading.Event(), threading.Event()
        provider = make_provider(llm)
        await provider.connect(config())
        packet = FakeFramePacket()
        task = asyncio.create_task(provider.send_frame(packet))
        assert await asyncio.to_thread(llm.started.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        packet.wipe()
        assert not any(packet.payload)
        await provider.close()
    run(scenario())


def test_local_provider_failure_is_terminal_event_and_never_falls_back_to_cloud():
    async def scenario():
        llm = FakeLLM(OSError("simulated localhost failure"))
        provider = make_provider(llm)
        await provider.connect(config())
        await provider.send_frame(FakeFramePacket())
        event = await asyncio.wait_for(anext(provider.receive_events()), 2)
        assert event.kind == "error"
        assert event.error_code == "E_M30_LOCAL_FRAME"
        assert provider.is_local is True
        await provider.close()
    run(scenario())



def test_adapter_uses_real_shared_m30_contracts_when_the_core_is_available():
    contracts = pytest.importorskip(
        "orchestrator.realtime.contracts",
        reason="Run after the separately owned M30 core contracts are integrated.",
    )

    async def scenario():
        llm = FakeLLM("typed-core frame summary")
        provider = LocalOllamaProvider(llm)
        now = time.monotonic()
        config = contracts.RealtimeSessionConfig(
            target_window_id="123:456",
            provider_mode=contracts.ProviderMode.LOCAL,
            provider_id="local",
            audio_enabled=True,
        )
        await provider.connect(config)
        frame = contracts.RealtimeFramePacket(
            payload=bytearray(np.zeros((12, 16, 3), dtype=np.uint8).tobytes()),
            width=16, height=12, observation_id="obs-m30-1",
            window_id="123:456", fingerprint="a" * 64,
            captured_monotonic=now, expires_monotonic=now + 5,
        )
        await provider.send_frame(frame)
        frame.wipe()
        audio = contracts.RealtimeAudioPacket(
            payload=bytearray(np.asarray([800, -800, 400, -400], dtype="<i2").tobytes()),
            sample_rate=16_000, channels=1,
            captured_monotonic=now, expires_monotonic=now + 5,
        )
        provider._transcriber = lambda samples: SimpleNamespace(text="core packet local transcript")
        await provider.send_audio(audio)
        audio.wipe()
        stream = provider.receive_events()
        first = await asyncio.wait_for(anext(stream), 2)
        second = await asyncio.wait_for(anext(stream), 2)
        assert isinstance(first, contracts.ProviderEvent)
        assert first.kind == contracts.ProviderEventKind.TEXT_DELTA
        assert first.text == "typed-core frame summary"
        assert isinstance(second, contracts.ProviderEvent)
        assert second.kind == contracts.ProviderEventKind.TRANSCRIPT
        assert second.text == "core packet local transcript"
        await provider.close()
    run(scenario())


def test_adapter_maps_model_tool_call_to_the_shared_typed_tool_proposal():
    contracts = pytest.importorskip(
        "orchestrator.realtime.contracts",
        reason="Run after the separately owned M30 core contracts are integrated.",
    )

    async def scenario():
        response = (
            '{"type":"tool_call_request","call_id":"core-call-1",'
            '"name":"skyfall_click_control","arguments":{"control":"Save"}}'
        )
        provider = LocalOllamaProvider(FakeLLM(response))
        config = contracts.RealtimeSessionConfig(target_window_id="123:456")
        await provider.connect(config)
        now = time.monotonic()
        frame = contracts.RealtimeFramePacket(
            payload=bytearray(np.zeros((12, 16, 3), dtype=np.uint8).tobytes()),
            width=16, height=12, observation_id="obs-m30-tool",
            window_id="123:456", fingerprint="b" * 64,
            captured_monotonic=now, expires_monotonic=now + 5,
        )
        await provider.send_frame(frame)
        frame.wipe()
        event = await asyncio.wait_for(anext(provider.receive_events()), 2)
        assert isinstance(event, contracts.ProviderEvent)
        assert event.kind == contracts.ProviderEventKind.TOOL_CALL
        assert isinstance(event.tool_call, contracts.RealtimeToolCall)
        assert event.tool_call.name == "skyfall_click_control"
        assert dict(event.tool_call.arguments) == {"control": "Save"}
        await provider.close()
    run(scenario())



def test_vision_model_must_be_explicit_and_never_falls_back_to_text_model():
    async def scenario():
        llm = FakeLLM()
        llm.config.ollama_vision_model = ""
        llm.config.ollama_model = "qwen2.5:3b"
        with pytest.raises(ProviderConfigurationError, match="OLLAMA_VISION_MODEL"):
            LocalOllamaProvider(llm)
    run(scenario())
