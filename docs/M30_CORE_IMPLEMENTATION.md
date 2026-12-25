# M30 realtime core and provider interface

**Status:** core implementation in draft PR #30. This document describes the integration contract; it is not a production-readiness claim.

## Ownership split

The M30 core owns:
- Session configuration and single-use lifecycle.
- Explicit session, microphone and cloud consent checks.
- Exact-window binding for incoming frames.
- Bounded, in-memory media queues and payload wiping.
- Frame/audio packet TTL and size validation.
- Provider event validation.
- M21 credential-pattern screening on provider text and tool-call arguments.
- Conversion of model tool calls into evidence-bound V4 proposals requiring the existing ApprovalReviewManager.

The provider/device implementation owns:
- Provider SDK/WebSocket implementation.
- Frame encoding and wire-format conversion.
- Microphone/speaker device capture and playback.
- Device selection and recovery.
- Provider-specific reconnect policy.
- Accurate provider usage/cost reporting.

Provider code must not own a second task state machine, policy gate, approval ledger, desktop dispatcher, or screen-capture implementation.

## Python interface

Import the contracts from orchestrator.realtime:

- RealtimeSessionConfig
- RealtimeFramePacket
- RealtimeAudioPacket
- ProviderEvent
- ProviderEventKind
- RealtimeToolCall
- RealtimeSession

A provider adapter implements the async protocol in orchestrator.realtime.contracts.RealtimeProvider:

- is_local: bool
- async connect(config)
- async send_frame(packet)
- async send_audio(packet)
- receive_events() returning an async iterator of ProviderEvent
- async close()

send_frame receives packed BGR24 pixels with dimensions and exact observation provenance. The adapter encodes/compresses them for its provider. send_audio receives signed PCM16 little-endian audio, sample rate and channel count. Both methods must finish consuming packet payloads before returning and must not retain packet or memoryview references after the awaited call. Provider tool-call arguments are bounded flat scalar JSON only; nested mutable structures are rejected. The core overwrites packet-owned mutable buffers after transmission.

ProviderEvent supports:
- TEXT_DELTA: bounded provider text delta.
- TRANSCRIPT: bounded transcription text.
- AUDIO_RESPONSE: one owned mutable PCM16 little-endian audio chunk with explicit sample-rate and channel metadata, wiped after the output callback returns. The host callback must copy it into a separately owned bounded playback buffer before returning; it must not enqueue the event's mutable buffer by reference.
- TOOL_CALL: a typed RealtimeToolCall.
- USAGE: provider-reported incremental Decimal cost.
- ERROR / CLOSED: terminal provider conditions.

Provider event text and tool-call arguments are screened with the existing M21 contains_credential_material tripwire before they are surfaced or reviewed. Do not log event contents or packet payloads.

## Session startup and consent

The host UI must collect typed consent before calling start():

- confirmation="YES" starts the session.
- When audio_enabled=True, also pass audio_consent="I AUTHORIZE MICROPHONE STREAMING FOR THIS SESSION".
- Cloud mode additionally requires cloud_consent="I AUTHORIZE CLOUD STREAMING FOR THIS SESSION".

These strings are contract checks, not a substitute for a trustworthy consent UI. The host must ensure they came from the intended typed user interaction, never from model-generated text or voice. Consent applies to the session; it is not a permanent OS microphone permission.

Audio is disabled by default. Device adapters must not open a microphone before start succeeds and the host has confirmed microphone use.

The default configuration is local/PRIVATE. No local-to-cloud fallback is allowed.

## Cloud restriction

Cloud mode is not enabled by default and requires all of the following:
- provider_mode=ProviderMode.CLOUD and cloud_opt_in=True.
- Explicit typed cloud consent at session start.
- A provider that declares is_local=False.
- A persistent budget guard that atomically reserves the per-session cap under the monthly cap (never above USD 1.00), records usage against the unique session ID, and settles/releases the unused reservation when the session closes.
- A trusted cloud_frame_authorizer supplied by the host.
- When microphone streaming is enabled, a separate trusted cloud_audio_authorizer supplied by the host.

The cloud frame authorizer must be a host-owned privacy decision made before the frame is copied into the outbound queue. It must reject any frame whose content has not been positively established as non-sensitive and allowed for cloud transmission. It must not blur or heuristically guess around sensitive content. Without this authorizer, cloud frame submission is blocked. The current M22 browser full-window capture restriction remains unchanged.

Cloud microphone streaming is blocked unless the host authorizes each audio packet as non-sensitive before it enters the cloud-bound queue. Audio screening must occur locally before the provider sees the bytes; a user-level cloud opt-in alone is not enough to prove a particular utterance is safe to transmit.

