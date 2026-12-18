import sys
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest

import router
import voice_input


def test_voice_command_routes_to_local_voice_input():
    assert router.route_instruction("voice") == {
        "action": "voice_input",
        "args": {},
    }


def test_transcribe_audio_uses_local_cpu_int8(monkeypatch):
    observed = {}

    class FakeModel:
        def __init__(self, name, **kwargs):
            observed["name"] = name
            observed["init"] = kwargs

        def transcribe(self, audio, **kwargs):
            observed["audio"] = audio
            observed["transcribe"] = kwargs
            return iter([SimpleNamespace(text=" open Notepad ")]), SimpleNamespace()

    monkeypatch.setitem(
        sys.modules,
        "faster_whisper",
        SimpleNamespace(WhisperModel=FakeModel),
    )
    result = voice_input.transcribe_audio(
        np.ones(3200, dtype=np.float32), model_name="tiny", language="en"
    )

    assert result == "open Notepad"
    assert observed["name"] == "tiny"
    assert observed["init"] == {"device": "cpu", "compute_type": "int8"}
    assert observed["transcribe"]["beam_size"] == 1
    assert observed["transcribe"]["vad_filter"] is False


def test_transcribe_audio_rejects_empty_audio():
    with pytest.raises(voice_input.VoiceInputError, match="No audio"):
        voice_input.transcribe_audio(np.array([], dtype=np.float32))


def test_transcribe_audio_rejects_empty_transcript(monkeypatch):
    class FakeModel:
        def __init__(self, *_args, **_kwargs):
            pass

        def transcribe(self, *_args, **_kwargs):
            return iter([]), SimpleNamespace()

    monkeypatch.setitem(
        sys.modules,
        "faster_whisper",
        SimpleNamespace(WhisperModel=FakeModel),
    )
    with pytest.raises(voice_input.VoiceInputError, match="no words"):
        voice_input.transcribe_audio(np.ones(3200, dtype=np.float32))
