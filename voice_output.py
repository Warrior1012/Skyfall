"""Local text-to-speech through Windows SAPI (no network, no extra packages).

Spoken output is short and privacy-safe: callers pass summaries, never raw OCR text.
"""
from __future__ import annotations

import os
import re
import threading

_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
SVS_ASYNC = 1
SVS_PURGE = 2


class NullBackend:
    """Used when SAPI is unavailable (tests, non-Windows, locked-down machines)."""
    available = False

    def __init__(self):
        self.spoken = []

    def speak(self, text, flags=0):
        self.spoken.append(text)

    def wait(self, timeout_ms=-1):
        return True

    def purge(self):
        self.purged = getattr(self, "purged", 0) + 1

    def select_voice(self, language_hint):
        return False


class SapiBackend:
    available = True

    def __init__(self):
        import win32com.client  # pywin32 ships with pywinauto
        self._voice = win32com.client.Dispatch("SAPI.SpVoice")
        rate = os.getenv("SKYFALL_TTS_RATE")
        if rate and re.fullmatch(r"-?\d{1,2}", rate.strip()) and -10 <= int(rate) <= 10:
            self._voice.Rate = int(rate)

    def speak(self, text, flags=0):
        self._voice.Speak(text, flags)

    def wait(self, timeout_ms=-1):
        return bool(self._voice.WaitUntilDone(timeout_ms))

    def purge(self):
        self._voice.Speak("", SVS_ASYNC | SVS_PURGE)

    def select_voice(self, language_hint):
        """Pick an installed voice whose description mentions the language (e.g. Hindi)."""
        try:
            voices = self._voice.GetVoices()
            for index in range(voices.Count):
                item = voices.Item(index)
                if language_hint.casefold() in item.GetDescription().casefold():
                    self._voice.Voice = item
                    return True
        except Exception:
            pass
        return False


def make_backend():
    try:
        return SapiBackend()
    except Exception:
        return NullBackend()


class Speaker:
    """Thread-safe speaker with interrupt support (used by the voice stop command)."""

    def __init__(self, backend=None, *, enabled: bool = True, max_chars: int = 300):
        self.backend = backend if backend is not None else make_backend()
        self.enabled = bool(enabled)
        self.max_chars = max_chars
        self._lock = threading.Lock()
        self._owner = threading.get_ident()      # SAPI (COM) must only be used from this thread
        self._cancel = threading.Event()

    @property
    def available(self) -> bool:
        return bool(getattr(self.backend, "available", True))

    def _prepare(self, text: str) -> str:
        cleaned = "".join(ch for ch in str(text or "") if ch.isprintable() or ch in "\n\t")
        return " ".join(cleaned.split())[: self.max_chars]

    def speak(self, text: str, *, wait: bool = True, interrupt: bool = False) -> bool:
        prepared = self._prepare(text)
        if not self.enabled or not prepared:
            return False
        if _DEVANAGARI.search(prepared):
            # Only read Devanagari aloud if a Hindi voice exists; otherwise the default voice garbles it.
            if not self.backend.select_voice("hindi"):
                return False
        self._cancel.clear()
        with self._lock:
            if interrupt:
                self.backend.purge()
            self.backend.speak(prepared, SVS_ASYNC)
        if wait:
            self._wait_until_done()
        return True

    def _wait_until_done(self, limit_ms: int = 15000):
        """Wait in short slices so a stop request from another thread ends speech promptly."""
        waited = 0
        while waited < limit_ms:
            if self.backend.wait(100):
                return
            waited += 100
            if self._cancel.is_set():
                break
        self.backend.purge()

    def stop(self):
        """Silence the speaker. Safe from any thread: other threads only set a flag."""
        self._cancel.set()
        if threading.get_ident() == self._owner:
            try:
                self.backend.purge()
            except Exception:
                pass
