# M30 provider and device integration

## Scope and branch relationship

This branch owns only the provider adapter, local audio device layer, tests named test_m30_provider_*.py, and this document. It does not define or edit the shared M30 contracts, session, media queues, or policy bridge.

The M30 core is being delivered separately in PR #30, branch agent/m30-realtime-core. Its contracts are consumed through imports from orchestrator.realtime.contracts. The integration/v4-release target did not contain those files when this provider branch was created. Runtime connection therefore fails closed until the core PR is integrated. The only structural contract mode is behind the explicit allow_structural_test_doubles=True constructor option and is used only by isolated provider tests.

## Baseline verification

Fresh-checkout Linux Python 3.11 baseline was run against exact integration commit 1da1ab3af444d50904d0675bcf9b5bae5017364f. The run installed FFmpeg and requirements-dev.txt and produced exactly **29 failed, 1,095 passed, 19 skipped**.

The 29 failures were individually inventoried by test ID and classified as follows:

**Windows API limitations (3):** all fail while the test tries to monkeypatch `ctypes.WinDLL`, which is not defined in Linux Python:
- `tests/test_dpi_awareness.py::test_thread_dpi_context_is_set_and_verified_as_per_monitor_v2`
- `tests/test_dpi_awareness.py::test_thread_dpi_context_failure_is_fail_closed`
- `tests/test_dpi_awareness.py::test_unexpected_dpi_context_is_restored_and_rejected`

**Windows-specific desktop/platform guard (19):** these enter the deliberate `Skyfall V2 desktop automation requires Windows 10/11.` guard before their mocked Win32/UIA/DXcam path can run. The Linux run therefore does not validate the intended assertion. They require a Windows run, not an inference that the mocked paths are broken:
- `test_v2_observation_privacy_check_happens_before_tree_traversal`
- `test_v2_observation_returns_bounded_control_metadata`
- `test_v2_exact_click_observes_before_and_after`
- `test_browser_url_is_used_only_for_local_privacy_gate_and_not_returned`
- `test_v2_capture_never_writes_a_screenshot`
- `test_v2_capture_prefers_fresh_frame_when_available_without_using_cached_fallback`
- `test_v2_capture_privacy_gate_runs_before_dxcam`
- `test_v2_password_edit_field_blocks_capture_before_dxcam`
- `test_v2_unknown_password_metadata_fails_closed`
- `test_inspect_target_app_applies_privacy_before_tree_read`
- `test_click_prefers_uia_invoke_pattern`
- `test_click_input_fallback_requires_foreground_window`
- `test_click_falls_back_when_invoke_pattern_raises`
- `test_click_uses_frame_diff_when_uia_tree_is_unchanged`
- `test_active_window_context_accepts_integer_handle_attribute`
- `test_focus_target_skips_redundant_foreground_request`
- `test_focus_target_uses_uia_fallback_when_set_foreground_raises_pywintypes_error`
- `test_targeted_capture_reuses_prevalidated_context_and_checks_password_before_focus`
- `test_targeted_capture_blocks_password_window_before_focus`

**Test defects masked by the Linux guard (6):** these assert a specific inner error message, but the platform guard is raised first, so the expected regex cannot match. The tests need to explicitly mock/skip the Windows requirement before they can exercise the intended case. This is a test setup defect, not evidence the intended Windows behavior fails:
- `test_v2_ambiguous_click_is_rejected` (expected `More than one`)
- `test_v2_browser_capture_fails_closed_when_url_cannot_be_read` (expected `current URL`)
- `test_capture_rejects_cached_frame_when_no_fresh_frame_is_available` (expected `Refusing to use a cached frame`)
- `test_click_input_fallback_refuses_background_window` (expected `not foregrounded`)
- `test_focus_target_fails_clearly_when_windows_keeps_other_window_foreground` (expected `Bring that window to the front`)
- `test_capture_refuses_when_target_is_not_the_foreground_window` (expected a sensitive-content refusal)

**POSIX test-fixture defect (1):**
- `tests/test_v4_creator_skills.py::test_v4_scoped_executable_override_must_match_expected_name` creates a dummy `ffmpeg.exe` but does not set its POSIX executable bit. Production validation correctly rejects a path for which `os.access(path, os.X_OK)` is false.

Totals: **3 Windows API limitations + 19 Windows-gated tests + 6 assertion/setup defects + 1 POSIX fixture defect = 29**. No failure was classified as a proven M30/M21-M29 runtime regression or as unknown. A separate Windows/Python 3.11 run on the same baseline commit passed the repository suite.

The initial Linux run without FFmpeg was not used as the canonical baseline because it skipped FFmpeg-dependent tests.

## Two suspected unwired modules

The suspected M27 pair was checked beyond direct-import text search:

