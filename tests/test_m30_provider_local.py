"""M30 local provider tests use fakes only; no Ollama/cloud request is made."""
from __future__ import annotations

import asyncio
import base64
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from orchestrator.realtime.providers.local_ollama import (
    LocalOllamaProvider,
    ProviderBackpressureError,
    ProviderClosedError,
    ProviderConfigurationError,
)


class FakeEvents:
    def text(self, **kw): return ("text", kw)
    def transcript(self, **kw): return ("transcript", kw)
    def audio_chunk(self, **kw): return ("audio_chunk", kw)
    def tool_call_request(self, **kw): return ("tool_call_request", kw)
    def error(self, **kw): return ("error", kw)


class FakeLLM:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.frames = []
        self.started = None
        self.release = None

    def ollama_generate(self, *args, **kwargs):
        return "unused"

    def ollama_generate_vision(self, prompt, image, **kwargs):
        self.frames.append((prompt, bytes(image), kwargs))
        if self.started is not None:
            self.started.set()
        if self.release is not None:
            while not self.release.wait(0.01):
                try:
                    kwargs["stop_check"]()
                except ProviderClosedError:
                    raise
        return self.responses.pop(0) if self.responses else "local description"


def frame_packet(data=b"\xff\xd8\xffframe"):
    return {"data": data, "released": 0}


def frame_reader(packet):
    return {
        "approved": True, "is_browser": False, "image_bytes": packet["data"],
        "expires_at": time.monotonic() + 5,
        "release": lambda: packet.__setitem__("released", packet["released"] + 1),
    }


def audio_packet(samples=None, final=True):
    return {
        "samples": np.asarray(samples if samples is not None else [0.1, -0.1], dtype=np.float32),
        "released": 0, "final": final,
    }


def audio_reader(packet):
    return {
        "approved": True, "samples": packet["samples"], "sample_rate": 16_000,
        "channels": 1, "is_final": packet["final"],
        "expires_at": time.monotonic() + 5,
        "release": lambda: packet.__setitem__("released", packet["released"] + 1),
    }


def provider(llm=None, *, transcriber=None, **kwargs):
    return LocalOllamaProvider(
        llm or FakeLLM(), event_factory=FakeEvents(),
        frame_packet_reader=frame_reader, audio_packet_reader=audio_reader,
        transcriber=transcriber or (lambda samples, rate: SimpleNamespace(text="hello from local ASR")),
        **kwargs,
    )


def run(coro):
    return asyncio.run(coro)


def config(**kwargs):
    return {
        "privacy_mode": "PRIVATE", "provider": "local_ollama",
        "ollama_model": "qwen2.5vl:3b", "request_timeout_seconds": 3, **kwargs,
    }


def test_local_private_connect_and_close_lifecycle():
    async def scenario():
        instance = provider()
        await instance.connect(config())
        assert instance.connected
        await instance.close()
        assert not instance.connected
        with pytest.raises(ProviderClosedError):
            await instance.send_frame(frame_packet())
    run(scenario())


@pytest.mark.parametrize("cfg", [
    config(privacy_mode="FREE_CLOUD_OPT_IN"),
    config(provider="openai"),
    config(hosted=True),
    config(cloud_enabled=True),
])
def test_cloud_or_non_private_provider_is_rejected(cfg):
    async def scenario():
        instance = provider()
        with pytest.raises(ProviderConfigurationError):
            await instance.connect(cfg)
        await instance.close()
    run(scenario())


def test_frame_packet_uses_local_ollama_and_is_released():
    async def scenario():
        llm = FakeLLM("a local description")
        instance = provider(llm)
        packet = frame_packet()
        await instance.connect(config())
        await instance.send_frame(packet)
        stream = instance.receive_events()
        event = await asyncio.wait_for(anext(stream), 2)
        assert event == ("text", {"text": "a local description"})
        assert llm.frames[0][2]["model"] == "qwen2.5vl:3b"
        assert packet["released"] == 1
        await instance.close()
    run(scenario())


def test_browser_capture_is_rejected_and_released_before_provider_call():
    async def scenario():
        llm = FakeLLM()
        instance = provider(llm)
        instance._frame_reader = lambda packet: {**frame_reader(packet), "is_browser": True}
        packet = frame_packet()
        await instance.connect(config())
        from orchestrator.realtime.providers.local_ollama import ProviderProtocolError
        with pytest.raises(ProviderProtocolError, match="Browser"):
            await instance.send_frame(packet)
        assert packet["released"] == 1
        assert llm.frames == []
        await instance.close()
    run(scenario())


