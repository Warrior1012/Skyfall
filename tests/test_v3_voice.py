"""V3 voice track: Hindi/Hinglish normalizer, spoken confirmations, wake word, stop watcher, confidence."""
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

import voice_input
from safety import PermissionLevel
from voice_confirm import VoiceInteraction, describe_action, short_target
from voice_input import Transcript, VoiceInputError
from voice_normalizer import (
    EXIT_VOICE_COMMAND, classify_reply, extract_choice, extract_code, has_approve_word, is_exit_voice,
    speakable_summary, strip_wake_word, to_command,
)
from voice_output import NullBackend, Speaker
from voice_session import StopWatcher, VoiceSession, _Interrupt


# ------------------------------------------------------------------ normalizer
@pytest.mark.parametrize("spoken, expected", [
    ("Open Notepad.", "open notepad"),
    ("please open note pad", "open notepad"),
    ("Can you launch Google Chrome", "open chrome"),
    ("notepad kholo", "open notepad"),
    ("chrome chalao", "open chrome"),
    ("kripya calculator khol do", "open calculator"),
    ("downloads folder kholo", "open folder downloads"),
    ("नोटपैड खोलो", "open notepad"),
    ("क्रोम चालू करो", "open chrome"),
    ("open the downloads folder", "open folder downloads"),
    ("resume dhundo", "search files for resume"),
    ("resume file dhundo", "search files for resume"),
    ("find my resume", "search files for resume"),
    ("search for invoice", "search files for invoice"),
    ("रिज्यूमे ढूंढो", "search files for रिज्यूमे"),
    ("ruko", "stop"), ("रुको", "stop"), ("band karo", "stop"), ("emergency stop", "stop"),
    ("windows dikhao", "list windows"),
    ("what's on my screen", "analyze screen"),
    ("screen padho", "analyze screen"),
])
def test_to_command(spoken, expected):
    assert to_command(spoken).casefold() == expected.casefold()


def test_commands_that_are_already_canonical_pass_through():
    assert to_command('type text "hello" in notepad') == 'type text "hello" in notepad'
    assert to_command("open folder Downloads") == "open folder Downloads"
    assert to_command("search files for budget") == "search files for budget"


def test_unknown_phrases_are_returned_unchanged_not_guessed():
    assert to_command("make me a sandwich") == "make me a sandwich"
    assert to_command("delete everything") == "delete everything"
    assert to_command("") == ""


def test_stop_word_inside_a_longer_sentence_is_not_a_stop_command():
    assert to_command("stop the video") != "stop"


@pytest.mark.parametrize("text", ["exit voice", "Skyfall exit voice session", "stop listening", "voice band karo",
                                  "go to sleep", "वॉइस बंद करो"])
def test_exit_phrases(text):
    assert is_exit_voice(text)
    assert to_command(text) == EXIT_VOICE_COMMAND


@pytest.mark.parametrize("text", ["Skyfall open notepad", "Skyfall, open notepad", "sky fall open notepad",
                                  "Skyfell open notepad", "skyfal open notepad", "स्काईफॉल open notepad"])
def test_wake_word_variants_are_accepted(text):
    heard, rest = strip_wake_word(text)
    assert heard and rest.casefold() == "open notepad"


@pytest.mark.parametrize("text", ["hello there", "open notepad", "the weather is nice", "skyline drive", ""])
def test_ambient_speech_is_not_a_wake_word(text):
    assert strip_wake_word(text)[0] is False


def test_bare_wake_word_has_empty_remainder():
    assert strip_wake_word("Skyfall.") == (True, "")


@pytest.mark.parametrize("text, expected", [
    ("yes", "yes"), ("Yes please", "yes"), ("haan", "yes"), ("हाँ", "yes"), ("okay", "yes"), ("go ahead", "yes"),
    ("no", "no"), ("nahi", "no"), ("नहीं", "no"), ("don't", "no"),
    ("stop", "stop"), ("ruko", "stop"), ("no stop", "stop"), ("yes but stop", "stop"), ("yes no", "no"),
    ("maybe", "unknown"), ("banana", "unknown"), ("", "unknown"),
])
def test_classify_reply_fails_closed(text, expected):
    assert classify_reply(text) == expected