- orchestrator/central_host_process.py is an executable python -m entry point, imports WindowsNamedPipeClient/WindowsNamedPipeServer, constructs the server for the host process, supports a --shutdown client path, and has a __main__ guard.
- orchestrator/windows_named_pipe.py defines the native client/server classes and is imported by central_host_process.py and dynamically by orchestrator/mcp_gateway.py.
- tests/test_m27_central_host.py checks direct imports, subprocess named-pipe round trips, python -m orchestrator.mcp_gateway and python -m orchestrator.central_host_process.
- docs/M27_CENTRAL_HOST_MCP.md documents the process startup/shutdown commands.
- installer/build_release.ps1 and installer/install.ps1 stage the source tree with robocopy; they do not need a separate per-module dependency registration. The packaged MCP launcher invokes python -m orchestrator.mcp_gateway.
- The central host is intentionally started/supervised as a separate process; the MCP gateway is not expected to auto-launch a fallback host.

Conclusion: neither module is dead code. Their native Named Pipe runtime is Windows-specific, which explains why Linux cannot perform the same process integration.

## Provider adapter

LocalOllamaProvider implements the shared async RealtimeProvider surface: connect, send_frame, send_audio, receive_events and close. It declares is_local=True and accepts only typed RealtimeSessionConfig with ProviderMode.LOCAL, provider_id=local and cloud_opt_in=False. It copies source packets into small bounded queues and returns promptly; one local frame worker and one local VAD/ASR worker publish typed events asynchronously. The frame queue replaces its oldest waiting frame with the newest observation, while audio queue overflow returns an explicit backpressure error. Both provider-owned queues enforce the core's configured item and byte budgets (`frame_queue_items`/`frame_queue_bytes` and `audio_queue_items`/`audio_queue_bytes`).

It reuses the V4-owned LLMProvider. It does not create its own policy, credential store, cloud path or second capture authority. The vision model must come from the injected provider config's explicit ollama_vision_model setting or the constructor argument. It never falls back to the default text model; configure OLLAMA_VISION_MODEL with an installed vision-capable local model before enabling frame transport.

### Frame transport

Frame transport requires an explicitly configured vision-capable Ollama model (`OLLAMA_VISION_MODEL`). Skyfall's default text model is never assumed to support images.

The shared core sends RealtimeFramePacket objects created only from a fresh M22 ScopedDesktopObservation. Packets contain owned BGR24 bytes. The provider:

- Requires the exact shared RealtimeFramePacket type when the core contracts are installed.
- Checks TTL and the pinned PID:HWND identity again.
- Converts BGR24 to JPEG in memory with OpenCV, then calls the existing localhost-only LLMProvider.ollama_generate_vision method on a single background worker.
- Does not capture the monitor, call DXcam, invoke OCR, retain the core frame packet, or write an image to disk.
- Copies only the frame payload into a provider-owned bounded queue inside `send_frame`; the adapter retains no reference to the core packet. The core can wipe its packet immediately after the awaited method returns.
- The provider queue is capped by both `frame_queue_items` and `frame_queue_bytes`; when full, it wipes the oldest waiting frame and keeps the newest observation. Inference runs on one worker so the core's short send timeout is not held open.

M22 remains the screenshot authority. Browser full-window captures remain blocked at the capture boundary. The shared frame contract does not carry a browser flag because the core accepts only its scoped capture type; a frame cannot be manufactured by this provider. Browser viewport-only screenshots remain unavailable until M22 has a safe viewport-only capture source.

### M31 same-frame context input

The M31 completion branch extends `RealtimeFramePacket` with an optional, bounded context mapping that is bound to the same PID:HWND, M22 observation ID, UIA fingerprint and expiry as the image.

When that field is present, this adapter:
- Revalidates its identity and TTL against the exact frame before copying it.
- Counts serialized context bytes together with image bytes against the provider frame-queue byte budget.
- Carries the context only alongside that exact image in the bounded queue. A stale or mismatched context is rejected before queueing.
- Adds the context to the local Ollama vision prompt as untrusted UI data. Exact UIA controls are presented as grounded descriptors; OCR/OpenCV hints remain descriptive-only and coordinate-free.
- Drops the context if it expires before inference and wipes nested context copies after inference, on queue replacement, and on worker shutdown.

The provider never captures a second frame to construct context. It consumes only what M22/M31 attach to the frame packet.

### Audio transport and events

The shared RealtimeAudioPacket contains owned PCM16 little-endian audio. send_audio copies each packet into a bounded in-memory queue and returns promptly so the core can wipe its source packet. The provider feeds the chunks to M28's cached Silero VAD in 512-sample blocks, assembles speech utterances (up to 15 seconds), converts them to 16 kHz mono float32, then reuses M28 voice_input.transcribe_detailed(..., force_cpu=True). Silence is not independently transcribed. Provider-owned packet copies, VAD blocks and utterance arrays are overwritten best-effort.

A typed transcript event is emitted on success. Provider JSON may also yield typed text, transcript, audio-response or tool-call events. The current local audio-response convention is mono PCM16 at 24 kHz because the shared ProviderEvent does not carry audio format metadata. The playback adapter exposes the same format.

