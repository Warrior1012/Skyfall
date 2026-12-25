"""Human approval, risk classification, and zero-leak text verification."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hmac
from threading import RLock
from uuid import uuid4

from safety import SafetyGate

from .policy import PolicyError, PolicyGate

from .action_contract import (
    ActionContractError, ActionProposal, ApprovalDecision, DesktopObservation,
    EvidenceReference, ExecutionBounds, RiskLevel, validate_action_proposal,
)


class ApprovalReviewError(RuntimeError):
    """Approval is missing, stale, mismatched, expired, or already consumed."""


class VerificationOutcome:
    __slots__ = ("verified", "reason_code")

    def __init__(self, verified: bool, reason_code: str):
        self.verified = bool(verified)
        self.reason_code = str(reason_code)[:64]

    def __repr__(self) -> str:
        return f"VerificationOutcome(verified={self.verified!r}, reason_code={self.reason_code!r})"


def classify_proposal_risk(proposal_or_action, target_label: str = "", *, safety_gate: SafetyGate | None = None) -> RiskLevel:
    """Compatibility adapter to the risk map owned by the V4 PolicyGate."""
    if isinstance(proposal_or_action, ActionProposal):
        return PolicyGate.classify_hybrid_action(
            proposal_or_action.action_type, proposal_or_action.params
        )
    return PolicyGate.classify_hybrid_action(str(proposal_or_action), {})


def build_evidence_proposal(
    observation: DesktopObservation,
    *, action_type: str, target_label: str, intended_result: str,
    postcondition: str, params: dict | None = None,
    risk_level: RiskLevel | None = None,
    safety_gate: SafetyGate | None = None,
    bounds: ExecutionBounds | None = None,
    ttl_seconds: int = 30,
) -> ActionProposal:
    if not isinstance(observation, DesktopObservation) or not observation.is_fresh():
        raise ApprovalReviewError("A fresh desktop observation is required to create a proposal.")
    if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 60:
        raise ApprovalReviewError("Proposal TTL must be between 1 and 60 seconds.")
    target = next((element for element in observation.elements if element.label == target_label), None)
    if target is None and action_type != "inspect_window":
        raise ApprovalReviewError("Target label does not exist in the current observation.")
    if target is not None and (not target.visible or not target.enabled) and action_type in {"click_control", "type_text"}:
        raise ApprovalReviewError("Target control is not visible and enabled.")
    if target is not None and target.sensitive and action_type in {"click_control", "type_text"}:
        raise ApprovalReviewError("Sensitive controls are not eligible for hybrid actions.")
    if target is not None and action_type == "click_control" and target.control_type not in {"Button", "Hyperlink", "TabItem", "MenuItem", "CheckBox", "RadioButton"}:
        raise ApprovalReviewError("Target is not a supported clickable control.")
    if target is not None and action_type == "type_text" and target.control_type.casefold() != "edit":
        raise ApprovalReviewError("Text entry requires a UIA Edit control.")
    now = datetime.now(timezone.utc)
    evidence = EvidenceReference(
        evidence_id=uuid4().hex,
        source=observation.source,
        observation_id=observation.observation_id,
        window_id=observation.window.window_id,
        fingerprint=observation.fingerprint,
        target_label_sha256=(target.label_sha256 if target else observation.window.title_sha256),
        target_bounds=target.bounds if target else observation.window.bounds,
        captured_at_utc=now,
        expires_at_utc=now + timedelta(seconds=ttl_seconds),
        host_fingerprint=observation.host_fingerprint,
    )
    risk = risk_level if risk_level is not None else classify_proposal_risk(action_type, target_label, safety_gate=safety_gate)
    try:
        return ActionProposal(
            proposal_id=uuid4().hex,
            action_type=action_type,
            target_label=target_label,
            intended_result=intended_result,
            postcondition=postcondition,
            params=dict(params or {}),
            window=observation.window,
            fingerprint=observation.fingerprint,
            evidence=evidence,
            risk_level=risk,
            bounds=bounds or ExecutionBounds(),
            created_at_utc=now,
            expires_at_utc=now + timedelta(seconds=ttl_seconds),
        )
    except ActionContractError as exc:
        raise ApprovalReviewError(str(exc)) from None


class ApprovalReviewManager:
    """Evidence-bound approval ledger backed by optional durable metadata receipts."""

    def __init__(
        self,
        *,
        safety_gate: SafetyGate | None = None,
        approval_ttl_seconds: int = 120,
        state_store=None,
        session_id: str | None = None,
        policy_gate: PolicyGate | None = None,
        context_text: str = "",
    ):
        if type(approval_ttl_seconds) is not int or not 5 <= approval_ttl_seconds <= 600:
            raise ApprovalReviewError("Approval TTL must be between 5 and 600 seconds.")
        if state_store is not None and not all(
            callable(getattr(state_store, name, None))
            for name in ("record_hybrid_approval", "consume_hybrid_approval")
        ):
            raise ApprovalReviewError("StateStore does not support durable hybrid approval receipts.")
        if session_id is None:
            session_id = uuid4().hex
        if not isinstance(session_id, str) or not session_id or len(session_id) > 128:
            raise ApprovalReviewError("Hybrid approval session ID is invalid.")
        self.safety_gate = safety_gate or SafetyGate(None, "PRIVATE")
        if policy_gate is not None and not callable(getattr(policy_gate, "assess_hybrid_action", None)):
            raise ApprovalReviewError("policy_gate must be the configured V4 PolicyGate.")
        if not isinstance(context_text, str) or len(context_text) > 1000:
            raise ApprovalReviewError("Policy context must be a bounded string of at most 1000 characters.")
        self._policy_gate = policy_gate
        self._context_text = context_text
        self._approval_ttl_s = approval_ttl_seconds
        self._state_store = state_store
        self.session_id = session_id
        self._lock = RLock()
        self._proposals: dict[str, ActionProposal] = {}
        self._decisions: dict[str, ApprovalDecision] = {}
        self._consumed: set[str] = set()
        self._pending_review: set[str] = set()
        self._receipt_ids: dict[str, str] = {}

    @property
    def policy_gate(self) -> PolicyGate | None:
        """The exact authority instance used to assess and approve proposals."""
        return self._policy_gate

    def trusted_risk(self, proposal: ActionProposal) -> RiskLevel:
        """Re-evaluate risk from V4 policy; proposal risk may only raise the floor."""
        try:
            if self._policy_gate is not None:
                policy_decision = self._policy_gate.assess_hybrid_action(
                    proposal, context_text=self._context_text,
                )
                if policy_decision.blocked:
                    raise ApprovalReviewError(
                        "V4 PolicyGate blocked this desktop action: " + ",".join(policy_decision.reasons)
                    )
                floor = policy_decision.risk_level
            else:
                # Backward-compatible unit/integration construction. Production
                # composition always injects the session's V4 PolicyGate.
                floor = PolicyGate.classify_hybrid_action(proposal.action_type, proposal.params)
        except PolicyError:
            raise ApprovalReviewError("V4 PolicyGate could not evaluate this desktop action; it remains blocked.") from None
        return max(floor, proposal.risk_level)

    def _persist_decision(self, proposal: ActionProposal, decision: ApprovalDecision) -> None:
        """Persist hashes and decision metadata only; never persist action params."""
        if self._state_store is None:
            return
        try:
            receipt_id = self._state_store.record_hybrid_approval(
                session_id=self.session_id,
                proposal_id=proposal.proposal_id,
                proposal_digest=decision.proposal_digest,
                evidence_sha256=decision.evidence_sha256,
                risk_level=decision.risk_level,
                channel=decision.channel,
                approved=decision.approved,
                expires_at=decision.expires_at_utc,
                task_id=self.session_id,
                step_id=proposal.proposal_id,
                plan_version=1,
                action_type=proposal.action_type,
                target_pid=proposal.window.pid,
                target_hwnd=proposal.window.handle,
            )
        except Exception:
            raise ApprovalReviewError("Could not persist the hybrid approval receipt; action remains blocked.") from None
        self._receipt_ids[proposal.proposal_id] = receipt_id

    def register_proposal(self, proposal: ActionProposal) -> None:
        if not isinstance(proposal, ActionProposal):
            raise ApprovalReviewError("Only validated ActionProposal objects can be registered.")
        with self._lock:
            if proposal.proposal_id in self._proposals:
                raise ApprovalReviewError("Proposal ID has already been registered.")
            self._proposals[proposal.proposal_id] = proposal

    def request_review(self, proposal_id: str) -> dict:
        with self._lock:
            proposal = self._proposals.get(proposal_id)
            if proposal is None:
                raise ApprovalReviewError("Unknown proposal ID.")
            trusted_risk = self.trusted_risk(proposal)
            if trusted_risk == RiskLevel.L4_NEVER:
                raise ApprovalReviewError("L4_NEVER actions cannot be approved.")
            requires_human = trusted_risk >= RiskLevel.L2_CONFIRM
            if requires_human:
                self._pending_review.add(proposal_id)
            return {"proposal_id": proposal_id, "requires_human": requires_human,
                    "risk_level": trusted_risk.name,
                    "target_label": proposal.target_label,
                    "intended_result": proposal.intended_result,
                    "evidence_sha256": proposal.evidence.sha256}

    def record_decision(
        self, proposal_id: str, *, approved: bool, channel: str,
        current_observation: DesktopObservation, reason: str = "",
        now_utc: datetime | None = None,
    ) -> ApprovalDecision:
        now = datetime.now(timezone.utc) if now_utc is None else now_utc
        with self._lock:
            proposal = self._proposals.get(proposal_id)
            if proposal is None:
                raise ApprovalReviewError("Unknown proposal ID.")
            if proposal_id in self._consumed:
                raise ApprovalReviewError("Approval has already been consumed.")
            if type(approved) is not bool:
                raise ApprovalReviewError("Approval decision must be a boolean.")
            trusted_risk = self.trusted_risk(proposal)
            if trusted_risk == RiskLevel.L4_NEVER:
                raise ApprovalReviewError("L4_NEVER actions cannot be approved.")
            if trusted_risk >= RiskLevel.L2_CONFIRM and proposal_id not in self._pending_review:
                raise ApprovalReviewError("Proposal was not submitted for human review.")
            if channel not in {"typed", "voice"}:
                raise ApprovalReviewError("Approval channel must be typed or voice.")
            if not isinstance(reason, str) or len(reason) > 200:
                raise ApprovalReviewError("Approval reason must be at most 200 characters.")
            if trusted_risk == RiskLevel.L3_EXPLICIT and channel != "typed":
                raise ApprovalReviewError("L3_EXPLICIT approval requires typed confirmation.")
            errors = validate_action_proposal(
                proposal, current_observation=current_observation,
                require_approval=False, now_utc=now,
            )
            if errors:
                raise ApprovalReviewError("Proposal evidence is stale or invalid: " + ",".join(errors))
            decision = ApprovalDecision(
                decision_id=uuid4().hex,
                proposal_id=proposal_id,
                proposal_digest=proposal.digest(),
                evidence_sha256=proposal.evidence.sha256,
                approved=bool(approved),
                risk_level=trusted_risk,
                channel=channel,
                decided_at_utc=now,
                expires_at_utc=now + timedelta(seconds=self._approval_ttl_s),
                reason=reason[:200],
            )
            self._persist_decision(proposal, decision)
            self._pending_review.discard(proposal_id)
            self._decisions[proposal_id] = decision
            return decision

    def consume_decision(self, proposal_id: str, *, now_utc: datetime | None = None) -> ApprovalDecision:
        now = datetime.now(timezone.utc) if now_utc is None else now_utc
        with self._lock:
            if proposal_id in self._consumed:
                raise ApprovalReviewError("Approval has already been consumed.")
            proposal = self._proposals.get(proposal_id)
            decision = self._decisions.get(proposal_id)
            if proposal is None or decision is None:
                raise ApprovalReviewError("No human approval exists for this proposal.")
            if not decision.approved:
                raise ApprovalReviewError("Proposal was denied by the user.")
            if decision.is_expired(now):
                raise ApprovalReviewError("Approval expired.")
            if decision.proposal_id != proposal_id or not hmac.compare_digest(decision.proposal_digest, proposal.digest()):
                raise ApprovalReviewError("Approval proposal digest mismatch.")
            if not hmac.compare_digest(decision.evidence_sha256, proposal.evidence.sha256):
                raise ApprovalReviewError("Approval evidence mismatch.")
            if decision.risk_level != self.trusted_risk(proposal):
                raise ApprovalReviewError("Approval risk level no longer matches V4 PolicyGate.")
            if self._state_store is not None:
                receipt_id = self._receipt_ids.get(proposal_id)
                if receipt_id is None:
                    raise ApprovalReviewError("Durable approval receipt is missing; action remains blocked.")
                try:
                    self._state_store.consume_hybrid_approval(
                        receipt_id,
                        session_id=self.session_id,
                        proposal_id=proposal_id,
                        proposal_digest=decision.proposal_digest,
                        evidence_sha256=decision.evidence_sha256,
                        risk_level=decision.risk_level,
                        now=now,
                        task_id=self.session_id,
                        step_id=proposal.proposal_id,
                        plan_version=1,
                        action_type=proposal.action_type,
                        target_pid=proposal.window.pid,
                        target_hwnd=proposal.window.handle,
                    )
                except Exception:
                    raise ApprovalReviewError("Durable approval receipt could not be consumed; action remains blocked.") from None
            self._consumed.add(proposal_id)
            return decision

    def auto_decision_if_allowed(self, proposal_id: str, *, now_utc: datetime | None = None) -> ApprovalDecision:
        now = datetime.now(timezone.utc) if now_utc is None else now_utc
        with self._lock:
            proposal = self._proposals.get(proposal_id)
            if proposal is None:
                raise ApprovalReviewError("Unknown proposal ID.")
            trusted_risk = self.trusted_risk(proposal)
            if trusted_risk != RiskLevel.L1_AUTO:
                raise ApprovalReviewError("Automatic approval is permitted only for L1_AUTO proposals.")
            errors = validate_action_proposal(proposal, require_approval=False, now_utc=now)
            if errors:
                raise ApprovalReviewError("Automatic approval refused stale evidence: " + ",".join(errors))
            decision = ApprovalDecision(
                decision_id=uuid4().hex,
                proposal_id=proposal.proposal_id,
                proposal_digest=proposal.digest(),
                evidence_sha256=proposal.evidence.sha256,
                approved=True,
                risk_level=trusted_risk,
                channel="auto",
                decided_at_utc=now,
                expires_at_utc=now + timedelta(seconds=self._approval_ttl_s),
                reason="policy_l1_auto",
            )
            self._persist_decision(proposal, decision)
            self._decisions[proposal_id] = decision
            return decision


def zero_leak_verify_text(expected: str, actual: str) -> VerificationOutcome:
    """Compare in memory; never return expected or actual text in result fields."""
    if not isinstance(expected, str) or not isinstance(actual, str):
        return VerificationOutcome(False, "invalid_input")
    match = hmac.compare_digest(expected.encode("utf-8"), actual.encode("utf-8"))
    return VerificationOutcome(match, "exact_match" if match else "text_mismatch")


__all__ = [
    "ApprovalReviewError", "ApprovalReviewManager", "VerificationOutcome",
    "build_evidence_proposal", "classify_proposal_risk", "zero_leak_verify_text",
]
