"""Local, opt-in M30 audio device adapters."""
from .capture import AudioCaptureError, WindowsMicrophoneCapture
from .playback import AudioPlaybackError, WindowsAudioPlayback
from .transcription import transcribe_local

__all__ = [
    "AudioCaptureError", "AudioPlaybackError", "WindowsAudioPlayback",
    "WindowsMicrophoneCapture", "transcribe_local",
]
