# Skyfall V4 Policy and Provenance Model

**Status:** The deterministic V4 DAG PolicyGate is integrated with the guided V4 executor on `v4-foundation` and its descendant `v4-hybrid-runtime` review branch. The separate hybrid desktop action path still uses its own `SafetyGate`-based risk classification and approval manager. Unifying those paths under one authority is an open M21 task tracked in [PROJECT_STATUS.md](PROJECT_STATUS.md).

## Authority boundary

- The planner may propose node IDs, skill names, parameters and dependencies only.
- The planner cannot set risk, approvals, policy receipts, taint labels or verification status.
- Risk is calculated from the frozen trusted SkillRegistry, runtime-resolved values, registered risk-policy callbacks and the runtime-only TaintLedger.
- The V4 DAG PolicyGate evaluates and records approvals; it never invokes a skill, launches a process, sends a network request, or prompts the user.
- The executor/UI must obtain real human consent before calling `record_human_approval`. L3_EXPLICIT accepts typed confirmation only.
- L4_NEVER and BLOCK_ALL decisions cannot be approved.
- The hybrid desktop adapter currently has a separate action risk/approval layer. Its metadata receipts are persisted through the V4 StateStore, but this does not yet make the V4 DAG PolicyGate the single approval authority for both runtimes.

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

A risk callback has a stable `risk_policy_id` and `risk_policy_version` in the registry digest. The Python callable itself is never serialized. A callback that throws or returns anything other than RiskLevel fails closed.

## Output-level taint

Taint labels are created by trusted runtime code, never by planner JSON.

- An output of a skill declared `reads_untrusted=True` receives UNTRUSTED taint.
- An output declared `sensitive=True` receives SENSITIVE taint.
- An output inherits taint from its declared source input parameters.
- `OutputSpec.taint_from_params=None` conservatively inherits from all input params.
- `ParamRef` connects the downstream input to the exact upstream output provenance.
- Missing provenance fails closed. Taint is append-only; there is no automatic declassification or LLM-controlled "trusted" override.

A local workspace write may consume untrusted text without blanket escalation. If UNTRUSTED or SENSITIVE data reaches network, UI input, process execution or an external write, the minimum level becomes L3_EXPLICIT. This is not a substitute for content validation, URL allowlists, or the existing cloud privacy gate.

## Approval binding

An approval hash is SHA-256 over the plan digest, node ID, canonical resolved parameters and computed risk level. The StateStore additionally ties the approval row to plan ID and node ID. Approval records are single-use and expire after the configured TTL (default 120 seconds, bounded to 5–600 seconds).

The consumption path checks the exact hash, expiry and unused status in one SQLite write transaction. A mismatch does not authorize execution. L3 approval requires the host to identify the confirmation channel as typed.

## BLOCK_ALL

The gate reads privacy rules from a trusted provider and enforces enabled BLOCK_ALL rules for title, process-name and URL-domain contexts. Failure to read the blocklist fails closed. SKIP_CAPTURE is intentionally not treated as an all-action block.

## Node state and recovery contract

The StateStore defines node states including pending, awaiting_approval, running, paused, interrupted, outcome_unknown, completed, failed, cancelled, blocked and skipped.

- Startup recovery is inspection-only; it never automatically replays an interrupted task.
- Non-idempotent or uncertain work is represented as `outcome_unknown` and requires human reconciliation.
- A saved plan or approval receipt is not permission to resume a desktop action without fresh evidence and a new valid authorization decision.

## Hybrid integration work remaining

The hybrid runtime has its own `ApprovalReviewManager` and recomputes action risk using `SafetyGate`. It records metadata-only receipts through `StateStore`, but executable proposal objects and their sensitive values remain in memory. M21 must move the hybrid dispatcher behind the V4 PolicyGate authority without weakening the stricter existing V4 policy or introducing a second permission ledger.

See [hybrid integration](hybrid_integration.md) and [the implementation tracker](PROJECT_STATUS.md).
