"""Hands-free voice control: wake word, spoken stop, and a stop-word watcher.

Everything is local. Audio lives in memory only; speech that does not start with the
wake word is discarded without being logged or acted on.
"""
from __future__ import annotations

import threading
import time

from voice_confirm import VoiceInteraction
from voice_input import VoiceInputError, listen_detailed
from voice_normalizer import (
    EXIT_VOICE_COMMAND, WAKE_WORD, is_exit_voice, is_stop_phrase, strip_wake_word, to_command,
)
from voice_output import Speaker


class _Interrupt(Exception):
    """Raised inside the capture loop to abandon a listen immediately."""


class StopWatcher:
    """Listens for a spoken 'stop' / 'ruko' while an action runs and triggers the stop signal."""

    def __init__(self, stop_controller, speaker=None, *, listen=listen_detailed,
                 min_confidence: float = 0.30, model_name: str | None = None,
                 force_cpu: bool = True, fail_closed: bool = False):
        self.stop_controller = stop_controller
        self.speaker = speaker
        self.listen = listen
        self.min_confidence = min_confidence
        if type(force_cpu) is not bool or type(fail_closed) is not bool:
            raise ValueError("force_cpu and fail_closed must be booleans.")
        self.force_cpu = force_cpu
        self.fail_closed = fail_closed
        self.model_name = model_name
        self.fired = False
        self.error = None
        self._interrupted = False
        self._halt = threading.Event()
        self._paused = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._thread = None
        self._state_lock = threading.Lock()

    def start(self):
        with self._state_lock:
            if self._thread is not None:
                raise RuntimeError("StopWatcher instances cannot be started more than once.")
            self._thread = threading.Thread(target=self._run, name="skyfall-stop-watch", daemon=True)
            self._thread.start()
        return self

    def stop(self):
        with self._state_lock:
            self._halt.set()
            self._paused.clear()
            thread = self._thread
        if thread is None or thread is threading.current_thread():
            return True
        thread.join(timeout=10.0)
        if thread.is_alive():
            # Do not let the caller begin another task with a microphone watcher still alive.
            self.stop_controller.request_stop()
            raise VoiceInputError(
                "The voice stop watcher did not terminate safely. The current session must stop."
            )
        return True

    def pause(self):
        with self._state_lock:
            thread = self._thread
            if thread is None or not thread.is_alive():
                return
            self._paused.set()
            already_idle = self._idle.is_set()
        if not already_idle and not self._idle.wait(timeout=10.0):
            self.stop()
            raise VoiceInputError(
                "The voice stop watcher did not release the microphone safely."
            )

    def resume(self):
        with self._state_lock:
            if not self._halt.is_set():
                self._paused.clear()

    def _check(self):
        if self._halt.is_set() or self._paused.is_set():
            self._interrupted = True      # record_utterance wraps exceptions, so also leave a flag
            raise _Interrupt()

    def _run(self):
        failures = 0
        while True:
            # The state lock closes the pause-vs-start race: once pause() sets the
            # flag under this lock, this worker cannot begin another microphone read.
            with self._state_lock:
                if self._halt.is_set():
                    break
                if self._paused.is_set():
                    should_wait = True
                else:
                    self._idle.clear()
                    self._interrupted = False
                    should_wait = False
            if should_wait:
                self._halt.wait(0.05)
                continue
            try:
                transcript = self.listen(
                    stop_check=self._check, max_seconds=4.0, silence_seconds=0.5,
                    force_cpu=self.force_cpu,
                    **({"model_name": self.model_name} if self.model_name else {}),
                )
                failures = 0
            except _Interrupt:
                continue
            except VoiceInputError as exc:
                if self._interrupted:         # we asked it to stop listening (pause / shutdown)
                    continue
                # "No speech detected" is normal while waiting; real mic failures repeat.
                failures = failures + 1 if "No speech" not in str(exc) else 0
                if failures >= 5:
                    self.error = "Microphone watcher stopped after repeated capture failures."
                    if self.fail_closed:
                        self.stop_controller.request_stop()
                        if self.speaker is not None:
                            self.speaker.stop()
                    return
                continue
            except Exception as exc:  # never echo raw device/transcript details into diagnostics
                self.error = f"{type(exc).__name__}: microphone watcher failed."
                if self.fail_closed:
                    self.stop_controller.request_stop()
                    if self.speaker is not None:
                        self.speaker.stop()
                return
            finally:
                with self._state_lock:
                    self._idle.set()
            if transcript.confidence >= self.min_confidence and is_stop_phrase(transcript.text):
                self.fired = True
                self.stop_controller.request_stop()
                if self.speaker is not None:
                    self.speaker.stop()
                return


class VoiceSession:
    """Wake-word command loop. next_instruction() returns a router-ready command or None to exit."""

    def __init__(self, speaker, *, listen=listen_detailed, wake_word: str = WAKE_WORD,
                 min_confidence: float = 0.40, say=print, force_cpu: bool = True):
        self.speaker = speaker
        self.listen = listen
        self.wake_word = wake_word
        self.min_confidence = float(min_confidence)
        self.say = say
        if type(force_cpu) is not bool:
            raise ValueError("force_cpu must be a boolean.")
        self.force_cpu = force_cpu
        self._awaiting_command = False

    def next_instruction(self, stop_check=None):
        while True:
            try:
                transcript = self.listen(
                    stop_check=stop_check, max_seconds=12.0, silence_seconds=0.9,
                    force_cpu=self.force_cpu,
                )
            except VoiceInputError:
                continue                      # silence / no speech: keep waiting
            if transcript.confidence < self.min_confidence:
                continue
            if self._awaiting_command:
                self._awaiting_command = False
                text = transcript.text
            else:
                heard_wake, text = strip_wake_word(transcript.text, self.wake_word)
                if not heard_wake:
                    continue                  # ambient speech is dropped, never logged
                if not text:
                    self._awaiting_command = True
                    self.speaker.speak("Yes?")
                    continue
            if is_exit_voice(text) or to_command(text) == EXIT_VOICE_COMMAND:
                return None
            command = to_command(text)
            if not command:
                continue
            self.say(f"Heard: {command}")
            return command


def preflight():
    """Fail early, with a clear message, if the optional voice packages are not installed."""
    import importlib.util
    missing = [name for name in ("sounddevice", "torch", "silero_vad", "faster_whisper")
               if importlib.util.find_spec(name) is None]
    if missing:
        raise VoiceInputError(
            f"Voice packages missing: {', '.join(missing)}. Run: pip install -r requirements-voice.txt"
        )


def start_voice_runtime(stop_controller, *, speaker=None, listen=listen_detailed, say=print,
                        force_cpu: bool = True):
    """Create (session, interaction, watcher_factory) for the legacy V3 command loop."""
    speaker = speaker or Speaker()
    session = VoiceSession(speaker, listen=listen, say=say, force_cpu=force_cpu)
    interaction = VoiceInteraction(speaker, listen=listen, say=say)

    def make_watcher():
        watcher = StopWatcher(
            stop_controller, speaker, listen=listen, force_cpu=force_cpu,
        )
        interaction.watcher = watcher
        return watcher

    return session, interaction, make_watcher
