"""Explicitly activated Windows microphone capture; PCM16 stays memory-only."""
from __future__ import annotations

import asyncio
import os
import time


class AudioCaptureError(RuntimeError):
    """Microphone initialization, capture, or cleanup failure."""


def _zero(value):
    if isinstance(value, bytearray):
        value[:] = b"\x00" * len(value)
    else:
        try:
            value.fill(0)
        except Exception:
            pass


class WindowsMicrophoneCapture:
    """Bounded 16 kHz mono PCM16 capture. Core consent must precede start()."""

    def __init__(self, *, device=None, sample_rate=16_000, channels=1,
                 blocksize=512, queue_size=8, backend=None):
        if sample_rate != 16_000 or channels != 1:
            raise AudioCaptureError("Microphone capture requires 16 kHz mono PCM16.")
        if type(blocksize) is not int or not 128 <= blocksize <= 4096:
            raise AudioCaptureError("Invalid microphone block size.")
        if type(queue_size) is not int or not 1 <= queue_size <= 32:
            raise AudioCaptureError("Microphone queue must be bounded from 1 to 32.")
        self.device, self.sample_rate, self.channels = device, sample_rate, channels
        self.blocksize, self.queue_size, self._backend = blocksize, queue_size, backend
        self._queue = self._loop = self._stream = None
        self._m28_mic_lock = None
        self._active, self._error = False, None

    @property
    def active(self):
        return self._active

    async def start(self, *, confirmed: bool = False):
        if confirmed is not True:
            raise AudioCaptureError("Microphone activation requires explicit user confirmation.")
        if self._active:
            raise AudioCaptureError("Microphone is already active.")
        backend = self._backend
        if backend is None:
            if os.name != "nt":
                raise AudioCaptureError("Physical microphone capture requires Windows.")
            try:
                import sounddevice as backend
            except Exception:
                raise AudioCaptureError("Optional sounddevice dependency is unavailable.") from None
        try:
            from voice_input import _MICROPHONE_LOCK
        except Exception:
            _MICROPHONE_LOCK = None
        if _MICROPHONE_LOCK is not None:
            if not _MICROPHONE_LOCK.acquire(blocking=False):
                raise AudioCaptureError("The M28 voice pipeline already owns the microphone.")
            self._m28_mic_lock = _MICROPHONE_LOCK
        self._loop = asyncio.get_running_loop()
        loop = self._loop
        self._queue = asyncio.Queue(maxsize=self.queue_size)
        self._error = None

        def callback(indata, frames, timing, status):
            try:
                import numpy as np
                chunk = np.asarray(indata, dtype=np.int16).copy()
                payload = bytearray(chunk.tobytes())
                chunk.fill(0)
                loop.call_soon_threadsafe(self._enqueue, payload, status)
            except Exception as exc:
                loop.call_soon_threadsafe(self._set_error, type(exc).__name__)

        try:
            self._stream = backend.InputStream(
                device=self.device, samplerate=self.sample_rate, channels=self.channels,
                dtype="int16", blocksize=self.blocksize, callback=callback,
            )
            self._stream.start()
            self._active = True
        except Exception as exc:
            stream, self._stream = self._stream, None
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
            self._drain()
            self._release_m28_lock()
            raise AudioCaptureError(f"Microphone initialization failed ({type(exc).__name__}).") from None

    def _signal_end(self):
        if self._queue is None:
            return
        if self._queue.full():
            self._drain()
        try:
            self._queue.put_nowait(None)
        except asyncio.QueueFull:
            pass

    def _set_error(self, name):
        self._error = str(name or "device_error")
        self._signal_end()

    def _enqueue(self, payload, status=None):
        if not self._active and self._stream is None:
            _zero(payload)
            return
        if status:
            self._set_error("device_status")
            _zero(payload)
            return
        item = {
            "payload": payload, "sample_rate": self.sample_rate,
            "channels": self.channels, "format": "pcm_s16le",
            "captured_monotonic": time.monotonic(),
        }
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            try:
                old = self._queue.get_nowait()
                if isinstance(old, dict):
                    _zero(old.get("payload"))
            except asyncio.QueueEmpty:
                pass
            try:
                self._queue.put_nowait(item)
            except asyncio.QueueFull:
                _zero(payload)

    async def receive(self):
        if not self._active or self._queue is None:
            raise AudioCaptureError("Explicitly start microphone capture before receiving chunks.")
        queue = self._queue
        while True:
            item = await queue.get()
            if item is None:
                if self._error:
                    raise AudioCaptureError(f"Microphone stream failed ({self._error}).")
                return
            yield item

    async def forward_to_session(self, session):
        """Feed device chunks to a running, consented RealtimeSession and wipe each chunk."""
        async for chunk in self.receive():
            payload = chunk["payload"]
            try:
                await session.submit_audio(
                    payload, sample_rate=chunk["sample_rate"], channels=chunk["channels"],
                )
            finally:
                _zero(payload)

    def _drain(self):
        if self._queue is not None:
            while not self._queue.empty():
                try:
                    item = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if isinstance(item, dict):
                    _zero(item.get("payload"))

    def _release_m28_lock(self):
        lock, self._m28_mic_lock = self._m28_mic_lock, None
        if lock is not None:
            try:
                lock.release()
            except RuntimeError:
                pass

    async def close(self):
        self._active = False
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception as exc:
                self._error = f"cleanup_{type(exc).__name__}"
        self._drain()
        self._signal_end()
        self._release_m28_lock()
        self._loop = None

    stop = close


__all__ = ["AudioCaptureError", "WindowsMicrophoneCapture"]
