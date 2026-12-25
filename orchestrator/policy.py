"""Deterministic V4 policy evaluation and output-level data provenance.

This module does not execute skills, prompt users, or accept authority metadata
from the planner. It computes risk from trusted registry contracts, runtime
parameters, policy callbacks and an internal taint ledger.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import ntpath
import re
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping

from .contracts import ParamRef, RiskLevel, SideEffect, SkillSpec, TaskNode
from .registry import SkillRegistry
from .state import StateError, StateStore, approval_digest
from .secret_vault import contains_credential_material


class PolicyError(RuntimeError):
    """Raised when the policy inputs are incomplete or cannot be trusted."""


class TaintLabel(str, Enum):
    UNTRUSTED = "untrusted"
    SENSITIVE = "sensitive"


@dataclass(frozen=True)
class PolicyDecision:
    plan_id: str
    plan_digest: str
    node_id: str
    skill_name: str
    risk_level: RiskLevel
    requires_approval: bool
    blocked: bool
    reasons: tuple[str, ...]
    approval_hash: str | None
    tainted_inputs: tuple[str, ...]


@dataclass(frozen=True)
class PolicyReceipt:
    plan_digest: str
    node_id: str
    risk_level: RiskLevel
    approval_id: str | None
    approved: bool


@dataclass(frozen=True)
class HybridPolicyDecision:
    """Trusted policy result for one evidence-bound desktop action."""

    action_type: str
    risk_level: RiskLevel
    requires_approval: bool
    blocked: bool
    reasons: tuple[str, ...]
    target_pid: int
    target_hwnd: int


_SIDE_EFFECT_FLOOR = {
    SideEffect.NONE: RiskLevel.L1_AUTO,
    SideEffect.WORKSPACE_WRITE: RiskLevel.L2_CONFIRM,
    SideEffect.EXTERNAL_WRITE: RiskLevel.L3_EXPLICIT,
    SideEffect.UI_INPUT: RiskLevel.L2_CONFIRM,
    SideEffect.PROCESS_EXEC: RiskLevel.L3_EXPLICIT,
    SideEffect.NETWORK: RiskLevel.L2_CONFIRM,
}
_TAINT_SINKS = {
    SideEffect.EXTERNAL_WRITE,
    SideEffect.UI_INPUT,
    SideEffect.PROCESS_EXEC,
    SideEffect.NETWORK,
}


def _normalise_taints(values: Iterable[TaintLabel | str]) -> frozenset[TaintLabel]:
    result = set()
    for value in values:
        try:
            result.add(value if isinstance(value, TaintLabel) else TaintLabel(value))
        except ValueError:
            raise PolicyError(f"Unknown taint label: {value!r}.") from None
    return frozenset(result)


class TaintLedger:
    """Runtime-only provenance ledger keyed by exact node/output identities.

    There is intentionally no API for the planner to set, clear or declassify
    taint. Missing provenance for a referenced output fails closed.
    """

    def __init__(self):
        self._outputs: dict[tuple[str, str], frozenset[TaintLabel]] = {}

    def input_taints(self, params: Mapping[str, Any]) -> dict[str, frozenset[TaintLabel]]:
        if not isinstance(params, Mapping):
            raise PolicyError("Node parameters must be a mapping.")
        result = {}
        for name, value in params.items():
            if isinstance(value, ParamRef):
                key = (value.from_node, value.output_name)
                if key not in self._outputs:
                    raise PolicyError(
                        f"Missing provenance for referenced output {value.from_node}.{value.output_name}."
                    )
                result[name] = self._outputs[key]
            else:
                result[name] = frozenset()
        return result

    def record_outputs(
        self, node_id: str, spec: SkillSpec, params: Mapping[str, Any],
        output_values: Mapping[str, Any] | None = None,
    ) -> dict[str, frozenset[TaintLabel]]:
        """Propagate input taint and detect credential-like material in outputs."""
        if not isinstance(node_id, str) or not node_id:
            raise PolicyError("Output provenance requires a node ID.")
        if output_values is not None and not isinstance(output_values, Mapping):
            raise PolicyError("Output values must be a mapping when supplied.")
        inputs = self.input_taints(params)
        sensitive_inputs = {
            param.name for param in spec.params if param.sensitive
        }
        recorded = {}
        for output in spec.outputs:
            source_names = (
                tuple(inputs) if output.taint_from_params is None else output.taint_from_params
            )
            labels = set()
            for source_name in source_names:
                labels.update(inputs.get(source_name, ()))
                if source_name in sensitive_inputs:
                    labels.add(TaintLabel.SENSITIVE)
            if spec.reads_untrusted:
                labels.add(TaintLabel.UNTRUSTED)
            if output.sensitive:
                labels.add(TaintLabel.SENSITIVE)
            if (
                output_values is not None
                and output.name in output_values
                and contains_credential_material(output_values[output.name])
            ):
                labels.add(TaintLabel.SENSITIVE)
            frozen = frozenset(labels)
            key = (node_id, output.name)
            if key in self._outputs:
                raise PolicyError(f"Output provenance is immutable once recorded: {node_id}.{output.name}.")
            self._outputs[key] = frozen
            recorded[output.name] = frozen
        return recorded

    def get(self, node_id: str, output_name: str) -> frozenset[TaintLabel]:
        try:
            return self._outputs[(node_id, output_name)]
        except KeyError:
            raise PolicyError(f"Unknown output provenance: {node_id}.{output_name}.") from None

    def snapshot(self) -> Mapping[tuple[str, str], frozenset[TaintLabel]]:
        return MappingProxyType(dict(self._outputs))


def _matches_block_all(entries: Iterable[Mapping[str, Any]], context: str) -> str | None:
    text = (context or "").casefold()
    for entry in entries:
        if entry.get("action") != "BLOCK_ALL" or not entry.get("enabled", True):
            continue
        match_type = entry.get("match_type")
        pattern = str(entry.get("pattern") or "").strip().casefold()
        if not pattern:
            continue
        matched = False
        if match_type == "title_contains":
            matched = bool(re.search(rf"(?<!\w){re.escape(pattern)}(?!\w)", text))
        elif match_type == "process_name":
            matched = ntpath.basename(pattern) in text
        elif match_type == "url_domain":
            domain = pattern.lstrip(".").rstrip(".")
            matched = bool(re.search(
                rf"(?<![a-z0-9.-])(?:[a-z0-9-]+\.)*{re.escape(domain)}(?![a-z0-9.-])",
                text,
            ))
        if matched:
            return f"BLOCK_ALL privacy rule matched {match_type}:{pattern}."
    return None


class PolicyGate:
    """Risk evaluator and approval-ledger facade; it never performs execution."""

    def __init__(
        self,
        registry: SkillRegistry,
        state_store: StateStore | None = None,
        *,
        taint_ledger: TaintLedger | None = None,
        blocklist_provider: Callable[[], Iterable[Mapping[str, Any]]] | None = None,
        approval_ttl_seconds: int = 120,
    ):
        if not isinstance(registry, SkillRegistry) or not registry.frozen:
            raise PolicyError("PolicyGate requires a frozen skill registry.")
        if state_store is not None and not isinstance(state_store, StateStore):
            raise PolicyError("state_store must be a V4 StateStore.")
        if type(approval_ttl_seconds) is not int or not 5 <= approval_ttl_seconds <= 600:
            raise PolicyError("Approval TTL must be between 5 and 600 seconds.")
        self.registry = registry
        self.state_store = state_store
        self.taint_ledger = taint_ledger or TaintLedger()
        self.blocklist_provider = blocklist_provider
        self.approval_ttl_seconds = approval_ttl_seconds

    @staticmethod
    def classify_hybrid_action(action_type: str, params: Mapping[str, Any] | None = None) -> RiskLevel:
        """Return the deterministic minimum risk for a bounded desktop action.

        This is the sole hybrid action risk map. Planner-provided risk is never
        consulted here and callers may only add stricter handling, never lower it.
        """
        values = params if isinstance(params, Mapping) else {}
        if action_type == "inspect_window":
            return RiskLevel.L1_AUTO
        if action_type == "click_control":
            return RiskLevel.L2_CONFIRM
        if action_type == "type_text":
            return RiskLevel.L3_EXPLICIT
        if action_type == "scroll":
            return RiskLevel.L2_CONFIRM
        if action_type == "press_key":
            key = str(values.get("key", "")).strip().upper()
            allowed = {
                "TAB", "ESC", "HOME", "END", "LEFT", "RIGHT", "UP", "DOWN",
                "PAGEUP", "PAGEDOWN", "ENTER", "SPACE", "BACKSPACE",
            }
            if key not in allowed:
                return RiskLevel.L4_NEVER
            return RiskLevel.L3_EXPLICIT if key in {"ENTER", "SPACE", "BACKSPACE"} else RiskLevel.L2_CONFIRM
        return RiskLevel.L4_NEVER

    def assess_hybrid_action(self, proposal, *, context_text: str = "") -> HybridPolicyDecision:
        """Evaluate a hybrid proposal through the V4 PolicyGate authority.

        The method consumes only bounded proposal metadata. It never executes
        input, creates approvals, or trusts the risk level supplied by a model.
        Existing SafetyGate capture checks remain mandatory at observation time.
        """
        from .action_contract import ActionProposal

        if not isinstance(proposal, ActionProposal):
            raise PolicyError("Hybrid policy requires a validated ActionProposal.")
        if not isinstance(context_text, str) or len(context_text) > 1000:
            raise PolicyError("Hybrid policy context must be a bounded string of at most 1000 characters.")
        window = proposal.window
        if (
            type(window.pid) is not int or window.pid <= 0
            or type(window.handle) is not int or window.handle <= 0
            or not isinstance(window.process_name, str) or not window.process_name
        ):
            raise PolicyError("Hybrid target window identity is incomplete; action blocked.")
        if any(not isinstance(key, str) for key in proposal.params):
            return HybridPolicyDecision(
                proposal.action_type, RiskLevel.L4_NEVER, False, True,
                ("Desktop action parameter keys must be strings.",),
                window.pid, window.handle,
            )
        parameter_keys = set(proposal.params)
        if proposal.action_type == "click_control":
            control_type = proposal.params.get("control_type")
            if (
                parameter_keys - {"control_type", "automation_id"}
                or control_type not in {
                    "Button", "Hyperlink", "TabItem", "MenuItem", "CheckBox", "RadioButton"
                }
            ):
                return HybridPolicyDecision(
                    proposal.action_type, RiskLevel.L4_NEVER, False, True,
                    ("Desktop click requires an allowlisted UIA control type and bounded parameters.",),
                    window.pid, window.handle,
                )
        if proposal.action_type == "type_text":
            if parameter_keys - {"secret_ref", "automation_id"}:
                return HybridPolicyDecision(
                    proposal.action_type, RiskLevel.L4_NEVER, False, True,
                    ("Only a SecretParamRef and AutomationId are allowed for text entry.",),
                    window.pid, window.handle,
                )
            secret_ref = proposal.params.get("secret_ref")
            if not isinstance(secret_ref, str) or not secret_ref.startswith("sv1:"):
                return HybridPolicyDecision(
                    proposal.action_type, RiskLevel.L4_NEVER, False, True,
                    ("Text entry requires an ephemeral SecretParamRef.",),
                    window.pid, window.handle,
                )
        if proposal.action_type == "inspect_window" and parameter_keys:
            return HybridPolicyDecision(
                proposal.action_type, RiskLevel.L4_NEVER, False, True,
                ("Window inspection does not accept action parameters.",),
                window.pid, window.handle,
            )
        if proposal.action_type == "press_key" and parameter_keys - {"key"}:
            return HybridPolicyDecision(
                proposal.action_type, RiskLevel.L4_NEVER, False, True,
                ("Key actions accept only an allowlisted key name.",),
                window.pid, window.handle,
            )
        if proposal.action_type == "scroll":
            if parameter_keys - {"direction", "steps"}:
                return HybridPolicyDecision(
                    proposal.action_type, RiskLevel.L4_NEVER, False, True,
                    ("Scroll actions accept only direction and bounded steps.",),
                    window.pid, window.handle,
                )
            direction = proposal.params.get("direction")
            steps = proposal.params.get("steps", 1)
            if direction not in {"up", "down"} or type(steps) is not int or not 1 <= steps <= 5:
                return HybridPolicyDecision(
                    proposal.action_type, RiskLevel.L4_NEVER, False, True,
                    ("Scroll direction or step count is outside the bounded policy.",),
                    window.pid, window.handle,
                )
        risk = self.classify_hybrid_action(proposal.action_type, proposal.params)
        if risk == RiskLevel.L4_NEVER:
            return HybridPolicyDecision(
                proposal.action_type, risk, False, True,
                ("Desktop action is outside the deterministic V4 allowlist.",),
                window.pid, window.handle,
            )

        reasons = [f"V4 PolicyGate desktop-action floor: {risk.name}."]
        if self.blocklist_provider is not None:
            try:
                entries = tuple(self.blocklist_provider())
            except Exception as exc:
                raise PolicyError(
                    f"Privacy blocklist could not be read; desktop action blocked ({type(exc).__name__})."
                ) from None
            blocked_reason = _matches_block_all(
                entries, f"{window.process_name} {proposal.target_label} {context_text}"
            )
            if blocked_reason:
                reasons.append(blocked_reason)
                return HybridPolicyDecision(
                    proposal.action_type, RiskLevel.L4_NEVER, False, True,
                    tuple(reasons), window.pid, window.handle,
                )
        return HybridPolicyDecision(
            action_type=proposal.action_type,
            risk_level=risk,
            requires_approval=risk >= RiskLevel.L2_CONFIRM,
            blocked=False,
            reasons=tuple(reasons),
            target_pid=window.pid,
            target_hwnd=window.handle,
        )

    def record_node_outputs(
        self, node: TaskNode, output_values: Mapping[str, Any] | None = None,
    ) -> dict[str, frozenset[TaintLabel]]:
        spec = self.registry.get(node.skill_name)
        return self.taint_ledger.record_outputs(
            node.node_id, spec, node.params, output_values=output_values,
        )

    def assess(
        self,
        *,
        plan_digest: str,
        plan_id: str,
        node: TaskNode,
        resolved_params: Mapping[str, Any],
        context_text: str = "",
    ) -> PolicyDecision:
        """Calculate permission using validated node identity and resolved runtime values.

        node.params is the validated plan data used only to derive provenance.
        resolved_params is the deterministic executor's resolved parameter mapping.
        Neither input may contain planner-supplied risk or trust levels.
        """
        if not isinstance(plan_id, str) or not plan_id or len(plan_id) > 128:
            raise PolicyError("A persisted plan ID is required for policy evaluation.")
        if not isinstance(plan_digest, str) or len(plan_digest) != 64:
            raise PolicyError("A validated plan SHA-256 digest is required.")
        if not isinstance(node, TaskNode):
            raise PolicyError("Policy evaluation requires a validated TaskNode.")
        if not isinstance(resolved_params, Mapping):
            raise PolicyError("Resolved parameters must be a mapping.")
        spec = self.registry.get(node.skill_name)
        if set(resolved_params) != set(node.params):
            raise PolicyError("Resolved parameters do not match the validated node parameter set.")
        if self.state_store is not None:
            stored_plan = self.state_store.get_plan(plan_id)
            if stored_plan is None:
                raise PolicyError("The plan ID is not present in the V4 state store.")
            if stored_plan["plan_digest"] != plan_digest:
                raise PolicyError("Persisted plan digest does not match the current validated plan.")
            if stored_plan["registry_digest"] != self.registry.digest:
                raise PolicyError("Registry schema or risk policy changed since this plan was validated.")
            if stored_plan["status"] not in {"validated", "awaiting_approval", "running"}:
                raise PolicyError("Plan is not in an executable state.")
            stored_nodes = {item["node_id"]: item for item in self.state_store.list_nodes(plan_id)}
            stored_node = stored_nodes.get(node.node_id)
            if stored_node is None or stored_node["skill_name"] != node.skill_name:
                raise PolicyError("Node identity does not match the persisted plan.")
            if stored_node["skill_version"] != spec.version:
                raise PolicyError("Skill version changed since this plan was validated.")
            if stored_node["state"] not in {"pending", "awaiting_approval"}:
                raise PolicyError("Node is not eligible for policy evaluation in its current state.")
        try:
            input_taints = self.taint_ledger.input_taints(node.params)
        except PolicyError:
            raise
        input_taints = dict(input_taints)
        for param in spec.params:
            if param.sensitive and param.name in input_taints:
                input_taints[param.name] = input_taints[param.name] | frozenset({TaintLabel.SENSITIVE})

        reasons = [f"Base skill risk: {spec.base_risk.name}."]
        risk = max(spec.base_risk, _SIDE_EFFECT_FLOOR[spec.side_effect])
        if risk > spec.base_risk:
            reasons.append(f"Side effect {spec.side_effect.value} raises the minimum risk to {risk.name}.")

        if spec.risk_fn is not None:
            try:
                dynamic = spec.risk_fn(MappingProxyType(dict(resolved_params)))
            except Exception as exc:
                raise PolicyError(f"Dynamic risk policy failed closed ({type(exc).__name__}).") from None
            if not isinstance(dynamic, RiskLevel):
                raise PolicyError("Dynamic risk policy must return a RiskLevel.")
            if dynamic > risk:
                reasons.append(f"Dynamic policy raised risk to {dynamic.name}.")
            risk = max(risk, dynamic)

        tainted_names = tuple(sorted(
            name for name, labels in input_taints.items() if labels
        ))
        sink_taints = set()
        for labels in input_taints.values():
            sink_taints.update(labels)
        is_taint_sink = (
            spec.side_effect in _TAINT_SINKS
            and not (spec.side_effect == SideEffect.NETWORK and spec.network_read_only)
        )
        if is_taint_sink and (
            TaintLabel.UNTRUSTED in sink_taints or TaintLabel.SENSITIVE in sink_taints
        ):
            if risk < RiskLevel.L3_EXPLICIT:
                risk = RiskLevel.L3_EXPLICIT
            reasons.append("Untrusted or sensitive input reaches an external side-effect sink.")

        blocked_reason = None
        if self.blocklist_provider is not None:
            try:
                entries = tuple(self.blocklist_provider())
            except Exception as exc:
                raise PolicyError(f"Privacy blocklist could not be read; operation blocked ({type(exc).__name__}).") from None
            parameter_context = " ".join(
                f"{key} {value}" for key, value in resolved_params.items()
                if isinstance(value, (str, int, float, bool))
            )
            combined_context = " ".join(part for part in (context_text, spec.name, parameter_context) if part)
            blocked_reason = _matches_block_all(entries, combined_context)
        if blocked_reason:
            reasons.append(blocked_reason)

        blocked = risk == RiskLevel.L4_NEVER or blocked_reason is not None
        if risk == RiskLevel.L4_NEVER:
            reasons.append("L4_NEVER operations cannot be approved.")
        approval_hash = None
        if not blocked:
            try:
                approval_hash = approval_digest(plan_digest, node.node_id, resolved_params, risk)
            except StateError as exc:
                raise PolicyError(f"Could not bind approval to canonical parameters: {exc}") from None
        return PolicyDecision(
            plan_id=plan_id,
            plan_digest=plan_digest,
            node_id=node.node_id,
            skill_name=node.skill_name,
            risk_level=risk,
            requires_approval=(not blocked and risk >= RiskLevel.L2_CONFIRM),
            blocked=blocked,
            reasons=tuple(reasons),
            approval_hash=approval_hash,
            tainted_inputs=tainted_names,
        )

    def record_human_approval(
        self,
        decision: PolicyDecision,
        *,
        confirmation_channel: str,
        approved_by: str = "user",
    ) -> str:
        """Persist a human decision after the host UI has actually obtained consent."""
        if self.state_store is None:
            raise PolicyError("Approval persistence is unavailable.")
        if decision.blocked or decision.risk_level == RiskLevel.L4_NEVER:
            raise PolicyError("A blocked operation cannot be approved.")
        if not decision.requires_approval or not decision.approval_hash:
            raise PolicyError("This decision does not require an approval token.")
        if confirmation_channel not in {"typed", "voice"}:
            raise PolicyError("Confirmation channel must be typed or voice.")
        if decision.risk_level == RiskLevel.L3_EXPLICIT and confirmation_channel != "typed":
            raise PolicyError("L3_EXPLICIT approval requires typed confirmation.")
        from datetime import datetime, timedelta, timezone
        expiry = datetime.now(timezone.utc) + timedelta(seconds=self.approval_ttl_seconds)
        try:
            return self.state_store.record_approval(
                # StateStore binds this record to the plan/node/params/risk digest.
                # The host must call this method only after the user confirms.
                plan_id=decision.plan_id,
                node_id=decision.node_id,
                approval_hash=decision.approval_hash,
                risk_level=decision.risk_level,
                expires_at=expiry,
                approved_by=f"{confirmation_channel}:{approved_by}",
            )
        except StateError as exc:
            raise PolicyError(str(exc)) from None


    def consume_approval(self, decision: PolicyDecision, approval_id: str) -> PolicyReceipt:
        """Consume the exact matching approval once; no prompt or action is performed here."""
        if self.state_store is None:
            raise PolicyError("Approval persistence is unavailable.")
        if decision.blocked or not decision.requires_approval or not decision.approval_hash:
            raise PolicyError("This decision is not eligible for approval consumption.")
        try:
            row = self.state_store.consume_approval(
                approval_id, expected_hash=decision.approval_hash
            )
        except StateError as exc:
            raise PolicyError(str(exc)) from None
        if (
            row["plan_id"] != decision.plan_id
            or row["node_id"] != decision.node_id
            or row["risk_level"] != decision.risk_level.name
        ):
            raise PolicyError("Approval record does not match the current policy decision.")
        return PolicyReceipt(
            plan_digest=decision.plan_digest,
            node_id=decision.node_id,
            risk_level=decision.risk_level,
            approval_id=approval_id,
            approved=True,
        )

    @staticmethod
    def automatic_receipt(decision: PolicyDecision) -> PolicyReceipt:
        if decision.blocked or decision.requires_approval:
            raise PolicyError("Decision is not eligible for automatic authorization.")
        return PolicyReceipt(
            plan_digest=decision.plan_digest,
            node_id=decision.node_id,
            risk_level=decision.risk_level,
            approval_id=None,
            approved=True,
        )