@pytest.mark.parametrize("text, expected", [
    ("approve four seven", "47"), ("approve 4 7", "47"), ("approve 47", "47"), ("forty seven", "47"),
    ("char saat", "47"), ("approve zero five", "05"), ("मंज़ूर चार सात", "47"),
])
def test_extract_code(text, expected):
    assert extract_code(text) == expected


@pytest.mark.parametrize("text", ["approve four", "approve", "banana"])
def test_extract_code_needs_two_digits(text):
    assert extract_code(text) is None


def test_approve_word():
    assert has_approve_word("approve 47") and has_approve_word("I approve")
    assert not has_approve_word("approval please")
    assert not has_approve_word("yes 47")


@pytest.mark.parametrize("text, maximum, expected", [
    ("two", 5, 2), ("number three", 5, 3), ("2", 5, 2), ("दो", 5, 2), ("cancel", 5, 0), ("no", 5, 0),
    ("seven", 5, None), ("banana", 5, None),
])
def test_extract_choice(text, maximum, expected):
    assert extract_choice(text, maximum) == expected


def test_spoken_summaries_never_read_screen_text_or_folders():
    assert "console" in speakable_summary("analyze_screen", "SECRET OCR TEXT 123456")
    assert "SECRET" not in speakable_summary("analyze_screen_for_app", "SECRET")
    spoken = speakable_summary("open_path", r"Opened C:\Users\me\Private\taxes.pdf")
    assert "taxes.pdf" in spoken and "Private" not in spoken


# ------------------------------------------------------------------ speech output
def test_speaker_speaks_short_clean_text():
    backend = NullBackend()
    speaker = Speaker(backend)
    assert speaker.speak("Hello\x00 world " + "x" * 500)
    assert backend.spoken and len(backend.spoken[0]) <= 300 and "\x00" not in backend.spoken[0]


def test_disabled_speaker_and_hindi_without_a_hindi_voice_stay_silent():
    backend = NullBackend()
    assert Speaker(backend, enabled=False).speak("hi") is False
    assert Speaker(backend).speak("नमस्ते") is False       # NullBackend has no Hindi voice
    assert backend.spoken == []


# ------------------------------------------------------------------ spoken confirmations
class Script:
    """Fake listen(): returns scripted transcripts (or raises scripted errors)."""
    def __init__(self, *items):
        self.items, self.calls = list(items), []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item if isinstance(item, Transcript) else Transcript(item, 0.9)


class FixedRng:
    def __init__(self, value):
        self.value = value

    def randrange(self, _limit):
        return self.value


def interaction(*script, rng=47, retries=2):
    listen = Script(*script)
    ui = VoiceInteraction(Speaker(NullBackend()), listen=listen, say=lambda *_: None, rng=FixedRng(rng), retries=retries)
    return ui, listen


def test_l2_clear_yes_is_accepted_in_english_and_hindi():
    for reply in ("yes", "haan", "Yes, go ahead"):
        assert interaction(reply)[0].confirm(PermissionLevel.L2_CONFIRM, "open_app", "notepad") == "YES"


def test_l2_no_or_stop_cancels():
    for reply in ("no", "nahi", "ruko"):
        assert interaction(reply)[0].confirm(PermissionLevel.L2_CONFIRM, "open_app", "x") == ""


def test_l2_unclear_noisy_or_silent_answers_are_a_no():
    ui, listen = interaction("banana", "mumble", "what")
    assert ui.confirm(PermissionLevel.L2_CONFIRM, "open_app", "x") == ""
    assert len(listen.calls) == 3
    assert interaction(Transcript("yes", 0.2), Transcript("yes", 0.3), Transcript("yes", 0.1))[0] \
        .confirm(PermissionLevel.L2_CONFIRM, "open_app", "x") == ""
    assert interaction(VoiceInputError("nothing"), VoiceInputError("nothing"), VoiceInputError("nothing"))[0] \
        .confirm(PermissionLevel.L2_CONFIRM, "open_app", "x") == ""


