"""Bounded local PCM16 speaker playback with Stop/cancellation cleanup."""
from __future__ import annotations

import asyncio
import os


class AudioPlaybackError(RuntimeError):
    """Speaker initialization, playback, interruption, or cleanup failure."""


class WindowsAudioPlayback:
    """Local int16 PCM output stream; no audio file is created."""

    def __init__(self, *, device=None, backend=None, max_pending_chunks=4):
        if type(max_pending_chunks) is not int or not 1 <= max_pending_chunks <= 16:
            raise AudioPlaybackError("Playback bound must be between 1 and 16.")
        self.device, self._backend = device, backend
        self._slots = asyncio.Semaphore(max_pending_chunks)
        self._write_lock = asyncio.Lock()
        self._stream = None
        self._active = self._closing = False
        self._sample_rate = self._channels = None

    @property
    def active(self):
        return self._active

    async def start(self, *, sample_rate=24_000, channels=1):
        if self._active:
            return
        if type(sample_rate) is not int or sample_rate not in {16_000, 22_050, 24_000, 32_000, 44_100, 48_000}:
            raise AudioPlaybackError("Unsupported speaker sample rate.")
        if type(channels) is not int or channels not in (1, 2):
            raise AudioPlaybackError("Speaker output must be mono or stereo.")
        backend = self._backend
        if backend is None:
            if os.name != "nt":
                raise AudioPlaybackError("Physical speaker playback requires Windows.")
            try:
                import sounddevice as backend
            except Exception:
                raise AudioPlaybackError("Optional sounddevice dependency is unavailable.") from None
        try:
            stream = backend.OutputStream(
                device=self.device, samplerate=sample_rate,
                channels=channels, dtype="int16",
            )
            stream.start()
        except Exception as exc:
            raise AudioPlaybackError(f"Speaker initialization failed ({type(exc).__name__}).") from None
        self._stream = stream
        self._sample_rate, self._channels = sample_rate, channels
        self._closing, self._active = False, True

    async def play_chunk(self, pcm, *, sample_rate, channels=1):
        if not self._active or self._closing or self._stream is None:
            raise AudioPlaybackError("Start speaker playback before sending audio.")
        if sample_rate != self._sample_rate or channels != self._channels:
            raise AudioPlaybackError("PCM format differs from the active output stream.")
        if not isinstance(pcm, (bytes, bytearray, memoryview)) or not pcm:
            raise AudioPlaybackError("Audio chunk must contain PCM16 little-endian bytes.")
        if len(pcm) > 256 * 1024 or len(pcm) % (2 * channels):
            raise AudioPlaybackError("Audio chunk is oversized or not PCM16 frame-aligned.")
        import numpy as np
        samples = np.frombuffer(pcm, dtype="<i2").reshape(-1, channels).copy()
        try:
            await asyncio.wait_for(self._slots.acquire(), timeout=2.0)
        except asyncio.TimeoutError:
            samples.fill(0)
            raise AudioPlaybackError("Speaker queue is full; playback backpressure timeout.") from None
        work = None
        try:
            if self._closing or not self._active:
                raise AudioPlaybackError("Speaker playback was interrupted.")
            async with self._write_lock:
                if self._closing or not self._active or self._stream is None:
                    raise AudioPlaybackError("Speaker playback was interrupted.")
                work = asyncio.create_task(asyncio.to_thread(self._stream.write, samples))
                await asyncio.shield(work)
        except asyncio.CancelledError:
            self.stop_now()
            if work is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(work), timeout=2)
                except Exception:
                    pass
            raise
        except AudioPlaybackError:
            raise
        except Exception as exc:
            self.stop_now()
            raise AudioPlaybackError(f"Speaker playback failed ({type(exc).__name__}).") from None
        finally:
            samples.fill(0)
            self._slots.release()

    def stop_now(self):
        self._closing = True
        self._active = False
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.abort()
            except Exception:
                try:
                    stream.stop()
                except Exception:
                    pass
            try:
                stream.close()
            except Exception:
                pass

    async def close(self):
        self.stop_now()

    stop = close


__all__ = ["AudioPlaybackError", "WindowsAudioPlayback"]
