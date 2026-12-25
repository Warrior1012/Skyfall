# Skyfall V4 hybrid runtime

**State:** evidence-bound runtime core and an opt-in Windows UIA host/CLI path are implemented on the `v4-hybrid-runtime` review branch; Windows hardware acceptance remains open.

This is an opt-in runtime alongside V4's existing planner, skill registry, `PolicyGate`, executor, workspace and `SafetyGate`. It does not change the default CLI path and does not enable LIVE desktop control by itself.

## Modules

- `action_contract.py`: immutable window/control observations, fingerprints, short-lived evidence, bounded proposals and results.
- `runtime_control.py`: task lifecycle, pause/resume/takeover/cancel, double-Esc, held-input cleanup, Win32 hooks, tagged `SendInput` and guarded dispatch.
- `approval_review.py`: V4 risk reclassification, one-time decisions, expiry, typed L3 approval and stale-evidence rejection.
- `adapters.py`: lazy adapters for existing local Whisper, SAPI, Ollama, OCR and visual-candidate functions; optional consent-gated cloud adapter.
- `bounded_loop.py`: bounded observe → propose → review → execute → verify loop, with zero automatic retries.
- `mcp_server.py`: bearer-authenticated loopback-only JSON-RPC service with four restricted tools.
- `hybrid_runtime.py`: composition helper for a configured V4 session.
- `windows_host.py`: Windows-only host adapter that converts the existing privacy-gated V4 UIA tree into short-lived evidence, asks local Ollama for one constrained UIA action, and dispatches only exact UIA click/Edit operations.
- `skyfall_v4.py`: opt-in `:hybrid <task>` command; ordinary V4 task flow is unchanged.

## Safety properties

Every action is grounded in a current observation and short-lived evidence reference. The dispatcher recalculates risk using the trusted `SafetyGate`, rejects L4 and stale/under-classified actions, consumes human approvals once, and treats exceptions or failed postconditions as `OUTCOME_UNKNOWN`. Uncertain actions are never blindly retried. LIVE mode requires an explicit backend, verifier, real key/mouse release callbacks and a ready input monitor; Windows dispatch is blocked unless native hooks are active.

MCP binds only to loopback, requires a strong bearer token and exposes status, privacy-filtered observation summary, proposal, and execution of an already human-approved proposal. It does not expose shell, arbitrary input, screenshots or self-approval.

The local adapter factory is lazy and does not record audio, capture a screen or infer at construction time. The Windows UIA host uses the existing V4 privacy gate before traversal; the local planner receives bounded UIA control metadata rather than screenshots. PRIVATE mode skips cloud. The optional cloud adapter is not itself a monthly-budget enforcer; it must be connected only to the existing budget-enforcing provider with explicit opt-in.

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

The Windows host now supplies the UIA observer, one-step local proposer, exact-control backend and postcondition verifier by reusing V4's `desktop_automation.py` functions. No generic click/type backend is installed. Hybrid approvals are currently process-memory scoped; they do not survive a restart. Visual candidates remain geometric heuristics, not semantic button detection.

## Reference review

No source files were copied from either reference repository. Architecture patterns were reviewed from [open-skydive](https://github.com/Valen-Team/open-skydive) (Apache-2.0) and [freefall](https://github.com/walidboulanouar/freefall) (MIT); the implementation is native Python for Skyfall's contracts and privacy model.

## Release gate

Run the existing V4 suite and complete `docs/V4_PHYSICAL_ACCEPTANCE.md` plus `docs/HYBRID_PHYSICAL_ACCEPTANCE.md` on the target Windows 11 machine before enabling LIVE. The CLI entry point is `:hybrid <task>`; it defaults to DRY_RUN, and LIVE additionally requires a typed per-action approval and successful native hook startup. Until then, keep production composition in DRY_RUN. This change is not a fully integrated or hardware-validated desktop operator.
