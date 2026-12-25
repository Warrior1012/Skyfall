"""Local M28 SAPI text-to-speech bridge for M30 response playback."""
from __future__ import annotations


class SpeechOutputError(RuntimeError):
    """Local text-to-speech adapter configuration or playback failure."""


class LocalSpeechOutput:
    """Reuse M28's thread-owned local SAPI Speaker for short safe summaries.

    Call speak() with text that has already passed the M30 core's output/privacy
    checks. The M28 Speaker performs its own bounded text cleanup and SAPI
    submission. Non-blocking SAPI mode keeps long speech off the event loop;
    stop() uses the existing M28 interruption path.
    """

    def __init__(self, *, speaker=None, enabled: bool = True, max_chars: int = 300):
        if speaker is None:
            try:
                from voice_output import Speaker
                speaker = Speaker(enabled=enabled, max_chars=max_chars)
            except Exception as exc:
                raise SpeechOutputError(
                    f"M28 local speech output could not initialize ({type(exc).__name__})."
                ) from None
        if not callable(getattr(speaker, "speak", None)) or not callable(getattr(speaker, "stop", None)):
            raise SpeechOutputError("M28 Speaker must expose speak() and stop().")
        self._speaker = speaker
        self._closed = False

    def speak(self, text: str, *, interrupt: bool = False) -> bool:
        """Queue short local SAPI speech without blocking for the full utterance."""
        if self._closed:
            raise SpeechOutputError("Local speech output is closed.")
        if not isinstance(text, str):
            raise SpeechOutputError("Speech text must be a string.")
        try:
            return bool(self._speaker.speak(text, wait=False, interrupt=bool(interrupt)))
        except Exception as exc:
            raise SpeechOutputError(f"Local SAPI playback failed ({type(exc).__name__}).") from None

    def stop(self) -> None:
        """Interrupt current local speech using the M28 Speaker's stop path."""
        if self._closed:
            return
        try:
            self._speaker.stop()
        except Exception as exc:
            raise SpeechOutputError(f"Local SAPI Stop failed ({type(exc).__name__}).") from None

    async def close(self) -> None:
        self.stop()
        self._closed = True


__all__ = ["LocalSpeechOutput", "SpeechOutputError"]
