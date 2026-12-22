# V4 Policy and Provenance Model

Status: implemented as a deterministic library layer on branch `v4-foundation`.
It is not wired to an autonomous executor; no skill execution is enabled by importing it.

## Authority boundary

- The planner may propose node IDs, skill names, parameters and dependencies only.
- The planner cannot set risk, approvals, policy receipts, taint labels or verification status.
- Risk is calculated from the frozen trusted SkillRegistry, runtime-resolved values,
  registered risk-policy callbacks and the runtime-only TaintLedger.
- The PolicyGate evaluates and records approvals; it never invokes a skill, launches
  a process, sends a network request, or prompts the user.
- The executor/UI must obtain real human consent before calling
  `record_human_approval`. L3_EXPLICIT accepts typed confirmation only.
- L4_NEVER and BLOCK_ALL decisions cannot be approved.

## Risk calculation

Risk is monotonic. The effective level is the maximum of:

1. The SkillSpec base risk.
2. The minimum floor implied by the declared side effect.
3. The optional registered deterministic risk callback.
4. Taint escalation for untrusted or sensitive data entering external side-effect sinks.

| Side effect | Minimum risk |
|---|---|
| none | L1_AUTO |
| workspace_write | L2_CONFIRM |
| external_write | L3_EXPLICIT |
| ui_input | L2_CONFIRM |
| process_exec | L3_EXPLICIT |
| network | L2_CONFIRM |

A risk callback has a stable `risk_policy_id` and `risk_policy_version` in the
registry digest. The Python callable itself is never serialized. A callback that
throws or returns anything other than RiskLevel fails closed.

## Output-level taint

Taint labels are created by trusted runtime code, never by planner JSON.

- An output of a skill declared `reads_untrusted=True` receives UNTRUSTED taint.
- An output declared `sensitive=True` receives SENSITIVE taint.
- An output inherits taint from its declared source input parameters.
- `OutputSpec.taint_from_params=None` conservatively inherits from all input params.
- An explicit tuple narrows inheritance to the listed parameter names.
- `ParamRef` connects the downstream input to the exact upstream output provenance.
- Missing provenance fails closed. Taint is append-only; there is no automatic
  declassification or LLM-controlled "trusted" override.

A local workspace write may consume untrusted text without blanket escalation.
If UNTRUSTED or SENSITIVE data reaches network, UI input, process execution or an
external write, the minimum level becomes L3_EXPLICIT. This is not a substitute
for content validation, URL allowlists, or the existing cloud privacy gate.

## Approval binding

An approval hash is SHA-256 over the plan digest, node ID, canonical resolved
parameters and computed risk level. The StateStore additionally ties the approval
row to plan ID and node ID. Approval records are single-use and expire after the
configured TTL (default 120 seconds, bounded to 5–600 seconds).

The consumption path checks the exact hash, expiry and unused status in one
SQLite write transaction. A mismatch does not authorize execution. L3 approval
requires the host to identify the confirmation channel as typed.

## BLOCK_ALL

The gate reads privacy rules from a trusted provider and enforces enabled
BLOCK_ALL rules for title, process-name and URL-domain contexts. Failure to read
the blocklist fails closed. SKIP_CAPTURE is intentionally not treated as an
all-action block.

## Node state and recovery contract

The StateStore defines these important node states:

| State | Meaning | Recovery behavior |
|---|---|---|
| pending | Not started | Eligible for normal policy evaluation |
| awaiting_approval | Waiting for a human decision | Never auto-approved |
| running | Side effect may be in progress | Reclassified at startup |
| interrupted | Interrupted, idempotent local-safe work | Explicit safe retry only |
| outcome_unknown | External/non-idempotent outcome cannot be proven | Human reconciliation only; never requeued |
| completed | Post-condition verified by caller | Terminal |
| failed / cancelled / blocked / skipped | Terminal result | Never automatically replayed |

At startup, `recover_running_nodes` only classifies rows; it never executes anything.
Idempotent nodes with side effect `none` or `workspace_write` become
`interrupted`. Other running nodes become `outcome_unknown`. A human may reconcile
an `outcome_unknown` node as completed, failed or cancelled, with a note; it cannot
be set back to pending or running.

## Current limitations and next integration work

- PolicyGate is implemented and unit-tested but not connected to a DAG executor.
- The host must pass the registered plan ID, validated TaskNode and deterministic
  resolved parameters. It must not pass planner-supplied risk or taint fields.
- Runtime taint persistence across process restarts is not yet implemented; until
  it is, plans that depend on persisted external/untrusted outputs must be treated
  conservatively and cannot be resumed as trusted.
- The legacy SafetyGate/provider controls remain in force. PolicyGate is an
  additional V4 boundary, not a replacement for existing V1–V3 checks.
- The executor, runtime verifier and startup recovery UI are future milestones.
