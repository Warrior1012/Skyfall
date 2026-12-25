"""Sequential, policy-gated V4 plan executor.

The executor accepts only ValidatedPlan objects and pre-registered skill
bindings. It never interprets shell strings or imports skills from plan data.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
from types import MappingProxyType
from typing import Any, Callable, Mapping

from .contracts import ParamRef, RiskLevel, SideEffect, ValidatedPlan, ValueType
from .policy import PolicyError, PolicyGate, TaintLabel
from .registry import SkillRegistry
from .skills.base import (
    CancellationToken, ExecutionCancelled, ExecutionContext,
    SkillBindingError, SkillRuntimeRegistry,
)
from .state import StateError, StateStore
from .workspace import Workspace, WorkspaceError
from .gpu import GpuError, GpuLeaseManager
from .secret_vault import SecretParamRef, SessionVault, contains_credential_material
from .cross_app import ArtifactReference, CrossAppError, TaskScope, UnknownDesktopOutcome, validate_cross_app_plan


class ExecutionError(RuntimeError):
    """A plan cannot be executed safely or a skill failed verification."""


@dataclass(frozen=True)
class ExecutionResult:
    plan_id: str
    status: str
    completed_nodes: tuple[str, ...]
    failed_node: str | None = None
    error_code: str | None = None


ApprovalHandler = Callable[[object], str | bool | None]


def _to_plain(value: Any) -> Any:
    if isinstance(value, ArtifactReference):
        return value.to_dict()
    if isinstance(value, ParamRef):
        raise ExecutionError("Unresolved ParamRef reached the skill boundary.")
    if isinstance(value, Mapping):
        return {key: _to_plain(child) for key, child in value.items()}
    if isinstance(value, (tuple, list)):
        return [_to_plain(child) for child in value]
    return value


def _json_safe(value: Any) -> bool:
    try:
        json.dumps(_to_plain(value), ensure_ascii=False, allow_nan=False)
        return True
    except (TypeError, ValueError, ExecutionError):
        return False


class Executor:
    """Runs validated DAG nodes sequentially on one foreground desktop/runtime."""

    def __init__(
        self,
        registry: SkillRegistry,
        state_store: StateStore,
        policy_gate: PolicyGate,
        runtime: SkillRuntimeRegistry,
        gpu_manager: GpuLeaseManager | None = None,
    ):
        if not isinstance(registry, SkillRegistry) or not registry.frozen:
            raise ExecutionError("Executor requires a frozen SkillRegistry.")
        if not isinstance(state_store, StateStore):
            raise ExecutionError("Executor requires a V4 StateStore.")
        if not isinstance(policy_gate, PolicyGate) or policy_gate.registry.digest != registry.digest:
            raise ExecutionError("PolicyGate registry does not match the executor registry.")
        if not isinstance(runtime, SkillRuntimeRegistry) or not runtime.frozen:
            raise ExecutionError("Executor requires frozen runtime skill bindings.")
        if runtime.contract_registry.digest != registry.digest:
            raise ExecutionError("Runtime bindings were created for a different registry.")
        self.registry = registry
        self.state_store = state_store
        self.policy_gate = policy_gate
        if gpu_manager is not None and not isinstance(gpu_manager, GpuLeaseManager):
            raise ExecutionError("gpu_manager must be a GpuLeaseManager.")
        self.runtime = runtime
        self.gpu_manager = gpu_manager
        self._session_outputs: dict[str, dict[str, dict[str, Any]]] = {}
        self._plan_vaults: dict[str, SessionVault] = {}
        self._staged_secret_inputs: dict[str, dict[tuple[str, str], SecretParamRef]] = {}
        self._task_scopes: dict[str, TaskScope] = {}

    def clear_plan_secrets(self, plan_id: str) -> None:
        """Wipe all vault-owned buffers and in-memory output handles for one plan."""
        vault = self._plan_vaults.pop(plan_id, None)
        if vault is not None:
            vault.clear()
        scope = self._task_scopes.pop(plan_id, None)
        if scope is not None:
            scope.close(clear_secrets=True)
        self._staged_secret_inputs.pop(plan_id, None)
        self._session_outputs.pop(plan_id, None)

    def clear_all_secrets(self) -> None:
        """Clear all active plan vaults during session shutdown."""
        for plan_id in tuple(self._plan_vaults):
            self.clear_plan_secrets(plan_id)

    @staticmethod
    def _encode_secret_payload(value: Any) -> str:
        try:
            return json.dumps(
                value, ensure_ascii=False, sort_keys=True,
                separators=(",", ":"), allow_nan=False,
            )
        except (TypeError, ValueError, RecursionError):
            raise ExecutionError("Sensitive value could not be encoded into the ephemeral vault.") from None

    def _stage_sensitive_params(
        self, spec, resolved, vault: SessionVault, *, plan_id: str, node_id: str,
    ):
        """Replace sensitive values with stable vault handles before policy callbacks.

        The cache is process-local and keyed by the immutable plan/node/parameter
        identity. It lets an approval pause reuse the same unexpired handle
        without creating orphan vault entries on each resume attempt.
        """
        skill_params = dict(resolved)
        secret_inputs: dict[str, SecretParamRef] = {}
        staged = self._staged_secret_inputs.setdefault(plan_id, {})
        for param in spec.params:
            if not param.sensitive or param.name not in skill_params:
                continue
            value = skill_params[param.name]
            cache_key = (node_id, param.name)
            if isinstance(value, SecretParamRef):
                reference = value
            else:
                reference = staged.get(cache_key)
                if reference is None or not vault.contains(reference):
                    reference = vault.put_payload(self._encode_secret_payload(value))
            staged[cache_key] = reference
            skill_params[param.name] = reference
            secret_inputs[param.name] = reference
        return skill_params, secret_inputs

    @staticmethod
    def _validate_value(value: Any, expected: ValueType, workspace: Workspace) -> bool:
        if expected == ValueType.STRING:
            return isinstance(value, str) and len(value) <= 16 * 1024
        if expected == ValueType.ARTIFACT:
            if not isinstance(value, str):
                return False
            try:
                workspace.describe(value)
                return True
            except WorkspaceError:
                return False
        if expected == ValueType.ARTIFACT_REF:
            try:
                reference = ArtifactReference.from_value(value)
                reference.validate_workspace(workspace)
                return True
            except CrossAppError:
                return False
        if expected == ValueType.PATH:
            if not isinstance(value, str):
                return False
            try:
                workspace.safe_path(value)
                return True
            except WorkspaceError:
                return False
        if expected == ValueType.INTEGER:
            return type(value) is int
        if expected == ValueType.NUMBER:
            return type(value) in (int, float) and math.isfinite(value)
        if expected == ValueType.BOOLEAN:
            return type(value) is bool
        if expected == ValueType.JSON:
            return _json_safe(value)
        return False

    def _resolve_params(self, node, outputs_by_node, workspace, nodes_by_id) -> dict[str, Any]:
        spec = self.registry.get(node.skill_name)
        param_specs = {param.name: param for param in spec.params}
        resolved = {}
        for name, raw_value in node.params.items():
            param = param_specs[name]
            if isinstance(raw_value, ParamRef):
                source_outputs = outputs_by_node.get(raw_value.from_node)
                if source_outputs is None or raw_value.output_name not in source_outputs:
                    raise ExecutionError(
                        f"Dependency output {raw_value.from_node}.{raw_value.output_name} is unavailable."
                    )
                value = source_outputs[raw_value.output_name]
                source_node = nodes_by_id.get(raw_value.from_node)
                if source_node is None:
                    raise ExecutionError("Dependency source node is missing from the validated plan.")
                source_spec = self.registry.get(source_node.skill_name)
                source_output = next(
                    (item for item in source_spec.outputs if item.name == raw_value.output_name),
                    None,
                )
                if source_output is None or source_output.value_type != param.value_type:
                    raise ExecutionError("Dependency output type no longer matches the consumer parameter contract.")
                source_taints = self.policy_gate.taint_ledger.get(
                    raw_value.from_node, raw_value.output_name,
                )
                if TaintLabel.SENSITIVE in source_taints:
                    if not param.sensitive or not isinstance(value, SecretParamRef):
                        raise ExecutionError("Sensitive dependency output cannot flow into a non-sensitive parameter.")
                    resolved[name] = value
                    continue
                if isinstance(value, SecretParamRef):
                    raise ExecutionError("A secret reference was found for an output not tainted sensitive.")
            else:
                value = _to_plain(raw_value)
            if not self._validate_value(value, param.value_type, workspace):
                raise ExecutionError(f"Resolved input {spec.name}.{name} failed its declared type check.")
            if isinstance(value, str) and param.max_length is not None and len(value) > param.max_length:
                raise ExecutionError(f"Resolved input {spec.name}.{name} exceeds its length limit.")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if param.minimum is not None and value < param.minimum:
                    raise ExecutionError(f"Resolved input {spec.name}.{name} is below its minimum.")
                if param.maximum is not None and value > param.maximum:
                    raise ExecutionError(f"Resolved input {spec.name}.{name} exceeds its maximum.")
            if param.choices and value not in param.choices:
                raise ExecutionError(f"Resolved input {spec.name}.{name} is not an allowed choice.")
            resolved[name] = value
        return resolved

    def _validate_outputs(
        self, node_id, spec, raw_outputs, workspace, *, allow_missing_sensitive: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(raw_outputs, Mapping):
            raise ExecutionError("Skill execute() must return a mapping of declared outputs.")
        expected = {item.name: item for item in spec.outputs}
        actual = set(raw_outputs)
        if allow_missing_sensitive:
            allowed = {name for name, output in expected.items() if output.sensitive}
            if actual - set(expected) or (set(expected) - actual) - allowed:
                raise ExecutionError("Skill outputs do not match the registered output contract.")
        elif actual != set(expected):
            raise ExecutionError("Skill outputs do not exactly match the registered output contract.")
        outputs = {}
        for name, value in raw_outputs.items():
            plain = _to_plain(value)
            output_spec = expected[name]
            if not self._validate_value(plain, output_spec.value_type, workspace):
                raise ExecutionError(f"Output {node_id}.{name} failed its declared type check.")
            if output_spec.value_type == ValueType.ARTIFACT_REF:
                reference = ArtifactReference.from_value(plain)
                if reference.sensitive and not output_spec.sensitive:
                    raise ExecutionError("Sensitive artifact references must be declared sensitive in SkillSpec.")
            outputs[name] = plain
        if not _json_safe(outputs):
            raise ExecutionError("Skill outputs are not finite JSON-safe values.")
        return outputs

    @staticmethod
    def _safe_to_retry(spec) -> bool:
        return spec.idempotent and spec.side_effect in {
            SideEffect.NONE, SideEffect.WORKSPACE_WRITE,
        }

    def _hydrate_completed_nodes(self, validated_plan, rows, outputs_by_node, workspace, *, plan_id: str) -> None:
        """Restore safe outputs and provenance; redact any legacy sensitive history."""
        by_id = {row["node_id"]: row for row in rows}
        referenced = {
            value.from_node
            for node in validated_plan.ordered_nodes
            for value in node.params.values()
            if isinstance(value, ParamRef)
        }
        for node in validated_plan.ordered_nodes:
            row = by_id[node.node_id]
            if row["state"] != "completed":
                continue
            spec = self.registry.get(node.skill_name)

            persisted_candidate = None
            if node.node_id not in outputs_by_node and row["output_json"]:
                try:
                    persisted_candidate = json.loads(row["output_json"])
                except (TypeError, json.JSONDecodeError):
                    raise ExecutionError("Persisted node outputs are corrupt; refusing resume.") from None
                if not isinstance(persisted_candidate, dict):
                    raise ExecutionError("Persisted node outputs have an invalid shape.")
            candidate_values = outputs_by_node.get(node.node_id, persisted_candidate or {})

            known = self.policy_gate.taint_ledger.snapshot()
            provenance_keys = {(node.node_id, output.name) for output in spec.outputs}
            present = provenance_keys & set(known)
            if present and present != provenance_keys:
                raise ExecutionError("Completed node has incomplete output provenance; safe resume is unavailable.")
            if not present:
                output_taints = self.policy_gate.record_node_outputs(
                    node, output_values=candidate_values,
                )
            else:
                output_taints = {
                    output.name: self.policy_gate.taint_ledger.get(node.node_id, output.name)
                    for output in spec.outputs
                }
            sensitive_names = {
                output.name for output in spec.outputs
                if output.sensitive or TaintLabel.SENSITIVE in output_taints[output.name]
            }
            # Older releases catalogued artifact path/hash/size independently
            # from node output_json. When a current contract reclassifies an
            # artifact as sensitive, redact that legacy metadata too while
            # preserving the artifact row and the user's local workspace file.
            sensitive_artifact_specs = tuple(
                output for output in spec.outputs
                if output.name in sensitive_names
                and output.value_type in {ValueType.ARTIFACT, ValueType.ARTIFACT_REF}
            )
            if sensitive_artifact_specs:
                redaction_paths = set()
                unresolved_sensitive_artifact = False
                for output in sensitive_artifact_specs:
                    if output.name not in candidate_values:
                        unresolved_sensitive_artifact = True
                        continue
                    value = candidate_values[output.name]
                    if output.value_type == ValueType.ARTIFACT and isinstance(value, str):
                        redaction_paths.add(value.replace("\\", "/"))
                    elif output.value_type == ValueType.ARTIFACT_REF and isinstance(value, Mapping):
                        relative_path = value.get("relative_path")
                        if isinstance(relative_path, str) and relative_path:
                            redaction_paths.add(relative_path.replace("\\", "/"))
                        else:
                            unresolved_sensitive_artifact = True
                    else:
                        unresolved_sensitive_artifact = True
                # Exact paths preserve catalogue entries for sibling non-sensitive
                # outputs. If an old sensitive path is already absent or malformed,
                # fail closed by redacting every artifact row tied to this node.
                self.state_store.redact_node_artifact_metadata(
                    plan_id,
                    node.node_id,
                    relative_paths=(
                        None if unresolved_sensitive_artifact or not redaction_paths
                        else redaction_paths
                    ),
                )

            if node.node_id in outputs_by_node:
                outputs = outputs_by_node[node.node_id]
                for name in sensitive_names:
                    if name in outputs and not isinstance(outputs[name], SecretParamRef):
                        raise ExecutionError("Sensitive output remained in plain executor memory; refusing resume.")
            elif persisted_candidate is not None:
                outputs = persisted_candidate
                # Remove output values written by older versions before the
                # current taint metadata classified them as sensitive.
                legacy_sensitive = sensitive_names & set(outputs)
                if legacy_sensitive:
                    self.state_store.redact_node_outputs(
                        plan_id, node.node_id, legacy_sensitive,
                    )
                    for name in legacy_sensitive:
                        outputs.pop(name, None)
                expected_keys = {output.name for output in spec.outputs}
                missing = expected_keys - set(outputs)
                unexpected = set(outputs) - expected_keys
                sensitive_missing = sensitive_names & missing
                non_sensitive_missing = missing - sensitive_names
                if unexpected or non_sensitive_missing:
                    raise ExecutionError("Completed node output set no longer matches its skill contract.")
                if sensitive_missing and node.node_id in referenced:
                    raise ExecutionError(
                        "Sensitive dependency outputs were intentionally redacted from history; safe resume is unavailable."
                    )
                outputs = self._validate_outputs(
                    node.node_id, spec, outputs, workspace,
                    allow_missing_sensitive=bool(sensitive_missing),
                )
                outputs_by_node[node.node_id] = outputs
            elif spec.outputs and node.node_id in referenced:
                raise ExecutionError(
                    "Completed dependency outputs were intentionally redacted; safe resume is unavailable."
                )
            else:
                outputs = {}
                outputs_by_node[node.node_id] = outputs

            expected_keys = {output.name for output in spec.outputs}
            missing = expected_keys - set(outputs)
            sensitive_missing = sensitive_names & missing
            if missing - sensitive_names:
                raise ExecutionError("Completed node output set no longer matches its skill contract.")
            if sensitive_missing and node.node_id in referenced:
                raise ExecutionError(
                    "Sensitive dependency outputs were intentionally redacted; safe resume is unavailable."
                )

    def _pause(self, plan_id: str, completed: list[str], node_id: str, error_code: str | None = None):
        self.state_store.set_plan_status(plan_id, "paused", event_code="EXECUTION_PAUSED")
        return ExecutionResult(plan_id, "paused", tuple(completed), node_id, error_code)

    def _run_impl(
        self,
        validated_plan: ValidatedPlan,
        *,
        plan_id: str,
        workspace: Workspace,
        approval_handler: ApprovalHandler | None = None,
        cancellation: CancellationToken | None = None,
        resume: bool = False,
        task_scope: TaskScope | None = None,
    ) -> ExecutionResult:
        if not isinstance(validated_plan, ValidatedPlan):
            raise ExecutionError("Executor accepts only a ValidatedPlan.")
        if not isinstance(workspace, Workspace):
            raise ExecutionError("A task-scoped Workspace is required.")
        if task_scope is not None:
            if (
                not isinstance(task_scope, TaskScope)
                or task_scope.task_id != plan_id
                or task_scope.workspace is not workspace
            ):
                raise ExecutionError("TaskScope does not own this exact plan and Workspace.")
            try:
                validate_cross_app_plan(validated_plan, self.registry, task_scope)
                task_scope.bind_plan(validated_plan.digest, self.registry.digest)
            except CrossAppError:
                raise ExecutionError("Cross-application plan validation failed closed.") from None
        if validated_plan.registry_digest != self.registry.digest:
            raise ExecutionError("Plan registry digest is stale; revalidate before execution.")
        stored = self.state_store.get_plan(plan_id)
        if stored is None:
            raise ExecutionError("Plan is not present in the durable V4 state store.")
        if stored["plan_digest"] != validated_plan.digest or stored["registry_digest"] != self.registry.digest:
            raise ExecutionError("Persisted plan or registry digest mismatch.")
        status = stored["status"]
        if task_scope is not None and resume:
            try:
                task_scope.load_checkpoint(
                    plan_digest=validated_plan.digest,
                    registry_digest=self.registry.digest,
                    node_rows=self.state_store.list_nodes(plan_id),
                )
            except UnknownDesktopOutcome:
                return ExecutionResult(plan_id, "interrupted", (), error_code="E_EXEC_OUTCOME_UNKNOWN")
            except CrossAppError:
                raise ExecutionError("Cross-application checkpoint reconciliation failed.") from None
        if status == "paused":
            if not resume:
                return ExecutionResult(plan_id, "paused", ())
            self.state_store.set_plan_status(plan_id, "validated", event_code="USER_RESUMED_PLAN")
        elif status != "validated":
            raise ExecutionError(f"Plan in state {status!r} cannot be started by this executor.")
        token = cancellation or CancellationToken()
        outputs_by_node = self._session_outputs.setdefault(plan_id, {})
        if task_scope is not None:
            existing_vault = self._plan_vaults.get(plan_id)
            if existing_vault is not None and existing_vault is not task_scope.secret_vault:
                raise ExecutionError("TaskScope SessionVault does not match the active plan vault.")
            plan_vault = task_scope.secret_vault
            self._plan_vaults[plan_id] = plan_vault
            self._task_scopes[plan_id] = task_scope
        else:
            plan_vault = self._plan_vaults.setdefault(plan_id, SessionVault())
        nodes_by_id = {item.node_id: item for item in validated_plan.ordered_nodes}
        completed: list[str] = []
        try:
            self.state_store.set_plan_status(plan_id, "running")
            rows = self.state_store.list_nodes(plan_id)
            self._hydrate_completed_nodes(validated_plan, rows, outputs_by_node, workspace, plan_id=plan_id)
        except (StateError, ExecutionError, WorkspaceError) as exc:
            current = self.state_store.get_plan(plan_id)
            if current and current["status"] == "running":
                self.state_store.set_plan_status(plan_id, "interrupted", event_code="EXECUTOR_PREFLIGHT_FAILED")
            raise ExecutionError(str(exc)) from None

        for node in validated_plan.ordered_nodes:
            current_rows = {row["node_id"]: row for row in self.state_store.list_nodes(plan_id)}
            current_row = current_rows[node.node_id]
            if current_row["state"] == "completed":
                completed.append(node.node_id)
                continue
            if current_row["state"] not in {"pending", "awaiting_approval"}:
                self.state_store.set_plan_status(plan_id, "interrupted", event_code="EXECUTOR_NODE_STATE_UNSAFE")
                return ExecutionResult(plan_id, "interrupted", tuple(completed), node.node_id, "E_EXEC_STATE")
            for dependency in node.depends_on:
                if current_rows[dependency]["state"] != "completed":
                    self.state_store.transition_node(
                        plan_id, node.node_id, "blocked", error_code="E_EXEC_DEPENDENCY",
                    )
                    self.state_store.set_plan_status(plan_id, "blocked", event_code="DEPENDENCY_NOT_COMPLETED")
                    return ExecutionResult(plan_id, "blocked", tuple(completed), node.node_id, "E_EXEC_DEPENDENCY")

            spec = self.registry.get(node.skill_name)
            if spec.requires_gpu and self.gpu_manager is None:
                self.state_store.transition_node(plan_id, node.node_id, "blocked", error_code="E_GPU_MANAGER_MISSING")
                self.state_store.set_plan_status(plan_id, "blocked", event_code="GPU_MANAGER_MISSING")
                return ExecutionResult(plan_id, "blocked", tuple(completed), node.node_id, "E_GPU_MANAGER_MISSING")
            try:
                # Resolve the trusted implementation before asking for approval or
                # marking the node running; a missing adapter must not strand a task.
                binding = self.runtime.get(node.skill_name)
                resolved = self._resolve_params(node, outputs_by_node, workspace, nodes_by_id)
                undeclared_credential = any(
                    not param.sensitive
                    and param.name in resolved
                    and contains_credential_material(resolved[param.name])
                    for param in spec.params
                )
                if undeclared_credential:
                    raise ExecutionError(
                        "Credential-like input was supplied to a parameter not declared sensitive."
                    )
                # Sensitive plaintext must not reach risk callbacks, blocklist
                # context construction, approval hashing, or policy diagnostics.
                resolved, secret_inputs = self._stage_sensitive_params(
                    spec, resolved, plan_vault, plan_id=plan_id, node_id=node.node_id,
                )
                decision = self.policy_gate.assess(
                    plan_digest=validated_plan.digest,
                    plan_id=plan_id,
                    node=node,
                    resolved_params=resolved,
                    context_text=" ".join([node.skill_name] + [
                        value for value in resolved.values() if isinstance(value, str)
                    ]),
                )
            except (ExecutionError, PolicyError, WorkspaceError, SkillBindingError) as exc:
                state = current_row["state"]
                if state in {"pending", "awaiting_approval"}:
                    self.state_store.transition_node(plan_id, node.node_id, "blocked", error_code="E_EXEC_POLICY")
                self.state_store.set_plan_status(plan_id, "blocked", event_code="POLICY_REJECTED")
                return ExecutionResult(plan_id, "blocked", tuple(completed), node.node_id, "E_EXEC_POLICY")

            if decision.blocked:
                self.state_store.transition_node(plan_id, node.node_id, "blocked", error_code="E_EXEC_BLOCKED")
                self.state_store.set_plan_status(plan_id, "blocked", event_code="POLICY_BLOCKED")
                return ExecutionResult(plan_id, "blocked", tuple(completed), node.node_id, "E_EXEC_BLOCKED")

            if decision.requires_approval:
                if current_row["state"] == "pending":
                    self.state_store.transition_node(plan_id, node.node_id, "awaiting_approval")
                if approval_handler is None:
                    return self._pause(plan_id, completed, node.node_id, "E_EXEC_APPROVAL_REQUIRED")
                try:
                    approval_id = approval_handler(decision)
                except Exception:
                    return self._pause(plan_id, completed, node.node_id, "E_EXEC_APPROVAL_UI")
                if approval_id is None:
                    return self._pause(plan_id, completed, node.node_id, "E_EXEC_APPROVAL_REQUIRED")
                if approval_id is False:
                    self.state_store.transition_node(plan_id, node.node_id, "cancelled", error_code="E_EXEC_USER_DECLINED")
                    self.state_store.set_plan_status(plan_id, "cancelled", event_code="USER_DECLINED_APPROVAL")
                    return ExecutionResult(plan_id, "cancelled", tuple(completed), node.node_id, "E_EXEC_USER_DECLINED")
                if not isinstance(approval_id, str):
                    return self._pause(plan_id, completed, node.node_id, "E_EXEC_APPROVAL_INVALID")
                try:
                    receipt = self.policy_gate.consume_approval(decision, approval_id)
                except PolicyError:
                    return self._pause(plan_id, completed, node.node_id, "E_EXEC_APPROVAL_INVALID")
            else:
                receipt = self.policy_gate.automatic_receipt(decision)

            scoped_observation = None
            try:
                if task_scope is not None:
                    scoped_observation = task_scope.prepare_node(
                        node.node_id, external_cancellation=token,
                    )
                token.check()
            except (ExecutionCancelled, KeyboardInterrupt):
                token.cancel()
                if task_scope is not None:
                    task_scope.cancel("executor_cancellation")
                state = current_row["state"]
                if state in {"pending", "awaiting_approval"}:
                    self.state_store.transition_node(plan_id, node.node_id, "cancelled", error_code="E_EXEC_CANCELLED")
                self.state_store.set_plan_status(plan_id, "cancelled", event_code="TASK_CANCELLED_BEFORE_SKILL")
                return ExecutionResult(plan_id, "cancelled", tuple(completed), node.node_id, "E_EXEC_CANCELLED")
            except Exception:
                return self._pause(plan_id, completed, node.node_id, "E_EXEC_SCOPE")

            gpu_lease = None
            if spec.requires_gpu:
                try:
                    gpu_lease = self.gpu_manager.acquire(
                        plan_id, node.node_id, requested_vram_mb=spec.gpu_memory_mb,
                    )
                except GpuError:
                    return self._pause(plan_id, completed, node.node_id, "E_GPU_UNAVAILABLE")
            try:
                binding_version = binding.version
                if binding_version != spec.version:
                    raise SkillBindingError(f"Runtime version drift for {node.skill_name}.")
                skill_params = resolved
                secret_sink = f"v4_skill:{node.skill_name}" if secret_inputs else None
                secret_capability = (
                    plan_vault.issue_local_sink_capability(secret_sink)
                    if secret_sink is not None else None
                )
                context = ExecutionContext(
                    plan_id=plan_id,
                    node_id=node.node_id,
                    workspace=workspace,
                    cancellation=token,
                    policy_receipt=receipt,
                    gpu_lease=gpu_lease,
                    secret_vault=plan_vault if secret_inputs else None,
                    secret_inputs=MappingProxyType(dict(secret_inputs)),
                    secret_sink=secret_sink,
                    secret_capability=secret_capability,
                    task_scope=task_scope,
                    scoped_observation=scoped_observation,
                    window_identity=scoped_observation.window if scoped_observation is not None else None,
                )
                if task_scope is not None:
                    for reference in secret_inputs.values():
                        task_scope.track_secret_reference(
                            f"secret_{len(task_scope.secret_references)}", reference,
                        )
                immutable_params = MappingProxyType(dict(skill_params))
                self.state_store.transition_node(plan_id, node.node_id, "running")
                raw_outputs = binding.execute(context, immutable_params)
                token.check()
                if task_scope is not None:
                    task_scope.validate_after_node(node.node_id)
                outputs = self._validate_outputs(node.node_id, spec, raw_outputs, workspace)
                output_taints = self.policy_gate.record_node_outputs(
                    node, output_values=outputs,
                )
                sensitive_output_names = {
                    output_spec.name for output_spec in spec.outputs
                    if output_spec.sensitive
                    or TaintLabel.SENSITIVE in output_taints[output_spec.name]
                }
                if binding.verify is not None:
                    verified = binding.verify(context, immutable_params, MappingProxyType(outputs))
                    if verified is not True:
                        raise ExecutionError(f"Post-condition verification failed for {node.node_id}.")
                if gpu_lease is not None:
                    gpu_lease.release()
                    gpu_lease = None
                # Register only verified non-sensitive workspace artifacts.
                # Sensitive paths, hashes and sizes are metadata too, so they
                # must not enter the durable artifact catalogue.
                for output_spec in spec.outputs:
                    if output_spec.name in sensitive_output_names:
                        continue
                    if output_spec.value_type == ValueType.ARTIFACT:
                        artifact = workspace.describe(outputs[output_spec.name])
                        self.state_store.add_artifact(
                            plan_id,
                            relative_path=artifact.relative_path,
                            sha256=artifact.sha256,
                            size_bytes=artifact.size_bytes,
                            node_id=node.node_id,
                        )
                    elif output_spec.value_type == ValueType.ARTIFACT_REF:
                        reference = ArtifactReference.from_value(outputs[output_spec.name])
                        reference.validate_workspace(workspace)
                        artifact = workspace.describe(reference.relative_path)
                        self.state_store.add_artifact(
                            plan_id,
                            relative_path=artifact.relative_path,
                            sha256=artifact.sha256,
                            size_bytes=artifact.size_bytes,
                            node_id=node.node_id,
                        )
                durable_outputs = {
                    output_spec.name: outputs[output_spec.name]
                    for output_spec in spec.outputs
                    if output_spec.name not in sensitive_output_names
                }
                self.state_store.transition_node(
                    plan_id, node.node_id, "completed", output=durable_outputs,
                )
                internal_outputs = {}
                for output_spec in spec.outputs:
                    value = outputs[output_spec.name]
                    if output_spec.name in sensitive_output_names:
                        value = plan_vault.put_payload(self._encode_secret_payload(value))
                    internal_outputs[output_spec.name] = value
                outputs_by_node[node.node_id] = internal_outputs
                if task_scope is not None:
                    for output_name, output_value in internal_outputs.items():
                        if isinstance(output_value, SecretParamRef):
                            task_scope.track_secret_reference(
                                f"secret_{len(task_scope.secret_references)}", output_value,
                            )
                    task_scope.write_checkpoint(
                        plan_digest=validated_plan.digest,
                        registry_digest=self.registry.digest,
                        node_rows=self.state_store.list_nodes(plan_id),
                    )
                completed.append(node.node_id)
            except (ExecutionCancelled, KeyboardInterrupt):
                token.cancel()
                if gpu_lease is not None:
                    try:
                        gpu_lease.release()
                    except GpuError:
                        pass
                safe = self._safe_to_retry(spec)
                target_state = "cancelled" if safe else "outcome_unknown"
                plan_state = "cancelled" if safe else "interrupted"
                self.state_store.transition_node(
                    plan_id, node.node_id, target_state, error_code="E_EXEC_CANCELLED",
                )
                self.state_store.set_plan_status(plan_id, plan_state, event_code="SKILL_CANCELLED")
                if task_scope is not None:
                    task_scope.write_checkpoint(
                        plan_digest=validated_plan.digest,
                        registry_digest=self.registry.digest,
                        node_rows=self.state_store.list_nodes(plan_id),
                    )
                return ExecutionResult(plan_id, plan_state, tuple(completed), node.node_id, "E_EXEC_CANCELLED")
            except Exception as exc:
                if gpu_lease is not None:
                    try:
                        gpu_lease.release()
                    except GpuError:
                        pass
                safe = self._safe_to_retry(spec)
                target_state = "failed" if safe else "outcome_unknown"
                plan_state = "failed" if safe else "interrupted"
                self.state_store.transition_node(
                    plan_id, node.node_id, target_state,
                    error_code="E_EXEC_SKILL_FAILED",
                )
                self.state_store.set_plan_status(plan_id, plan_state, event_code="SKILL_FAILED")
                if task_scope is not None:
                    task_scope.write_checkpoint(
                        plan_digest=validated_plan.digest,
                        registry_digest=self.registry.digest,
                        node_rows=self.state_store.list_nodes(plan_id),
                    )
                return ExecutionResult(plan_id, plan_state, tuple(completed), node.node_id, "E_EXEC_SKILL_FAILED")

        self.state_store.set_plan_status(plan_id, "completed")
        if task_scope is not None:
            task_scope.write_checkpoint(
                plan_digest=validated_plan.digest,
                registry_digest=self.registry.digest,
                node_rows=self.state_store.list_nodes(plan_id),
            )
        return ExecutionResult(plan_id, "completed", tuple(completed))


    def prepare_interrupted_resume(
        self,
        validated_plan: ValidatedPlan,
        *,
        plan_id: str,
        workspace: Workspace,
        task_scope: TaskScope,
        human_confirmed: bool,
    ) -> tuple[str, ...]:
        """Prepare an interrupted task for explicit user-confirmed safe resume.

        StateStore requeues only interrupted, idempotent local-safe nodes. Any
        unknown desktop outcome, changed plan/registry, invalid checkpoint or
        changed workspace artifact blocks resume. This method never executes.
        """
        if human_confirmed is not True:
            raise ExecutionError("Interrupted-plan resume requires explicit human confirmation.")
        if (
            not isinstance(validated_plan, ValidatedPlan)
            or not isinstance(workspace, Workspace)
            or not isinstance(task_scope, TaskScope)
            or task_scope.task_id != plan_id
            or task_scope.workspace is not workspace
        ):
            raise ExecutionError("Resume requires the exact validated plan, Workspace and TaskScope.")
        stored = self.state_store.get_plan(plan_id)
        if (
            stored is None
            or stored.get("status") != "interrupted"
            or stored.get("plan_digest") != validated_plan.digest
            or stored.get("registry_digest") != self.registry.digest
            or validated_plan.registry_digest != self.registry.digest
        ):
            raise ExecutionError("Only the exact interrupted plan and registry may be resumed.")
        try:
            task_scope.bind_plan(validated_plan.digest, self.registry.digest)
            task_scope.load_checkpoint(
                plan_digest=validated_plan.digest,
                registry_digest=self.registry.digest,
                node_rows=self.state_store.list_nodes(plan_id),
            )
            validate_cross_app_plan(validated_plan, self.registry, task_scope)
            expected_nodes = {
                node.node_id: (
                    node.skill_name,
                    self.registry.get(node.skill_name).version,
                    tuple(node.depends_on),
                    self.registry.get(node.skill_name).idempotent,
                    self.registry.get(node.skill_name).side_effect.value,
                )
                for node in validated_plan.ordered_nodes
            }
            requeued = self.state_store.prepare_interrupted_plan_resume(
                plan_id,
                expected_plan_digest=validated_plan.digest,
                expected_registry_digest=self.registry.digest,
                expected_nodes=expected_nodes,
            )
        except UnknownDesktopOutcome:
            raise ExecutionError("An uncertain desktop outcome must be reconciled before resume.") from None
        except (CrossAppError, StateError):
            raise ExecutionError("Cross-application resume reconciliation failed closed.") from None
        return requeued

    def run(
        self,
        validated_plan: ValidatedPlan,
        *,
        plan_id: str,
        workspace: Workspace,
        approval_handler: ApprovalHandler | None = None,
        cancellation: CancellationToken | None = None,
        resume: bool = False,
        task_scope: TaskScope | None = None,
    ) -> ExecutionResult:
        """Run a plan and wipe its ephemeral secrets on every non-paused exit."""
        try:
            result = self._run_impl(
                validated_plan,
                plan_id=plan_id,
                workspace=workspace,
                approval_handler=approval_handler,
                cancellation=cancellation,
                resume=resume,
                task_scope=task_scope,
            )
        except Exception:
            self.clear_plan_secrets(plan_id)
            raise
        if result.status != "paused":
            self.clear_plan_secrets(plan_id)
        return result