def test_l2_recovers_after_a_noisy_first_attempt():
    ui, _ = interaction(Transcript("yes", 0.2), "yes")
    assert ui.confirm(PermissionLevel.L2_CONFIRM, "open_app", "x") == "YES"


def test_l3_is_typed_only_and_never_accepts_spoken_approval():
    ui, listen = interaction("approve four seven")
    assert ui.confirm(PermissionLevel.L3_EXPLICIT, "open_path", "x.exe") == ""
    assert listen.calls == []


@pytest.mark.parametrize("replies", [
    ["yes", "yes", "yes"],                       # a plain yes is never enough
    ["approve 12", "approve 99", "approve 00"],  # wrong code
    ["four seven", "47", "forty seven"],         # right code, no approve word
    ["no"],                                      # explicit refusal
])
def test_l3_rejects_everything_else(replies):
    assert interaction(*replies)[0].confirm(PermissionLevel.L3_EXPLICIT, "open_path", "x.exe") == ""


def test_l3_low_confidence_cannot_approve():
    ui, _ = interaction(Transcript("approve 47", 0.3), Transcript("approve 47", 0.3), Transcript("approve 47", 0.3))
    assert ui.confirm(PermissionLevel.L3_EXPLICIT, "open_path", "x.exe") == ""


def test_l1_needs_no_prompt():
    ui, listen = interaction()
    assert ui.confirm(PermissionLevel.L1_AUTO, "inspect_window", "x") is None
    assert listen.calls == []


def test_choose_file_by_number_and_cancel():
    matches = [r"C:\a\one.txt", r"C:\a\two.txt", r"C:\a\three.txt"]
    assert interaction("two")[0].choose_file(matches) == matches[1]
    assert interaction("cancel")[0].choose_file(matches) is None
    assert interaction("banana", "mumble", "huh")[0].choose_path(matches) is None


def test_microphone_is_handed_over_from_the_stop_watcher_and_back():
    events = []
    ui, _ = interaction("yes")
    ui.watcher = SimpleNamespace(pause=lambda: events.append("pause"), resume=lambda: events.append("resume"))
    ui.confirm(PermissionLevel.L2_CONFIRM, "open_app", "x")
    assert events == ["pause", "resume"]


def test_spoken_text_never_includes_full_paths():
    assert short_target(r"C:\Users\me\Documents\Private\taxes.pdf") == "taxes.pdf"
    assert "Private" not in describe_action("open_path", r"C:\Users\me\Documents\Private\taxes.pdf")
    assert describe_action("click_control_in_app", "Save") == "click the control Save"


# ------------------------------------------------------------------ wake-word session
class Recorder:
    def __init__(self):
        self.spoken = []

    def speak(self, text, **_kw):
        self.spoken.append(text)

    def stop(self):
        self.spoken.append("<purged>")


def test_session_ignores_ambient_speech_and_returns_the_first_wake_word_command():
    listen = Script("what a nice day", VoiceInputError("silence"), Transcript("skyfall open notepad", 0.2),
                    "Skyfall, open Notepad please")
    session = VoiceSession(Recorder(), listen=listen, say=lambda *_: None)
    assert session.next_instruction().casefold() == "open notepad"
    assert listen.items == []


def test_bare_wake_word_asks_yes_then_takes_the_next_utterance_without_wake_word():
    speaker = Recorder()
    session = VoiceSession(speaker, listen=Script("Skyfall", "list windows"), say=lambda *_: None)
    assert session.next_instruction() == "list windows"
    assert speaker.spoken == ["Yes?"]


def test_hindi_command_after_wake_word():
    session = VoiceSession(Recorder(), listen=Script("skyfall notepad kholo"), say=lambda *_: None)
    assert session.next_instruction().casefold() == "open notepad"


def test_exit_phrase_ends_the_session():
    assert VoiceSession(Recorder(), listen=Script("Skyfall exit voice"), say=lambda *_: None).next_instruction() is None
    assert VoiceSession(Recorder(), listen=Script("skyfall stop listening"), say=lambda *_: None).next_instruction() is None


