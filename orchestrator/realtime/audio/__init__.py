"""Local, opt-in M30 audio device adapters."""
from .capture import AudioCaptureError, WindowsMicrophoneCapture
from .playback import AudioPlaybackError, WindowsAudioPlayback
from .speech import LocalSpeechOutput, SpeechOutputError
from .transcription import M28StreamingVAD, transcribe_local

__all__ = [
    "AudioCaptureError", "AudioPlaybackError", "SpeechOutputError",
    "LocalSpeechOutput", "WindowsAudioPlayback",
    "WindowsMicrophoneCapture", "M28StreamingVAD", "transcribe_local",
]
