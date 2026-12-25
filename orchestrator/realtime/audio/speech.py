"""Thread-affine adapter over M28's local SAPI Speaker.

SAPI/COM objects must be created and used on one thread. This adapter owns a
worker thread, creates the default M28 Speaker there, and serializes both speech
and Stop/purge operations on that thread. SAPI Speak is issued asynchronously
so the worker can process an interruption request immediately afterwards.
"""
from __future__ import annotations

import asyncio
import os
import queue
import threading


class SpeechOutputError(RuntimeError):
    """Local text-to-speech adapter configuration or playback failure."""


_STOP = object()
_INTERRUPT = object()


class LocalSpeechOutput:
    """Bounded worker-thread bridge to M28's local SAPI Speaker.

    Call speak() only with text already screened by the M30 core. The default
    Speaker is constructed on the worker thread. All SAPI speak/stop operations
    run on that same thread. A bounded FIFO queue serializes response speech and
    interruption commands without blocking the realtime session's event loop.
    """

    def __init__(
        self,
        *,
        speaker=None,
        speaker_factory=None,
        enabled: bool = True,
        max_chars: int = 300,
        queue_size: int = 4,
        startup_timeout: float = 5.0,
    ):
        if speaker is not None and speaker_factory is not None:
            raise SpeechOutputError("Pass either a Speaker instance or a factory, not both.")
        if type(queue_size) is not int or not 2 <= queue_size <= 16:
            raise SpeechOutputError("Speech output queue must be between 2 and 16.")
        if type(startup_timeout) not in {int, float} or not 0.1 <= startup_timeout <= 30:
            raise SpeechOutputError("Speech worker startup timeout is invalid.")
        if type(max_chars) is not int or not 1 <= max_chars <= 2000:
            raise SpeechOutputError("Speech output character limit is invalid.")

        self._injected_speaker = speaker
        self._speaker_factory = speaker_factory or self._default_speaker_factory(
            enabled=enabled, max_chars=max_chars,
        )
        self._queue = queue.Queue(maxsize=queue_size)
        self._startup_timeout = float(startup_timeout)
        self._ready = threading.Event()
        self._lock = threading.RLock()
        self._thread = None
        self._speaker = None
        self._startup_error = None
        self._last_error = None
        self._generation = 0
        self._closing = False
        self._closed = False

    @staticmethod
    def _default_speaker_factory(*, enabled: bool, max_chars: int):
        def factory():
            from voice_output import Speaker
            return Speaker(enabled=enabled, max_chars=max_chars)
        return factory

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._closed or self._closing:
                raise SpeechOutputError("Local speech output is closed.")
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._worker,
                    name="skyfall-m30-sapi-speaker",
                    daemon=True,
                )
                self._thread.start()

        if not self._ready.wait(self._startup_timeout):
            raise SpeechOutputError("M28 SAPI speaker worker did not initialize in time.")
        if self._startup_error is not None:
            raise SpeechOutputError(
                f"M28 SAPI speaker initialization failed ({self._startup_error})."
            )

    def _worker(self) -> None:
        pythoncom = None
        com_initialized = False
        try:
            try:
                # SAPI is COM-based. Initialize an STA on this worker thread
                # before constructing Speaker/SpVoice; the M28 main-thread
                # initialization does not carry over to newly created threads.
                if os.name == "nt":
                    import pythoncom as com_module
                    pythoncom = com_module
                    pythoncom.CoInitialize()
                    com_initialized = True

                self._speaker = (
                    self._injected_speaker
                    if self._injected_speaker is not None
                    else self._speaker_factory()
                )
                if not callable(getattr(self._speaker, "speak", None)) or not callable(
                    getattr(self._speaker, "stop", None)
                ):
                    raise TypeError("Speaker must expose speak() and stop().")
            except Exception as exc:
                self._startup_error = type(exc).__name__
                return
            finally:
                self._ready.set()

            while True:
                item = self._queue.get()
                if item is _STOP:
                    return
                if item is _INTERRUPT:
                    try:
                        # Purge SAPI on its owning COM thread.
                        self._speaker.stop()
                    except Exception as exc:
                        self._last_error = type(exc).__name__
                    continue

                text, generation = item
                # Stop() increments the generation and queues an interrupt while
                # holding the same lock. If Stop wins the race, stale speech is
                # discarded. If Speak wins, the following interrupt purges it.
                with self._lock:
                    if self._closing or generation != self._generation:
                        continue
                    try:
                        self._speaker.speak(text, wait=False, interrupt=False)
                    except Exception as exc:
                        self._last_error = type(exc).__name__
        finally:
            try:
                if self._speaker is not None:
                    self._speaker.stop()
            except Exception:
                pass
            finally:
                if com_initialized and pythoncom is not None:
                    try:
                        pythoncom.CoUninitialize()
                    except Exception:
                        pass

    def speak(self, text: str, *, interrupt: bool = False) -> bool:
        """Queue one short, locally spoken response without blocking the caller."""
        if not isinstance(text, str):
            raise SpeechOutputError("Speech text must be a string.")
        self._ensure_worker()
        if interrupt:
            self.stop()
        with self._lock:
            if self._closing or self._closed:
                raise SpeechOutputError("Local speech output is closed.")
            try:
                self._queue.put_nowait((text, self._generation))
            except queue.Full:
                raise SpeechOutputError("Speech output queue is full; apply playback backpressure.") from None
        return True

    def _drain_locked(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return

    def stop(self) -> None:
        """Discard queued speech and enqueue an owner-thread SAPI purge."""
        with self._lock:
            if self._closing or self._closed:
                return
            self._generation += 1
            self._drain_locked()
            if self._thread is not None and self._thread.is_alive():
                try:
                    self._queue.put_nowait(_INTERRUPT)
                except queue.Full:
                    self._drain_locked()
                    self._queue.put_nowait(_INTERRUPT)

    async def close(self) -> None:
        """Stop speech and join the SAPI owner thread."""
        with self._lock:
            if self._closed:
                return
            if self._closing:
                thread = self._thread
            else:
                self._closing = True
                self._generation += 1
                self._drain_locked()
                thread = self._thread
                if thread is not None and thread.is_alive():
                    self._queue.put_nowait(_STOP)

        if thread is not None:
            await asyncio.to_thread(thread.join, 5.0)
            if thread.is_alive():
                raise SpeechOutputError("M28 SAPI speaker did not stop within the cleanup deadline.")
        with self._lock:
            self._closed = True
            self._closing = False


__all__ = ["LocalSpeechOutput", "SpeechOutputError"]
