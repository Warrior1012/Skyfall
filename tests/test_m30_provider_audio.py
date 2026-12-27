"""Audio device tests use fake streams; they never open physical devices."""
from __future__ import annotations

import asyncio
import threading

import numpy as np
import pytest

from orchestrator.realtime.audio.capture import AudioCaptureError, WindowsMicrophoneCapture
from orchestrator.realtime.audio.playback import AudioPlaybackError, WindowsAudioPlayback


class FakeInputStream:
    def __init__(self, **kwargs):
        self.callback = kwargs["callback"]
        self.started = self.stopped = self.closed = False
        self.dtype = kwargs["dtype"]
    def start(self): self.started = True
    def stop(self): self.stopped = True
    def close(self): self.closed = True


class FakeOutputStream:
    def __init__(self, **kwargs):
        self.started = self.stopped = self.closed = self.aborted = False
        self.writes = []
    def start(self): self.started = True
    def write(self, samples): self.writes.append(samples.copy())
    def abort(self): self.aborted = True
    def stop(self): self.stopped = True
    def close(self): self.closed = True


class FakeBackend:
    def __init__(self): self.inputs, self.outputs = [], []
    def InputStream(self, **kwargs):
        stream = FakeInputStream(**kwargs); self.inputs.append(stream); return stream
    def OutputStream(self, **kwargs):
        stream = FakeOutputStream(**kwargs); self.outputs.append(stream); return stream


def run(coro):
    return asyncio.run(coro)


def test_microphone_does_not_activate_without_explicit_confirmation():
    async def scenario():
        backend = FakeBackend()
        microphone = WindowsMicrophoneCapture(backend=backend)
        with pytest.raises(AudioCaptureError, match="confirmation"):
            await microphone.start()
        assert not backend.inputs
        await microphone.close()
    run(scenario())


def test_microphone_streams_bounded_pcm16_and_close_wakes_receiver():
    async def scenario():
        backend = FakeBackend()
        microphone = WindowsMicrophoneCapture(backend=backend, queue_size=1)
        await microphone.start(confirmed=True)
        stream = backend.inputs[0]
        assert stream.dtype == "int16"
        stream.callback(np.ones((512, 1), dtype=np.int16), 512, None, None)
        await asyncio.sleep(0.01)
        stream.callback(np.full((512, 1), 2, dtype=np.int16), 512, None, None)
        await asyncio.sleep(0.01)
        receiver = microphone.receive()
        item = await asyncio.wait_for(anext(receiver), 1)
        values = np.frombuffer(item["payload"], dtype="<i2")
        assert np.all(values == 2)
        await microphone.close()
        with pytest.raises(StopAsyncIteration):
            await anext(receiver)
        assert stream.started and stream.stopped and stream.closed
    run(scenario())


def test_microphone_device_error_fails_closed_and_cleans_up():
    async def scenario():
        backend = FakeBackend()
        microphone = WindowsMicrophoneCapture(backend=backend)
        await microphone.start(confirmed=True)
        backend.inputs[0].callback(np.ones((512, 1), dtype=np.int16), 512, None, "overflow")
        await asyncio.sleep(0.01)
        with pytest.raises(AudioCaptureError, match="failed"):
            await anext(microphone.receive())
        await microphone.close()
        assert backend.inputs[0].closed
    run(scenario())


def test_speaker_streams_pcm16_and_stop_aborts_output():
    async def scenario():
        backend = FakeBackend()
        speaker = WindowsAudioPlayback(backend=backend)
        await speaker.start(sample_rate=24_000)
        stream = backend.outputs[0]
        assert stream.started
        pcm = np.asarray([120, -120], dtype="<i2").tobytes()
        await speaker.play_chunk(pcm, sample_rate=24_000)
        assert len(stream.writes) == 1
        assert np.array_equal(stream.writes[0].reshape(-1), np.asarray([120, -120], dtype=np.int16))
        speaker.stop_now()
        assert stream.aborted and stream.closed and not speaker.active
    run(scenario())


