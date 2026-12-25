"""Convert untrusted realtime tool calls into review-only V4 proposals."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Mapping

from ..action_contract import ActionProposal, DesktopObservation, validate_action_proposal
from ..secret_vault import contains_credential_material
from .contracts import RealtimeToolCall


class RealtimePolicyBridgeError(RuntimeError):
    """A provider tool call could not be safely converted to a V4 proposal."""


@dataclass(frozen=True)
class ToolCallReview:
    """Redacted review metadata; deliberately excludes model arguments and params."""

    call_id: str
    proposal_id: str
    action_type: str
    target_label: str
    intended_result: str
    risk_level: str
    requires_human: bool
    status: str = "awaiting_review"


class RealtimePolicyBridge:
    """Proposal-only bridge into the existing V4 approval ledger.

    The injected proposal_factory is trusted host code. It must create an
    evidence-bound ActionProposal from the fresh observation and the validated
    tool call. This class never records an approval, consumes a receipt, or
    invokes the dispatcher.
    """

    TOOL_ACTION_TYPES = {
        "skyfall_inspect_window": "inspect_window",
        "skyfall_click_control": "click_control",
        "skyfall_type_text": "type_text",
        "skyfall_press_key": "press_key",
        "skyfall_scroll": "scroll",
    }
    DEFAULT_TOOL_ALLOWLIST = frozenset(TOOL_ACTION_TYPES)

    def __init__(
        self, *, task_controller, approval_manager,
        proposal_factory: Callable[[RealtimeToolCall, DesktopObservation], ActionProposal],
        allowed_tool_names=None, max_tool_calls: int = 128,
    ):
        required_controller_methods = ("check", "observed", "awaiting_approval")
        if any(not callable(getattr(task_controller, name, None)) for name in required_controller_methods):
            raise RealtimePolicyBridgeError("The existing V4 TaskController is required.")
        required_approval_methods = ("register_proposal", "request_review")
        if any(not callable(getattr(approval_manager, name, None)) for name in required_approval_methods):
            raise RealtimePolicyBridgeError("The existing V4 ApprovalReviewManager is required.")
        policy_gate = getattr(approval_manager, "policy_gate", None)
        if not callable(getattr(policy_gate, "assess_hybrid_action", None)):
            raise RealtimePolicyBridgeError("Realtime actions require the configured V4 PolicyGate.")
        if not callable(proposal_factory):
            raise RealtimePolicyBridgeError("A trusted host proposal factory is required.")
        names = self.DEFAULT_TOOL_ALLOWLIST if allowed_tool_names is None else frozenset(allowed_tool_names)
        if not names or not names.issubset(self.DEFAULT_TOOL_ALLOWLIST):
            raise RealtimePolicyBridgeError("Tool allowlist contains an unsupported tool.")
        if type(max_tool_calls) is not int or not 1 <= max_tool_calls <= 128:
            raise RealtimePolicyBridgeError("Tool-call limit must be between 1 and 128.")
        self.task_controller = task_controller
        self.approval_manager = approval_manager
        self.proposal_factory = proposal_factory
        self.allowed_tool_names = names
        self.max_tool_calls = max_tool_calls
        self._seen_call_ids: set[str] = set()

    def review_tool_call(
        self, tool_call: RealtimeToolCall, observation: DesktopObservation,
    ) -> ToolCallReview:
        """Register a fresh proposal and return redacted review metadata only."""
        if not isinstance(tool_call, RealtimeToolCall):
            raise RealtimePolicyBridgeError("Provider tool call is not a validated typed request.")
        if tool_call.name not in self.allowed_tool_names:
            raise RealtimePolicyBridgeError("Provider requested a tool outside the desktop allowlist.")
        if contains_credential_material(tool_call.arguments):
            raise RealtimePolicyBridgeError("Credential-like tool arguments were blocked by the M21 tripwire.")
        if tool_call.call_id in self._seen_call_ids:
            raise RealtimePolicyBridgeError("Provider tool-call replay was rejected.")
        if len(self._seen_call_ids) >= self.max_tool_calls:
            raise RealtimePolicyBridgeError("Realtime tool-call limit reached; start a new session.")
        if not isinstance(observation, DesktopObservation) or not observation.is_fresh():
            raise RealtimePolicyBridgeError("A fresh V4 desktop observation is required.")
        self.task_controller.check()
        self.task_controller.observed(observation)

        # Mark the call ID before invoking trusted host code. A factory exception
        # must not make a provider replay eligible for a second attempt.
        self._seen_call_ids.add(tool_call.call_id)
        try:
            proposal = self.proposal_factory(tool_call, observation)
        except Exception:
            raise RealtimePolicyBridgeError("Trusted proposal construction failed; no action was approved.") from None
        if not isinstance(proposal, ActionProposal):
            raise RealtimePolicyBridgeError("Proposal factory did not return a typed ActionProposal.")
        if contains_credential_material({
            "target_label": proposal.target_label,
            "intended_result": proposal.intended_result,
            "postcondition": proposal.postcondition,
            "params": dict(proposal.params),
        }):
            raise RealtimePolicyBridgeError("Credential-like proposal content was blocked by the M21 tripwire.")
        if (
            proposal.evidence.observation_id != observation.observation_id
            or proposal.evidence.window_id != observation.window.window_id
            or proposal.fingerprint != observation.fingerprint
            or not proposal.window.matches(observation.window)
            or not proposal.evidence.fingerprint == observation.fingerprint
        ):
            raise RealtimePolicyBridgeError("Proposal is not bound to the current observation.")
        try:
            self.approval_manager.register_proposal(proposal)
            review = self.approval_manager.request_review(proposal.proposal_id)
            self.task_controller.awaiting_approval(proposal.proposal_id)
        except Exception:
            raise RealtimePolicyBridgeError("V4 review registration failed; no action was dispatched.") from None

        risk = review.get("risk_level")
        target_label = review.get("target_label")
        intended_result = review.get("intended_result")
        requires_human = review.get("requires_human")
        if (
            not isinstance(risk, str) or not isinstance(target_label, str)
            or not isinstance(intended_result, str) or type(requires_human) is not bool
        ):
            raise RealtimePolicyBridgeError("V4 approval manager returned invalid review metadata.")
        return ToolCallReview(
            call_id=tool_call.call_id,
            proposal_id=proposal.proposal_id,
            action_type=proposal.action_type,
            target_label=target_label[:256],
            intended_result=intended_result[:300],
            risk_level=risk[:32],
            requires_human=requires_human,
        )


__all__ = ["RealtimePolicyBridge", "RealtimePolicyBridgeError", "ToolCallReview"]
