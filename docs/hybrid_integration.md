# Skyfall V4 hybrid runtime

**State:** evidence-bound runtime core added; host application wiring and Windows hardware acceptance are still open.

This is an opt-in runtime alongside V4's existing planner, skill registry, `PolicyGate`, executor, workspace and `SafetyGate`. It does not change the default CLI path and does not enable LIVE desktop control by itself.

## Modules

- `action_contract.py`: immutable window/control observations, fingerprints, short-lived evidence, bounded proposals and results.
- `runtime_control.py`: task lifecycle, pause/resume/takeover/cancel, double-Esc, held-input cleanup, Win32 hooks, tagged `SendInput` and guarded dispatch.
- `approval_review.py`: V4 risk reclassification, one-time decisions, expiry, typed L3 approval and stale-evidence rejection.
- `adapters.py`: lazy adapters for existing local Whisper, SAPI, Ollama, OCR and visual-candidate functions; optional consent-gated cloud adapter.
- `bounded_loop.py`: bounded observe → propose → review → execute → verify loop, with zero automatic retries.
- `mcp_server.py`: bearer-authenticated loopback-only JSON-RPC service with four restricted tools.
- `hybrid_runtime.py`: composition helper for a configured V4 session.

## Safety properties

Every action is grounded in a current observation and short-lived evidence reference. The dispatcher recalculates risk using the trusted `SafetyGate`, rejects L4 and stale/under-classified actions, consumes human approvals once, and treats exceptions or failed postconditions as `OUTCOME_UNKNOWN`. Uncertain actions are never blindly retried. LIVE mode requires an explicit backend, verifier, real key/mouse release callbacks and a ready input monitor; Windows dispatch is blocked unless native hooks are active.

MCP binds only to loopback, requires a strong bearer token and exposes status, privacy-filtered observation summary, proposal, and execution of an already human-approved proposal. It does not expose shell, arbitrary input, screenshots or self-approval.

The local adapter factory is lazy and does not record audio, capture a screen or infer at construction time. The host must call the existing V4 privacy gate before capture. PRIVATE mode skips cloud. The optional cloud adapter is not itself a monthly-budget enforcer; it must be connected only to the existing budget-enforcing provider with explicit opt-in.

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

The observer, one-step proposer, evidence-bound OS backend and postcondition verifier remain host-owned integration points. No generic click/type backend is installed. Hybrid approvals are currently process-memory scoped; they do not survive a restart. Visual candidates remain geometric heuristics, not semantic button detection.

## Reference review

No source files were copied from either reference repository. Architecture patterns were reviewed from [open-skydive](https://github.com/Valen-Team/open-skydive) (Apache-2.0) and [freefall](https://github.com/walidboulanouar/freefall) (MIT); the implementation is native Python for Skyfall's contracts and privacy model.

## Release gate

Run the existing V4 suite and complete `docs/V4_PHYSICAL_ACCEPTANCE.md` plus `docs/HYBRID_PHYSICAL_ACCEPTANCE.md` on the target Windows 11 machine before enabling LIVE. Until then, keep production composition in DRY_RUN. This change is not a fully integrated or hardware-validated desktop operator.
