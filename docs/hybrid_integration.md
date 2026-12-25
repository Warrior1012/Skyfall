# Skyfall V4 hybrid runtime

**State:** Evidence-bound hybrid runtime core and an opt-in Windows UIA host/CLI path are implemented on the `v4-hybrid-runtime` review branch. The branch is still a draft review against `v4-foundation`; it is not merged into `main` and is not a production release.

## Scope

This runtime is an opt-in adapter alongside V4's planner, frozen skill registry, DAG executor, workspace, recovery and `SafetyGate`. It does not change the default CLI path. The hybrid path is deliberately bounded to one observed foreground window and exact UIA controls.

## Modules

- `action_contract.py`: immutable window/control observations, fingerprints, short-lived evidence, bounded proposals and results.
- `runtime_control.py`: task lifecycle, pause/resume/takeover/cancel, double-Esc, held-input cleanup, Win32 hooks, tagged SendInput and guarded dispatch.
- `approval_review.py`: delegates hybrid action risk to the session V4 `PolicyGate`; maintains one-time decisions, expiry, typed L3 approval, stale-evidence rejection and metadata-only durable receipts.
- `secret_vault.py`: ephemeral one-time text-value handles in mutable UTF-8 buffers, best-effort overwrite on take/expiry/discard/clear, and a capability-bound `windows_host.text_entry` sink. Python strings/bytes returned to a trusted input sink cannot be guaranteed zeroized.
- `perception/`: explicit virtual-screen coordinate transforms, UIA-first Set-of-Mark candidates, observation fingerprints, TTL and an optional coarse luma frame gate.
- `vision.py`: opt-in local Ollama VLM candidate selection; it returns only a current observation-bound UIA candidate and never sends OS input.
- `gpu_probe.py` and `gpu.py`: optional NVIDIA-SMI free-VRAM probe and a single-slot reservation/lease abstraction. These do not yet provide complete model load/unload/readiness management or epoch invalidation.
- `adapters.py`: lazy adapters for existing local ASR, SAPI, Ollama, OCR and visual-candidate functions; optional consent-gated cloud adapter.
- `bounded_loop.py`: bounded observe → propose → review → execute → verify loop, with zero automatic retries.
- `mcp_server.py`: custom bearer-authenticated loopback JSON-RPC service with four restricted tools, strict Host validation and same-loopback Origin checks.
- `mcp_stdio.py`: stdio entry point that owns an interactive Windows Host in the same process.
- `hybrid_runtime.py`: composition helper for a configured V4 session.
- `windows_host.py`: Windows-only host adapter that prefers the constrained local text/UIA proposer and optionally falls back to local VLM + Set-of-Mark when `OLLAMA_VISION_MODEL` is explicitly configured. Both routes produce evidence-bound UIA action contracts.
- `skyfall_v4.py`: opt-in `:hybrid <task>` command; ordinary V4 task flow remains separate.

## Current authority boundary — M21 implementation in progress

The V4 guided DAG path uses the deterministic `orchestrator.policy.PolicyGate`. The hybrid task loop, `ApprovalReviewManager` and LIVE `HybridActionDispatcher` now receive the same `session.policy` instance and re-evaluate hybrid proposals through it. The dispatcher refuses LIVE construction unless the manager and dispatcher share that exact PolicyGate instance.

`SafetyGate` remains responsible for pre-capture privacy checks and cloud-use policy. It is no longer used as a second hybrid action-risk classifier. The V4 PolicyGate provides a deterministic risk floor and blocklist decision for supported hybrid actions; unsupported actions, parameter shapes and control roles fail closed.

DAG and hybrid approval writes now share the schema-v3 `v4_approval_receipts` table. Migration 3 copies existing `v4_approvals` and `v4_hybrid_approval_receipts` rows into the unified ledger without deleting the legacy tables. New writes use the unified ledger only. Receipts bind scope, owner/session, task, step, plan version, action type, target PID/HWND, proposal digest, evidence digest, risk, channel and expiry; consumption is atomic and single-use.

The hybrid executable proposal remains in process memory and is not restored after restart. Hybrid approval receipts are audit/replay-prevention metadata, not resumable action tickets.

`SessionVault` stores mutable UTF-8 buffers, and the Windows host consumes text through the explicit `windows_host.text_entry` capability. The MCP approval UI displays a redacted summary instead of retrieving plaintext. Buffer overwriting is best-effort: Python strings/bytes returned to the input sink or copied by the interpreter cannot be guaranteed zeroized.

**M21 remains PARTIAL.** The existing V4 DAG's sensitive `ParamRef`/output dataflow has not yet been fully connected to the same vault boundary, and all downstream log/artifact/preview consumers still need a comprehensive secret-flow review.

## Current MCP boundary

The service is a custom JSON-RPC implementation with four restricted tools: status, privacy-filtered observation summary, proposal creation and execution of an already human-approved proposal. It has loopback HTTP authentication/Host/Origin checks and a stdio entry point.

It is **not** yet the Rev 2.0 architecture's official Python MCP SDK/FastMCP server, persistent Central Host daemon, or Named Pipe IPC bridge. The stdio process itself owns the interactive Host and shares the V4 single-instance lock.

## Current GPU boundary

The hybrid VLM uses the existing single-slot V4 GPU lease and an optional bounded NVIDIA-SMI free-VRAM probe. The reservation is not proof of actual model VRAM use. Ollama requests use `keep_alive=0`, but a complete model residency manager, model-ready state machine, `vram_epoch` and post-swap observation invalidation remain M23 work.

## Release limitations

- Only exact eligible UIA controls can become actionable. Weak-UIA canvas or custom-rendered controls do not yet have a safe general visual-click backend.
- The hybrid path does not yet execute a multi-window cross-application DAG.
- VLM remains disabled unless `OLLAMA_VISION_MODEL` is configured, and hardware-specific VRAM/latency have not been established by documentation alone.
- Voice adapters exist, but continuous V3 voice/live-frame interaction is not integrated into the hybrid task loop.
- Hosted CI does not prove the physical Windows hooks, foreground UIA, DPI projection, Stop behavior or target-machine application compatibility.

See [PROJECT_STATUS.md](PROJECT_STATUS.md) for remaining M21–M29 implementation work and [HYBRID_PHYSICAL_ACCEPTANCE.md](HYBRID_PHYSICAL_ACCEPTANCE.md) for the separate physical acceptance procedure.
