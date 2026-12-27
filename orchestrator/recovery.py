"""Startup-only recovery inspection and explicit safe-resume preparation.

Recovery never runs a skill. It classifies durable state, presents the user with
what is known/unknown, and prepares only a digest/version-matched plan for a
separate, explicitly invoked Executor.run call.
"""
from __future__ import annotations

from dataclasses import dataclass

from .contracts import ValidatedPlan
from .registry import SkillRegistry
from .state import StateError, StateStore


class RecoveryError(RuntimeError):
    """A recovery operation is invalid or unsafe."""


@dataclass(frozen=True)
class RecoveryPlan:
    plan_id: str
    status: str
    completed_nodes: tuple[str, ...]
    interrupted_nodes: tuple[str, ...]
    outcome_unknown_nodes: tuple[str, ...]
    awaiting_approval_nodes: tuple[str, ...]
    pending_nodes: tuple[str, ...]
    blocked_nodes: tuple[str, ...]
    can_prepare_resume: bool
    can_resume_paused: bool
    reason: str | None = None


@dataclass(frozen=True)
class RecoveryScan:
    reclassified_interrupted: int
    reclassified_outcome_unknown: int
    plans: tuple[RecoveryPlan, ...]


@dataclass(frozen=True)
class ResumePreparation:
    plan_id: str
    status: str
    requeued_nodes: tuple[str, ...]
    execution_started: bool = False


class RecoveryManager:
    """Inspect/reconcile crash state. No autonomous execution methods exist."""

    def __init__(self, state_store: StateStore, registry: SkillRegistry):
        if not isinstance(state_store, StateStore):
            raise RecoveryError("RecoveryManager requires a V4 StateStore.")
        if not isinstance(registry, SkillRegistry) or not registry.frozen:
            raise RecoveryError("RecoveryManager requires a frozen SkillRegistry.")
        self.state_store = state_store
        self.registry = registry

    def _summary(self, plan: dict) -> RecoveryPlan:
        rows = self.state_store.list_nodes(plan["plan_id"])
        completed = tuple(row["node_id"] for row in rows if row["state"] == "completed")
        interrupted = tuple(row["node_id"] for row in rows if row["state"] == "interrupted")
        unknown = tuple(row["node_id"] for row in rows if row["state"] == "outcome_unknown")
        awaiting = tuple(
            row["node_id"] for row in rows
            if row["state"] in {"awaiting_approval", "paused"}
        )
        pending = tuple(row["node_id"] for row in rows if row["state"] == "pending")
        blocked = tuple(
            row["node_id"] for row in rows
            if row["state"] in {"failed", "cancelled", "blocked", "skipped"}
        )
        reason = None
        can_resume_paused = plan["status"] == "paused"
        can_prepare_resume = False
        if plan["status"] == "interrupted":
            if unknown:
                reason = "One or more side effects have unknown outcomes; reconcile them manually."
            elif blocked:
                reason = "A node is failed, cancelled, blocked or skipped; abandon or create a new plan."
            else:
                unsafe = [
                    row["node_id"] for row in rows
                    if row["state"] == "interrupted"
                    and (not row["idempotent"] or row["side_effect"] not in {"none", "workspace_write"})
                ]
                if unsafe:
                    reason = "Interrupted non-idempotent or external-side-effect nodes cannot be replayed."
                else:
                    can_prepare_resume = True
        return RecoveryPlan(
            plan_id=plan["plan_id"], status=plan["status"],
            completed_nodes=completed, interrupted_nodes=interrupted,
            outcome_unknown_nodes=unknown, awaiting_approval_nodes=awaiting,
            pending_nodes=pending, blocked_nodes=blocked,
            can_prepare_resume=can_prepare_resume,
            can_resume_paused=can_resume_paused,
            reason=reason,
        )

    def scan_startup(self) -> RecoveryScan:
        """Reclassify leftover running nodes, then return summaries; never execute."""
        counts = self.state_store.recover_running_nodes()
        plans = self.state_store.list_plans(("interrupted", "paused"))
        return RecoveryScan(
            reclassified_interrupted=counts["interrupted"],
            reclassified_outcome_unknown=counts["outcome_unknown"],
            plans=tuple(self._summary(plan) for plan in plans),
        )

    def prepare_resume(
        self, plan_id: str, validated_plan: ValidatedPlan,
    ) -> ResumePreparation:
        """Prepare an interrupted plan after the user explicitly chooses Resume.

        All checks and state mutations are performed as one SQLite transaction.
        This returns the plan to validated; it does not call the executor.
        """
        if not isinstance(validated_plan, ValidatedPlan):
            raise RecoveryError("A freshly validated plan is required.")
        if validated_plan.registry_digest != self.registry.digest:
            raise RecoveryError("The skill registry changed; revalidate the plan.")
        stored = self.state_store.get_plan(plan_id)
        if stored is None:
            raise RecoveryError("Unknown plan.")
        if stored["status"] != "interrupted":
            raise RecoveryError("Only an interrupted plan can use this recovery path.")
        expected_nodes = {}
        for node in validated_plan.ordered_nodes:
            spec = self.registry.get(node.skill_name)
            expected_nodes[node.node_id] = (
                node.skill_name,
                spec.version,
                tuple(node.depends_on),
                spec.idempotent,
                spec.side_effect.value,
            )
        try:
            requeued = self.state_store.prepare_interrupted_plan_resume(
                plan_id,
                expected_plan_digest=validated_plan.digest,
                expected_registry_digest=self.registry.digest,
                expected_nodes=expected_nodes,
            )
        except StateError as exc:
            raise RecoveryError(str(exc)) from None
        return ResumePreparation(
            plan_id=plan_id,
            status="validated",
            requeued_nodes=requeued,
            execution_started=False,
        )

    def abandon(self, plan_id: str) -> None:
        """Explicitly abandon a paused/interrupted plan; no side effects occur."""
        plan = self.state_store.get_plan(plan_id)
        if plan is None:
            raise RecoveryError("Unknown plan.")
        if plan["status"] not in {"paused", "interrupted"}:
            raise RecoveryError("Only a paused or interrupted plan can be abandoned here.")
        try:
            self.state_store.set_plan_status(plan_id, "abandoned", event_code="USER_ABANDONED_RECOVERY")
        except StateError as exc:
            raise RecoveryError(str(exc)) from None
