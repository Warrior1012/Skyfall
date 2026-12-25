# M31 and M32 — Realtime context and safe operator loop

**M31 completion branch:** agent/m31-context-pipeline  
**M31 base:** agent/m31-m32-realtime-operator  
**M30 base:** agent/m30-realtime-core  
**Status:** M31 same-frame context pipeline implemented on a dependent branch; hosted Windows validation and M33 host composition are tracked separately.

This document defines two follow-on software milestones that were not previously present in the M21–M29 tracker. They intentionally build on M30 and do not implement provider SDK/WebSocket or OS audio devices.

## M31 — Grounded realtime context and evidence fusion

M31 is implemented in orchestrator/realtime/context.py.

The RealtimeContextBuilder consumes:
- One fresh M22 DesktopObservation.
- Optionally, one M24 SomSnapshot produced from that exact observation ID and PID:HWND scope.

It returns a short-lived RealtimeContextSnapshot:
- Unique, visible, enabled, non-sensitive UIA controls only.
- Exact supported action labels and operation types; no automation IDs.
- M24 OCR/OpenCV hints as separate non-actionable metadata.
- OCR hint labels are omitted by default. An explicit include_ocr_labels=True is required to include locally screened labels.
- No screenshots, pixel arrays, raw bounds, browser URL metadata, or history are stored.
- Credential-like labels are omitted using the M21 pattern tripwire.
- A digest binds the context to the exact observation and optional SOM fingerprint.
- TTL and PID:HWND identity are checked at creation, retrieval, and prompt serialization.

RealtimeContextCache holds one context only. Replacing it discards the prior reference; window/observation/fingerprint mismatch and expiry fail closed.

### M31 live same-frame pipeline

The initial M31 builder/cache were not enough on their own: merely having a context builder did not put context into the live provider prompt. The completion branch closes that gap.

The live data path is now:

1. M28 produces one M22 `ScopedDesktopObservation` containing the exact privacy-gated UIA observation, read-only BGR crop, coordinate transform, capture time and pinned PID:HWND.
2. `build_scoped_som_snapshot()` runs the existing local OCR and OpenCV geometry functions on that same scoped frame. It does not recapture the screen. Because M22 intentionally withholds desktop bounds from UIA elements, this generated M24 snapshot contains descriptive OCR/geometry hints only; the original M22 UIA elements remain the actionable authority.
3. `RealtimeContextBuilder` fuses those M22 controls and M24 hints into a digest-bound M31 snapshot. If an M24 snapshot includes UIA candidates, every actionable M22 control must have one exact, non-ambiguous M24 match. A visual-only SOM snapshot adds hints without invalidating M22 UIA controls. A mismatch never silently falls back to M22-only controls when M24 did supply UIA candidates.
4. The M28 callback publishes the exact snapshot to the one-entry `RealtimeContextCache`, then synchronously hands that same snapshot and scoped frame to M30. The handoff waits until M30 has copied the frame and context into bounded owned memory before M28 releases the crop.
5. M30's `RealtimeFramePacket` owns a bounded JSON copy of the matching M31 context. It checks the exact observation ID, PID:HWND, UIA fingerprint and expiry. Packet wipe clears both pixel bytes and the context copy.
6. The local Ollama provider validates the frame/context identity again, includes the bounded context in its prompt as **untrusted UI data**, never elevates OCR/OpenCV hints to actions or coordinates, and wipes its provider-owned context copy when the frame request finishes or is dropped.
7. M32 read-only inspection can reuse only the cached context whose observation ID/fingerprint exactly matches the observation being returned. Stop invalidates the cache.

If context derivation fails, M28 can still submit the independently approved frame without M31 context. It never recaptures, never reuses a context from a different observation, and never lets weak visual hints authorize input.

### M31 cloud context gate

Cloud frame pixels and UIA/OCR text are separate privacy surfaces. M30's existing `cloud_frame_authorizer` still decides whether the image may be sent. In addition, `cloud_context_authorizer` must separately approve serialization of UIA/OCR context. If this second gate is missing or denies, the frame may still proceed when the frame gate approves it, but the M31 text context is omitted. Typed cloud consent alone does not authorize visible UI text export.

The M31 context packet is bounded to 32 KiB in the M30 frame contract; the actual per-session packet queue byte accounting includes both pixels and context. No context or frame is persisted to disk.

For external/cloud prompt use, prompt_payload(external=True, external_authorizer=...) requires a trusted host-side callback. A user cloud opt-in alone is not sufficient to export context labels. The M21 scanner is heuristic and is not a general PII/DLP engine; physical and application-level protected-content handling remains owned by M22.

Visual hints never become actionable because a model selects them. Only exact UIA-backed controls can be represented as executable candidates.

## M32 — Approval, dispatch, verification and tool feedback

M32 is implemented in orchestrator/realtime/operator.py.

CoordinatedRealtimePolicyBridge subclasses the M30 review-only bridge. It retains a bounded one-shot host reference to each reviewed proposal so the execution stage can retrieve exactly the proposal whose digests and evidence were reviewed. A proposal is removed from this bridge store when consumed, expired, or when realtime Stop clears the pending store. Any associated M21 secret handle is discarded on review failure, evidence mismatch, expiry, denied/deferred/blocked/DRY_RUN/coordinator exit, task cancellation, or after the local dispatcher consumes it. The raw media and tool arguments are not added to the provider-facing review object.

