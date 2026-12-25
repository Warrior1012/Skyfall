# M21 secret-flow audit and hardening

**Audit baseline:** `integration/v4-release` at `be927f9e38df9ebc1b86d9c44f5d228129b80c45` (M29 integrated; PR #27 merged).  
**Scope:** software data-flow review of V4 skill contracts, executor/DAG propagation, SessionVault, StateStore/recovery, task checkpoints, artifacts, policy/planner/approval surfaces, MCP/Central Host IPC, and verifier/retry/resume boundaries.

## Secret-flow inventory

| Sensitive source | Transform and propagation | Permitted consumer | Persistence / logging boundary |
|---|---|---|---|
| Direct parameters declared `ParamSpec.sensitive` (including credentials, private paths, browser targets and user text) | Executor now converts the resolved value to a `SecretParamRef` before calling `PolicyGate.assess`. The reference is reused across a same-process approval pause while unexpired. | The exact registered V4 skill receives the reference in immutable params and may decode it through `ExecutionContext.read_sensitive_param` using its own `v4_skill:<name>` capability. | Plan objective and parameter history are redacted by `StateStore.create_plan`; policy risk callbacks, blocklist context and approval digest see the opaque handle, not the plaintext. |
| Sensitive DAG output or output inheriting sensitive input taint | `TaintLedger` inherits sensitive labels through declared `taint_from_params`; executor stores the output in SessionVault and propagates only a `SecretParamRef` to downstream nodes. | A downstream skill whose corresponding input is itself declared sensitive; cross-skill capability is checked by SessionVault. | Sensitive output JSON is excluded from `v4_plan_nodes.output_json`; a historical value newly classified sensitive is deleted from that output JSON during hydration, with an audit event. |
| Secret references in DAG `ParamRef` edges | Source output provenance and consumer parameter contract are rechecked by executor; missing provenance, non-sensitive consumers, and untainted references fail closed. | Only a declared sensitive sink with the matching skill capability. | References may appear in process memory/checkpoints only as opaque handles; the referenced plaintext is not serialized. |
| Credential/provider secrets | M29 credential management uses Windows Credential Manager; configuration retains provider/key identifiers rather than raw API keys. | Provider adapter at the point of use. | Never commit credentials; rotating/redacted operational logs; no credential values in config or release artifacts by contract. |
| Hybrid typed text / sensitive control input | V4 PolicyGate requires `sv1:` secret reference for text entry; sensitive controls are excluded. Windows text sink is capability-bound. | `windows_host.text_entry` only, after its approval/dispatch contract. | Approval preview/receipt contains proposal digests and target metadata, not entered text. |
| Desktop/UIA observations and artifacts | UIA and scoped capture are local-only, privacy-gated, exact-window-bound. Sensitive task/artifact outputs retain sensitivity metadata. | Explicit local task consumer or user-visible artifact path after applicable policy checks. | Checkpoints hold metadata and redacted node rows; StateStore artifact table stores path/hash/size, not file bytes. Workspace artifact bytes remain local and may intentionally contain user data; they are not automatically safe to export or publish. |

## Reviewed transformation and sink boundaries

- **Registered skills/contracts:** reviewed the frozen registry and the V4 adapters in `orchestrator/skills/{coding,creator,creator_skill,deck,desktop,imports,research}.py`. Each `SkillSpec` defines typed inputs and outputs; secret-bearing inputs use `ParamSpec.sensitive`, and output propagation is explicit or conservative by default. Coding/import/desktop/research paths call `read_sensitive_param` at the adapter boundary. Non-sensitive summaries are only safe when the output contract excludes sensitive input taint.
- **DAG outputs and inter-node references:** `TaintLedger.input_taints/record_outputs` is process-local and immutable; executor checks source output type, taint, consumer declaration and the actual `SecretParamRef`. A reference is never accepted as an untainted ordinary value.
- **SessionVault lifecycle:** mutable UTF-8 `bytearray` buffers are wiped on consume, expiry, explicit discard, clear and plan/session shutdown. The new `contains` query purges expired records before reuse. Per-skill capability tokens are checked against the exact caller skill.
- **StateStore, checkpoints and recovery:** V4 schema migrations are versioned and transactional; migration 3 copies legacy DAG/hybrid approvals to the unified schema-v3 receipt table without deleting source rows. New history redacts sensitive plan parameters and outputs. Executor hydration reclassifies completed historical outputs under the current contract; when a prior output has become sensitive, that value is removed from persisted output JSON without deleting the surrounding plan/node history. A dependent node cannot be resumed when its sensitive dependency was intentionally redacted.
- **Artifacts and export:** artifact metadata records confined workspace-relative paths, SHA-256 and size; it does not copy artifact bytes into SQLite. Sensitive artifact content remains in the local workspace and must not be passed to a cloud/export sink unless a separately approved workflow permits it.
- **Planner and policy:** private execution mode is local-only; policy callbacks receive staged values. Approval canonicalization hashes opaque references and preview builders omit raw parameters. Policy rejection and execution results use bounded error codes rather than exception content.
- **MCP and Central Host IPC:** MCP result filtering rejects sensitive key names and raw visual/text values; Named Pipe IPC is strict bounded JSON, never pickle. Secrets are not allowed as arbitrary MCP result fields. Host-side callback errors should remain code-only and must not serialize raw skill parameters.
- **CLI, application logs and exceptions:** operational logging is configured with redaction/rotation; execution returns error codes and does not expose caught skill exception messages. Never log a secret value, decoded payload, checkpoint body or credential object.
- **Verifiers, postconditions, retry and resume:** verifier failures are collapsed to a bounded failure result; cancellation and failed execution release plan-owned vaults except an intentional paused same-process task. Unknown desktop/network outcomes are not blindly retried. Restart cannot restore a SessionVault plaintext value from SQLite.

## Adversarial regression coverage added

- Sensitive direct input is now staged before risk callbacks, blocklist context construction and approval hashing. A pause/resume regression asserts the same unexpired opaque reference is reused and the plaintext reaches only the registered local skill consumer.
- Legacy DAG/hybrid approval migration is exercised with populated v1/v2 tables. The test reopens the database and verifies both new unified receipts and old historical source rows remain present.
- Existing tests continue to cover sensitive output taint inheritance, rejection of unauthorized cross-skill flow, legacy sensitive-output redaction, single-use approval receipts, vault expiry/discard/clear buffer overwrites, same-process resume and cancellation behavior.

## Memory-zeroization limitation

SessionVault overwrites only the mutable buffers that it owns. Python `str` objects, decoded JSON values, immutable `bytes`, provider/library copies, OS buffers and interpreter-managed temporaries cannot be reliably zeroized by this application. The implementation makes no claim of perfect memory zeroization or physical acceptance.

## Remaining limitations / software acceptance gates

- A code-level scan cannot prove that an arbitrary third-party skill/provider never copies values into unmanaged memory; each new skill must declare sensitive inputs/outputs and be reviewed at its sink.
- Local workspace artifacts may deliberately contain private source material. Their metadata is protected, but content-level secret scanning is not a proof that arbitrary user files contain no credentials.
- Process-crash recovery cannot reconstruct in-memory SessionVault payloads; tasks that depend on redacted secret outputs are not resumable after restart and require fresh input/reconciliation.
- Full Windows/Python 3.11 focused and repository CI evidence must be green before this milestone is marked COMPLETE. Physical acceptance and interpreter-wide zeroization are explicitly excluded.
