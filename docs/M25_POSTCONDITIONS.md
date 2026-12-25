# M25: Typed Postcondition Evaluation

## Purpose

orchestrator/postconditions.py provides a pure, fail-closed evaluator for deciding whether one bounded desktop action reached its declared postcondition. It separates observed state from action dispatch and approval authority.

The evaluator does not capture the screen, inspect controls, send input, approve actions, retry, or persist evidence. A host adapter supplies typed evidence, then the evaluator binds that evidence to one proposal and one fresh post-action observation.

## Evidence contract

- ActionBinding binds the exact proposal ID and digest, target PID/HWND identity, pre-action observation identity/fingerprint, and monotonic dispatch time.
- PostActionObservation is a metadata-only view of the fresh post-action DesktopObservation.
- UIAControlEvidence carries bounded control-state facts from an explicitly trusted UIA adapter. It carries no accessible text or control value. An absent control is proof only when the UIA adapter declares the inspected tree complete.
- ReadbackEvidence contains only a boolean matched result and a stable condition ID. The trusted adapter must compare expected and actual values inside its own boundary; raw values must never be passed to this module.
- VisualHintEvidence can describe OCR, geometry, or vision hints, but it is non-authoritative.

## Outcomes

| Status | Meaning |
|---|---|
| VERIFIED | Fresh evidence from an allowlisted UIA or readback adapter proves the exact condition for this action and observation. |
| FAILED | Fresh trusted evidence proves the declared condition is not satisfied. |
| UNKNOWN | Evidence is missing, stale, mismatched, untrusted, incomplete, or contradictory. OCR/geometry/vision-only evidence always remains UNKNOWN. |

Stable PostconditionReason values explain the outcome without storing user text or values. Conflicting trusted evidence returns UNKNOWN, not a guessed result.

## Trust configuration

The host must construct EvaluationPolicy with exact adapter IDs it owns and has audited. The default allowlists are empty, so no adapter is trusted by default. Never allow a planner, model response, external page, or user-controlled string to register a trusted adapter.

The evaluator enforces short monotonic freshness windows and checks the proposal digest, PID/HWND, post-action observation ID, observation fingerprint, and action dispatch time. A pre-action observation cannot be reused as post-action proof.

## Current integration boundary

This is an isolated M25 component. The existing HybridActionDispatcher boolean verifier hook is not yet replaced or wired to this evaluator. Production wiring must be added only alongside audited host-side UIA/readback adapters, action-specific postcondition mappings, and tests proving the same policy/approval/Stop boundaries remain authoritative.

Run its isolated tests with:

    python -m pytest tests/test_m25_postconditions.py