RealtimeActionCoordinator then:
1. Receives the redacted M30 ToolCallReview.
2. Retrieves the exact retained ActionProposal once.
3. Rechecks the task controller, fresh observation, exact PID:HWND identity and proposal fingerprint.
4. Obtains a human decision through a trusted host callback whenever V4 risk requires it.
5. Records the decision through the existing ApprovalReviewManager.
6. Re-observes after the approval dialog and rejects the action if evidence changed while the dialog was open.
7. Dispatches through the existing HybridActionDispatcher.
8. Relies on M25 typed postcondition verification; it never treats a successful backend return alone as proof.
9. Sends a bounded result to the provider adapter.

The dispatcher, approval manager, policy gate and task controller must be the exact shared V4 objects. There is no second policy engine, approval database, dispatcher or retry loop.

### Executable tool surface

M32 deliberately restricts its realtime bridge to:
- skyfall_inspect_window: read-only pinned-window inspection. It returns an M31 context packet and does not call the OS dispatcher. V4 must classify the operation as L1_AUTO.
- skyfall_click_control: only Button, Hyperlink and MenuItem UIA targets supported by the existing V4 PolicyGate and postcondition resolver.
- skyfall_type_text: only an exact substring of the original user objective, targeted at a safe UIA Edit. Text is placed in M21 SessionVault and the proposal carries only the sv1: reference.

skyfall_press_key and skyfall_scroll are intentionally not enabled in the M32 coordinator. The current V4 focus/scroll verification contracts do not provide a strong enough end-to-end target and postcondition guarantee for those operations. Do not enable them by editing only the tool allowlist.

### Approval behavior

- DRY_RUN returns simulated; it sends no OS input.
- LIVE requires a configured approval handler for human-review actions.
- L2 may use a trusted typed or voice approval callback, subject to the existing V4 approval rules.
- L3 uses the exact APPROVE typed confirmation through VisibleStopControl; voice cannot approve L3.
- No approval, denied approval, stale evidence, user Stop, or failed policy result never dispatches input.
- A dispatched action with an uncertain outcome is not retried. The result reports outcome_unknown and requires the existing V4 human reconciliation workflow.

make_visible_stop_approval_handler() adapts the current VisibleStopControl dialog. For text-entry proposals, the host must pass the proposal factory's capability-bound preview helper as secret_preview_resolver (for example, make_visible_stop_approval_handler(stop_control, secret_preview_resolver=proposal_factory.preview_text)). This uses SessionVault.peek_for_local_sink() under the named windows_host.text_entry capability, displays the exact text locally to the user, and leaves the one-time secret in the vault for the authorized dispatcher sink. If no safe preview can be produced, L3 text entry is blocked. The preview is never added to provider results or durable approval metadata.

### Provider feedback contract

RealtimeActionCoordinator calls the supplied result_sink with a mapping containing:
- call_id
- proposal_id
- status
- verified
- error_code
- duration_ms
- optional M31 context

The result excludes raw text-entry values, screenshots, coordinates, OCR text unless explicitly enabled in M31, and backend output. For a CLOUD provider, a context snapshot is serialized only when the supplied external-context authorizer approves it. Otherwise the context is dropped and the status-only result is still delivered.

The provider/device adapter should pass its send_tool_result method as result_sink.

## Host composition

The host must first build the existing Windows hybrid runtime and its M21/M22/M25 controls. Use the exact same runtime.controller, runtime.approvals, and runtime.dispatcher when calling build_realtime_operator.

The proposal_factory should be built with build_realtime_proposal_factory(objective=..., safety_gate=runtime.safety_gate, secret_vault=runtime.secret_vault). The observer must be the same privacy-gated host observer used by the hybrid runtime. The host must not construct a second TaskController or ApprovalReviewManager.

For LIVE use, start the existing Windows input hooks and visible Stop control, then pass make_visible_stop_approval_handler(stop_control, secret_preview_resolver=proposal_factory.preview_text) as approval_handler. The M21 preview capability is host-local and is mandatory for L3 text entry; omitted/failed preview blocks the approval dialog. The provider adapter supplies its async send_tool_result as the result_sink.

The M28 synchronous live-observation loop remains on a worker thread and uses make_m28_change_callback; M31 consumes typed observations/SOM snapshots and does not start a second capture path.

## Remaining integration and acceptance

- M30 provider/device PR must implement its real provider transport and media devices against the M30 packet/event contracts.
- The provider adapter must expose a bounded send_tool_result(mapping) operation and feed received tool calls into the existing M30 event stream.
- The M33 Windows host must connect its M28 frame loop using the M31 same-frame context provider/publisher, pass the exact V4 observer/cache and configure the separate M31 cloud-context authorizer.
- A host composition must supply a persistent budget guard and trusted per-frame/per-audio cloud privacy authorizers for CLOUD mode.
- Run the focused M31/M32 and M30 regression tests, then the full Windows/Python 3.11 suite.
- Test on the target Windows laptop for actual UIA behavior, hooks, microphone/speaker, Stop/takeover, frame timing and RTX 3050 resource use. Hosted CI is not physical acceptance.

No production-readiness or full multimodal operator claim is made by this implementation branch alone.
