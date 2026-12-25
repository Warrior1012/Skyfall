# Skyfall V4 implementation status

**Last updated:** 2026-12-25  
**Tracking branch:** `v4-hybrid-runtime` (M27 implementation branch: `agent/m27-central-host`)  
**Review:** [PR #23](https://github.com/Warrior1012/Skyfall/pull/23), targeting `v4-hybrid-runtime`  
**Release state:** Development only. This checklist tracks implementation, not physical acceptance.

This is the working source of truth for the M21–M29 backlog. Status is based on the code present on the tracking branch, not on the architecture specification alone.

## Status legend

- **PARTIAL** — meaningful code exists, but the milestone's complete scope is not integrated.
- **NOT STARTED** — the milestone's main deliverable is not implemented as a usable integrated feature.
- **COMPLETE** — all implementation deliverables are present and reviewed. This does not automatically mean physical acceptance has passed.

M27 is marked COMPLETE for software scope. Physical desktop acceptance is tracked separately and does not block M27; other milestones retain their individual statuses below.

## Milestone tracker

| Milestone | Status | Existing implementation | Remaining implementation |
|---|---|---|---|
| M21 — Authority and sensitive-data unification | **PARTIAL** | Hybrid task loop, `ApprovalReviewManager` and LIVE dispatcher share the V4 session `PolicyGate`; DAG/hybrid approvals use schema-v3 `v4_approval_receipts`; sensitive DAG inputs and inherited-sensitive outputs are represented by SessionVault `SecretParamRef` handles, consumed by per-skill capabilities; history omits sensitive outputs and scrubs legacy sensitive output JSON; MCP approval preview is redacted. | Complete exhaustive secret-flow audit across every skill/logger/artifact/preview; add persisted-schema migration tests for historical secret-taint changes; verify cancellation/resume and physical buffer cleanup; run full Windows CI and target-laptop acceptance. Python string/sink copies cannot be guaranteed zeroized. |
| M22 — Scoped perception and capture | **PARTIAL** | New typed `CaptureRequest`/`ScopedDesktopObservation` API is integrated into `visual_perception.analyze_screen()`; privacy-gated UIA runs before/after capture; frame capture is pinned to exact HWND and PID/title/UIA fingerprint; capture refuses to activate another window; frames are memory-only, read-only and explicitly zero-filled on release; existing frame gate/OCR/OpenCV/SOM pipeline uses the verified transform. | Validate capture metadata and privacy behavior against real Win11 multi-monitor/DPI configurations; cover browser URL privacy and password Edit redaction on every backend; add end-to-end drift/foreground-change tests; complete target-laptop acceptance. No weak visual candidate may become actionable. |
| M23 — Local vision and model lifecycle | **PARTIAL** | Optional local Ollama VLM selector; single-slot GPU lease abstraction; optional NVIDIA-SMI free-VRAM probe; VLM off by default. | Implement explicit model load/unload/readiness lifecycle; model exclusivity across planner and VLM; measured VRAM budget; CPU fallback policy; cancellation-safe unload; `vram_epoch` and mandatory fresh observation after model transitions. |
| M24 — Semantic grounding | **PARTIAL** | UIA-first Set-of-Mark candidates; numbered in-memory overlay; observation/fingerprint-bound candidate IDs; OCR and geometry hints; VLM can select only a current UIA-backed candidate. | Complete read-only locate/annotate APIs; improve candidate merge and ambiguity handling; support safe weak-UIA visual targets only through a separate calibrated and policy-approved backend; never make OCR/geometry boxes directly actionable. |
| M25 — Safe desktop interaction | **PARTIAL** | Exact UIA click; explicit text entry to eligible Edit controls; L2/L3 typed approval; visible Stop, input monitoring, takeover and postcondition verification. | Complete visual action backend; action-specific postconditions; fresh re-observation around consequential actions; unified permission checks; process-tree cancellation/cleanup; robust input release and recovery for uncertain dispatches. |
| M26 — Cross-application DAG execution | **NOT STARTED** | V4 has a sequential DAG executor and task-scoped state/workspaces; hybrid runtime is bounded around the observed foreground window. | Add TaskScope and allowed-window registry; generic window enumeration/focus; multi-HWND/PID observation; application switching with fresh evidence; DAG dataflow across apps; secure secret references; checkpoints and outcome reconciliation. |
| M27 — Central Host and MCP | **COMPLETE (software)** | Native Windows Named Pipe server/client with bounded framed IPC, fragmented reads/writes, reconnect, strict request/response correlation and high-priority Stop; remote-client rejection; canonical-SID-validated user/SYSTEM DACL; OS token impersonation/SID verification, client-PID cross-check and guaranteed revert; SID-derived named mutex with abandoned-owner recovery; persistent Central Host with startup recovery scan and fatal-listener supervision; no-fallback MCP Gateway; official SDK v2 stdio and authenticated loopback Streamable HTTP transports; six tools; Windows transport/security/process/client integration tests. | Final software verification on PR #23 head `388f7f312cfbbc025bca7168a6b882bf6afc8c1f` (Windows/Python 3.11 run #595): focused M27 + adjacent regressions **62 passed**; full repository suite **908 passed, 19 skipped, 0 failed**. Skips are POSIX-only checks and interactive-desktop M26 smoke tests. Physical desktop acceptance is separate and does not block software completion. |
| M28 — Voice and live interaction | **PARTIAL** | V3 voice modules and lazy adapters; V4 one-shot local voice task dictation; Stop and cancellation hooks. | Integrate voice session lifecycle with hybrid task controller; bounded change-gated live frame loop; CPU Whisper/VAD/TTS coordination; Hindi/English stop commands; guarantee voice cannot approve L3. |
| M29 — Packaging and operational hardening | **NOT STARTED** | Python CLI entry points, requirements files, Windows CI workflow and setup/acceptance documentation. | Windows installer/uninstaller; first-run checks; Ollama/model setup guidance; secure configuration; clean upgrades/migrations; log rotation/redaction; crash-safe Host lifecycle; dependency lock and license inventory; release notes and supported-app matrix. |

## Current implementation boundaries

These details prevent the status table from being interpreted too optimistically:

1. The V4 DAG executor and hybrid desktop path use the same `PolicyGate` instance in production composition. The hybrid task loop, approval manager and LIVE dispatcher re-evaluate through that authority. `SafetyGate` remains the pre-capture privacy/cloud gate; it is not a second hybrid action-risk classifier.
2. New DAG and hybrid approval writes use the unified schema-v3 `v4_approval_receipts` table. Migration 3 copies older approval rows into this table without deleting legacy tables. Receipts are metadata-only, single-use and bound to the relevant digests and target identity. Executable proposals remain process-local and are not restored after restart.
3. `SessionVault` stores mutable UTF-8 buffers and overwrites its owned buffers on take, expiry, discard, clear and shutdown. V4 DAG sensitive inputs and tainted outputs are represented by references; registered skills receive values only through a scoped `v4_skill:<name>` capability. Hybrid text entry requires `windows_host.text_entry`. Approval previews are redacted. Python strings/bytes returned to a trusted sink and interpreter copies cannot be guaranteed zeroized.
4. The typed capture API binds frame and UIA state to one PID/HWND, title hash, UIA fingerprint and TTL. Analysis rechecks the same UIA fingerprint after OCR/OpenCV processing. OCR and OpenCV candidates remain non-actionable hints. The optional VLM may select only an eligible UIA-backed candidate. The current visual pipeline is not a general canvas-control clicker.
5. `GpuLeaseManager` enforces reservations and serializes GPU-bound work. It is not yet a full Ollama model lifecycle manager and its configured reservation is not a measurement of actual VRAM usage.
6. The M27 review branch replaces the production MCP path with an official SDK v2 Gateway and a separate persistent Central Host. The Gateway is only an IPC client; it does not create a V4Session or local execution authority. The legacy stdio module is now only a compatibility alias. The M27 implementation is now COMPLETE for software scope on `e40f3652a46dc10f28b2ecc9e9c2070e5a6231c2`; the final hosted Windows run passed focused and complete suites. Target-machine desktop acceptance remains separate.
7. The hybrid runtime is not yet a general multi-application DAG executor. Existing V4 DAG execution and hybrid foreground-window interaction are separate capabilities.
8. Voice adapters do not yet constitute a continuous hybrid voice-and-screen session.

## Recommended implementation order

1. M21 — unify PolicyGate, approval receipts and secret handling.
2. M22 — consolidate privacy-safe capture and typed observation contracts.
3. M23 — finish the local model/VRAM lifecycle and observation invalidation.
4. M24 — finish grounding and read-only locate/annotation contracts.
5. M25 — complete safe interaction and verification.
6. M26 — implement cross-application TaskScope and DAG workflows.
7. M27 — complete the persistent Central Host, real Windows Named Pipe security boundary, and official SDK v2 MCP transports.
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

- **2026-12-25:** M27 native transport/process implementation delivered on `agent/m27-central-host`: real Windows Named Pipe listener/client, 64 KiB request and response framing/correlation, fragmented I/O, reconnect, fatal-listener supervision, high-priority Stop/shutdown channel, canonical SID validation before SDDL construction, user-SID + SYSTEM DACL, remote-client rejection, OS token impersonation/SID validation and guaranteed RevertToSelf cleanup, SID-derived per-user named mutex with abandoned-owner recovery, startup recovery scan without automatic resume, persistent Central Host process, no-fallback official MCP SDK v2 Gateway (stdio and authenticated loopback Streamable HTTP), six tools, and real Windows security/process/MCP client integration tests.
- **2026-12-25:** Final M27 verification on PR #23 head `388f7f312cfbbc025bca7168a6b882bf6afc8c1f`: **62 focused M27 tests passed**; full Windows/Python 3.11 suite **908 passed, 19 skipped, 0 failed** (workflow run `51813828574`). M27 is COMPLETE for software scope; physical target-desktop acceptance remains separate and is not a software blocker.