# ------------------------------------------------------------------ stop watcher
class FakeStop:
    def __init__(self):
        self.requested = threading.Event()

    def request_stop(self):
        self.requested.set()


def test_spoken_stop_triggers_the_stop_signal_and_silences_the_speaker():
    stop, speaker = FakeStop(), Recorder()
    listen = Script(VoiceInputError("No speech was detected."), "random chatter", "ruko")
    watcher = StopWatcher(stop, speaker, listen=listen).start()
    assert stop.requested.wait(3)
    watcher.stop()
    assert watcher.fired and "<purged>" in speaker.spoken


def test_low_confidence_stop_is_ignored():
    stop = FakeStop()
    listen = Script(Transcript("stop", 0.05), VoiceInputError("No speech was detected."))
    # After the scripted items run out the fake raises IndexError, which ends the watcher with an error.
    watcher = StopWatcher(stop, None, listen=listen).start()
    time.sleep(0.3)
    watcher.stop()
    assert not stop.requested.is_set()


def _blocking_listen(calls):
    def listen(*, stop_check=None, **_kw):
        calls.append(1)
        for _ in range(500):
            stop_check()
            time.sleep(0.01)
        raise VoiceInputError("No speech was detected.")
    return listen


def test_watcher_shuts_down_promptly_and_pauses_for_the_main_microphone():
    calls = []
    watcher = StopWatcher(FakeStop(), None, listen=_blocking_listen(calls)).start()
    time.sleep(0.1)
    started = time.monotonic()
    watcher.pause()                       # must interrupt the blocked listen quickly
    assert time.monotonic() - started < 1.0
    seen = len(calls)
    time.sleep(0.2)
    assert len(calls) == seen             # nothing listens while paused
    watcher.resume()
    time.sleep(0.2)
    assert len(calls) > seen
    started = time.monotonic()
    watcher.stop()
    assert time.monotonic() - started < 2.0


def test_watcher_gives_up_quietly_when_the_microphone_keeps_failing():
    watcher = StopWatcher(FakeStop(), None, listen=Script(*[VoiceInputError("Microphone capture failed")] * 6)).start()
    deadline = time.monotonic() + 3
    while watcher.error is None and time.monotonic() < deadline:
        time.sleep(0.02)
    watcher.stop()
    assert "Microphone" in (watcher.error or "")


def test_interrupt_is_an_exception_type():
    assert issubclass(_Interrupt, Exception)


# ------------------------------------------------------------------ confidence + model cache
class _FakeSegments:
    def __init__(self, *segments):
        self.segments = segments


def _install_fake_whisper(monkeypatch, segments, created):
    class FakeModel:
        def __init__(self, name, **kwargs):
            created.append((name, kwargs))

        def transcribe(self, audio, **kwargs):
            return iter(segments), SimpleNamespace(language="hi")

    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=FakeModel))
    voice_input._MODEL_CACHE.clear()


def test_confidence_reflects_log_probability_and_language(monkeypatch):
    created = []
    _install_fake_whisper(monkeypatch, [SimpleNamespace(text=" open notepad ", avg_logprob=-0.2, no_speech_prob=0.01)], created)
    result = voice_input.transcribe_detailed(np.ones(3200, dtype=np.float32))
    assert result.text == "open notepad" and result.language == "hi"
    assert 0.75 < result.confidence < 0.85


def test_probably_silence_gets_very_low_confidence(monkeypatch):
    _install_fake_whisper(monkeypatch, [SimpleNamespace(text="thank you", avg_logprob=-0.5, no_speech_prob=0.9)], [])
    assert voice_input.transcribe_detailed(np.ones(3200, dtype=np.float32)).confidence < 0.2


def test_plain_segments_without_scores_fail_closed_but_keep_transcript(monkeypatch):
    _install_fake_whisper(monkeypatch, [SimpleNamespace(text="hello")], [])
    transcript = voice_input.transcribe_detailed(np.ones(3200, dtype=np.float32))
    assert transcript.text == "hello"
    assert transcript.confidence == 0.0


