"""Local push-to-talk voice input for Skyfall.

Audio is captured in memory, segmented with Silero VAD, and transcribed with
Faster-Whisper on CPU. No audio is written to disk and no cloud API is used.
"""
from __future__ import annotations

import math
import os
import queue
import threading
import time
from dataclasses import dataclass

import numpy as np


class VoiceInputError(RuntimeError):
    """Raised when local voice capture or transcription cannot complete."""


@dataclass(frozen=True)
class Transcript:
    """A local transcription plus how sure the model was. Audio is never kept."""
    text: str
    confidence: float = 0.0       # 0..1; unknown confidence must fail closed
    language: str = ""


_MODEL_CACHE = {}
_MODEL_LOCK = threading.Lock()
# The physical microphone and stateful local inference models are single-owner resources.
_MICROPHONE_LOCK = threading.Lock()
_INFERENCE_LOCK = threading.RLock()


def _cached(key, factory):
    """Load heavy models once per process (Whisper/Silero take seconds to initialise)."""
    with _MODEL_LOCK:
        if key not in _MODEL_CACHE:
            _MODEL_CACHE[key] = factory()
        return _MODEL_CACHE[key]


def _whisper_runtime(*, force_cpu: bool = False):
    """CPU/int8 by default; force_cpu prevents voice competing with GPU-bound VLM work."""
    if type(force_cpu) is not bool:
        raise VoiceInputError("force_cpu must be a boolean.")
    if force_cpu:
        return "cpu", "int8"
    device = (os.getenv("SKYFALL_WHISPER_DEVICE") or "cpu").strip().casefold()
    if device not in {"cpu", "cuda"}:
        device = "cpu"
    return device, ("float16" if device == "cuda" else "int8")


def _record_utterance_unlocked(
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
        vad_model = _cached(("silero", id(load_silero_vad)), load_silero_vad)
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
                    with _INFERENCE_LOCK:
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


def record_utterance(
    *,
    stop_check=None,
    sample_rate: int = 16000,
    max_seconds: float = 15.0,
    silence_seconds: float = 1.0,
):
    """Acquire exclusive microphone ownership for a single recording."""
    if not _MICROPHONE_LOCK.acquire(timeout=10.0):
        raise VoiceInputError("The microphone is already in use by another Skyfall voice task.")
    try:
        return _record_utterance_unlocked(
            stop_check=stop_check,
            sample_rate=sample_rate,
            max_seconds=max_seconds,
            silence_seconds=silence_seconds,
        )
    finally:
        _MICROPHONE_LOCK.release()


def transcribe_detailed(audio, *, model_name: str | None = None, language: str | None = None,
                        force_cpu: bool = False) -> Transcript:
    """Transcribe in-memory float32 audio locally and report a confidence score."""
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
    device, compute = _whisper_runtime(force_cpu=force_cpu)
    language = language or (os.getenv("SKYFALL_VOICE_LANGUAGE") or "").strip() or None
    try:
        with _INFERENCE_LOCK:
            model = _cached(
                ("whisper", id(WhisperModel), selected_model, device, compute),
                lambda: WhisperModel(selected_model, device=device, compute_type=compute),
            )
            segments, info = model.transcribe(
                samples,
                language=language,
                beam_size=1,
                vad_filter=False,
                condition_on_previous_text=False,
            )
            pieces, logprobs = [], []
            for segment in segments:
                text = segment.text.strip()
                if not text:
                    continue
                pieces.append(text)
                logprob = getattr(segment, "avg_logprob", None)
                no_speech = getattr(segment, "no_speech_prob", 0.0) or 0.0
                if isinstance(logprob, (int, float)):
                    # A segment the model thinks is probably silence is heavily down-weighted.
                    logprobs.append(float(logprob) - 2.0 * float(no_speech))
    except Exception as exc:
        raise VoiceInputError(
            f"Local speech transcription failed ({type(exc).__name__}). "
            "Check that the selected Whisper model is available."
        ) from exc

    cleaned = " ".join(" ".join(pieces).split())
    if not cleaned:
        raise VoiceInputError("Speech was captured, but no words could be transcribed.")
    confidence = 0.0
    if logprobs:
        confidence = max(0.0, min(1.0, math.exp(sum(logprobs) / len(logprobs))))
    return Transcript(cleaned, round(confidence, 3), str(getattr(info, "language", "") or ""))


def transcribe_audio(audio, *, model_name: str | None = None, language: str | None = None,
                     force_cpu: bool = False) -> str:
    """Transcribe in-memory audio; force_cpu avoids GPU contention with VLM work."""
    return transcribe_detailed(
        audio, model_name=model_name, language=language, force_cpu=force_cpu
    ).text


def listen_detailed(*, stop_check=None, language: str | None = None, model_name: str | None = None,
                    max_seconds: float = 15.0, silence_seconds: float = 1.0,
                    force_cpu: bool = False) -> Transcript:
    """Capture one utterance locally; force_cpu avoids contention with GPU-bound work."""
    audio = record_utterance(stop_check=stop_check, max_seconds=max_seconds, silence_seconds=silence_seconds)
    try:
        return transcribe_detailed(
            audio, model_name=model_name, language=language, force_cpu=force_cpu
        )
    finally:
        del audio


def listen_and_transcribe(*, stop_check=None, language: str | None = None) -> str:
    """Capture one utterance and transcribe it locally; never persist the audio."""
    audio = record_utterance(stop_check=stop_check)
    try:
        return transcribe_audio(audio, language=language)
    finally:
        del audio