def test_frame_backpressure_is_bounded_and_rejected_packet_is_released():
    async def scenario():
        llm = FakeLLM()
        llm.started, llm.release = threading.Event(), threading.Event()
        instance = provider(llm, frame_queue_size=1)
        await instance.connect(config())
        first, second, third = frame_packet(), frame_packet(), frame_packet()
        await instance.send_frame(first)
        assert await asyncio.to_thread(llm.started.wait, 1)
        await instance.send_frame(second)
        with pytest.raises(ProviderBackpressureError):
            await instance.send_frame(third)
        assert third["released"] == 1
        llm.release.set()
        stream = instance.receive_events()
        events = [
            await asyncio.wait_for(anext(stream), 2),
            await asyncio.wait_for(anext(stream), 2),
        ]
        assert len(events) == 2
        assert first["released"] == second["released"] == 1
        await instance.close()
    run(scenario())


def test_audio_is_transcribed_locally_using_m28_bridge_and_released():
    async def scenario():
        instance = provider(transcriber=lambda samples, rate: SimpleNamespace(text="local transcript"))
        packet = audio_packet()
        await instance.connect(config())
        await instance.send_audio(packet)
        event = await asyncio.wait_for(anext(instance.receive_events()), 2)
        assert event == ("transcript", {"text": "local transcript"})
        assert packet["released"] == 1
        assert not np.any(packet["samples"])
        await instance.close()
    run(scenario())


def test_tool_call_becomes_typed_proposal_event_only():
    async def scenario():
        response = '{"type":"tool_call_request","call_id":"c1","name":"skyfall.propose","arguments":{"objective":"open notepad"}}'
        instance = provider(FakeLLM(response))
        await instance.connect(config())
        await instance.send_frame(frame_packet())
        event = await asyncio.wait_for(anext(instance.receive_events()), 2)
        assert event[0] == "tool_call_request"
        assert event[1]["name"] == "skyfall.propose"
        assert not hasattr(instance, "execute")
        assert not hasattr(instance, "dispatcher")
        await instance.close()
    run(scenario())


@pytest.mark.parametrize("message", [
    '{"type":"tool_call_request","call_id":"","name":"x","arguments":{}}',
    '{"type":"audio_chunk","data":"not base64!","sample_rate":24000,"channels":1}',
    '{"type":"not-an-event","payload":1}',
    '{"type":"transcript","text":""}',
])
def test_invalid_provider_messages_emit_protocol_error(message):
    async def scenario():
        instance = provider(FakeLLM(message))
        await instance.connect(config())
        await instance.send_frame(frame_packet())
        event = await asyncio.wait_for(anext(instance.receive_events()), 2)
        assert event[0] == "error"
        assert event[1]["code"] == "E_PROVIDER_FRAME"
        await instance.close()
    run(scenario())


def test_audio_response_chunk_is_converted_to_core_event():
    async def scenario():
        pcm = np.asarray([0.0, 0.5], dtype="<f4").tobytes()
        payload = base64.b64encode(pcm).decode("ascii")
        response = '{"type":"audio_chunk","data":"' + payload + '","sample_rate":24000,"channels":1}'
        instance = provider(FakeLLM(response))
        await instance.connect(config())
        await instance.send_frame(frame_packet())
        event = await asyncio.wait_for(anext(instance.receive_events()), 2)
        assert event[0] == "audio_chunk"
        assert event[1]["sample_rate"] == 24000
        assert len(event[1]["data"]) == 8
        await instance.close()
    run(scenario())


def test_failed_local_request_does_not_terminate_session_or_auto_retry():
    async def scenario():
        class Flaky(FakeLLM):
            def ollama_generate_vision(self, prompt, image, **kwargs):
                if not self.frames:
                    self.frames.append((prompt, bytes(image), kwargs))
                    raise OSError("fake localhost outage")
                return "recovered local request"
        instance = provider(Flaky())
        await instance.connect(config())
        await instance.send_frame(frame_packet())
        stream = instance.receive_events()
        first = await asyncio.wait_for(anext(stream), 2)
        assert first[0] == "error"
        await instance.send_frame(frame_packet())
        second = await asyncio.wait_for(anext(stream), 2)
        assert second == ("text", {"text": "recovered local request"})
        await instance.close()
    run(scenario())


def test_expired_frame_is_rejected_and_released():
    async def scenario():
        instance = provider()
        instance._frame_reader = lambda packet: {
            **frame_reader(packet), "expires_at": time.monotonic() - 1,
        }
        packet = frame_packet()
        await instance.connect(config())
        from orchestrator.realtime.providers.local_ollama import ProviderProtocolError
        with pytest.raises(ProviderProtocolError, match="expired"):
            await instance.send_frame(packet)
        assert packet["released"] == 1
        assert not instance._llm.frames
        await instance.close()
    run(scenario())


def test_close_cancels_blocked_provider_work_and_releases_frame():
    async def scenario():
        llm = FakeLLM()
        llm.started, llm.release = threading.Event(), threading.Event()
        instance = provider(llm)
        packet = frame_packet()
        await instance.connect(config())
        await instance.send_frame(packet)
        assert await asyncio.to_thread(llm.started.wait, 1)
        await asyncio.wait_for(instance.close(), 2)
        assert packet["released"] == 1
        assert not instance.connected
    run(scenario())
