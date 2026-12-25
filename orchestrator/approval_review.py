"""Human approval, risk classification, and zero-leak text verification."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hmac
from threading import RLock
from uuid import uuid4

from safety import PermissionLevel, SafetyGate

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
    """Delegate ordinary classification to SafetyGate and keep text entry L3."""
    if isinstance(proposal_or_action, ActionProposal):
        action = proposal_or_action.action_type
        target = proposal_or_action.target_label
    else:
        action = str(proposal_or_action)
        target = target_label
    if action == "type_text":
        return RiskLevel.L3_EXPLICIT
    if isinstance(proposal_or_action, ActionProposal) and action == "press_key":
        key = str(proposal_or_action.params.get("key", "")).upper()
        if key in {"ENTER", "SPACE", "BACKSPACE"}:
            return RiskLevel.L3_EXPLICIT
    if action == "inspect_window":
        return RiskLevel.L1_AUTO
    gate = safety_gate or SafetyGate(None, "PRIVATE")
    action_map = {
        "click_control": "click_control",
        "press_key": "press_keys",
        "scroll": "scroll",
    }
    level = gate.classify_permission(action_map.get(action, action), instruction=f"{action} {target}", target=target)
    return {
        PermissionLevel.L1_AUTO: RiskLevel.L1_AUTO,
        PermissionLevel.L2_CONFIRM: RiskLevel.L2_CONFIRM,
        PermissionLevel.L3_EXPLICIT: RiskLevel.L3_EXPLICIT,
        PermissionLevel.L4_NEVER: RiskLevel.L4_NEVER,
    }[level]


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
    """In-memory approval ledger with expiry, evidence binding and anti-replay."""
    def __init__(self, *, safety_gate: SafetyGate | None = None, approval_ttl_seconds: int = 120):
        if type(approval_ttl_seconds) is not int or not 5 <= approval_ttl_seconds <= 600:
            raise ApprovalReviewError("Approval TTL must be between 5 and 600 seconds.")
        self.safety_gate = safety_gate or SafetyGate(None, "PRIVATE")
        self._approval_ttl_s = approval_ttl_seconds
        self._lock = RLock()
        self._proposals: dict[str, ActionProposal] = {}
        self._decisions: dict[str, ApprovalDecision] = {}
        self._consumed: set[str] = set()
        self._pending_review: set[str] = set()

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
            if proposal.risk_level == RiskLevel.L4_NEVER:
                raise ApprovalReviewError("L4_NEVER actions cannot be approved.")
            requires_human = proposal.risk_level >= RiskLevel.L2_CONFIRM
            if requires_human:
                self._pending_review.add(proposal_id)
            return {"proposal_id": proposal_id, "requires_human": requires_human,
                    "risk_level": proposal.risk_level.name,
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
            if proposal.risk_level == RiskLevel.L4_NEVER:
                raise ApprovalReviewError("L4_NEVER actions cannot be approved.")
            if proposal.risk_level >= RiskLevel.L2_CONFIRM and proposal_id not in self._pending_review:
                raise ApprovalReviewError("Proposal was not submitted for human review.")
            if channel not in {"typed", "voice"}:
                raise ApprovalReviewError("Approval channel must be typed or voice.")
            if not isinstance(reason, str) or len(reason) > 200:
                raise ApprovalReviewError("Approval reason must be at most 200 characters.")
            if proposal.risk_level == RiskLevel.L3_EXPLICIT and channel != "typed":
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
                risk_level=proposal.risk_level,
                channel=channel,
                decided_at_utc=now,
                expires_at_utc=now + timedelta(seconds=self._approval_ttl_s),
                reason=reason[:200],
            )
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
            if decision.risk_level != proposal.risk_level:
                raise ApprovalReviewError("Approval risk level mismatch.")
            self._consumed.add(proposal_id)
            return decision

    def auto_decision_if_allowed(self, proposal_id: str, *, now_utc: datetime | None = None) -> ApprovalDecision:
        now = datetime.now(timezone.utc) if now_utc is None else now_utc
        with self._lock:
            proposal = self._proposals.get(proposal_id)
            if proposal is None:
                raise ApprovalReviewError("Unknown proposal ID.")
            if proposal.risk_level != RiskLevel.L1_AUTO:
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
                risk_level=RiskLevel.L1_AUTO,
                channel="auto",
                decided_at_utc=now,
                expires_at_utc=now + timedelta(seconds=self._approval_ttl_s),
                reason="policy_l1_auto",
            )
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
