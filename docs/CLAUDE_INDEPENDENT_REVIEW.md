# Independent Claude Review Brief — Skyfall V4

**Purpose:** Run an adversarial, evidence-based review of the integrated M21–M29 implementation. This is a review charter, not a claim that the project is production-ready.

## Review baseline

- Repository: `Warrior1012/Skyfall`
- Required branch: `integration/v4-release`
- Start by recording `git status --short`, `git branch --show-current`, and `git rev-parse HEAD`.
- Review the exact checked-out commit. Do not assume that `main`, `v4-hybrid-runtime`, or an old PR head contains the integrated implementation.
- M21 and M22 were merged into `integration/v4-release` after the M23–M29 integration work. Check the current branch history and the latest CI runs instead of relying on this note.

## Non-negotiable project constraints

1. Windows-first and local-first. The default privacy mode is `PRIVATE`; cloud inference must never be a silent fallback.
2. Paid API use must remain opt-in, metered, and within the project's hard USD $1/month ceiling. Prefer local/free paths.
3. A model, OCR result, screenshot, browser page, file, MCP message, or other external content is untrusted input. It must not be allowed to alter the policy authority or grant itself permission.
4. The planner/VLM may propose; deterministic policy, typed evidence, approval, TaskController, and verified dispatch govern execution.
5. Ambiguous target identity, stale evidence, replayed approval, foreground drift, unknown sensitivity, failed cleanup, or uncertain action outcome must fail closed.
6. Do not describe Skyfall as a sandbox, universal computer-use operator, cryptographically secure memory eraser, or production-ready product without direct evidence.
7. The target development laptop is Windows 11, Intel i5-13450HX, RTX 3050 6 GB, 16 GB RAM. Do not infer hardware performance from hosted CI.

## Required review scope

Review the integrated source, not just the documentation or milestone summaries.

- **M21 — secrets and authority:** sensitive-input staging, SessionVault ownership/capabilities, taint propagation through DAG/ParamRef and skills, output reclassification, approval preview/receipt redaction, StateStore/history/checkpoints/recovery, logs/exceptions, MCP and Host IPC, migration and shutdown paths. Challenge heuristic credential screening and any paths where secrets can be copied into immutable strings, provider buffers, artifacts, logs, or error messages.
- **M22 — capture privacy and identity:** source-level blocklist ordering before pixel acquisition, protected/password UIA metadata, browser URL/title/tab suppression, whole-window browser screenshot denial, HWND/PID/process-incarnation binding, foreground drift, UIA fingerprint/TTL, capture release, DPI and negative-monitor geometry. Confirm that no OCR or VLM path bypasses the privacy gate.
- **M23 — model/GPU lifecycle:** concurrency and lease ownership, cancellation, load/unload races, readiness probes, stale `vram_epoch` rejection, cleanup failure reporting, actual-vs-configured VRAM assumptions.
- **M24 — semantic grounding:** UIA-first evidence, visual-hint non-actionability, ambiguity/duplicate handling, transform/fingerprint/TTL binding, protected-region suppression, stale observation rejection.
- **M25 — interaction and postconditions:** proposal digest binding, exact target identity, approval levels, LIVE dispatch boundary, held-input cleanup, Stop/takeover/pause, complete UIA-tree requirements, post-action verification, outcome-unknown handling, and no blind retries.
- **M26 — cross-application DAG:** TaskScope, application/process identity, publisher validation, policy-gated switching, typed dataflow, artifact provenance, secret propagation, recovery and idempotency.
- **M27 — Central Host and MCP:** one-session ownership, Windows Named Pipe DACL and remote-client rejection, client-token/SID/PID checks, impersonation cleanup, framing/replay/rate limits, priority Stop, mutex/recovery, Gateway transport/authentication, and no fallback Host.
- **M28 — voice and live observation:** explicit microphone consent, local transcription, voice approval restrictions, StopWatcher, interruption, frame bounds, synchronous callback lifetime and frame release. Distinguish bounded local frame sampling from a persistent multimodal realtime AI session; do not claim they are equivalent.
- **M29 — packaging and operations:** installer/update rollback, database backups/migrations, uninstall data preservation, config validation, credential storage, logging redaction, dependency lock/hash limitations, license metadata, release reproducibility and supply-chain risks.
- **Cross-cutting:** skill registry and skill contracts, prompt injection, command/shell exposure, path traversal, SSRF/network policy, resource exhaustion, race conditions, exception handling, dependency security, Windows-only behavior and regression compatibility.

