"""Async bridges to M28 local Faster-Whisper and streaming Silero VAD."""
from __future__ import annotations

import asyncio


class M28StreamingVAD:
    """Reuse M28's cached local Silero model to segment external PCM16 chunks.

    This class does not open a microphone. The device adapter owns capture and
    supplies 512-sample float32 mono blocks. Only utterances marked by Silero
    are forwarded to M28 Whisper, so silence and tiny callback blocks are never
    transcribed independently.
    """

    def __init__(self, *, sample_rate: int = 16_000, silence_ms: int = 800):
        if sample_rate != 16_000:
            raise ValueError("M28 streaming VAD requires 16 kHz audio.")
        if type(silence_ms) is not int or not 250 <= silence_ms <= 3000:
            raise ValueError("Silence duration must be between 250 and 3000 ms.")
        try:
            import torch
            from silero_vad import VADIterator, load_silero_vad
            from voice_input import _INFERENCE_LOCK, _cached
        except Exception as exc:
            raise RuntimeError(
                "M28 streaming VAD requires requirements-voice.txt."
            ) from exc
        torch.set_num_threads(1)
        model = _cached(("silero", id(load_silero_vad)), load_silero_vad)
        self._torch = torch
        self._lock = _INFERENCE_LOCK
        self._iterator = VADIterator(
            model,
            sampling_rate=sample_rate,
            threshold=0.5,
            min_silence_duration_ms=silence_ms,
            speech_pad_ms=160,
        )

    def feed(self, block):
        """Process exactly one 512-sample float32 mono block."""
        import numpy as np
        if not isinstance(block, np.ndarray) or block.dtype != np.float32 or block.shape != (512,):
            raise ValueError("M28 VAD expects one 512-sample float32 block.")
        tensor = self._torch.from_numpy(block)
        with self._lock:
            return self._iterator(tensor)

    def reset(self) -> None:
        with self._lock:
            self._iterator.reset_states()


async def transcribe_local(samples, *, sample_rate=16_000):
    """Run M28 Faster-Whisper locally on CPU; caller owns and wipes samples."""
    if sample_rate != 16_000:
        raise ValueError("M28 local ASR requires 16 kHz mono audio.")
    from voice_input import transcribe_detailed
    return await asyncio.to_thread(transcribe_detailed, samples, force_cpu=True)


__all__ = ["M28StreamingVAD", "transcribe_local"]
