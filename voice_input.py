"""Local push-to-talk voice input for Skyfall.

Audio is captured in memory, segmented with Silero VAD, and transcribed with
Faster-Whisper on CPU. No audio is written to disk and no cloud API is used.
"""
from __future__ import annotations

import os
import queue
import time

import numpy as np


class VoiceInputError(RuntimeError):
    """Raised when local voice capture or transcription cannot complete."""


def record_utterance(
    *,
    stop_check=None,
    sample_rate: int = 16000,
    max_seconds: float = 15.0,
    silence_seconds: float = 1.0,
):
    """Record one speech segment, stopping after Silero detects trailing silence."""
    try:
        import sounddevice as sd
        import torch
        from silero_vad import load_silero_vad, VADIterator
    except Exception as exc:
        raise VoiceInputError(
            "Voice dependencies are missing. Install requirements-voice.txt first."
        ) from exc

    if sample_rate != 16000:
        raise VoiceInputError("The local Silero voice pipeline currently requires 16 kHz audio.")
    if not 2 <= float(max_seconds) <= 60:
        raise VoiceInputError("Maximum recording duration must be between 2 and 60 seconds.")

    try:
        torch.set_num_threads(1)
        vad_model = load_silero_vad()
        vad = VADIterator(
            vad_model,
            sampling_rate=sample_rate,
            threshold=0.5,
            min_silence_duration_ms=int(max(250, min(3000, silence_seconds * 1000))),
            speech_pad_ms=160,
        )
    except Exception as exc:
        raise VoiceInputError(f"Could not initialize local Silero VAD ({type(exc).__name__}).") from exc

    chunks = queue.Queue()
    block_size = 512

    def callback(indata, frames, time_info, status):
        if status:
            # Device overflow/underflow is surfaced as a capture failure below.
            chunks.put(("status", str(status)))
        chunks.put(("audio", np.asarray(indata[:, 0], dtype=np.float32).copy()))

    captured = []
    speech_started = False
    started_at = time.monotonic()
    max_blocks = int(max_seconds * sample_rate / block_size) + 2

    try:
        with sd.InputStream(
            samplerate=sample_rate,
            channels=1,
            dtype="float32",
            blocksize=block_size,
            callback=callback,
        ):
            for _ in range(max_blocks):
                if stop_check:
                    stop_check()
                try:
                    kind, payload = chunks.get(timeout=0.25)
                except queue.Empty:
                    if time.monotonic() - started_at >= max_seconds:
                        break
                    continue
                if kind == "status":
                    raise VoiceInputError("Microphone reported an audio stream error.")
                tensor = torch.from_numpy(payload)
                try:
                    event = vad(tensor)
                except Exception as exc:
                    raise VoiceInputError(
                        f"Silero VAD failed while processing microphone audio ({type(exc).__name__})."
                    ) from exc
                if event and "start" in event:
                    speech_started = True
                if speech_started:
                    captured.append(payload)
                if event and "end" in event:
                    break
                if time.monotonic() - started_at >= max_seconds:
                    break
    except VoiceInputError:
        raise
    except Exception as exc:
        raise VoiceInputError(f"Microphone capture failed ({type(exc).__name__}).") from exc

    if not speech_started or not captured:
        raise VoiceInputError("No speech was detected. Try again closer to the microphone.")
    audio = np.concatenate(captured).astype(np.float32, copy=False)
    if audio.size < int(sample_rate * 0.2):
        raise VoiceInputError("The detected speech was too short to transcribe.")
    return audio


def transcribe_audio(audio, *, model_name: str | None = None, language: str | None = None) -> str:
    """Transcribe an in-memory float32 audio array using local Faster-Whisper."""
    if audio is None:
        raise VoiceInputError("No audio was provided.")
    samples = np.asarray(audio, dtype=np.float32).reshape(-1)
    if samples.size == 0:
        raise VoiceInputError("No audio was provided.")

    try:
        from faster_whisper import WhisperModel
    except Exception as exc:
        raise VoiceInputError(
            "Faster-Whisper is missing. Install requirements-voice.txt first."
        ) from exc

    selected_model = model_name or os.getenv("SKYFALL_WHISPER_MODEL", "base")
    try:
        model = WhisperModel(selected_model, device="cpu", compute_type="int8")
        segments, _info = model.transcribe(
            samples,
            language=language or None,
            beam_size=1,
            vad_filter=False,
            condition_on_previous_text=False,
        )
        text = " ".join(segment.text.strip() for segment in segments if segment.text.strip())
    except Exception as exc:
        raise VoiceInputError(
            f"Local speech transcription failed ({type(exc).__name__}). "
            "Check that the selected Whisper model is available."
        ) from exc

    cleaned = " ".join(text.split())
    if not cleaned:
        raise VoiceInputError("Speech was captured, but no words could be transcribed.")
    return cleaned


def listen_and_transcribe(*, stop_check=None, language: str | None = None) -> str:
    """Capture one utterance and transcribe it locally; never persist the audio."""
    audio = record_utterance(stop_check=stop_check)
    try:
        return transcribe_audio(audio, language=language)
    finally:
        del audio