def test_speaker_rejects_invalid_pcm_and_interrupts_inflight_write():
    async def scenario():
        backend = FakeBackend()
        speaker = WindowsAudioPlayback(backend=backend)
        await speaker.start()
        with pytest.raises(AudioPlaybackError):
            await speaker.play_chunk(b"not-pcm16", sample_rate=24_000)
        entered, aborted = threading.Event(), threading.Event()
        stream = backend.outputs[0]
        def blocking(samples):
            entered.set()
            aborted.wait(1)
        def abort():
            stream.aborted = True
            aborted.set()
        stream.write, stream.abort = blocking, abort
        task = asyncio.create_task(speaker.play_chunk(np.zeros(32, dtype="<i2").tobytes(), sample_rate=24_000))
        assert await asyncio.to_thread(entered.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stream.aborted and not speaker.active
    run(scenario())



def test_m28_local_sapi_speech_adapter_reuses_thread_affine_speaker_and_supports_stop():
    from orchestrator.realtime.audio.speech import LocalSpeechOutput, SpeechOutputError

    class FakeSpeaker:
        def __init__(self):
            self.calls = []
            self.stops = 0
            self.speak_called = threading.Event()
            self.stop_called_twice = threading.Event()
            self.call_thread = None
        def speak(self, text, *, wait=True, interrupt=False):
            self.call_thread = threading.get_ident()
            self.calls.append((text, wait, interrupt))
            self.speak_called.set()
            return True
        def stop(self):
            self.stops += 1
            if self.stops >= 2:
                self.stop_called_twice.set()

    speaker = FakeSpeaker()
    factory_threads = []
    def factory():
        factory_threads.append(threading.get_ident())
        return speaker

    output = LocalSpeechOutput(speaker_factory=factory)
    assert output.speak("A short privacy-screened summary", interrupt=True)
    run(asyncio.to_thread(speaker.speak_called.wait, 1))
    assert speaker.calls == [("A short privacy-screened summary", False, False)]
    assert speaker.call_thread == factory_threads[0]
    output.stop()
    run(asyncio.to_thread(speaker.stop_called_twice.wait, 1))
    run(output.close())
    with pytest.raises(SpeechOutputError, match="closed"):
        output.speak("late speech")



def test_speaker_serializes_concurrent_chunk_writes_in_submission_order():
    async def scenario():
        backend = FakeBackend()
        speaker = WindowsAudioPlayback(backend=backend, max_pending_chunks=4)
        await speaker.start(sample_rate=24_000)
        stream = backend.outputs[0]
        entered, release = threading.Event(), threading.Event()
        writes = []
        def write(samples):
            values = samples.reshape(-1).copy()
            if not writes:
                entered.set()
                release.wait(1)
            writes.append(values)
        stream.write = write
        first = asyncio.create_task(speaker.play_chunk(
            np.asarray([1, 2], dtype="<i2").tobytes(), sample_rate=24_000))
        assert await asyncio.to_thread(entered.wait, 1)
        second = asyncio.create_task(speaker.play_chunk(
            np.asarray([3, 4], dtype="<i2").tobytes(), sample_rate=24_000))
        await asyncio.sleep(0.03)
        assert len(writes) == 0
        release.set()
        await asyncio.gather(first, second)
        assert [values.tolist() for values in writes] == [[1, 2], [3, 4]]
        await speaker.close()
    run(scenario())



def test_playback_worker_buffer_remains_valid_until_native_write_returns():
    async def scenario():
        backend = FakeBackend()
        speaker = WindowsAudioPlayback(backend=backend, write_timeout_seconds=5)
        await speaker.start(sample_rate=24_000)
        stream = backend.outputs[0]
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        observed = []

        def delayed_write(samples):
            entered.set()
            release.wait(3)
            observed.append(samples.copy())
            finished.set()

        stream.write = delayed_write
        pcm = np.asarray([120, -120, 240, -240], dtype="<i2").tobytes()
        task = asyncio.create_task(speaker.play_chunk(pcm, sample_rate=24_000))
        assert await asyncio.to_thread(entered.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        assert await asyncio.to_thread(finished.wait, 2)
        assert observed and np.any(observed[0])
        assert stream.aborted and not speaker.active
        await speaker.close()
    run(scenario())


def test_playback_write_timeout_aborts_stream_and_reports_failure():
    async def scenario():
        backend = FakeBackend()
        speaker = WindowsAudioPlayback(
            backend=backend, write_timeout_seconds=0.1,
        )
        await speaker.start(sample_rate=24_000)
        stream = backend.outputs[0]
        release = threading.Event()
        def delayed_write(samples):
            release.wait(2)
        def abort():
            stream.aborted = True
            release.set()
        stream.write = delayed_write
        stream.abort = abort
        pcm = np.asarray([120, -120], dtype="<i2").tobytes()
        with pytest.raises(AudioPlaybackError, match="timed out"):
            await speaker.play_chunk(pcm, sample_rate=24_000)
        assert stream.aborted and not speaker.active
        await speaker.close()
    run(scenario())
