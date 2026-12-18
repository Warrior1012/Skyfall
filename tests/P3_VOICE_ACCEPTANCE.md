# P3 local voice acceptance

This is an opt-in manual test for a real Windows microphone. It is separate from the normal mocked unit-test suite.

## 1. Install the optional dependencies

From the repository root, in the active Python 3.11 virtual environment:

```powershell
python -m pip install -r requirements-voice.txt
python -m pip check
```

Use a working default microphone and keep the environment quiet for the first test. The default Whisper model is `base`; the first run may download and cache model weights.

To select a smaller/faster model:

```powershell
$env:SKYFALL_WHISPER_MODEL = "tiny"
```

## 2. Start Skyfall

```powershell
python agent.py
```

At the `You >` prompt, enter:

```text
voice
```

Skyfall must ask for L2 confirmation. Type `YES` only if you intend to activate the microphone for one utterance.

## 3. Safe test phrase

Say a harmless supported command such as:

> Open Notepad.

Expected behavior:

1. Skyfall captures one utterance from the default microphone.
2. Silero VAD detects speech and stops after trailing silence.
3. Faster-Whisper transcribes locally on CPU.
4. Skyfall prints the transcript.
5. The transcript is routed through the same deterministic command router as typed text.
6. The normal permission checks run before any desktop action.

If Notepad launch is resolved and allowed, it should open. If the transcript is ambiguous or unsupported, Skyfall must reject it rather than guessing.

## 4. Privacy checks

- Do not speak passwords, OTPs, banking details, or other secrets during testing.
- The voice module should not create audio files.
- Audio is held in memory and discarded after transcription.
- No cloud speech API should be called.
- The optional Whisper model cache contains model weights, not recordings.

## 5. Failure cases to test

- Deny confirmation: no microphone stream should start.
- Disconnect/disable the microphone: Skyfall should show a bounded error and return to the CLI.
- Say nothing: it should report that no speech was detected.
- Speak an unsupported request: it should print the transcript and execute nothing.
- Press the configured stop hotkey during capture: capture should stop at a cooperative checkpoint.

## 6. Current limitations

This is push-to-talk command dictation. It does not provide wake-word detection, continuous listening, speech output/TTS, interruptible streaming transcription, or a general LLM planner. CPU latency depends on the selected Whisper model and machine.
