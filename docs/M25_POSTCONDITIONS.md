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

## LIVE dispatcher integration

The evaluator is now part of the LIVE HybridActionDispatcher lifecycle:

1. The host resolves each approved proposal to a typed PostconditionSpec. Unsupported action types are rejected before dispatch.
2. Immediately before entering the OS backend, the dispatcher creates an ActionBinding containing the immutable proposal digest, target PID/HWND, pre-action observation identity/fingerprint, and monotonic dispatch time.
3. The backend runs under the existing PolicyGate, single-use ApprovalReviewManager receipt, Stop/takeover monitor, and input tracker.
4. The dispatcher releases all injected keys and mouse buttons before it requests a new post-action DesktopObservation.
5. The host evidence provider returns typed UIA/readback facts. The evaluator checks that the observation and evidence belong to the exact proposal, digest, PID/HWND, fresh observation and dispatch time.
6. Only VERIFIED permits the bounded loop to advance. FAILED, UNKNOWN, stale evidence, provider errors and observation identity changes become outcome_unknown; automatic retries remain disabled until explicit reconciliation. Stop, physical takeover and pause remain authoritative during verification; uncertainty is recorded without overwriting those task states, and resume/revise remains blocked until reconciliation.

The legacy (bool, reason) verifier is not accepted by the LIVE dispatcher. It remains available only to preserve non-LIVE/test construction compatibility and is never used to authorize a LIVE action.

## Windows host adapters

The Windows host registers three exact, host-owned adapter IDs:

- windows_host.uia_tree_change.v1: a click on an ordinary button, hyperlink or menu item is considered matched only when a fresh post-action UIA observation for the same PID/HWND has a different UIA-backed fingerprint from the proposal's pre-action fingerprint. The visual screenshot difference returned by the click helper is ignored as verification evidence.
- windows_host.uia_selection.v1: for CheckBox, RadioButton and TabItem controls whose pre-action state is available from a UIA Toggle or SelectionItem pattern, the proposal digest binds the pre-action selected state. The host derives the expected post-action state (toggle for CheckBox; selected for RadioButton/TabItem) and evaluates a fresh exact-target UIAControlEvidence object. Unknown pre-action state does not get guessed; the generic click fallback remains explicitly weaker.
- windows_host.edit_readback.v1: set_edit_text_exact performs the comparison inside the UIA adapter. Only the resulting boolean and the actual monotonic time of that comparison cross into the host evidence provider; submitted or read-back text is never included in the evidence object, output summary, or audit record. The evaluator allows this action-local readback to precede the final metadata observation, but still requires it to be after dispatch, fresh, and bound to the same proposal and PID/HWND.

The Windows EvaluationPolicy allowlists those exact UIA/readback adapter IDs. The evaluator's default allowlists remain empty. OCR, geometry and VLM hints cannot establish VERIFIED or FAILED.

These adapters are intentionally conservative. A UIA tree change for an ordinary click is a weak generic postcondition, not proof that an entire user objective has completed. A missing change or any ambiguous verification is surfaced as uncertain rather than silently retried. Checkable controls have a stronger state-based predicate only when their observed UIA state is available. Physical target-laptop acceptance is still required.

Run the evaluator and dispatcher tests with:

    python -m pytest tests/test_m25_postconditions.py tests/test_hybrid_runtime_control.py tests/test_hybrid_runtime.py


### Stop and takeover precedence

The dispatcher keeps the physical input monitor armed through post-action verification. If Stop, physical takeover, or pause occurs after the OS backend has been entered, the task state remains CANCELLED, TAKEN_OVER, or PAUSED; recording an uncertain action no longer overwrites that state. The proposal is still retained as uncertain, and resume/revise remains blocked until the matching proposal is explicitly reconciled.
