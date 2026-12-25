# M33 and M34 — Realtime Windows host and durable cloud budget

**Branch:** agent/m33-m34-host-budget  
**Base:** agent/m31-context-pipeline (M31 completion PR #34)  
**Status:** dependent feature branch. It does not merge or replace PRs #30, #31, #32 or #34.

These milestones close two gaps left by the M30–M32 interfaces: a supervised host composition and a persistent implementation of the monthly spend guard.

## M33 — Supervised Windows realtime host

Implemented in orchestrator/realtime/windows_host.py as WindowsRealtimeHost.

The host receives, rather than recreates, the existing V4 HybridRuntime. The privacy-gated observer passed into build_v4_hybrid_runtime is retained as runtime.observer; the host uses that exact callable. Supplying a different observer is rejected, so M33 cannot quietly replace the M22 privacy-gated capture boundary. At construction it verifies:
- The exact same TaskController is owned by the runtime and HybridActionDispatcher.
- Dispatcher and ApprovalReviewManager are the same objects already used by V4.
- Both share the identical V4 PolicyGate.
- M21 SessionVault is present.
- M28 capture HWND matches the PID:HWND target in RealtimeSessionConfig.
- A privacy-gated observer and a provider with a bounded `send_tool_result` method are supplied. A trusted custom result sink may override the provider method.

No second action controller, policy engine, approval ledger, capture implementation or dispatcher is constructed.

### Startup ordering

The host's start() takes typed consent values that must originate from the host's real user interface. The order is:

1. In LIVE mode, start Windows physical-input takeover hooks and the existing visible Stop/approval control. Both must report success.
2. Start the M30 RealtimeSession, which verifies typed consent and reserves cloud spend before provider connection.
3. Only after M30 startup succeeds, open the microphone adapter with confirmed=True.
4. Forward audio packets into M30 with the adapter's bounded copy/wipe behavior.
5. Run M28's existing exact-HWND LiveFrameLoop on asyncio.to_thread. Its synchronous callback builds M24 OCR/OpenCV hints from the exact scoped M22 frame, fuses them with M22 UIA through M31, publishes the observation-bound context cache, then uses make_m28_change_callback() to wait for M30's queue-copy completion before M28 releases the scoped frame.
6. M30 applies its separate cloud-context authorizer before attaching UIA/OCR text to a cloud frame packet. The frame pixel gate and context export gate are independent.
7. Route provider audio responses to the bounded speaker adapter; route screened text/transcript events to the host's text callback and optional local speech output.
8. Route M32's sanitized result mapping through the host's injected result sink or the provider's bounded `send_tool_result` method.

A provider/device adapter is injected. The host does not import or start a specific provider SDK or audio device at import time.

### Stop and failure

Explicit host Stop:
- Clears unconsumed M32 proposals and associated M21 secret handles.
- Stops the M30 session/provider and settles any M34 budget reservation.
- Cancels the M28 frame worker and microphone forwarding task.
- Closes microphone and speaker adapters.
- Stops optional local speech output.
- Closes VisibleStopControl and removes physical input hooks.
- Clears remaining M21 SessionVault contents.

A V4 task cancellation, provider failure, duration limit, or frame-loop failure also causes host resource cleanup. The host is single-use; create a new host and session for a later task.

### Provider tool-result path

PR #31's `LocalOllamaProvider` implements a bounded `send_tool_result(mapping)` method. M33 uses it automatically when no explicit trusted result sink is injected. It validates the allowlisted call/proposal/status envelope, stores a bounded sanitized representation, and includes those reviewed outcomes as untrusted context in the next fresh local frame prompt. It never routes a provider result directly into an action dispatcher and never treats a previous outcome as authorization.

This is a bounded next-frame continuation path, not a duplex/WebSocket conversation channel: the local model sees the tool outcome on its next fresh frame inference. A cloud provider must implement its own equivalent provider-owned continuation and accounting behavior. If a provider has no bounded `send_tool_result` method and no explicit sink is supplied, host construction fails closed.

### Host usage shape

The host should be composed only after the V4 Windows runtime, visible Stop control, M30 provider and device adapters are available:

- Build the V4 Windows HybridRuntime once; its observer is retained by the runtime and must not be recreated with weaker capture rules.
- Configure RealtimeSessionConfig with the exact PID:HWND, LOCAL by default, audio disabled by default, 60-second/120-frame bounds and the USD 1.00 monthly ceiling.
- Construct VisibleStopControl using runtime.controller for LIVE mode.
- Pass the same runtime, provider and M21 SessionVault into WindowsRealtimeHost; the exact V4 observer is read from the runtime and cannot be replaced.
- Use PR #31's bounded provider `send_tool_result` method or provide an explicit trusted result sink.
- Call start(confirmation="YES") only after the real typed consent UI has returned the exact consent tokens required by M30.

Cloud mode additionally requires M34's durable budget guard, typed cloud consent, a trusted per-frame privacy authorizer, a separate trusted UIA/OCR `cloud_context_authorizer`, and (when audio is enabled) a separate trusted per-audio-packet authorizer. M33 does not make cloud mode available by itself.

## M34 — Persistent SQLite realtime monthly budget guard

Implemented in orchestrator/realtime/budget.py as SQLiteRealtimeBudgetGuard.

It satisfies the M30 RealtimeBudgetGuard protocol:
- reserve_session(session_id, provider_id, monthly_cap_usd, session_cap_usd)
- record_usage(session_id, provider_id, cost_usd)
- close_session(session_id, provider_id)

### Accounting rules

- An explicit SQLite file path is required; the in-memory database mode is rejected.
- The ledger stores only opaque session/provider identifiers, UTC month, caps, actual cost, reserved allowance and lifecycle status. It never stores media, prompts, transcripts, UI labels, tool arguments or API keys.
- Monetary values are stored as Decimal text, not binary floating-point.
- Every write uses BEGIN IMMEDIATE so concurrent processes cannot both reserve the same remainder.
- The configured monthly cap must be positive and cannot exceed USD 1.00.
- The monthly cap may be tightened during a month but can never be raised above the first/lowest cap recorded for that month.
- A tightened lower cap is persisted even when already-authorized active reservations temporarily exceed it. New sessions are blocked immediately; each active session's next provider usage event is checked against the tighter cap and causes a fail-closed stop if committed spend still exceeds it. Actual reported spend is retained and unused reservation is released.
- Reservation initially counts the entire per-session cap as committed.
- Each incremental usage event moves value from the reservation into actual spend. The monthly projection includes both actual spend and the session's remaining reservation, so it does not free monthly allowance while the session is still active.
- close_session releases unused reservation but retains all actual provider-reported spend.
- Provider usage exceeding the per-session or monthly budget is still recorded as actual spend, the session is marked limit_exceeded, unused reservation is released, and record_usage returns False so M30 must stop.
- UTC month rollover uses separate monthly ledgers. A December reservation is not reused in January.

### Process crash and recovery

Active reservations survive a process crash/restart. They are not automatically expired because the guard cannot safely infer that a provider session stopped merely because its host process disappeared.

After checking that the corresponding provider session is actually stopped, an operator/host recovery path may call release_abandoned_session(..., confirmed_stopped=True). A false or omitted confirmation cannot release an orphaned reservation. This keeps crash recovery conservative and auditable without storing media or user content.

month_summary() and session_summary() expose only budget/accounting metadata.

## Tests and acceptance boundaries

tests/test_m33_m34_realtime_host_budget.py covers:
- Concurrent reservations against a shared SQLite file.
- A tightened monthly cap that is below active reservations; it persists the lower cap, blocks new sessions and stops overcommitted sessions on their next usage report.
- Monthly projection that retains both actual spend and each session's remaining reservation.
- M30 provider USAGE events that persist actual cost, and stop the M30 session when an overrun is reported.
- Monthly cap tightening, per-session overruns and exact USD accounting.
- Restart persistence, explicit orphan recovery and UTC month rollover.
- M30 cloud-session reservation and settlement using the concrete SQLite guard.
- M33 provider-before-microphone startup ordering and Stop cleanup.
- M33 rejection of missing/split V4 PolicyGate and SafetyGate, mismatched LIVE UserInputMonitor, and attempts to replace the exact retained V4 observer.
- Allowlisted provider feedback and audio/text output callbacks.

Hosted Windows/Python 3.11 run #51849615081 passed on rebased head `0a39eb8ff14012b05e7a82be38fbb88e425690fe`:
- M31/M32: **21 passed**
- M31 same-frame context pipeline: **10 passed**
- M30 core: **40 passed**
- M33/M34 host and budget: **24 passed**
- Full repository suite: **1,219 passed, 19 skipped**
- `pip check`: **No broken requirements found**

The three added M33 host integration tests verify the default provider-owned result sink, M31 context publication from the M28 live frame loop, and the separate cloud UI-context authorizer.

Hosted CI uses fake providers/devices. It is not physical Windows 11 microphone/speaker acceptance. The current LocalOllamaProvider tool-result continuation gap remains open. Target laptop frame timing, hardware audio, RTX 3050 resource use, Stop takeover and real provider continuation still require physical integration acceptance.

No production-readiness claim is made by M33/M34 alone.
