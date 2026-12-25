"""Thread-affine adapter over M28's local SAPI Speaker.

SAPI/COM objects must be created and used on one thread. M28's Speaker also
observes cross-thread Stop requests while its synchronous wait loop is active.
This adapter therefore owns a worker thread and invokes Speaker.speak(wait=True)
there, keeping the asyncio/session thread non-blocking while preserving Stop.
"""
from __future__ import annotations

import asyncio
import queue
import threading


class SpeechOutputError(RuntimeError):
    """Local text-to-speech adapter configuration or playback failure."""


_STOP = object()


class LocalSpeechOutput:
    """Bounded worker-thread bridge to M28's local SAPI Speaker.

    Call speak() only with text already screened by the M30 core. The worker
    constructs the default M28 Speaker on its own thread, then serializes all
    SAPI operations on that same thread. Stop sets M28's cross-thread
    cancellation flag; the worker's wait=True call observes it and purges SAPI
    from the owning thread.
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
        if type(queue_size) is not int or not 1 <= queue_size <= 16:
            raise SpeechOutputError("Speech output queue must be between 1 and 16.")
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
            thread = self._thread

        if not self._ready.wait(self._startup_timeout):
            raise SpeechOutputError("M28 SAPI speaker worker did not initialize in time.")
        if self._startup_error is not None:
            raise SpeechOutputError(
                f"M28 SAPI speaker initialization failed ({self._startup_error})."
            )

    def _worker(self) -> None:
        try:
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
            self._ready.set()
            return

        self._ready.set()
        try:
            while True:
                item = self._queue.get()
                if item is _STOP:
                    return
                text, interrupt = item
                try:
                    # Keep the M28 wait loop on the SAPI-owning thread. A Stop
                    # from another thread sets its cancellation event; M28's
                    # wait loop then purges SAPI itself.
                    self._speaker.speak(text, wait=True, interrupt=interrupt)
                except Exception as exc:
                    self._last_error = type(exc).__name__
        finally:
            try:
                self._speaker.stop()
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
                self._queue.put_nowait((text, bool(interrupt)))
            except queue.Full:
                raise SpeechOutputError("Speech output queue is full; apply playback backpressure.") from None
        return True

    def stop(self) -> None:
        """Cancel active speech and discard queued utterances."""
        with self._lock:
            speaker = self._speaker
            if self._closing or self._closed:
                return
            if speaker is not None:
                try:
                    speaker.stop()
                except Exception as exc:
                    self._last_error = type(exc).__name__
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break

    async def close(self) -> None:
        """Stop speech and join the SAPI owner thread."""
        with self._lock:
            if self._closed:
                return
        self.stop()
        with self._lock:
            if self._closed:
                return
            self._closing = True
            thread = self._thread
            if thread is not None and thread.is_alive():
                try:
                    self._queue.put_nowait(_STOP)
                except queue.Full:
                    while True:
                        try:
                            self._queue.get_nowait()
                        except queue.Empty:
                            break
                    self._queue.put_nowait(_STOP)

        if thread is not None:
            await asyncio.to_thread(thread.join, 5.0)
            if thread.is_alive():
                raise SpeechOutputError("M28 SAPI speaker did not stop within the cleanup deadline.")
        with self._lock:
            self._closed = True
            self._closing = False


__all__ = ["LocalSpeechOutput", "SpeechOutputError"]