The provider adapter must emit usage events frequently enough for the budget guard to halt a session before exceeding the reserved amount. Reservation and accounting must survive process restarts in the host implementation. The core itself does not persist a billing database.

## Frame and audio submission

Screen frames enter only through RealtimeSession.submit_scoped_frame(ScopedDesktopObservation), using M28's existing make_scoped_frame_capture and LiveFrameLoop via orchestrator.realtime.m28_bridge:
- LiveFrameLoop invokes its on_change callback synchronously and releases the ScopedDesktopObservation as soon as the callback returns. Use the provided make_m28_change_callback(session, event_loop) helper. It submits to the M30 event loop and waits for the queue-copy result before returning; it never fire-and-forgets the frame.
- Run the synchronous M28 observation loop on a worker thread, not on the M30 asyncio event-loop thread. For example: capture the running loop, build the callback, then await asyncio.to_thread(voice_session.run_live_observation, target=..., on_change=callback). Do not call run_coroutine_threadsafe(...).result() from the event-loop thread itself.
- The voice session's active TaskController must be the same TaskController used by the M30 RealtimeSession so M28's stop check and M30's lifecycle guard observe the same cancellation/pause/takeover state.
- The handoff has a bounded timeout; on timeout it cancels the coroutine and waits for its cancellation/finally path to complete before returning to M28. The M30 frame-submit path explicitly wipes the owned packet if it is cancelled while waiting to enter the frame queue.
- Exact configured PID:HWND identity is required.
- The observation must be fresh and contain a frame.
- The payload must be contiguous uint8 BGR data and stay within the configured byte cap.
- The frame is copied into a mutable bytearray in memory; no screenshot file is written.
- Queue overflow drops and wipes the oldest video frame to prefer recent context.
- Expired frames are discarded and wiped before send.

Audio enters through submit_audio() only after audio was configured and separately consented:
- In cloud mode, each packet must additionally pass the trusted host cloud_audio_authorizer; otherwise the packet is wiped and blocked.
- Signed PCM16 little-endian only.
- Packet size, sample rate and channel count are bounded.
- Audio queue overflow backpressures; it does not silently drop arbitrary speech chunks.
- Pending audio is wiped when the session stops.

The session is single-use, capped at 120 frames and 60 seconds by default. Stop cancels the linked active task, closes queues, wipes pending buffers, cancels workers and closes the provider. In-flight packet buffers are wiped in each sender's finally block.

## Tool-call authority boundary

Provider tool calls are untrusted requests. The current fixed tool schema is:
- skyfall_inspect_window: {"target":"pinned"} only.
- skyfall_click_control: {"target_label":"<exact UIA label>"} only.
- skyfall_type_text: {"target_label":"<exact UIA label>","text":"<bounded text>"} only; the trusted host factory must stage the text through SessionVault and put only the sv1 reference in ActionProposal.params.
- skyfall_press_key: {"key":"<bounded key name>"} only.
- skyfall_scroll: {"target_label":"<exact UIA label>","direction":"up|down","amount":1..5} only.

Arguments are flat scalar JSON; nested objects/arrays and extra keys are rejected. The proposal factory cannot change the requested action or target. The bridge:
1. Enforces the fixed tool-name and exact argument schemas.
2. Rejects replayed call IDs and calls after the per-session cap.
3. Screens arguments and proposal metadata with M21 credential detection.
4. Requires a fresh DesktopObservation.
5. Calls trusted host code to build an ActionProposal.
6. Verifies proposal evidence matches the current observation/window/fingerprint.
7. Registers the proposal with the existing ApprovalReviewManager and requests review.

It does not create approvals, consume approval receipts, dispatch desktop input, or verify outcomes. The existing V4 PolicyGate, approval manager, TaskController, dispatcher and postcondition verifier remain authoritative. The proposal factory is trusted host code and must stage any sensitive text through the existing M21 SessionVault contract; raw model-supplied text must never be treated as a secret reference.

## Current limitations

- No provider or device adapter is included in this core PR.
- No persistent realtime model connection is usable until a provider/device PR integrates against these contracts.
- No default local realtime model backend is claimed.
- Cloud frame streaming remains blocked unless the host provides the non-sensitive-frame authorization callback and persistent budget guard.
- The session core does not include UI consent surfaces or a durable usage ledger.
- Cloud microphone streaming depends on a host-side non-sensitive-audio authorizer; no generic speech redaction or audio DLP is claimed.
- Windows microphone, speaker, DPI, target-laptop and real provider acceptance have not been demonstrated by this PR.
