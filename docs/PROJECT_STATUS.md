# Skyfall V4 implementation status

**Last updated:** 2026-12-26  
**Tracking branch:** `integration/v4-release`  
**Integrated milestones:** M21–M29 are consolidated on this branch. M21 and M22 were merged through PRs [#28](https://github.com/Warrior1012/Skyfall/pull/28) and [#29](https://github.com/Warrior1012/Skyfall/pull/29).  
**Release state:** Development only. This checklist tracks software implementation and hosted evidence, not physical acceptance or production readiness.

This is the source of truth for M21–M29 on `integration/v4-release`. Status is based on code present on this branch, not on architecture plans or PR descriptions alone.

## Status legend

- **PARTIAL** — meaningful code exists, but the milestone's complete scope is not integrated.
- **NOT STARTED** — the milestone's main deliverable is not implemented as a usable integrated feature.
- **COMPLETE** — all implementation deliverables are present and reviewed. This does not automatically mean physical acceptance has passed.

M21 through M29 are integrated and complete for their documented software scope on `integration/v4-release`. Hosted Windows CI evidence is recorded per milestone; physical target-desktop acceptance and release gates remain separate and outstanding.

## Milestone tracker

| Milestone | Status | Existing implementation | Remaining implementation |
|---|---|---|---|
| M21 — Authority and sensitive-data unification | **COMPLETE (software)** | Audited all 19 active V4 skills and their sensitive input/output contracts, DAG/ParamRef taint propagation, SessionVault lifecycle and per-skill capabilities, StateStore/history/recovery, metadata-only checkpoints, artifact creation/catalogue, local planner, PolicyGate, approval previews/receipts, MCP/Central Host IPC, logging/errors, verifiers, retry and resume. Declared sensitive inputs are converted to vault handles before policy callbacks. Credential-pattern screening protects planner, runtime output, persistence, logging and MCP/IPC response boundaries. Sensitive outputs and sensitive artifact metadata are excluded from new durable history; historical output and node-linked artifact metadata are redacted on recovery without deleting plans, node rows or local workspace files. Legacy approval migration preserves old source records. Cancellation, failure, pause/resume, expiry/discard, session shutdown and host shutdown cleanup paths are regression-tested. | No remaining M21 software implementation items identified. Limitations: credential-pattern screening is heuristic, user-authored workspace artifact contents are not universally DLP-scanned, and Python strings/interpreter/provider/OS copies cannot be reliably zeroized. Node-less legacy artifact metadata has no trustworthy skill provenance for automatic reclassification. Process-crash recovery cannot recreate in-memory secrets. Physical acceptance is separate and not claimed. Windows/Python 3.11 run #51829723178 on PR head `34bb9767f170de41a35e4c4a572254a5a4cb822b`: **1,102 passed, 19 skipped, 0 failed**; focused M21 run #51829723190: **210 passed**; focused M26/M27 suite: **141 passed**; PowerShell validation, release ZIP, clean install, upgrade and data-preserving uninstall passed. |
| M22 — Scoped perception and capture | **COMPLETE (software)** | Preserved typed `CaptureRequest`/`ScopedDesktopObservation`, exact HWND/PID/title/UIA binding plus process-incarnation identity, TTL, non-activating capture, memory-only read-only frames and explicit release. Browser URL/path/query/fragment and tab/title/accessibility metadata are withheld from observations and diagnostics; trusted address-bar sensitivity is verified before reading, and browser screenshots fail closed before pixel acquisition. Password Edit metadata is redacted at the UIA source and unknown sensitivity blocks observation/capture. Source-level privacy gating remains before screenshots. Foreground drift aborts capture; the app-owned temporary full-monitor NumPy buffer is overwritten before the independent window crop is returned, and error paths attempt buffer overwrite. Explicit DPI metadata, Per-Monitor V2 awareness, mixed-DPI/negative-origin transforms and stale process/window identity rejection are tested; M24 grounding and M25 postconditions remain compatible. | No remaining M22 software implementation items identified. Browser screenshot/OCR remains deliberately unavailable until a trusted viewport-only capture boundary excludes browser chrome. Physical Windows multi-monitor/DPI and target-desktop acceptance remains outstanding and is not claimed. DXcam/driver/OS/interpreter copies cannot be promised zeroized. Windows/Python 3.11 run #51830006522 on PR head `70407b67c17da072efc0b49da5bca252eba1a5f3`: **1,100 passed, 19 skipped, 0 failed**; focused M26/M27: **127 passed**; focused M21: **81 passed**; focused M22: **142 passed**; PowerShell validation, release ZIP, clean install, upgrade and data-preserving uninstall passed. |
| M23 — Local vision and model lifecycle | **COMPLETE** | Shared GPU lease and model lifecycle state machine; lease-owned unload with fail-closed cleanup and retry; explicit Ollama install/readiness probes; shared planner/VLM lease; measured VRAM; `vram_epoch` checks that reject stale observations; cancellation-safe load/generation cleanup. | No remaining M23 software implementation items. Physical RTX 3050 timing and live desktop checks are tracked separately and are not implementation blockers. Hosted Windows CI #519 passed: 893 passed, 19 skipped. |
| M24 — Semantic grounding | **COMPLETE** | Typed UIA-first grounded controls and visual hints; immutable observation identity; transform-bound, fingerprinted and TTL-limited snapshots; read-only locate/annotate APIs; strict duplicate/ambiguity rejection; protected-region masking suppressing intersecting OCR/geometry hints; OCR/geometry remain non-actionable. | No remaining M24 software implementation items. Weak visual hints intentionally remain non-actionable; physical desktop checks are tracked separately. Hosted Windows CI #544 passed: 920 passed, 19 skipped. |
| M25 — Safe desktop interaction | **COMPLETE** | Exact UIA click; explicit text entry to eligible non-password Edit controls; L2/L3 typed approval; visible Stop, input monitoring, takeover and typed postcondition evaluation integrated into the LIVE dispatcher. Dispatch binds the exact proposal digest, PID/HWND, pre-action observation and dispatch time; injected inputs are released before fresh post-action observation. Edit text uses exact in-adapter readback with boolean-only evidence. CheckBox, RadioButton and TabItem use exact selection-state postconditions; Button, Hyperlink and MenuItem clicks use exact-target inactive-state postconditions. Both require a complete post-action UIA tree; a truncated scan cannot prove target identity even when a matching node is visible. UIA tree completeness is fingerprint-bound. Unknown/ambiguous evidence fails closed to outcome_unknown with no automatic retry. Stop/takeover/pause state is preserved during verification, failed held-input releases remain individually retryable, adapter/provider failures require explicit reconciliation, and OCR/geometry/VLM hints cannot prove completion. | No remaining M25 software implementation items. Controls without an observable typed postcondition remain non-verifiable and cannot advance the loop. Process-tree cancellation belongs with M26's application/process lifecycle; weak-UIA canvas targets remain non-actionable. Physical acceptance is tracked separately and is not an M25 implementation blocker. |
| M26 — Cross-application DAG execution | **COMPLETE** | Added task/plan/registry-bound TaskScope; explicit per-node application classifications; exact PID/HWND plus process-incarnation binding; Authenticode validation with per-application publisher thumbprint pins; policy-gated application switching; fresh observations; typed cross-app DAG dataflow and content-hashed artifacts; SessionVault-backed secret propagation; metadata-only checkpoints; safe interrupted resume; unknown-outcome protection; typed M25 postcondition reconciliation bound to the exact plan, node, proposal and window; focused and full Windows CI. | Physical Windows acceptance only: real multi-application activation, UIA provider behavior, multi-monitor/DPI, Stop/takeover and live process identity validation on the target machine. |
| M27 — Central Host and MCP | **COMPLETE (software)** | Native Windows Named Pipe server/client with bounded 64 KiB framed IPC, fragmentation, deadlines, reconnect and priority Stop/shutdown; strict JSON and replay controls; remote-client rejection; canonical current-user + SYSTEM DACL; OS token impersonation/SID check, client-PID token cross-check and guaranteed `RevertToSelf`; SID-derived named mutex with abandoned-owner recovery; persistent Central Host owns one V4 session and startup recovery inspection; fatal listener supervision; no-fallback official MCP SDK v2 Gateway (stdio and authenticated loopback Streamable HTTP), six bounded tools. | No remaining M27 software implementation items. Hosted Windows CI on head `33e963a8511b9a59093eaf0131266ff19042b2f1`: focused M27 suite **62 passed**; full Windows/Python 3.11 suite **908 passed, 19 skipped, 0 failed** (run #51814478448). Target-machine physical desktop checks remain separate. |
| M28 — Voice and live interaction | **COMPLETE** | Typed microphone consent through V4 SafetyGate; CPU-only local transcription; wake-word routing with English/Hindi Stop with or without wake word; V4 TaskController-backed execution; spoken L2 confirmation only and typed-only L3; explicit fail-closed StopWatcher while preserving legacy V3 defaults; interruptible microphone reads on close; bounded exact-HWND privacy-gated live observations linked to Stop/task cancellation; immediate scoped-frame release; cleanup failures cannot report success. | No remaining M28 software implementation items. Physical microphone/speaker and interactive desktop checks are separate and are not software implementation blockers. Hosted Windows CI #549 passed: 910 passed, 19 skipped. |
| M29 — Packaging and operational hardening | **COMPLETE (software; hosted acceptance)** | Per-user PowerShell install/uninstall; reproducible Windows/Python 3.11 release ZIP with generated lock and third-party inventory; strict PRIVATE/local Ollama config and $1 ceiling; Windows Credential Manager-only provider credentials; rotating/redacted logs; verified SQLite pre-migration backup; first-run checks; M27 MCP Gateway launcher; rollback-safe upgrades and data-preserving default uninstall; compatibility and operational docs. | No remaining software implementation items identified. Final M29 branch Windows CI run `51816141316` passed **914 passed, 19 skipped, 0 failed**, PowerShell parser, ZIP build, clean install, injected rollback, in-place upgrade and uninstall/data preservation. Target-laptop acceptance and manual review of UNKNOWN licence metadata/release supply-chain policy remain release gates, not code-completion blockers. |

## Current implementation boundaries

These details prevent the status table from being interpreted too optimistically:

1. The V4 DAG executor and hybrid desktop path use the same `PolicyGate` instance in production composition. The hybrid task loop, approval manager and LIVE dispatcher re-evaluate through that authority. `SafetyGate` remains the pre-capture privacy/cloud gate; it is not a second hybrid action-risk classifier.
2. New DAG and hybrid approval writes use the unified schema-v3 `v4_approval_receipts` table. Migration 3 copies older approval rows into this table without deleting legacy tables. Receipts are metadata-only, single-use and bound to the relevant digests and target identity. Executable proposals remain process-local and are not restored after restart.
3. `SessionVault` stores mutable UTF-8 buffers and overwrites its owned buffers on take, expiry, discard, clear and shutdown. V4 DAG sensitive inputs and tainted outputs are represented by references; registered skills receive values only through a scoped `v4_skill:<name>` capability. Hybrid text entry requires `windows_host.text_entry`. Approval previews are redacted. Python strings/bytes returned to a trusted sink and interpreter copies cannot be guaranteed zeroized.
4. The typed capture API binds frame and UIA state to one PID/HWND, process incarnation, title hash, UIA fingerprint and TTL. Analysis rechecks the same UIA fingerprint after OCR/OpenCV processing. M22 adds source-level sensitive metadata redaction and browser screenshot denial before whole-window pixels are acquired. OCR and OpenCV candidates remain non-actionable hints; the optional VLM may select only an eligible UIA-backed candidate. The current visual pipeline is not a general canvas-control clicker.
5. M23 adds a shared GPU lease and model lifecycle state machine, readiness probes, cancellation-safe cleanup and `vram_epoch` invalidation. A configured reservation is still not a measurement of actual VRAM usage; peak VRAM and latency must be measured on the target RTX 3050 laptop.
6. M27 provides a persistent Central Host, protected Windows Named Pipe IPC, and an official MCP SDK v2 Gateway with six bounded tools. The Gateway does not create a fallback Host; verify that the Host is already running and that local transport authentication remains enforced.
7. M26 provides policy-gated cross-application DAG execution with TaskScope and per-node process/application identity. This does not imply every hybrid UIA interaction can target arbitrary windows or that unsupported accessibility providers are safe to automate; preserve the explicit boundary between DAG orchestration and foreground desktop interaction.
8. M28 provides an opt-in local voice session and bounded exact-HWND live frame sampling. It is not yet a persistent multimodal realtime AI session that continuously streams screen frames and microphone audio to a model; that remains a separate architecture decision and must preserve M21/M22 privacy and approval boundaries.

## Original implementation order (historical)

1. M21 — unify PolicyGate, approval receipts and secret handling.
2. M22 — consolidate privacy-safe capture and typed observation contracts.
3. M23 — finish the local model/VRAM lifecycle and observation invalidation.
4. M24 — finish grounding and read-only locate/annotation contracts.
5. M25 — complete safe interaction and verification.
6. M26 — implement cross-application TaskScope and DAG workflows.
7. M27 — replace the custom MCP transport with the official SDK and central Host.
8. M28 — integrate V3 voice and live interaction.
9. M29 — packaging and operational hardening.

This sequence is retained for project history; M21–M29 are now integrated for their documented software scope. Do not parallelize edits to shared policy, StateStore, approval or execution contracts. Independent documentation, adapters and isolated tests may be developed in parallel after their interfaces are fixed.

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
- **2026-12-25:** Hosted Windows CI for commit `584939e2a945b9e264716be59277dfd819c2dcc3` passed: **883 passed, 19 skipped, 0 failed** (run `51785593113`). Skips include tests requiring an interactive Windows desktop or platform-specific behavior. This is hosted test evidence only; target-laptop physical acceptance remains open.

- **2026-12-25:** M24 read-only semantic grounding and protected-region masking verified on PR #19 head `bad1490039a412e487da0a3764e3a6f40a7b25c4`; hosted Windows CI #544 passed **920 passed, 19 skipped, 0 failed**. M24 is COMPLETE for software scope; visual hints remain deliberately non-actionable.

- **2026-12-25:** M25 software implementation verified on PR #20 after M23 shared-GPU integration: exact-target typed postconditions, full-tree UIA evidence, boolean-only Edit readback and retry-safe input release; hosted Windows CI #535 passed **921 passed, 19 skipped, 0 failed**. M25 is COMPLETE for software scope; controls without trusted observable postconditions remain non-verifiable.

- **2026-12-25:** M26 cross-application TaskScope, process-incarnation-bound HWND registry, Authenticode publisher pins, policy-gated app switching, typed DAG dataflow, content-hashed artifacts, SessionVault-backed secret propagation, metadata-only checkpoints, safe resume and M25 outcome reconciliation verified on PR #22 head `3b6237a4300ffda7af552f6682daac974479c031`; hosted Windows CI #539 passed **910 passed, 19 skipped, 0 failed** (94 focused M26/adjacent tests). M26 is COMPLETE for software scope; target-machine cross-app/UIA/DPI/Stop acceptance is separate.

- **2026-12-25:** M28 local voice/live-interaction lifecycle verified on PR #24 implementation head `ad6ee2fc4e00287e8a7e63c59fe820809c6f6ce8`; hosted Windows CI #549 passed **910 passed, 19 skipped, 0 failed**. Includes interruptible microphone-read shutdown, TaskController-bound session cancellation, fail-closed StopWatcher and bounded exact-HWND live observation. M28 is COMPLETE for software scope; physical microphone/speaker and target-desktop checks are separate.

- **2026-12-25:** M27 Persistent Central Host and official MCP SDK v2 Gateway verified on PR #23 implementation head `33e963a8511b9a59093eaf0131266ff19042b2f1`. Hosted Windows CI #51814478448: **62 focused M27 tests passed; 908 passed, 19 skipped, 0 failed** in the full repository suite. M27 is COMPLETE for software scope; physical target-machine acceptance is separate.

- **2026-12-25:** M29 packaging implementation passed feature-branch hosted Windows CI run `51816141316`: 914 passed, 19 skipped, 0 failed. After integration with M23–M28 and alignment with the M27 Gateway, consolidated PR #27 head `933a95444deee1bbf3cc90ca157118c8664fbab8` passed Windows CI run `51818449856`: **1,078 passed, 19 skipped, 0 failed**, PowerShell parser validation, Windows release ZIP creation, clean install, forced failed-upgrade rollback, successful in-place upgrade and default uninstall with user-data preservation. PR #27 merged into `integration/v4-release` as `d4548b5b54d31825f447f15b4a3e57355dd89c18`. M29 is COMPLETE for software scope and hosted installer acceptance; target-laptop acceptance and manual review of UNKNOWN license metadata/hash-lock supply-chain controls remain release gates.

- **2026-12-26:** M21 secret-flow hardening completed for software scope on PR #28 head `34bb9767f170de41a35e4c4a572254a5a4cb822b`. Windows/Python 3.11 run #51829723178 passed **1,102 tests, 19 skipped, 0 failed**; focused M21 run #51829723190 passed **210**; focused M26/M27 passed **141**; packaging/install/upgrade/uninstall checks passed. Credential scanning remains heuristic, workspace binary contents are not universally DLP-scanned, historical node-less artifact metadata requires manual provenance review, Python/provider/OS copies cannot be reliably zeroized, and physical acceptance remains separate.
- **2026-12-26:** M22 capture privacy and observation-integrity completed for software scope on PR #29 head `70407b67c17da072efc0b49da5bca252eba1a5f3`. Windows/Python 3.11 run #51830006522 passed **1,100 tests, 19 skipped, 0 failed**; focused M26/M27 passed **127**, focused M21 passed **81**, focused M22 passed **142**; packaging/install/upgrade/uninstall checks passed. Browser screenshot/OCR remains disabled until verified viewport-only capture exists; physical multi-monitor/DPI acceptance and OS/driver buffer zeroization remain unclaimed.
- **2026-12-26:** M21 PR #28 merged into `integration/v4-release` as `8473570d8a2361ca2bc5857bca5210393450734b`; M22 PR #29 merged immediately afterwards as `5f86e20ea5bebf4e56c01cfa48f4c1dff1a42627`. Each PR's latest pre-merge Windows CI passed. The consolidated branch push triggered new Windows CI runs #51833861291 and #51833886477; their completion must be checked before treating the combined post-merge branch as green.

## Skyfall Learning Engine (SLE) implementation status

Scope tracked separately from the M21–M34 desktop/runtime milestones. Evidence below refers to PR #35 branch `agent/sle-foundation`; it must not be read as merged-release status.

| SLE area | Status | Evidence / boundary |
|---|---|---|
| Opt-in collection | **IMPLEMENTED** | Disabled by default; typed consent required; bounded generic plan and frozen-registry skill outcomes; planner-eligible provenance is reserved to the exact frozen registry instance bound to the owning V4 session. Paused/interrupted/exceptional outcomes are skipped. |
| Episodic memory | **IMPLEMENTED** | Local SQLite plan and frozen-registry per-skill outcomes, provenance, bounded recall into future proposals scoped to the current registry digest, 10,000-episode, 20,000-fact and 5,000-skill storage caps. |
| Semantic memory | **IMPLEMENTED** | Reflection/user-authored confidence/provenance facts, explicit verification metadata, selective deletion and verified-fact proposal recall; rows lacking matching user/timestamp metadata are treated as unverified. |
| Procedural memory | **PARTIAL** | Versioned descriptive candidates can be user-approved for bounded advisory planner recall, bound to current registry digest and canonical specification SHA-256; registry changes or spec edits revoke approval eligibility. No sandboxed app-level replay/rollback harness exists; candidates remain non-executable and are not registered. |
| Feedback loop | **IMPLEMENTED** | User's latest -1/0/+1 rating per episode is persisted and passed to local reflection as a weak signal, not verification. |
| Local reflection | **IMPLEMENTED** | On-demand local Ollama path, strict JSON/duplicate-key rejection, bounded output and no cloud fallback. |
| Skill validation | **PARTIAL** | Trusted validator callback, content-bound evidence digest and explicit promotion gate exist; no isolated application-level regression harness or rollback runner yet. |
| Consent / privacy / forgetting | **IMPLEMENTED** | Default-off collection, individual episode/fact/skill forget controls and confirmed erase-all; no raw screen/audio/transcript storage. |
| Retrieval quality | **PARTIAL** | Bounded token/alias matching plus SQLite LIKE; verified facts, registered skill outcomes and user-approved descriptive templates are passed to planner as untrusted JSON context. No FTS5 or embeddings. These should be benchmark-driven, not added speculatively. |
| Migration compatibility | **PARTIAL** | SLE schema v1→v6 migration and idempotence tests exist; V4 rejects split-brain LearningStore paths; legacy verified flags without explicit user metadata are downgraded on upgrade; upgrade testing against a representative populated pre-SLE V4 database remains required. |
| Windows CI | **PENDING** | Must pass on the final PR #35 head. Earlier green runs do not count for a later commit. |
| Physical Windows acceptance | **UNVERIFIED** | No target-laptop acceptance or real Ollama latency/VRAM measurements claimed. |

### SLE-02–SLE-05 implementation record — 2026-12-26

- Added schema v3 feedback storage and schema v4 separate fact-verification metadata; original fact source provenance is retained, and legacy verification flags are downgraded unless the explicit metadata exists.
- Added selective episode/fact/skill forgetting, explicit fact verification, read-only skill inspection and skill retirement controls. Selective forgetting remains available when learning is paused.
- Added CLI controls for feedback, manual unverified fact entry, fact-ID review/verification, read-only skill specification inspection, explicit content-bound advisory skill-recall approval, selective deletion and retirement; status reports aggregate memory counts and recall state.
- Restricted skill drafts to a small descriptive schema; command/code-like text, URLs and raw coordinates are rejected at draft, reflection and approval boundaries; execution authority is forced to `none` and PolicyGate remains mandatory.
- Skill-validation commit now rechecks consent and the exact draft content; evidence digest binds skill ID, canonical specification and supplied evidence.
- Added caps for episodes/facts/skills, reserved source-episode provenance for reflection output, atomic all-or-nothing reflection persistence, dependent-memory cascade deletion, reserved planner-eligible provenance written only after exact V4 registry-instance binding and frozen-registry resolution; skill history is invalidated for recall after registry-digest changes, per-skill terminal outcome collection, and bounded verified-memory injection into local planner proposals with transactionally consistent consent checks.
- Exceptional/ambiguous executor exits are not recorded as failures; only explicit terminal result states are eligible for collection.
- User-approved procedures are advisory context only. No learned skill is executed, auto-registered or allowed to bypass V4 planning, observation freshness, approvals or PolicyGate.
- Added bounded planner recall using relevant registered-skill episodes, user-verified facts and explicitly user-approved descriptive skill candidates; all recall is separately schema-validated, marked untrusted, never alters the objective/registry/policy, and is dropped fail-open if invalid.
- Added local reflection and planner recall tests including duplicate-key/malformed context, prompt-injection-like content and off-state behavior.
- The automatic collector intentionally stores only per-skill terminal outcome evidence; deeper step/postcondition traces need a separate privacy review.
- CI on the final head and physical Windows checks remain open gates.
