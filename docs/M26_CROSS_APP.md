# M26: Cross-Application DAG Execution

## Status

M26 introduces a reusable cross-application execution boundary around the existing V4 DAG executor. It does not replace the V4 planner, PolicyGate, approval ledger, StateStore, Workspace, SessionVault, cancellation token, or skill runtime registry.

The software implementation includes a generic Windows top-level-window backend, publisher-pinned executable identity, process-incarnation-aware PID/HWND binding, typed M25 postcondition evaluation and M26 reconciliation. Only interactive multi-application acceptance remains open; hosted tests do not prove that Windows activation, DPI behavior, foreground changes, Stop/takeover hooks or application-specific UIA providers work on a physical desktop.

## Task and window scope

`TaskScope` owns one exact V4 plan ID and Workspace, the explicitly allowed application identities and PID/HWND bindings, per-node application classifications, in-memory per-window observations, SessionVault references, checkpoint metadata and cancellation state.

Each DAG node must be classified as exactly one of:
- application-bound to one task-allowlisted application;
- an explicit `switch_application` node targeting one allowlisted application; or
- explicitly application-independent.

Unclassified nodes are rejected. The default Windows backend validates Authenticode status with Windows and requires the signer thumbprint to be explicitly pinned for each application ID. Application identity is a SHA-256 fingerprint of canonical executable path, binary contents and signer thumbprint; process names are only a secondary consistency filter. Each window binding also includes the process creation FILETIME, so a reused PID/HWND from a new process incarnation is rejected. Window titles are represented only by hashes and never select a target.

## Host boundary and switching

`AllowedWindowRegistry` and `ApplicationSwitchController` accept trusted host callbacks for top-level window enumeration, exact bound-window activation, foreground inspection and UIA observation. They do not use title matching to activate windows. The generic `WindowsWindowBackend` supplies these callbacks using Win32 top-level enumeration, exact HWND activation, foreground inspection and privacy-filtered UIA observation. Its default resolver uses native WinVerifyTrust/CryptoAPI (no shell process), pins each app to an explicit signer-certificate SHA-256 thumbprint allowlist, and includes canonical executable path and on-disk SHA-256 in the application fingerprint. A custom identity resolver must return the identity hash, process name, signer thumbprint and process creation time, and must be treated as trusted host code. Example configuration: `WindowsWindowBackend(safety_gate, trusted_publisher_thumbprints={"editor": {"<64-hex signer SHA-256>"}})`.

A switch is represented by a non-idempotent `switch_application` skill with a minimum L2 risk and UI_INPUT side effect. It can only run as a validated V4 DAG node through `Executor`; the V4 PolicyGate calculates risk and Executor consumes the real approval receipt before invoking the skill. The TaskScope is bound to the exact validated plan and registry digests, and the switch controller checks that the consumed PolicyReceipt matches the active plan and switch node. L3 actions retain the existing typed approval requirement.

After activation, the controller polls for the exact foreground identity, revalidates the live PID/HWND binding and collects a new DesktopObservation from the target. Any cancellation, stale/mismatched observation, focus timeout or identity drift invalidates the active scope and requires user takeover. Each application-bound node receives a fresh observation before execution and a fresh foreground/window check after execution.

## DAG dataflow and artifacts

The existing V4 `ParamRef` dependency machinery continues to enforce explicit DAG dependencies and SkillSpec input/output schemas. M26 adds `ValueType.ARTIFACT_REF`, an immutable typed reference that binds task ID, relative workspace path, SHA-256 content digest, size, media type and sensitivity. The referenced bytes remain in the task Workspace and are read only after revalidating task ownership, path confinement and content hash.

Sensitive outputs retain the existing V4 taint ledger and SessionVault flow. The reference is carried as SecretParamRef when tainted; it is not serialized into plan history or checkpoint metadata. A sensitive artifact reference must also be declared sensitive by its output SkillSpec. Plaintext secret values are never written to the M26 checkpoint.

## Checkpoint, resume and recovery

M26 checkpoints are metadata-only workspace artifacts bound to task ID, plan digest and skill-registry digest. They contain node states, current app/window metadata and non-sensitive artifact references, but never observations, secrets, secret handles or output values. On resume, the durable V4 StateStore remains authoritative; checkpoint and database state are reconciled, artifact hashes are rechecked and old observations are discarded. An `outcome_unknown` node prevents unattended resume.

Consequential operations are never automatically retried after uncertain dispatch. The `Executor.prepare_interrupted_resume()` API wraps V4 StateStore's interrupted-plan preparation and requires explicit human confirmation. It revalidates the exact plan/registry, checkpoint, artifact hashes and every node contract before StateStore requeues only idempotent local-safe interrupted nodes. It refuses any unresolved `outcome_unknown` state. Human reconciliation alone does not recreate missing sensitive outputs or stale observations; a new plan may be required. M26 consumes the typed M25 `ActionBinding`, `PostconditionResult` and `PostconditionStatus` contracts. An application-bound skill registers its immutable action binding immediately before dispatch through `ExecutionContext.bind_postcondition_action()`. M26 writes only the binding's IDs, hashes, PID/HWND and monotonic dispatch timestamp to a workspace metadata ledger; it never stores proposal parameters, accessible text or secret values. This lets a new TaskScope restore the exact binding after a process restart without restoring the old observation. Reconciliation requires an `M26PostconditionEvidence` envelope bound to the exact task, plan, DAG node, pre-action observation, PID/HWND and proposal; a trusted host callback must cross-check the M25 result against its own dispatched-action ledger. Only VERIFIED or FAILED results can be considered, and both still require explicit human confirmation. UNKNOWN, stale, untrusted, mismatched or unregistered results fail closed.

## Deliberate limitations

- The Windows backend remains opt-in; no application is implicitly allowlisted. Each application requires a configured trusted publisher thumbprint and an explicit PID/HWND/process-incarnation binding.
- The M25 pure typed evaluator is included unchanged as `orchestrator/postconditions.py` (the same content as the separately proposed M25 PR); M26 adds the task/plan/node/action envelope and trusted ledger callback needed for reconciliation. M26 does not modify M25's dispatcher or host files.
- No new application is implicitly authorized; no shell or arbitrary process launch is introduced.
- Hosted CI is not physical Windows acceptance. Interactive target-machine validation remains the sole M26 acceptance item outside this software PR.

## Focused tests

`python -m pytest -q tests/test_m26_cross_app.py tests/test_v4_executor.py tests/test_v4_workspace.py tests/test_secret_vault.py tests/test_scoped_capture.py`

Full repository CI is configured in `.github/workflows/windows-tests.yml` and runs `python -m pytest -q -rs` on Windows/Python 3.11.
