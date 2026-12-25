# Skyfall V4 hybrid runtime

**State:** evidence-bound runtime core and an opt-in Windows UIA host/CLI path are implemented on the `v4-hybrid-runtime` review branch; Windows hardware acceptance remains open.

This is an opt-in runtime alongside V4's existing planner, skill registry, `PolicyGate`, executor, workspace and `SafetyGate`. It does not change the default CLI path and does not enable LIVE desktop control by itself.

## Modules

- `action_contract.py`: immutable window/control observations, fingerprints, short-lived evidence, bounded proposals and results.
- `runtime_control.py`: task lifecycle, pause/resume/takeover/cancel, double-Esc, held-input cleanup, Win32 hooks, tagged `SendInput` and guarded dispatch.
- `approval_review.py`: V4 risk reclassification, one-time decisions, expiry, typed L3 approval, stale-evidence rejection and metadata-only durable approval receipts.
- `secret_vault.py`: ephemeral one-time text-value handles; proposal parameters and SQLite receipts never contain the sensitive value.
- `perception/`: explicit virtual-screen coordinate transforms, UIA-first Set-of-Mark candidates, observation fingerprints, TTL and an optional coarse luma frame gate.
- `vision.py`: opt-in local Ollama VLM candidate selection; it returns only a current observation-bound UIA candidate and never sends OS input.
- `gpu_probe.py`: optional bounded NVIDIA-SMI free-VRAM probe; absent tooling means reservation-only accounting.
- `adapters.py`: lazy adapters for existing local Whisper, SAPI, Ollama, OCR and visual-candidate functions; optional consent-gated cloud adapter.
- `bounded_loop.py`: bounded observe → propose → review → execute → verify loop, with zero automatic retries.
- `mcp_server.py`: bearer-authenticated loopback-only JSON-RPC service with four restricted tools, strict Host validation and same-loopback Origin checks.
- `hybrid_runtime.py`: composition helper for a configured V4 session.
- `windows_host.py`: Windows-only host adapter that prefers the constrained local text/UIA proposer and optionally falls back to local VLM + Set-of-Mark when `OLLAMA_VISION_MODEL` is explicitly configured. Both routes produce the same evidence-bound UIA action contracts.
- `skyfall_v4.py`: opt-in `:hybrid <task>` command; ordinary V4 task flow is unchanged.

## Safety properties

Every action is grounded in a current observation and short-lived evidence reference. The dispatcher recalculates risk using the trusted `SafetyGate`, rejects L4 and stale/under-classified actions, consumes human approvals once, and treats exceptions or failed postconditions as `OUTCOME_UNKNOWN`. Uncertain actions are never blindly retried. LIVE mode requires an explicit backend, verifier, real key/mouse release callbacks and a ready input monitor; Windows dispatch is blocked unless native hooks are active.

MCP binds only to loopback, requires a strong bearer token, validates the HTTP Host header and rejects foreign/non-loopback Origin headers. It exposes status, privacy-filtered observation summary, proposal, and execution of an already human-approved proposal. It does not expose shell, arbitrary input, screenshots or self-approval.

The local adapter factory is lazy and does not record audio, capture a screen or infer at construction time. The Windows host uses the existing V4 privacy gate before UIA traversal and screen capture. The text planner receives bounded UIA metadata rather than screenshots; the optional VLM receives only one in-memory foreground-window crop after the UIA path cannot propose a safe next action. PRIVATE mode skips cloud, and no silent cloud fallback exists. The VLM is disabled unless `OLLAMA_VISION_MODEL` is explicitly configured; Ollama requests use `keep_alive=0`, a shared single-slot V4 GPU lease and an optional free-VRAM check.

## Host composition

```python
from orchestrator.hybrid_runtime import build_v4_hybrid_runtime

runtime = build_v4_hybrid_runtime(
    session,
    objective="Save the current document",
    observer=host_observer,
    proposer=local_step_proposer,
)  # DRY_RUN by default
result = runtime.loop.run()
```

The Windows host now supplies the UIA observer, one-step local proposer, exact-control backend and postcondition verifier by reusing V4's `desktop_automation.py` functions. No generic click/type backend is installed. Hybrid approval decisions are backed by durable metadata-only receipts bound to session, proposal digest, evidence hash, risk level, channel and expiry. The executable proposal and sensitive values remain process-local; a restart never restores an executable action from a receipt. Set-of-Mark grounding ranks privacy-filtered UIA controls first, with OCR and geometry as non-actionable hints. An optional local VLM may select a current UIA candidate but still cannot bypass the normal PolicyGate, approval, UIA revalidation or postcondition checks.

## Reference review

No source files were copied from either reference repository. Architecture patterns were reviewed from [open-skydive](https://github.com/Valen-Team/open-skydive) (Apache-2.0) and [freefall](https://github.com/walidboulanouar/freefall) (MIT); the implementation is native Python for Skyfall's contracts and privacy model.

## Release gate

Run the existing V4 suite and complete `docs/V4_PHYSICAL_ACCEPTANCE.md` plus `docs/HYBRID_PHYSICAL_ACCEPTANCE.md` on the target Windows 11 machine before enabling LIVE. The CLI entry point is `:hybrid <task>`; it defaults to DRY_RUN, and LIVE additionally requires a typed per-action approval and successful native hook startup. Until then, keep production composition in DRY_RUN. This change is not a fully integrated or hardware-validated desktop operator.
