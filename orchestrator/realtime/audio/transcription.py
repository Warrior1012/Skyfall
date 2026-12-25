"""Async bridge to M28 local Faster-Whisper transcription."""
from __future__ import annotations

import asyncio


async def transcribe_local(samples, *, sample_rate=16_000):
    if sample_rate != 16_000:
        raise ValueError("M28 local ASR requires 16 kHz mono audio.")
    from voice_input import transcribe_detailed
    return await asyncio.to_thread(transcribe_detailed, samples, force_cpu=True)


__all__ = ["transcribe_local"]