def test_whisper_model_is_loaded_once_and_cuda_is_opt_in(monkeypatch):
    created = []
    _install_fake_whisper(monkeypatch, [SimpleNamespace(text="hi")], created)
    monkeypatch.delenv("SKYFALL_WHISPER_DEVICE", raising=False)
    voice_input.transcribe_detailed(np.ones(3200, dtype=np.float32), model_name="base")
    voice_input.transcribe_detailed(np.ones(3200, dtype=np.float32), model_name="base")
    assert created == [("base", {"device": "cpu", "compute_type": "int8"})]
    monkeypatch.setenv("SKYFALL_WHISPER_DEVICE", "cuda")
    voice_input.transcribe_detailed(np.ones(3200, dtype=np.float32), model_name="base")
    assert created[-1] == ("base", {"device": "cuda", "compute_type": "float16"})
    monkeypatch.setenv("SKYFALL_WHISPER_DEVICE", "rm -rf")
    voice_input.transcribe_detailed(np.ones(3200, dtype=np.float32), model_name="small")
    assert created[-1][1]["device"] == "cpu"


# ------------------------------------------------------------------ regressions found by reading the real code
def test_watcher_survives_many_pauses_even_though_the_recorder_wraps_interrupts():
    """voice_input.record_utterance re-raises ANY stop_check exception as VoiceInputError('Microphone capture failed')."""
    def wrapping_listen(*, stop_check=None, **_kw):
        try:
            for _ in range(500):
                stop_check()
                time.sleep(0.005)
        except Exception as exc:                       # mimic record_utterance's blanket handler
            raise VoiceInputError(f"Microphone capture failed ({type(exc).__name__}).") from exc
        raise VoiceInputError("No speech was detected.")

    watcher = StopWatcher(FakeStop(), None, listen=wrapping_listen).start()
    for _ in range(8):                                 # more than the 5-failure give-up limit
        time.sleep(0.03)
        watcher.pause()
        watcher.resume()
    time.sleep(0.1)
    assert watcher.error is None
    assert watcher._thread.is_alive()
    watcher.stop()


class SlowBackend(NullBackend):
    """Speech that never finishes by itself; records which thread called purge."""
    def __init__(self):
        super().__init__()
        self.purge_threads = []

    def wait(self, timeout_ms=-1):
        time.sleep(timeout_ms / 1000 if timeout_ms > 0 else 0.1)
        return False

    def purge(self):
        self.purge_threads.append(threading.get_ident())


def test_stop_from_another_thread_never_touches_the_speech_engine_but_ends_speech():
    backend = SlowBackend()
    speaker = Speaker(backend)
    threading.Timer(0.25, speaker.stop).start()        # like the stop watcher thread
    started = time.monotonic()
    speaker.speak("a very long sentence")
    assert time.monotonic() - started < 3.0            # ended long before the 15 s limit
    assert backend.purge_threads == [threading.get_ident()]   # purge ran on the owning thread only


def test_stop_on_the_owning_thread_purges_immediately():
    backend = SlowBackend()
    Speaker(backend).stop()
    assert backend.purge_threads == [threading.get_ident()]


def test_watcher_pause_prevents_a_new_capture_until_resumed():
    calls = []
    watcher = StopWatcher(FakeStop(), None, listen=_blocking_listen(calls)).start()
    time.sleep(0.05)
    watcher.pause()
    paused_count = len(calls)
    time.sleep(0.12)
    assert len(calls) == paused_count
    watcher.resume()
    time.sleep(0.12)
    assert len(calls) > paused_count
    watcher.stop()
    assert watcher._thread is not None and not watcher._thread.is_alive()


def test_watcher_stop_verifies_the_worker_has_exited():
    watcher = StopWatcher(FakeStop(), None, listen=_blocking_listen([])).start()
    time.sleep(0.05)
    assert watcher.stop() is True
    assert not watcher._thread.is_alive()


def test_voice_models_use_a_shared_inference_lock():
    assert voice_input._INFERENCE_LOCK is not voice_input._MODEL_LOCK
    assert voice_input._MICROPHONE_LOCK is not voice_input._MODEL_LOCK
