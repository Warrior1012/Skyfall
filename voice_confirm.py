"""Spoken confirmations and choices that replace typed YES / APPROVE / numbered menus.

Design rules (fail closed):
  * Anything unclear, low-confidence, or noisy is a "no".
  * L2 needs a clear spoken yes (haan / yes).
  * L3 needs "approve" plus a random spoken 2-digit code, so TV audio or a stray "yes"
    cannot approve a dangerous action.
  * Spoken text never includes full paths or OCR content.
"""
from __future__ import annotations

import ntpath
import random
from contextlib import contextmanager

from safety import PermissionLevel
from voice_input import VoiceInputError, listen_detailed
from voice_normalizer import (
    classify_reply, extract_choice, extract_code, has_approve_word, speakable_summary,
)

_DESCRIPTIONS = {
    "open_app": "open the app {t}", "open_path": "open {t}", "open_url": "open the link {t}",
    "search_files": "search your files for {t}", "focus_app": "bring {t} to the front",
    "click_control_in_app": "click the control {t}", "click_control": "click the control {t}",
    "click_control_expect_text": "click the control {t} and check the result",
    "click_ocr_text": "click the on-screen text {t}", "click_point": "click a point in {t}",
    "type_text": "type text into {t}", "press_keys": "press keys in {t}", "scroll": "scroll in {t}",
    "analyze_screen": "read the screen", "analyze_screen_for_app": "read the window of {t}",
    "capture_screen": "capture the window in memory", "capture_screen_for_app": "capture the window of {t}",
    "voice_input": "listen with the microphone", "voice_session": "start hands-free voice control",
    "video_trim": "trim the video {t}", "video_audio": "extract audio from {t}",
    "video_vertical": "convert {t} to vertical format", "video_compress": "compress the video {t}",
    "video_frame": "save a still frame from {t}", "video_info": "read information about {t}",
    "html_page": "create a web page called {t}", "make_thumbnail": "create a thumbnail called {t}",
    "blender_character": "build a Blender {t} character",
}


def short_target(target: str, limit: int = 48) -> str:
    text = str(target or "").strip()
    if "\\" in text or "/" in text:
        text = ntpath.basename(text.replace("/", "\\")) or text
    return text if len(text) <= limit else text[: limit - 1] + "…"


def describe_action(action: str, target: str = "") -> str:
    template = _DESCRIPTIONS.get(action)
    short = short_target(target)
    if template:
        return template.format(t=short or "the selected item")
    base = action.replace("_", " ")
    return f"{base} {short}".strip()


class VoiceInteraction:
    """Console + speech UI used while a hands-free voice session is active."""

    def __init__(self, speaker, *, listen=listen_detailed, retries: int = 2,
                 min_confidence: float = 0.55, say=print, rng=None):
        self.speaker = speaker
        self.listen = listen
        self.retries = max(0, int(retries))
        self.min_confidence = float(min_confidence)
        self.say_console = say
        self.rng = rng or random.SystemRandom()
        self.watcher = None          # set by the agent; paused while we need the microphone

    # -- helpers -------------------------------------------------------------------------
    @contextmanager
    def _microphone(self):
        watcher = self.watcher
        if watcher is not None:
            watcher.pause()
        try:
            yield
        finally:
            if watcher is not None:
                watcher.resume()

    def say(self, text: str):
        self.say_console(text)
        self.speaker.speak(text)

    def _hear(self, spoken_prompt: str, *, stop_check=None):
        self.say(spoken_prompt)
        with self._microphone():
            try:
                transcript = self.listen(
                    stop_check=stop_check, max_seconds=8.0, silence_seconds=0.8,
                )
            except VoiceInputError as exc:
                self.say_console(f"(no answer heard: {exc})")
                return None
        self.say_console(f"Heard: {transcript.text}  (confidence {transcript.confidence:.2f})")
        return transcript

    # -- permission prompts --------------------------------------------------------------
    def confirm(self, level, action: str, target: str):
        """Return "YES" / "APPROVE" on success, "" for anything else, None for no-prompt levels."""
        what = describe_action(action, target)
        if level == PermissionLevel.L2_CONFIRM:
            for _ in range(self.retries + 1):
                heard = self._hear(f"Confirm: {what}. Say yes or no. Haan ya nahi.")
                if heard is None:
                    continue
                if heard.confidence < self.min_confidence:
                    self.say("I was not sure what you said.")
                    continue
                reply = classify_reply(heard.text)
                if reply == "yes":
                    return "YES"
                if reply in {"no", "stop"}:
                    self.say("Cancelled.")
                    return ""
            self.say("I did not get a clear yes, so I cancelled.")
            return ""
        if level == PermissionLevel.L3_EXPLICIT:
            code = f"{self.rng.randrange(100):02d}"
            spoken_code = " ".join(code)
            for _ in range(self.retries + 1):
                heard = self._hear(
                    f"This needs explicit approval: {what}. To approve, say: approve {spoken_code}. "
                    "To cancel, say no."
                )
                if heard is None:
                    continue
                reply = classify_reply(heard.text)
                if reply in {"no", "stop"}:
                    self.say("Cancelled.")
                    return ""
                if (heard.confidence >= self.min_confidence and has_approve_word(heard.text)
                        and extract_code(heard.text, 2) == code):
                    return "APPROVE"
                self.say("That did not match the approval code.")
            self.say("Approval was not given, so I cancelled.")
            return ""
        return None

    # -- numbered choices ----------------------------------------------------------------
    def _choose(self, noun: str, matches, stop_check=None):
        matches = list(matches)
        count = len(matches)
        names = ", ".join(f"{i}: {short_target(m, 30)}" for i, m in enumerate(matches[:4], 1))
        more = f" and {count - 4} more" if count > 4 else ""
        for _ in range(self.retries + 1):
            heard = self._hear(
                f"I found {count} {noun}s. {names}{more}. Say a number from 1 to {count}, or cancel.",
                stop_check=stop_check,
            )
            if heard is None or heard.confidence < self.min_confidence:
                continue
            choice = extract_choice(heard.text, count)
            if choice == 0:
                return None
            if choice:
                return matches[choice - 1]
        self.say("No clear choice, so I cancelled.")
        return None

    def choose_path(self, matches, stop_check=None):
        return self._choose("folder", matches, stop_check)

    def choose_file(self, matches, stop_check=None):
        return self._choose("file", matches, stop_check)

    def error(self, message: str, spoken: str | None = None):
        self.say_console(message)
        self.speaker.speak(spoken or "Something went wrong.")

    # -- results -------------------------------------------------------------------------
    def report(self, action: str, result: str):
        self.say_console(result)
        self.speaker.speak(speakable_summary(action, result))
