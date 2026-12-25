# M28: Voice and live interaction

M28 adds an opt-in local voice frontend to the V4 hybrid runtime. It reuses the existing V4 SafetyGate, TaskController, approval manager, bounded task loop and exact-HWND capture contracts. It does not create a parallel desktop executor or approval authority.

## Voice session

```python
from orchestrator.voice_live import HybridVoiceSession

session = HybridVoiceSession(
    safety_gate=existing_v4_safety_gate,
    runtime_factory=build_runtime_for_objective,
)

# Typed local consent is required before the microphone is opened.
session.start(confirmation="YES")
try:
    session.run_forever(max_tasks=20)
finally:
    session.close()
```

The default wake word is `skyfall`. Speech is captured and transcribed locally; the optional audio stack is installed separately with `pip install -r requirements-voice.txt`. Voice inference is forced to CPU so it does not compete with a GPU-backed vision model. No audio recording is written to disk by the voice-input pipeline.

Ambient speech without the wake word is ignored. English, Hindi and Hinglish command normalization uses the existing deterministic voice normalizer. A direct Stop phrase (including Hindi `ruko`) closes an idle session or signals cancellation through the active V4 TaskController. Stop is recognized both as a standalone phrase and after the wake word (for example, `Skyfall ruko`).

## Approval boundary

- Starting microphone access requires explicit typed `YES` through the configured V4 SafetyGate.
- L2 may use a spoken yes/no confirmation, bound to the current V4 proposal and observation through the existing approval manager.
- L3 cannot be approved by speech. An optional typed approval callback is accepted only when it returns a real typed-channel `ApprovalDecision` for the exact proposal and L3 risk level.
- L4 remains blocked by the existing V4 policy. Voice is not an alternative permission gate.
- The active StopWatcher uses the CPU voice path and fails closed after repeated microphone failures.
- Closing the session interrupts an in-progress microphone read through its stop callback.

## Bounded live observation

`LiveFrameLoop` samples privacy-gated captures for one exact HWND. It is bounded to at most 120 frames and 60 seconds per run, uses the existing `FrameGate` only to classify frame changes, and releases the scoped frame immediately after the synchronous `on_change` callback returns. The frame gate is an optimization, not action evidence or authorization.

A running voice session can expose that operation with `run_live_observation(target="hwnd:...", on_change=...)`. Run it on a worker thread when it must overlap the command listener. The loop checks the session shutdown and active TaskController between capture/poll operations; Stop or task cancellation therefore interrupts the observation loop. The caller's callback must finish processing before it returns because the frame is zeroed/released immediately afterwards. Do not retain the frame, upload it, or use it as proof for an action.

## Verification

Focused M28 tests are in `tests/test_m28_voice_live.py`. They use fake microphone, runtime, watcher and captured frames, so they do not claim physical microphone, speaker, UIA, HWND or live Windows desktop acceptance.

Run:

```powershell
python -m pytest -q tests/test_m28_voice_live.py tests/test_v3_voice.py tests/test_voice_input.py
python -m pytest -q -rs
python -m pytest -q -rs
```

Physical microphone calibration and interactive desktop acceptance remain a separate operational check. They are not a software implementation test.