## Live-video architecture review

Assess whether Skyfall should add a Freefall-inspired persistent live screen/audio session as a future milestone. Do not copy code blindly.

A viable design must:
- Capture only an explicitly pinned, privacy-approved HWND or a separately verified viewport crop. Whole-window browser capture must remain blocked while it includes browser chrome.
- Keep `PRIVATE` local-only by default. Any remote realtime provider requires an explicit mode transition/consent, an allowlisted provider, budget accounting and visible metering.
- Use bounded frame rate, duration, queue depth, image size and audio buffering; backpressure and provider disconnects must stop cleanly.
- Keep frames in memory only, gate unchanged frames, release/overwrite app-owned buffers on every path, and document what the OS/driver/provider may retain.
- Tie the stream to the current process incarnation, observation fingerprint, task and Stop/takeover state. A window change or cancellation must immediately invalidate pending frames and model outputs.
- Treat model tool calls as proposals only. Convert them to typed evidence-bound proposals and pass them through the existing PolicyGate, approval manager, TaskController, dispatcher and postcondition verifier. No direct model-to-mouse or raw coordinate execution.
- Preserve the USD $1/month ceiling. Estimate the cost of realistic continuous use; a provider that cannot meet the budget must be optional or rejected.
- Include a local-only fallback and tests for privacy blocks, stale frames, disconnects, audio/frame queue overflow, Stop, takeover, repeated tool calls, and cleanup errors.

## Verification expectations

Run the applicable commands on the integrated branch and report the exact environment and outputs:
- `python -m pytest -q -rs`
- `python -m pip check`
- Focused tests for M21–M29 and all affected cross-milestone regressions.
- Windows packaging/build/install/upgrade/rollback/uninstall tests from the repository's documented scripts.
- Static checks and dependency/security scans that are already configured or can be run without introducing new services.

Do not change code during the initial review. Do not say a test passed unless you ran it and captured its output. Hosted CI is useful evidence but does not prove physical acceptance. The following require the real target Windows laptop: mixed-DPI and multi-monitor capture, real foreground/window/process identity, UIA provider quirks, physical Stop/takeover/input hooks, microphone/speaker behavior, Ollama latency/peak VRAM, app-specific workflows and upgrade behavior on the target profile.

## Required report format

1. **Executive verdict:** safe to continue development / blocked pending fixes / candidate for supervised pilot / production-ready. Use the most conservative verdict supported by evidence.
2. **Findings first:** each finding must include ID, severity (P0–P3), confidence, exact file path and line range, concrete impact, reproducible trigger, and recommended fix. No vague "could be improved" findings.
3. **Cross-milestone interactions:** especially M21 × M22, M21 × M26/M27, M22 × M24/M25/M28, M23 × M24/M28, M25 × M26/M27, and M27 × M29.
4. **Test evidence table:** command/workflow, environment, exact result, skips, and what the test does not prove.
5. **Unverified acceptance gates:** enumerate physical and operational checks not performed.
6. **Prioritized remediation plan:** P0/P1 before P2/P3; estimate scope, not optimistic completion dates.
7. **Claims audit:** identify inaccurate/stale README, docs, comments, feature claims or test-count claims.

## Review discipline

- Cite concrete code and tests for every material finding. Prefer line-numbered source references and minimal reproductions.
- Separate confirmed bugs from missing tests, architectural risks, and unverified assumptions.
- Do not invent a vulnerability merely because a theoretical attack exists; state attacker prerequisites and evidence.
- Do not downgrade a finding because the code has a comment or a test with a broad name. Inspect the actual assertion and reachable production call path.
- Do not edit, merge, rewrite history, or push fixes during the review. Deliver the report first. A separate implementation pass should address agreed findings on an isolated branch with regression tests.
