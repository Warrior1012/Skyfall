# Skyfall V4 implementation status

**Last updated:** 2026-12-25  
**Tracking branch:** `v4-hybrid-runtime`  
**Review:** [Draft PR #17](https://github.com/Warrior1012/Skyfall/pull/17), targeting `v4-foundation`  
**Release state:** Development only. This checklist tracks implementation, not physical acceptance.

This is the working source of truth for the M21–M29 backlog. Status is based on the code present on the tracking branch, not on the architecture specification alone.

## Status legend

- **PARTIAL** — meaningful code exists, but the milestone's complete scope is not integrated.
- **NOT STARTED** — the milestone's main deliverable is not implemented as a usable integrated feature.
- **COMPLETE** — all implementation deliverables are present and reviewed. This does not automatically mean physical acceptance has passed.

M25 — Safe desktop interaction is marked COMPLETE on its implementation branch; all other milestone statuses remain as listed.

## Milestone tracker

| Milestone | Status | Existing implementation | Remaining implementation |
|---|---|---|---|
| M21 — Authority and sensitive-data unification | **PARTIAL** | Hybrid task loop, `ApprovalReviewManager` and LIVE dispatcher share the V4 session `PolicyGate`; DAG/hybrid approvals use schema-v3 `v4_approval_receipts`; sensitive DAG inputs and inherited-sensitive outputs are represented by SessionVault `SecretParamRef` handles, consumed by per-skill capabilities; history omits sensitive outputs and scrubs legacy sensitive output JSON; MCP approval preview is redacted. | Complete exhaustive secret-flow audit across every skill/logger/artifact/preview; add persisted-schema migration tests for historical secret-taint changes; verify cancellation/resume and physical buffer cleanup; run full Windows CI and target-laptop acceptance. Python string/sink copies cannot be guaranteed zeroized. |
| M22 — Scoped perception and capture | **PARTIAL** | New typed `CaptureRequest`/`ScopedDesktopObservation` API is integrated into `visual_perception.analyze_screen()`; privacy-gated UIA runs before/after capture; frame capture is pinned to exact HWND and PID/title/UIA fingerprint; capture refuses to activate another window; frames are memory-only, read-only and explicitly zero-filled on release; existing frame gate/OCR/OpenCV/SOM pipeline uses the verified transform. | Validate capture metadata and privacy behavior against real Win11 multi-monitor/DPI configurations; cover browser URL privacy and password Edit redaction on every backend; add end-to-end drift/foreground-change tests; complete target-laptop acceptance. No weak visual candidate may become actionable. |
| M23 — Local vision and model lifecycle | **PARTIAL** | Optional local Ollama VLM selector; single-slot GPU lease abstraction; optional NVIDIA-SMI free-VRAM probe; VLM off by default. | Implement explicit model load/unload/readiness lifecycle; model exclusivity across planner and VLM; measured VRAM budget; CPU fallback policy; cancellation-safe unload; `vram_epoch` and mandatory fresh observation after model transitions. |
| M24 — Semantic grounding | **PARTIAL** | UIA-first Set-of-Mark candidates; numbered in-memory overlay; observation/fingerprint-bound candidate IDs; OCR and geometry hints; VLM can select only a current UIA-backed candidate. | Complete read-only locate/annotate APIs; improve candidate merge and ambiguity handling; support safe weak-UIA visual targets only through a separate calibrated and policy-approved backend; never make OCR/geometry boxes directly actionable. |
| M25 — Safe desktop interaction | **COMPLETE** | Exact UIA click; explicit text entry to eligible non-password Edit controls; L2/L3 typed approval; visible Stop, input monitoring, takeover and typed postcondition evaluation integrated into the LIVE dispatcher. Dispatch binds the exact proposal digest, PID/HWND, pre-action observation and dispatch time; injected inputs are released before fresh post-action observation. Edit text uses exact in-adapter readback with boolean-only evidence. CheckBox, RadioButton and TabItem use exact selection-state postconditions; Button, Hyperlink and MenuItem clicks use exact-target inactive-state postconditions. Both require a complete post-action UIA tree; a truncated scan cannot prove target identity even when a matching node is visible. UIA tree completeness is fingerprint-bound. Unknown/ambiguous evidence fails closed to outcome_unknown with no automatic retry. Stop/takeover/pause state is preserved during verification, failed held-input releases remain individually retryable, adapter/provider failures require explicit reconciliation, and OCR/geometry/VLM hints cannot prove completion. | No remaining M25 software implementation items. Controls without an observable typed postcondition remain non-verifiable and cannot advance the loop. Process-tree cancellation belongs with M26's application/process lifecycle; weak-UIA canvas targets remain non-actionable. Physical acceptance is tracked separately and is not an M25 implementation blocker. |
| M26 — Cross-application DAG execution | **NOT STARTED** | V4 has a sequential DAG executor and task-scoped state/workspaces; hybrid runtime is bounded around the observed foreground window. | Add TaskScope and allowed-window registry; generic window enumeration/focus; multi-HWND/PID observation; application switching with fresh evidence; DAG dataflow across apps; secure secret references; checkpoints and outcome reconciliation. |
| M27 — Central Host and MCP | **PARTIAL** | Restricted custom JSON-RPC MCP-style service; loopback HTTP authentication/Host/Origin checks; stdio entry point; visible approval/Stop UI; four tools. | Adopt the official Python MCP SDK and supported transports; implement the persistent Central Host; Named Pipe IPC with current-user ACL/client identity checks; single Host ownership of state/vault/policy/Stop; expand the tool catalogue only when each tool has a bounded contract. |
| M28 — Voice and live interaction | **PARTIAL** | V3 voice modules and lazy adapters; V4 one-shot local voice task dictation; Stop and cancellation hooks. | Integrate voice session lifecycle with hybrid task controller; bounded change-gated live frame loop; CPU Whisper/VAD/TTS coordination; Hindi/English stop commands; guarantee voice cannot approve L3. |
| M29 — Packaging and operational hardening | **NOT STARTED** | Python CLI entry points, requirements files, Windows CI workflow and setup/acceptance documentation. | Windows installer/uninstaller; first-run checks; Ollama/model setup guidance; secure configuration; clean upgrades/migrations; log rotation/redaction; crash-safe Host lifecycle; dependency lock and license inventory; release notes and supported-app matrix. |

## Current implementation boundaries

These details prevent the status table from being interpreted too optimistically:

1. The V4 DAG executor and hybrid desktop path use the same `PolicyGate` instance in production composition. The hybrid task loop, approval manager and LIVE dispatcher re-evaluate through that authority. `SafetyGate` remains the pre-capture privacy/cloud gate; it is not a second hybrid action-risk classifier.
2. New DAG and hybrid approval writes use the unified schema-v3 `v4_approval_receipts` table. Migration 3 copies older approval rows into this table without deleting legacy tables. Receipts are metadata-only, single-use and bound to the relevant digests and target identity. Executable proposals remain process-local and are not restored after restart.
3. `SessionVault` stores mutable UTF-8 buffers and overwrites its owned buffers on take, expiry, discard, clear and shutdown. V4 DAG sensitive inputs and tainted outputs are represented by references; registered skills receive values only through a scoped `v4_skill:<name>` capability. Hybrid text entry requires `windows_host.text_entry`. Approval previews are redacted. Python strings/bytes returned to a trusted sink and interpreter copies cannot be guaranteed zeroized.
4. The typed capture API binds frame and UIA state to one PID/HWND, title hash, UIA fingerprint and TTL. Analysis rechecks the same UIA fingerprint after OCR/OpenCV processing. OCR and OpenCV candidates remain non-actionable hints. The optional VLM may select only an eligible UIA-backed candidate. The current visual pipeline is not a general canvas-control clicker.
5. `GpuLeaseManager` enforces reservations and serializes GPU-bound work. It is not yet a full Ollama model lifecycle manager and its configured reservation is not a measurement of actual VRAM usage.
6. The current MCP implementation is custom JSON-RPC with four restricted tools. A stdio entry point exists, but the persistent Central Host and Named Pipe bridge in Rev 2.0 are not implemented.
7. The hybrid runtime is not yet a general multi-application DAG executor. Existing V4 DAG execution and hybrid foreground-window interaction are separate capabilities.
8. Voice adapters do not yet constitute a continuous hybrid voice-and-screen session.
9. The M25 evaluator is integrated into the LIVE `HybridActionDispatcher`. LIVE no longer accepts the legacy boolean verifier; it requires a fresh post-action observer, typed action-specific specification, host evidence provider and non-empty audited adapter allowlist. Input release precedes post-action observation. The Windows host uses exact UIA selection-state evidence for CheckBox/RadioButton/TabItem, exact-target inactive-state evidence for Button/Hyperlink/MenuItem (complete-tree absence, disabled, or hidden), and boolean-only exact readback evidence for Edit text. Tree completeness is fingerprint-bound; generic fingerprint changes and screenshot diffs are not trusted. Provider/observation failures and unsuccessful postconditions block retries until explicit reconciliation. The evaluator defaults remain deny-by-default, and OCR/geometry/VLM hints cannot prove an action outcome.

## Recommended implementation order

1. M21 — unify PolicyGate, approval receipts and secret handling.
2. M22 — consolidate privacy-safe capture and typed observation contracts.
3. M23 — finish the local model/VRAM lifecycle and observation invalidation.
4. M24 — finish grounding and read-only locate/annotation contracts.
5. M25 — complete safe interaction and verification.
6. M26 — implement cross-application TaskScope and DAG workflows.
7. M27 — replace the custom MCP transport with the official SDK and central Host.
8. M28 — integrate V3 voice and live interaction.
9. M29 — packaging and operational hardening.

Do not parallelize edits to shared policy, StateStore, approval or execution contracts. Independent documentation, adapters and isolated tests may be developed in parallel after their interfaces are fixed.

## Definition of implementation complete

A milestone may be changed to **COMPLETE** only after:

- Its intended interfaces and error behavior are implemented in the repository.
- Existing V1–V4 behavior is preserved.
- The milestone's implementation checklist is reviewed against actual code.
- The exact commit and changed files are recorded here.

Automated tests, hosted CI and physical Windows acceptance are tracked separately as release evidence. A milestone being implemented does not imply that those acceptance gates have passed.

## Repository maintenance baseline

The following repository-hygiene tasks are complete on the tracking branch:

- **DONE:** Replaced the 830-line, branch-mixed root README with a concise current-branch guide and explicit capability limitations.
- **DONE:** Added this M21–M29 tracker as the single implementation-status source.
- **DONE:** Added a documentation index and verified that its relative document links resolve.
- **DONE:** Expanded `.gitignore` for local secrets, databases, Python caches, test output, packaging artifacts and temporary files.
- **DONE:** Added `.editorconfig` for consistent UTF-8/LF/indentation defaults.
- **DONE:** Updated Windows CI pull-request triggers to include `v3-*` and `v4-*` target branches.
- **DONE:** Corrected stale PolicyGate/hybrid authority claims in the architecture docs and refreshed the PR description.
- **PRESERVED:** No application source files, test fixtures, historical audit evidence or Git history were deleted.

## Update history

- **2026-12-25:** Initial consolidated M21–M29 tracker created from the current `v4-hybrid-runtime` branch. No milestones marked complete.
- **2026-12-25:** Repository README/docs/ignore/CI hygiene pass completed.
- **2026-12-25:** M21 authority work: schema-v3 unified approval ledger, shared PolicyGate for hybrid risk/permission checks, SessionVault-backed DAG sensitive `ParamRef`/tainted-output dataflow, per-skill secret capabilities, legacy sensitive-output history scrubbing, redacted MCP approval preview. M21 remains PARTIAL pending exhaustive secret-consumer audit and full Windows/physical validation.
- **2026-12-25:** M22 typed capture API added and integrated into `visual_perception.analyze_screen`: exact-HWND non-activating capture, pre/post UIA identity checks, TTL-bound observations, validated coordinate transforms, read-only in-memory frames and explicit release. M22 remains PARTIAL pending real Win11 multi-monitor/DPI and privacy acceptance.
- **2026-12-25:** Hosted Windows CI for commit `584939e2a945b9e264716be59277dfd819c2dcc3` passed: **883 passed, 19 skipped, 0 failed** (run `51785593113`). Skips include tests requiring an interactive Windows desktop or platform-specific behavior. This is hosted test evidence only; target-laptop physical acceptance remains open.
- **2026-12-25:** M25 typed postcondition evaluator added and integrated into the LIVE dispatcher lifecycle. LIVE requires trusted host-owned evidence, creates action bindings at dispatch, releases inputs before fresh post-action observation, and blocks automatic retry on FAILED/UNKNOWN. The Windows host now supplies separate UIA fingerprint-change and boolean-only Edit readback adapters; no raw text or visual-only evidence is trusted. M25 remains PARTIAL pending stronger action-specific checks, broader end-to-end failure coverage and physical acceptance.
- **2026-12-25:** M25 hardening on `agent/chatgpt-m25-postconditions`: exact held-input cleanup retry retains only failed key/mouse records; CheckBox/RadioButton/TabItem use exact UIA selection-state evidence; Button/Hyperlink/MenuItem now use exact-target inactive-state evidence. The host carries a fail-closed UIA tree-completeness flag through the observation fingerprint, rejects CheckBox dispatch without a known pre-action toggle state, and no longer trusts generic UIA fingerprint changes or visual diffs as click proof. Adapter failures, cancellation precedence, uncertainty reconciliation and release retry are covered by tests. The owner explicitly excluded physical target-laptop acceptance from M25's implementation definition; this is not a claim that physical acceptance was run. The latest full-suite CI run for the resulting branch head is recorded on PR #20.
