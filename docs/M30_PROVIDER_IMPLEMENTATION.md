# M30 provider and device integration

## Scope and baseline

This branch changes only the provider/audio packages, tests named test_m30_provider_*.py, and this document. It does not define or edit the M30 core contracts, session, queues, or policy bridge.

The M30 core branch was not populated when this provider work began. Therefore, the provider uses injected packet readers and an injected event factory. These are integration seams, not replacement packet/event classes. The core must provide readers that validate its exact typed packet classes before returning the descriptor fields documented below.

The baseline commit is 1da1ab3af444d50904d0675bcf9b5bae5017364f on integration/v4-release. Linux x86_64 / Python 3.11 with FFmpeg installed reproduced exactly 29 failed, 1,095 passed, 19 skipped in a fresh GitHub Actions checkout. Classifications:
- 3 DPI-awareness failures: tests call ctypes.WinDLL and native thread DPI APIs that exist only on Windows.
- 25 legacy V2 desktop failures: code reaches the deliberate Windows 10/11 platform guard before mocked Win32 calls; several expected-message assertions fail because this earlier guard wins. These are platform-specific tests that require Windows execution; the Linux result does not establish the mocked paths pass on Windows.
- 1 V4 creator executable test defect: the test creates a dummy ffmpeg.exe but does not set the POSIX executable bit. The production check at creator_common.py:189-190 correctly rejects a non-executable file.
- No baseline failure is a proven M30 or M21-M29 runtime regression. The separate Windows/Python 3.11 baseline on the same commit passed.

The preliminary run without FFmpeg was discarded as the canonical baseline because FFmpeg-dependent tests were skipped.

## Existing module wiring audit

The two suspected modules were the M27 process/transport pair:
- orchestrator/central_host_process.py is a python -m entry point, imports and starts WindowsNamedPipeServer, creates WindowsNamedPipeClient for --shutdown, and has a __main__ guard.
- orchestrator/windows_named_pipe.py defines the native client/server. orchestrator/mcp_gateway.py dynamically imports WindowsNamedPipeClient. M27 tests exercise direct imports, real subprocess clients, python -m orchestrator.mcp_gateway and python -m orchestrator.central_host_process. M27 docs document startup/shutdown. Packaging scripts stage the full source tree with robocopy, and installer detection recognizes the Central Host process name.
They are wired, packaged and tested on Windows. Their native runtime being unavailable on Linux is not evidence that they are dead code.

## Provider adapter

LocalOllamaProvider provides async connect, send_frame, send_audio, receive_events and close methods. It owns a logical persistent session with separate bounded frame and audio queues. Its model requests use the existing V4 LLMProvider; connect itself makes no network request.

The core must supply:
- frame_packet_reader(packet): validates the exact M30 core frame packet and returns approved=True, is_browser=False, image_bytes, monotonic expires_at, and release().
- audio_packet_reader(packet): validates the exact M30 core audio packet and returns approved=True, float PCM samples, sample_rate, channels=1, is_final, monotonic expires_at, and release().
- event_factory: core-owned builders named text, transcript, audio_chunk, tool_call_request, and error. They must return the actual shared typed events.

The frame reader must accept only packets created from the M22 capture path and a fresh ScopedDesktopObservation. It must not call desktop_automation.capture_screen, DXcam, OCR, or any independent capture API. Browser screenshots must stay blocked until a safe, identity-bound viewport-only boundary exists. This provider additionally refuses descriptors marked browser, unapproved, stale, or malformed, and releases the packet on success/failure/overflow. The frame size is limited to 2 MiB.

Audio queue inputs are copied to bounded in-memory float32 buffers and the original core packet is released immediately. Each utterance is limited to 15 seconds. The default transcriber reuses M28 voice_input.transcribe_detailed with force_cpu=True. Transcription is local and no recording is written to disk. App-owned arrays are overwritten best-effort.

Provider model responses are converted by the event factory. Plain text becomes a text event; supported typed JSON records can produce text, transcript, audio_chunk or tool_call_request events. Audio response chunks are bounded base64 float32 PCM. Tool-call output is only a proposal event. No desktop dispatcher, input injection, arbitrary shell or TaskController execution method exists in the provider package. PolicyGate, approval, dispatch and postcondition verification stay in the core.

## Audio device integration

WindowsMicrophoneCapture opens sounddevice.InputStream only after start(confirmed=True). The core may pass this latch only after explicit user consent through its own safety/policy flow. This local latch is not an authorization mechanism by itself. Capture is 16 kHz mono float32, uses a bounded queue, drops and overwrites old queued audio on overflow, and wakes a waiting receiver on close.

WindowsAudioPlayback streams float32 PCM to a local sounddevice.OutputStream. It bounds in-flight chunks and aborts/closes the output stream on Stop or task cancellation. It does not open a microphone. Existing M28 SAPI Speaker remains available for local text-to-speech; SAPI text synthesis is not treated as an incoming provider PCM-chunk API.

Linux tests inject deterministic fake streams. They do not prove Windows device enumeration, privacy prompts, physical microphone, speaker, timing, driver or device cleanup behavior.

## Privacy, cloud and cost

- Only implemented mode: PRIVATE plus loopback Ollama.
- No hosted adapter, remote WebSocket, user API key, cloud credential storage, cloud fallback or API spend is introduced.
- connect rejects non-PRIVATE modes, other providers, hosted mode and cloud-enabled mode.
- No automated test sends a real API request.
- Project hosted API cost from this change is $0 because no hosted provider exists. This does not establish that a future hosted realtime audio/video session can fit the USD $1/month limit.
- Frame/audio data are never logged or written to disk by these modules. Python, NumPy, Ollama, OS and driver copies cannot be promised cryptographically erased.
- Queue capacities, request timeouts, image size, audio chunk size and utterance duration are bounded.
- The adapter does not silently fall back to cloud. A local request failure is surfaced as a typed error event; the logical session remains open for a later explicit request.

## Known limitations and acceptance gates

1. Exact M30 core contracts were unavailable during this implementation. The core owner must review and supply the typed packet readers and event factory, then run end-to-end integration tests before merge.
2. This is one local Ollama HTTP adapter, not a persistent WebSocket realtime model connection. WebSocket reconnect is not applicable. Tests exercise a failed local request followed by a successful independent request; no request is automatically replayed.
3. Ollama text/vision generation does not natively provide speech audio chunks. The event bridge and local PCM playback accept typed audio responses for integration, but native provider-generated speech streaming is not implemented.
4. Actual Windows microphone/speaker startup, permissions, timing, interruptions and driver cleanup require physical Windows 11 acceptance.
5. M22 browser full-window screenshot denial remains unchanged. No browser screenshot or OCR bypass is present.
6. The core remains solely responsible for observation freshness, evidence validation, PolicyGate, risk classification, human approval, TaskController, dispatch and postcondition verification.
7. This implementation is not a production-readiness claim.
