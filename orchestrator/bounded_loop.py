"""Bounded observe–propose–authorize–execute–verify task loop."""
from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Callable

from safety import SafetyGate

from .action_contract import ActionProposal, ActionResult, DesktopObservation, ExecutionMode, RiskLevel, TaskState
from .approval_review import ApprovalReviewManager
from .runtime_control import HybridActionDispatcher, RuntimeControlError, TaskController


class BoundedLoopError(RuntimeError):
    """A loop dependency or invariant is invalid."""


@dataclass(frozen=True)
class LoopMetrics:
    total_ms: int
    observations: int
    proposals: int
    dispatched: int
    replans: int
    retries: int


@dataclass(frozen=True)
class LoopResult:
    status: str
    steps: int
    pending_proposal_id: str | None
    error_code: str | None
    reason: str
    results: tuple[ActionResult, ...]
    metrics: LoopMetrics


ApprovalPrompter = Callable[[ActionProposal, DesktopObservation], object | None]
CompletionVerifier = Callable[[str, DesktopObservation, tuple[ActionResult, ...]], bool]
StepProposer = Callable[[str, DesktopObservation, tuple[ActionResult, ...]], ActionProposal | None]
Observer = Callable[[], DesktopObservation]


class BoundedTaskLoop:
    """A finite task loop with hard caps and no retry on uncertain outcomes."""
    def __init__(
        self,
        *, controller: TaskController,
        dispatcher: HybridActionDispatcher,
        approvals: ApprovalReviewManager,
        observer: Observer,
        proposer: StepProposer,
        approval_prompter: ApprovalPrompter | None = None,
        completion_verifier: CompletionVerifier | None = None,
        safety_gate: SafetyGate | None = None,
        max_steps: int = 8,
        max_replans: int = 1,
        max_retries: int = 0,
    ):
        if not isinstance(controller, TaskController) or not isinstance(dispatcher, HybridActionDispatcher):
            raise BoundedLoopError("BoundedTaskLoop requires a TaskController and HybridActionDispatcher.")
        if not isinstance(approvals, ApprovalReviewManager):
            raise BoundedLoopError("BoundedTaskLoop requires an ApprovalReviewManager.")
        if not callable(observer) or not callable(proposer):
            raise BoundedLoopError("Observer and proposer callbacks are required.")
        if dispatcher.mode == ExecutionMode.LIVE and approval_prompter is not None and not callable(approval_prompter):
            raise BoundedLoopError("approval_prompter must be callable when configured.")
        if completion_verifier is not None and not callable(completion_verifier):
            raise BoundedLoopError("completion_verifier must be callable when configured.")
        for name, value, low, high in (("max_steps", max_steps, 1, 20), ("max_replans", max_replans, 0, 3)):
            if type(value) is not int or not low <= value <= high:
                raise BoundedLoopError(f"{name} must be between {low} and {high}.")
        if type(max_retries) is not int or max_retries != 0:
            raise BoundedLoopError("max_retries is fixed at 0: uncertain dispatched actions are never automatically retried.")
        self.controller, self.dispatcher, self.approvals = controller, dispatcher, approvals
        self.observer, self.proposer, self.approval_prompter = observer, proposer, approval_prompter
        self.completion_verifier = completion_verifier
        self.safety_gate = safety_gate or approvals.safety_gate
        self.max_steps, self.max_replans, self.max_retries = max_steps, max_replans, max_retries

    def run(self) -> LoopResult:
        started = time.monotonic()
        observations = proposals = dispatched = replans = retries = 0
        results: list[ActionResult] = []

        def done(status: str, *, code: str | None = None, reason: str = "", pending: str | None = None) -> LoopResult:
            return LoopResult(
                status, len(results), pending, code, reason[:240], tuple(results),
                LoopMetrics(int((time.monotonic() - started) * 1000), observations, proposals, dispatched, replans, retries),
            )

        for _step in range(self.max_steps):
            try:
                self.controller.check()
                observation = self.observer()
                observations += 1
                if not isinstance(observation, DesktopObservation) or not observation.is_fresh():
                    return done("failed", code="E_OBSERVATION_INVALID", reason="observer returned invalid or stale evidence")
                self.controller.observed(observation)
                proposal = self.proposer(self.controller.objective, observation, tuple(results))
                if proposal is None:
                    # A planner's silence is not proof that the user's objective
                    # was completed. Only a trusted host verifier may complete it.
                    if self.completion_verifier is None:
                        return done(
                            "awaiting_completion_check",
                            code="E_COMPLETION_UNVERIFIED",
                            reason="no next action was proposed; objective completion requires host verification",
                        )
                    try:
                        completion_verified = self.completion_verifier(
                            self.controller.objective, observation, tuple(results)
                        )
                    except Exception:
                        return done(
                            "failed", code="E_COMPLETION_VERIFY_FAILED",
                            reason="host completion verifier failed; task remains incomplete",
                        )
                    if completion_verified is not True:
                        return done(
                            "awaiting_completion_check", code="E_COMPLETION_UNVERIFIED",
                            reason="host verifier did not confirm the objective",
                        )
                    self.controller.complete("host_verified_objective")
                    return done("completed", reason="host verifier confirmed the objective")
                if not isinstance(proposal, ActionProposal):
                    return done("failed", code="E_PROPOSAL_INVALID", reason="proposer did not return an ActionProposal")
                proposals += 1
                # The planner cannot lower risk. Recompute from trusted policy and target text.
                try:
                    trusted_risk = self.approvals.trusted_risk(proposal)
                except Exception:
                    return done("blocked", code="E_POLICY_EVALUATION_FAILED", reason="V4 PolicyGate could not authorize the proposed action")
                if proposal.risk_level < trusted_risk:
                    return done("failed", code="E_RISK_UNDERCLASSIFIED", reason="proposal risk is lower than trusted policy risk")
                if trusted_risk == RiskLevel.L4_NEVER or proposal.risk_level == RiskLevel.L4_NEVER:
                    return done("blocked", code="E_ACTION_HARD_BLOCKED", reason="L4_NEVER action is not approvable")
                self.approvals.register_proposal(proposal)
                review = self.approvals.request_review(proposal.proposal_id)
                approval = None
                if self.dispatcher.mode == ExecutionMode.LIVE and review["requires_human"]:
                    self.controller.awaiting_approval(proposal.proposal_id)
                    if self.approval_prompter is None:
                        return done("awaiting_approval", code="E_APPROVAL_REQUIRED", reason="no interactive approval handler is configured", pending=proposal.proposal_id)
                    approval = self.approval_prompter(proposal, observation)
                    if approval is None:
                        return done("awaiting_approval", code="E_APPROVAL_DEFERRED", reason="approval was deferred", pending=proposal.proposal_id)
                    if getattr(approval, "proposal_id", None) != proposal.proposal_id:
                        return done("failed", code="E_APPROVAL_MISMATCH", reason="approval handler returned a decision for another proposal")
                elif self.dispatcher.mode == ExecutionMode.LIVE and proposal.risk_level == RiskLevel.L1_AUTO:
                    approval = self.approvals.auto_decision_if_allowed(proposal.proposal_id)

                # Re-observe immediately before dispatch; approvals cannot outlive evidence.
                fresh = self.observer()
                observations += 1
                if not isinstance(fresh, DesktopObservation) or not fresh.is_fresh():
                    return done("failed", code="E_OBSERVATION_INVALID", reason="fresh pre-dispatch observation is invalid")
                self.controller.observed(fresh)
                result = self.dispatcher.dispatch(proposal, approval=approval, current_observation=fresh)
                results.append(result)
                if result.status == "simulated":
                    return done("dry_run", reason="proposal validated; no desktop action executed")
                if result.status == "executed" and result.verified:
                    dispatched += 1
                    continue
                if result.status == "outcome_unknown":
                    dispatched += 1
                    return done("outcome_unknown", code=result.error_code or "E_OUTCOME_UNKNOWN", reason="action result is uncertain; automatic retry is prohibited")
                if result.error_code in {"E_FINGERPRINT_CHANGED", "E_WINDOW_CHANGED", "E_OBSERVATION_EXPIRED", "E_EVIDENCE_EXPIRED"}:
                    if replans < self.max_replans:
                        replans += 1
                        continue
                    return done("replan_limit", code="E_REPLAN_LIMIT", reason="desktop evidence changed too often")
                if result.status == "cancelled":
                    return done("stopped", code=result.error_code, reason=result.verification_reason)
                return done("failed", code=result.error_code, reason=result.verification_reason)
            except RuntimeControlError as exc:
                state = self.controller.state
                status = "stopped" if state in {TaskState.CANCELLED, TaskState.TAKEN_OVER} else "failed"
                return done(status, code="E_RUNTIME_CONTROL", reason=str(exc))
            except Exception as exc:
                return done("failed", code="E_LOOP_INTERNAL", reason=f"{type(exc).__name__}: bounded loop aborted")
        return done("step_limit", code="E_STEP_LIMIT", reason=f"reached the {self.max_steps}-step limit")


__all__ = ["ApprovalPrompter", "BoundedLoopError", "BoundedTaskLoop", "CompletionVerifier", "LoopMetrics", "LoopResult", "StepProposer"]
