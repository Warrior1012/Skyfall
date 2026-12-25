# M25: Typed Postcondition Evaluation

## Purpose

orchestrator/postconditions.py provides a pure, fail-closed evaluator for deciding whether one bounded desktop action reached its declared postcondition. It separates observed state from action dispatch and approval authority.

The evaluator does not capture the screen, inspect controls, send input, approve actions, retry, or persist evidence. A host adapter supplies typed evidence, then the evaluator binds that evidence to one proposal and one fresh post-action observation.

## Evidence contract

- ActionBinding binds the exact proposal ID and digest, target PID/HWND identity, pre-action observation identity/fingerprint, and monotonic dispatch time.
- PostActionObservation is a metadata-only view of the fresh post-action DesktopObservation. It carries the UIA tree-completeness bit.
- UIAControlEvidence carries bounded state facts from an explicitly trusted adapter. It includes only exact control identity and booleans such as present, enabled, visible and selected. It carries no accessible text or control value.
- An absent control is proof only when the UIA adapter declares that the bounded traversal reached the end of the tree. The host probes one node beyond its 80-element observation cap to distinguish complete from truncated trees.
- ReadbackEvidence contains only a boolean matched result and a stable condition ID. The trusted adapter compares expected and actual values inside its own boundary; raw values must never be passed to this module.
- VisualHintEvidence can describe OCR, geometry or vision hints, but it is non-authoritative.

## Outcomes

| Status | Meaning |
|---|---|
| VERIFIED | Fresh evidence from an allowlisted UIA or readback adapter proves the exact condition for this action and observation. |
| FAILED | Fresh trusted evidence proves the declared condition is not satisfied. |
| UNKNOWN | Evidence is missing, stale, mismatched, untrusted, incomplete or contradictory. OCR/geometry/vision-only evidence always remains UNKNOWN. |

Stable PostconditionReason values explain the outcome without storing user text or values. Conflicting trusted evidence returns UNKNOWN, not a guessed result.

## Trust configuration

The host constructs EvaluationPolicy with exact adapter IDs it owns and has audited. The default allowlists are empty, so no adapter is trusted by default. A planner, model response, external page or user-controlled string can never register a trusted adapter.

The evaluator enforces short monotonic freshness windows and checks the proposal digest, PID/HWND, post-action observation ID, observation fingerprint and action dispatch time. A pre-action observation cannot be reused as post-action proof.

## LIVE dispatcher integration

1. The host resolves each approved proposal to a typed PostconditionSpec. Unsupported action types are rejected before dispatch.
2. Immediately before entering the OS backend, the dispatcher creates an ActionBinding containing the immutable proposal digest, target PID/HWND, pre-action observation identity/fingerprint and monotonic dispatch time.
3. The backend runs under the existing PolicyGate, single-use ApprovalReviewManager receipt, Stop/takeover monitor and input tracker.
4. The dispatcher releases all injected keys and mouse buttons before it requests a new post-action DesktopObservation.
5. The host evidence provider returns typed UIA/readback facts. The evaluator checks that evidence belongs to the exact proposal, digest, PID/HWND, fresh observation and dispatch time.
6. Only VERIFIED permits the bounded loop to advance. FAILED, UNKNOWN, stale evidence, provider errors and observation identity changes become outcome_unknown; automatic retries remain disabled until explicit reconciliation. Stop, physical takeover and pause remain authoritative during verification; uncertainty is recorded without overwriting those task states, and resume/revise remains blocked until reconciliation.

The legacy (bool, reason) verifier is not accepted by the LIVE dispatcher. It remains available only for non-LIVE/test construction compatibility and is never used to authorize a LIVE action.

## Windows host postcondition catalog

The Windows host registers three exact, host-owned adapters:

- **windows_host.uia_inactive.v1** — for Button, Hyperlink and MenuItem clicks. The postcondition is bound to the exact target's control type, automation ID and accessible label. It is VERIFIED only from a complete post-action UIA tree and when that exact target is absent, disabled, or hidden. A target that remains visible and enabled is FAILED. Any truncated tree, ambiguous target, or unavailable state yields UNKNOWN; the completeness requirement applies even when the target is present. A generic fingerprint change or screenshot difference is never enough.
- **windows_host.uia_selection.v1** — for CheckBox, RadioButton and TabItem. The proposal binds the pre-action selected state when available. CheckBox clicks are rejected before proposal dispatch when the pre-action toggle state is unavailable; the expected state is the inverse of the observed state. RadioButton and TabItem postconditions require the exact target to be selected. The evaluator consumes a fresh exact-target UIAControlEvidence object.
- **windows_host.edit_readback.v1** — set_edit_text_exact performs the comparison inside the UIA adapter. Only the resulting boolean and the actual monotonic time of that comparison cross into the evidence provider. Submitted or read-back text is never included in the evidence object, output summary or audit record. The comparison must be after dispatch, fresh and bound to the same proposal and PID/HWND.

The tree-completeness flag is carried through DesktopObservation and PostActionObservation and participates in the observation fingerprint. Both inactive-state and selection-state postconditions require a complete bounded tree; a truncated list cannot establish exact target identity, even when a matching node is visible.

The Windows EvaluationPolicy allowlists only those exact UIA/readback adapter IDs. Evaluator defaults remain deny-by-default. OCR, geometry and VLM hints cannot establish VERIFIED or FAILED.

These contracts verify a bounded UI action, not the user's entire multi-step objective. A button that remains enabled/visible, a hyperlink whose target cannot be proven inactive, or a truncated/ambiguous UIA tree is not treated as success. The action is surfaced as outcome_unknown and cannot be silently retried. Application-specific side effects beyond these observable UIA transitions require a separate typed readback adapter; there is no coordinate-only or visual-only fallback.

## Tests

Run the evaluator, Windows host adapter, and dispatcher recovery suites with:

    python -m pytest tests/test_m25_postconditions.py tests/test_hybrid_windows_host.py tests/test_hybrid_runtime_control.py tests/test_hybrid_runtime.py

Hosted Windows CI runs the complete repository test suite. The M25 software definition of done does not require physical target-laptop acceptance; no physical test result is claimed.

### Stop, takeover and recovery precedence

The dispatcher keeps the input monitor armed through post-action verification. If Stop, physical takeover or pause occurs after the OS backend has been entered, task state remains CANCELLED, TAKEN_OVER or PAUSED; recording an uncertain action does not overwrite that state. The proposal remains uncertain, and resume/revise is blocked until that exact proposal is explicitly reconciled.

Input-release failures retain only the exact failed key or mouse item for retry. A postcondition provider/observer failure also produces outcome_unknown, blocks automatic retries, and requires explicit reconciliation before another action can be dispatched.