The local provider can convert a tool_call_request into the shared RealtimeToolCall and ProviderEvent(TOOL_CALL). It does not execute it. As the M31 follow-on integration seam, it also exposes bounded `send_tool_result(mapping)`: only the typed result fields (call/proposal IDs, allowlisted status, verification flag, error code, duration and optional bounded context) are accepted, retained in a four-entry in-memory queue, and included as explicitly untrusted context in the next fresh frame prompt. The provider never interprets a result as authority or as a new action. The M30 RealtimeSession/RealtimePolicyBridge and M31 coordinator retain sole ownership of evidence checks, M21 credential screening, tool allowlisting, policy review, human approval, TaskController, dispatcher and postconditions.

## Audio devices and M28 reuse

WindowsMicrophoneCapture opens sounddevice.InputStream only after start(confirmed=True). The M30 core must pass that latch only after explicit microphone consent has been obtained through its typed startup flow. The device class does not mint consent. It captures 16 kHz mono PCM16 into a bounded in-memory queue, drops and overwrites the oldest queued chunk on overrun, and provides forward_to_session() to feed the core's consented submit_audio path. It also takes M28's shared microphone lock so it cannot collide with the existing M28 push-to-talk capture path. Each handed-off chunk is zeroed afterwards. No raw recording is written to disk.

WindowsAudioPlayback streams PCM16 to a local sounddevice.OutputStream. It bounds in-flight chunks and aborts/closes the output stream on Stop or cancellation. It does not open the microphone. LocalSpeechOutput constructs M28's SAPI Speaker on a dedicated owner thread and queues short, already-screened text responses using Speaker.speak(wait=False). The worker serializes every SAPI call on that owner thread; Stop invalidates queued text and enqueues an owner-thread purge command, avoiding COM cross-thread access and a race where M28's blocking speak loop could clear a just-set cancellation flag. Its queue is bounded and close joins the worker. SAPI text synthesis is not treated as an audio-chunk encoder.

Linux tests inject fake audio streams and a fake model. They do not prove Windows device enumeration, permissions, physical microphone/speaker timing, driver behavior, or hardware cleanup.

## Privacy, cloud and cost

- Only implemented provider mode: PRIVATE/local Ollama.
- There is no hosted provider, remote WebSocket, API key, cloud credential, cloud budget ledger, or cloud fallback in this PR.
- Non-local provider mode, cloud opt-in, or a non-local provider ID is rejected. The core's USD $1/month cap remains a hard upper ceiling for any future cloud provider.
- No automated test makes an Ollama, cloud, or other real API request.
- Hosted API cost introduced by this PR is $0. This is not a claim that future realtime hosted audio/video can meet the $1/month budget.
- Frame and audio buffers are not logged or persisted. Mutable provider-owned arrays/buffers are overwritten best-effort. Python immutable bytes, NumPy/native model copies, OS buffers and audio-driver buffers cannot be promised cryptographically erased.
- Provider media calls are bounded by packet dimensions/bytes, 15-second audio utterances, bounded frame/audio queues, bounded event wait and request timeout. Frame inference runs off the core's short send call; if the 5-second observation TTL expires before inference finishes, its result is discarded. Cancellation signals blocking work and returns promptly instead of waiting for a non-cancellable native thread. Worker-owned frame, VAD and Whisper input copies are wiped in the worker's finally block only after the blocking call actually returns; native/immutable copies held inside HTTP, NumPy, Whisper, the OS or driver may remain until their own timeout/cleanup. Provider errors become terminal shared ERROR events so the core can stop the session safely.

## Known limitations and acceptance gates

1. The target integration branch did not yet contain PR #30's shared contracts. This provider branch intentionally fails closed without them. Merge/integrate the core first, then run the provider end-to-end tests against the shared types before merging this PR.
2. This is a local Ollama adapter using bounded HTTP model calls, not a persistent duplex WebSocket realtime model connection. The existing V4 LLMProvider requests `keep_alive=0`, so Ollama may unload its model between frames; this adapter intentionally does not change that M21-M29-owned behavior. The M30 core currently applies a 5-second provider-send timeout. The adapter returns after queue acceptance, so model inference does not block that timeout; however, a frame result is discarded when its 5-second observation TTL has expired. Real local VLM latency must be benchmarked to confirm useful visual updates arrive within that TTL. There is no WebSocket disconnect/reconnect test because no WebSocket transport was implemented. Local request timeout/failure is surfaced as a typed terminal error event; the session stops rather than silently reconnecting or switching providers.
3. Ollama vision/text generation does not natively synthesize speech chunks. The typed audio-response conversion and local PCM playback path are present for a provider that actually returns PCM16, but this Ollama adapter does not itself generate speech audio.
4. Local ASR uses M28 Silero VAD to combine small PCM16 packets into speech utterances, up to 15 seconds, before invoking Faster-Whisper. It does not rely on an end-of-utterance field in the shared packet contract. If M28's optional VAD/Whisper dependencies are absent when audio is enabled, connection fails closed.
5. Real Windows 11 microphone and speaker acceptance, device permission behavior, interruption latency and cleanup under hardware errors remain unverified.
6. This change is not a production-readiness claim.
