"""Explicitly activated Windows microphone capture; PCM is memory-only."""
from __future__ import annotations

import asyncio
import os
import time


class AudioCaptureError(RuntimeError):
    """Microphone initialization, capture, or cleanup failure."""


def _zero(value):
    try:
        value.fill(0)
    except Exception:
        pass


class WindowsMicrophoneCapture:
    """Bounded 16 kHz mono capture. The core must obtain explicit consent first."""

    def __init__(self, *, device=None, sample_rate=16_000, channels=1,
                 blocksize=512, queue_size=8, backend=None):
        if sample_rate != 16_000 or channels != 1:
            raise AudioCaptureError("Microphone capture requires 16 kHz mono PCM.")
        if type(blocksize) is not int or not 128 <= blocksize <= 4096:
            raise AudioCaptureError("Invalid microphone block size.")
        if type(queue_size) is not int or not 1 <= queue_size <= 32:
            raise AudioCaptureError("Microphone queue must be bounded from 1 to 32.")
        self.device, self.sample_rate, self.channels = device, sample_rate, channels
        self.blocksize, self.queue_size, self._backend = blocksize, queue_size, backend
        self._queue = self._loop = self._stream = None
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
        self._loop = asyncio.get_running_loop()
        loop = self._loop
        self._queue = asyncio.Queue(maxsize=self.queue_size)
        self._error = None

        def callback(indata, frames, timing, status):
            try:
                import numpy as np
                chunk = np.asarray(indata, dtype=np.float32).copy()
                loop.call_soon_threadsafe(self._enqueue, chunk, status)
            except Exception as exc:
                loop.call_soon_threadsafe(self._set_error, type(exc).__name__)

        try:
            self._stream = backend.InputStream(
                device=self.device, samplerate=self.sample_rate, channels=self.channels,
                dtype="float32", blocksize=self.blocksize, callback=callback,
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
            raise AudioCaptureError(f"Microphone initialization failed ({type(exc).__name__}).") from None

    def _set_error(self, name):
        self._error = str(name or "device_error")

    def _enqueue(self, chunk, status=None):
        if not self._active and self._stream is None:
            _zero(chunk)
            return
        if status:
            self._set_error("device_status")
            _zero(chunk)
            return
        item = {"samples": chunk, "sample_rate": self.sample_rate,
                "channels": self.channels, "captured_monotonic": time.monotonic()}
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            try:
                old = self._queue.get_nowait()
                if isinstance(old, dict):
                    _zero(old.get("samples"))
            except asyncio.QueueEmpty:
                pass
            try:
                self._queue.put_nowait(item)
            except asyncio.QueueFull:
                _zero(chunk)

    async def receive(self):
        if not self._active or self._queue is None:
            raise AudioCaptureError("Explicitly start microphone capture before receiving chunks.")
        queue = self._queue
        while True:
            if self._error:
                raise AudioCaptureError(f"Microphone stream failed ({self._error}).")
            item = await queue.get()
            if item is None:
                return
            yield item

    def _drain(self):
        if self._queue is not None:
            while not self._queue.empty():
                try:
                    item = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if isinstance(item, dict):
                    _zero(item.get("samples"))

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
        if self._queue is not None:
            try:
                self._queue.put_nowait(None)
            except asyncio.QueueFull:
                self._drain()
                self._queue.put_nowait(None)
        self._loop = None

    stop = close


__all__ = ["AudioCaptureError", "WindowsMicrophoneCapture"]
