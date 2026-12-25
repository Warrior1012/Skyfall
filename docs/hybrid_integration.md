# Skyfall V4 hybrid runtime

**State:** Evidence-bound hybrid runtime core and an opt-in Windows UIA host/CLI path are implemented on the `v4-hybrid-runtime` review branch. The branch is still a draft review against `v4-foundation`; it is not merged into `main` and is not a production release.

## Scope

This runtime is an opt-in adapter alongside V4's planner, frozen skill registry, DAG executor, workspace, recovery and `SafetyGate`. It does not change the default CLI path. The hybrid path is deliberately bounded to one observed foreground window and exact UIA controls.

## Modules

- `action_contract.py`: immutable window/control observations, fingerprints, short-lived evidence, bounded proposals and results.
- `runtime_control.py`: task lifecycle, pause/resume/takeover/cancel, double-Esc, held-input cleanup, Win32 hooks, tagged SendInput and guarded dispatch.
- `approval_review.py`: hybrid risk reclassification, one-time decisions, expiry, typed L3 approval, stale-evidence rejection and metadata-only durable approval receipts.
- `secret_vault.py`: ephemeral one-time text-value handles; proposal parameters and SQLite receipts do not contain the sensitive value. The current implementation holds Python strings and does not claim secure memory zeroization.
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

## Current authority boundary — M21 remains open

The V4 guided DAG path uses the deterministic `orchestrator.policy.PolicyGate` with the frozen skill registry, V4 StateStore and taint ledger. The hybrid desktop action path currently uses `ApprovalReviewManager` and reclassifies action risk through the existing `SafetyGate` API.

The hybrid approval manager can persist metadata-only receipts through V4 `StateStore`, but it remains a separate authorization path. These receipts contain identifiers, digests, risk, channel, decision and expiry only. Proposal objects and executable evidence remain process-local; a receipt cannot restore an executable action after a process restart.

This is an explicit M21 integration gap. Do not describe the two paths as a single PolicyGate authority until the hybrid dispatcher actually uses the V4 PolicyGate contracts and the duplicate decision path is removed.

## Safety properties

- Every action must be grounded in a current observation and short-lived evidence reference.
- The hybrid dispatcher recomputes risk using its trusted SafetyGate path; planner risk cannot lower the computed level.
- Stale evidence, changed window identity and unsupported controls are rejected.
- L4 and sensitive Edit targets are blocked.
- Human approvals are one-time, time-limited and bound to proposal/evidence digests.
- Exceptions and failed postconditions become `OUTCOME_UNKNOWN`; the loop does not blindly retry.
- LIVE requires native input hooks, real key/mouse release callbacks, an input monitor and the visible Stop control to initialize.
- The host observer calls the existing privacy-gated UIA/capture functions. The local text proposer receives bounded UIA metadata; the optional VLM receives one in-memory foreground-window crop.
- OCR and geometry candidates are visual hints only. The optional VLM can choose only an eligible UIA-backed candidate; it cannot return coordinates or dispatch input.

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
