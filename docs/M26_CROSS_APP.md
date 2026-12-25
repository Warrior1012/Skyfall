# M26: Cross-Application DAG Execution

## Status

M26 introduces a reusable cross-application execution boundary around the existing V4 DAG executor. It does not replace the V4 planner, PolicyGate, approval ledger, StateStore, Workspace, SessionVault, cancellation token, or skill runtime registry.

The implementation includes a generic Windows top-level-window backend in `orchestrator/windows_cross_app.py`, and a host-adapter driven switching contract. Interactive multi-application acceptance is still required; hosted tests do not prove that Windows activation, HWND reuse checks, DPI behavior, foreground changes, Stop/takeover hooks or application-specific UIA providers work on a physical desktop.

## Task and window scope

`TaskScope` owns one exact V4 plan ID and Workspace, the explicitly allowed application identities and PID/HWND bindings, per-node application classifications, in-memory per-window observations, SessionVault references, checkpoint metadata and cancellation state.

Each DAG node must be classified as exactly one of:
- application-bound to one task-allowlisted application;
- an explicit `switch_application` node targeting one allowlisted application; or
- explicitly application-independent.

Unclassified nodes are rejected. Application identity is a host-supplied SHA-256 fingerprint of the trusted executable/package identity; process names are only a secondary consistency filter. Window titles are represented only by hashes and never select a target. The registry binds the complete PID/HWND/application tuple and rejects a reused or changed identity.

## Host boundary and switching

`AllowedWindowRegistry` and `ApplicationSwitchController` accept trusted host callbacks for top-level window enumeration, exact bound-window activation, foreground inspection and UIA observation. They do not use title matching to activate windows. The generic `WindowsWindowBackend` supplies these callbacks using Win32 top-level enumeration, exact HWND activation, foreground inspection and privacy-filtered UIA observation. It fingerprints the canonical executable path plus on-disk file contents by default. A production host should inject an identity resolver that additionally enforces Authenticode/package publisher policy before allowlisting an application.

A switch is represented by a non-idempotent `switch_application` skill with a minimum L2 risk and UI_INPUT side effect. It can only run as a validated V4 DAG node through `Executor`; the V4 PolicyGate calculates risk and Executor consumes the real approval receipt before invoking the skill. The TaskScope is bound to the exact validated plan and registry digests, and the switch controller checks that the consumed PolicyReceipt matches the active plan and switch node. L3 actions retain the existing typed approval requirement.

After activation, the controller polls for the exact foreground identity, revalidates the live PID/HWND binding and collects a new DesktopObservation from the target. Any cancellation, stale/mismatched observation, focus timeout or identity drift invalidates the active scope and requires user takeover. Each application-bound node receives a fresh observation before execution and a fresh foreground/window check after execution.

## DAG dataflow and artifacts

The existing V4 `ParamRef` dependency machinery continues to enforce explicit DAG dependencies and SkillSpec input/output schemas. M26 adds `ValueType.ARTIFACT_REF`, an immutable typed reference that binds task ID, relative workspace path, SHA-256 content digest, size, media type and sensitivity. The referenced bytes remain in the task Workspace and are read only after revalidating task ownership, path confinement and content hash.

Sensitive outputs retain the existing V4 taint ledger and SessionVault flow. The reference is carried as SecretParamRef when tainted; it is not serialized into plan history or checkpoint metadata. A sensitive artifact reference must also be declared sensitive by its output SkillSpec. Plaintext secret values are never written to the M26 checkpoint.

## Checkpoint, resume and recovery

M26 checkpoints are metadata-only workspace artifacts bound to task ID, plan digest and skill-registry digest. They contain node states, current app/window metadata and non-sensitive artifact references, but never observations, secrets, secret handles or output values. On resume, the durable V4 StateStore remains authoritative; checkpoint and database state are reconciled, artifact hashes are rechecked and old observations are discarded. An `outcome_unknown` node prevents unattended resume.

Consequential operations are never automatically retried after uncertain dispatch. The `Executor.prepare_interrupted_resume()` API wraps V4 StateStore's interrupted-plan preparation and requires explicit human confirmation. It revalidates the exact plan/registry, checkpoint, artifact hashes and every node contract before StateStore requeues only idempotent local-safe interrupted nodes. It refuses any unresolved `outcome_unknown` state. Human reconciliation alone does not recreate missing sensitive outputs or stale observations; a new plan may be required. M26's optional postcondition validator must be a trusted host callback that validates typed M25 evidence against the exact action before a human reconciliation is accepted. Without that callback, reconciliation fails closed.

## Deliberate limitations

- The Windows backend is an opt-in host adapter; no application is implicitly allowlisted. The caller must construct ApplicationIdentity values from the trusted identity resolver and explicitly bind PID/HWND pairs.
- The current base branch contains an isolated hybrid runtime and V4 boolean verifier contract. The separately proposed M25 typed postcondition evaluator is not merged into this base and is not changed by M26. A host-side M25 adapter remains integration work.
- No new application is implicitly authorized; no shell or arbitrary process launch is introduced.
- The controller cannot prove cryptographic publisher identity by itself. The trusted host must resolve executable/package identity and signer policy before constructing ApplicationIdentity.
- Hosted CI is not physical Windows acceptance.

## Focused tests

`python -m pytest -q tests/test_m26_cross_app.py tests/test_v4_executor.py tests/test_v4_workspace.py tests/test_secret_vault.py tests/test_scoped_capture.py`

Full repository CI is configured in `.github/workflows/windows-tests.yml` and runs `python -m pytest -q -rs` on Windows/Python 3.11.
