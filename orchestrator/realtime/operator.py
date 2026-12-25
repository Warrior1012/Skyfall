"""M32: approval-gated realtime action orchestration.

Realtime model tool calls are reviewed by the M30 bridge, then this module
routes the resulting proposal through the existing V4 approval ledger and
HybridActionDispatcher. It never sends raw model arguments to the dispatcher,
never auto-retries, and returns only typed/redacted execution receipts.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import inspect
import re
import threading
import time
from typing import Any, Callable, Mapping

from safety import SafetyGate

from ..action_contract import (
    ActionProposal, DesktopObservation, ExecutionMode,
)
from ..approval_review import ApprovalReviewManager, build_evidence_proposal
from ..runtime_control import HybridActionDispatcher, TaskController
from ..secret_vault import SessionVault, contains_credential_material
from .context import (
    RealtimeContextBuilder, RealtimeContextCache, RealtimeContextError,
    RealtimeContextSnapshot,
)
from .contracts import (
    ProviderMode, RealtimeBudgetGuard, RealtimeProvider, RealtimeSessionConfig,
)
from .policy_bridge import (
    RealtimePolicyBridge, RealtimePolicyBridgeError, ToolCallReview,
)
from .session import RealtimeSession, RealtimeSessionError


class RealtimeOperatorError(RuntimeError):
    """Realtime action orchestration could not preserve the V4 safety contract."""


@dataclass(frozen=True, repr=False)
class TypedApprovalResponse:
    """Host-generated approval response; raw entered text is never retained."""

    confirmation: str = field(repr=False)
    channel: str
    reason: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        if self.confirmation not in {"YES", "APPROVE", "NO", "CANCEL", ""}:
            raise RealtimeOperatorError("Approval confirmation is outside the host allowlist.")
        if self.channel not in {"typed", "voice"}:
            raise RealtimeOperatorError("Approval channel must be typed or voice.")
        if not isinstance(self.reason, str) or len(self.reason) > 200:
            raise RealtimeOperatorError("Approval reason must be a bounded string.")


@dataclass(frozen=True, repr=False)
class RealtimeToolExecutionResult:
    """Safe provider-facing result. Contains no raw text, coordinates or screenshots."""

    call_id: str
    proposal_id: str
    status: str
    verified: bool
    error_code: str | None
    duration_ms: int
    context: RealtimeContextSnapshot | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.call_id, str) or not 1 <= len(self.call_id) <= 128:
            raise RealtimeOperatorError("Tool result call ID is invalid.")
        if not isinstance(self.proposal_id, str) or not 1 <= len(self.proposal_id) <= 128:
            raise RealtimeOperatorError("Tool result proposal ID is invalid.")
        if self.status not in {
            "observed", "verified", "simulated", "denied", "awaiting_approval",
            "blocked", "outcome_unknown", "failed", "stopped",
        }:
            raise RealtimeOperatorError("Tool result status is invalid.")
        if type(self.verified) is not bool:
            raise RealtimeOperatorError("Tool result verification flag must be boolean.")
        if self.error_code is not None and (
            not isinstance(self.error_code, str)
            or not re.fullmatch(r"[A-Z0-9_]{1,80}", self.error_code)
        ):
            raise RealtimeOperatorError("Tool result error code is invalid.")
        if type(self.duration_ms) is not int or not 0 <= self.duration_ms <= 60000:
            raise RealtimeOperatorError("Tool result duration is invalid.")

    def to_provider_payload(
        self, *, external: bool = False,
        external_context_authorizer: Callable[[RealtimeContextSnapshot], bool] | None = None,
    ) -> dict[str, Any]:
        """Serialize only typed status metadata and optionally privacy-authorized context."""
        result = {
            "call_id": self.call_id,
            "proposal_id": self.proposal_id,
            "status": self.status,
            "verified": self.verified,
            "error_code": self.error_code,
            "duration_ms": self.duration_ms,
        }
        if self.context is not None:
            result["context"] = self.context.prompt_payload(
                external=external,
                external_authorizer=external_context_authorizer,
            )
        return result


@dataclass(frozen=True, repr=False)
class _ReviewedTool:
    proposal: ActionProposal = field(repr=False)
    observation: DesktopObservation = field(repr=False)
    tool_name: str
    call_id: str
    created_monotonic: float
    discard_staged_secret: Callable[[ActionProposal], Any] | None = field(
        default=None, repr=False, compare=False,
    )

    def discard_secret(self) -> None:
        if self.discard_staged_secret is None:
            return
        try:
            self.discard_staged_secret(self.proposal)
        except Exception:
            # Never turn cleanup errors into a payload that could contain text.
            return


class CoordinatedRealtimePolicyBridge(RealtimePolicyBridge):
    """M30 review-only bridge which keeps a one-shot host-side proposal handoff."""

    EXECUTABLE_TOOLS = frozenset({
        "skyfall_inspect_window",
        "skyfall_click_control",
        "skyfall_type_text",
    })

    def __init__(self, *, task_controller, approval_manager, proposal_factory, max_tool_calls: int = 128):
        self._review_lock = threading.RLock()
        self._reviewed: dict[str, _ReviewedTool] = {}
        self._max_pending = 8

        def recording_factory(tool_call, observation):
            proposal = proposal_factory(tool_call, observation)
            if not isinstance(proposal, ActionProposal):
                raise RealtimeOperatorError("Realtime proposal factory returned an invalid action.")
            with self._review_lock:
                self._prune_reviewed_locked()
                discard_secret = getattr(proposal_factory, "discard_staged_secret", None)
                if not callable(discard_secret):
                    discard_secret = None
                if len(self._reviewed) >= self._max_pending or proposal.proposal_id in self._reviewed:
                    if discard_secret is not None:
                        discard_secret(proposal)
                    raise RealtimeOperatorError("Realtime proposal queue is full or proposal ID was reused.")
                self._reviewed[proposal.proposal_id] = _ReviewedTool(
                    proposal=proposal,
                    observation=observation,
                    tool_name=tool_call.name,
                    call_id=tool_call.call_id,
                    created_monotonic=time.monotonic(),
                    discard_staged_secret=discard_secret,
                )
            return proposal

        super().__init__(
            task_controller=task_controller,
            approval_manager=approval_manager,
            proposal_factory=recording_factory,
            allowed_tool_names=self.EXECUTABLE_TOOLS,
            max_tool_calls=max_tool_calls,
        )

    def _prune_reviewed_locked(self) -> None:
        now = time.monotonic()
        expired = [
            proposal_id for proposal_id, item in self._reviewed.items()
            if now - item.created_monotonic >= 30.0
            or item.proposal.expires_at_utc <= datetime.now(timezone.utc)
            or not item.observation.is_fresh()
        ]
        for proposal_id in expired:
            item = self._reviewed.pop(proposal_id, None)
            if item is not None:
                item.discard_secret()

    def review_tool_call(self, tool_call, observation):
        try:
            return super().review_tool_call(tool_call, observation)
        except Exception:
            # A failed call may only remove its own staged proposal. Other
            # pending calls can refer to the same window/control label.
            with self._review_lock:
                stale = [
                    proposal_id for proposal_id, item in self._reviewed.items()
                    if item.call_id == getattr(tool_call, "call_id", None)
                ]
                for proposal_id in stale:
                    item = self._reviewed.pop(proposal_id, None)
                    if item is not None:
                        item.discard_secret()
            raise

    @classmethod
    def _validate_proposal_matches_tool(cls, tool_call, proposal):
        if tool_call.name == "skyfall_inspect_window":
            if proposal.action_type != "inspect_window" or dict(proposal.params):
                raise RealtimePolicyBridgeError("Inspection proposal must be a read-only parameter-free action.")
            return
        super()._validate_proposal_matches_tool(tool_call, proposal)

    def clear_pending(self) -> int:
        """Discard all unconsumed proposals and any associated M21 secret handles."""
        with self._review_lock:
            pending = list(self._reviewed.values())
            self._reviewed.clear()
        for item in pending:
            item.discard_secret()
        return len(pending)

    def take_reviewed_tool(self, review: ToolCallReview) -> _ReviewedTool:
        if not isinstance(review, ToolCallReview):
            raise RealtimeOperatorError("A typed M30 ToolCallReview is required.")
        with self._review_lock:
            self._prune_reviewed_locked()
            item = self._reviewed.pop(review.proposal_id, None)
        if item is None:
            raise RealtimeOperatorError("Reviewed proposal is missing, expired, or already consumed.")
        if (
            item.call_id != review.call_id
            or item.proposal.proposal_id != review.proposal_id
            or item.proposal.action_type != review.action_type
            or item.proposal.target_label != review.target_label
            or not item.observation.is_fresh()
            or item.proposal.expires_at_utc <= datetime.now(timezone.utc)
        ):
            item.discard_secret()
            raise RealtimeOperatorError("M30 review metadata or evidence does not match its retained proposal.")
        return item


def build_realtime_proposal_factory(
    *, objective: str, safety_gate: SafetyGate, secret_vault: SessionVault,
) -> Callable:
    """Create only V4-native, UIA-grounded realtime proposals.

    Current supported actions: read-only pinned-window inspection, exact UIA
    click, and explicit objective-substring text entry through SessionVault.
    Key and scroll tools remain unavailable until their focus/verification
    contracts can be proved end-to-end.
    """
    if not isinstance(objective, str) or not objective.strip() or len(objective) > 500:
        raise RealtimeOperatorError("Realtime task objective must contain 1–500 characters.")
    if not isinstance(safety_gate, SafetyGate) or not isinstance(secret_vault, SessionVault):
        raise RealtimeOperatorError("The configured V4 SafetyGate and M21 SessionVault are required.")

    def find_unique_target(observation: DesktopObservation, label: str):
        matches = [item for item in observation.elements if item.label == label]
        if len(matches) != 1:
            raise RealtimeOperatorError("Target must match exactly one control in the current UIA observation.")
        target = matches[0]
        if not target.visible or not target.enabled or target.sensitive:
            raise RealtimeOperatorError("Target control is hidden, disabled, or sensitive.")
        if contains_credential_material(target.label):
            raise RealtimeOperatorError("Credential-like target labels are blocked by M21.")
        return target

    text_preview_capability = secret_vault.issue_local_sink_capability("windows_host.text_entry")

    def factory(tool_call, observation):
        args = dict(tool_call.arguments)
        if not isinstance(observation, DesktopObservation) or not observation.is_fresh():
            raise RealtimeOperatorError("Proposal creation requires fresh UIA evidence.")

        if tool_call.name == "skyfall_inspect_window":
            return build_evidence_proposal(
                observation,
                action_type="inspect_window",
                target_label="Pinned window",
                intended_result="Read the current safe context of the already pinned window.",
                postcondition="Read-only observation; no desktop input is dispatched.",
                params={},
                safety_gate=safety_gate,
            )

        if getattr(observation, "tree_complete", False) is not True:
            raise RealtimeOperatorError("Action proposals require a complete UIA tree.")
        label = args["target_label"]
        target = find_unique_target(observation, label)
        if tool_call.name == "skyfall_click_control":
            if target.control_type not in {"Button", "Hyperlink", "MenuItem"}:
                raise RealtimeOperatorError("Only allowlisted clickable UIA controls can be clicked.")
            params = {"control_type": target.control_type}
            if target.automation_id:
                params["automation_id"] = target.automation_id
            postcondition = "The exact UIA target becomes absent in a complete tree, disabled, or hidden."
            return build_evidence_proposal(
                observation,
                action_type="click_control",
                target_label=target.label,
                intended_result=f"Click the visible UIA {target.control_type} control '{target.label}'.",
                postcondition=postcondition,
                params=params,
                safety_gate=safety_gate,
            )

        if tool_call.name == "skyfall_type_text":
            text_value = args["text"]
            if target.control_type.casefold() != "edit":
                raise RealtimeOperatorError("Text entry requires an eligible UIA Edit control.")
            if not isinstance(text_value, str) or not text_value or len(text_value) > 2000:
                raise RealtimeOperatorError("Text entry is outside the V4 1–2,000 character bound.")
            if text_value not in objective:
                raise RealtimeOperatorError("Text entry must be an exact substring of the original user objective.")
            if contains_credential_material(text_value):
                raise RealtimeOperatorError("Credential-like text is blocked before SessionVault staging.")
            secret_ref = secret_vault.put(text_value)
            params = {"secret_ref": secret_ref.token}
            if target.automation_id:
                params["automation_id"] = target.automation_id
            try:
                return build_evidence_proposal(
                    observation,
                    action_type="type_text",
                    target_label=target.label,
                    intended_result=f"Enter the user-authorized text in UIA Edit '{target.label}'.",
                    postcondition="The exact Edit value is read back and matched in memory.",
                    params=params,
                    safety_gate=safety_gate,
                )
            except Exception:
                secret_vault.discard(secret_ref)
                raise

        raise RealtimeOperatorError("Tool is outside the M32 executable action contract.")

    def preview_text(proposal: ActionProposal) -> str | None:
        """Preview staged text only through the named local Windows sink capability."""
        if not isinstance(proposal, ActionProposal) or proposal.action_type != "type_text":
            return None
        reference = proposal.params.get("secret_ref")
        if not isinstance(reference, str):
            raise RealtimeOperatorError("Text-entry proposal has no M21 SessionVault reference.")
        try:
            return secret_vault.peek_for_local_sink(
                reference,
                caller_skill="windows_host.text_entry",
                capability=text_preview_capability,
            )
        except Exception:
            raise RealtimeOperatorError("M21 refused the local approval preview.") from None

    # Keep the callable backwards-compatible while exposing a typed host-only
    # preview helper. The capability itself stays inside this closure.
    def discard_staged_secret(proposal: ActionProposal) -> bool:
        if not isinstance(proposal, ActionProposal) or proposal.action_type != "type_text":
            return False
        reference = proposal.params.get("secret_ref")
        if not isinstance(reference, str):
            return False
        return secret_vault.discard(reference)

    factory.preview_text = preview_text
    factory.discard_staged_secret = discard_staged_secret
    return factory


class RealtimeActionCoordinator:
    """Turn reviewed model proposals into one-shot V4-approved verified actions."""

    def __init__(
        self, *, policy_bridge: CoordinatedRealtimePolicyBridge,
        controller: TaskController, approvals: ApprovalReviewManager,
        dispatcher: HybridActionDispatcher,
        observer: Callable[[], DesktopObservation],
        approval_handler: Callable[[ActionProposal, ToolCallReview], TypedApprovalResponse | None] | None,
        result_sink: Callable[[Mapping[str, Any]], Any],
        context_builder: RealtimeContextBuilder | None = None,
        context_cache: RealtimeContextCache | None = None,
        visual_snapshot_provider: Callable[[DesktopObservation], Any] | None = None,
        external_context_authorizer: Callable[[RealtimeContextSnapshot], bool] | None = None,
        provider_mode: ProviderMode = ProviderMode.LOCAL,
        event_sink: Callable[[Any], Any] | None = None,
    ):
        if not isinstance(policy_bridge, CoordinatedRealtimePolicyBridge):
            raise RealtimeOperatorError("M32 requires the coordinated M30 policy bridge.")
        if not isinstance(controller, TaskController) or policy_bridge.task_controller is not controller:
            raise RealtimeOperatorError("M32, M30 bridge and V4 must share one TaskController.")
        if not isinstance(approvals, ApprovalReviewManager) or policy_bridge.approval_manager is not approvals:
            raise RealtimeOperatorError("M32 and M30 must share one ApprovalReviewManager.")
        if not isinstance(dispatcher, HybridActionDispatcher) or dispatcher.controller is not controller:
            raise RealtimeOperatorError("M32 must use the exact V4 HybridActionDispatcher and TaskController.")
        if dispatcher.approval_manager is not approvals:
            raise RealtimeOperatorError("Dispatcher and realtime coordinator must share one approval ledger.")
        if approvals.policy_gate is not dispatcher.policy_gate:
            raise RealtimeOperatorError("Dispatcher and approval manager must share the exact V4 PolicyGate.")
        if not callable(observer) or not callable(result_sink):
            raise RealtimeOperatorError("A fresh observer and provider tool-result sink are required.")
        if dispatcher.mode == ExecutionMode.LIVE and not callable(approval_handler):
            raise RealtimeOperatorError("LIVE realtime actions require a typed human approval handler.")
        if approval_handler is not None and not callable(approval_handler):
            raise RealtimeOperatorError("approval_handler must be callable.")
        if context_builder is not None and not isinstance(context_builder, RealtimeContextBuilder):
            raise RealtimeOperatorError("context_builder must be a RealtimeContextBuilder.")
        if context_cache is not None and not isinstance(context_cache, RealtimeContextCache):
            raise RealtimeOperatorError("context_cache must be a RealtimeContextCache.")
        if visual_snapshot_provider is not None and not callable(visual_snapshot_provider):
            raise RealtimeOperatorError("visual_snapshot_provider must be callable.")
        if external_context_authorizer is not None and not callable(external_context_authorizer):
            raise RealtimeOperatorError("external_context_authorizer must be callable.")
        if not isinstance(provider_mode, ProviderMode):
            raise RealtimeOperatorError("provider_mode must be typed.")
        self.policy_bridge = policy_bridge
        self.controller = controller
        self.approvals = approvals
        self.dispatcher = dispatcher
        self.observer = observer
        self.approval_handler = approval_handler
        self.result_sink = result_sink
        self.context_builder = context_builder or RealtimeContextBuilder()
        self.context_cache = context_cache or RealtimeContextCache()
        self.visual_snapshot_provider = visual_snapshot_provider
        self.external_context_authorizer = external_context_authorizer
        self.provider_mode = provider_mode
        self.event_sink = event_sink
        self._execution_lock = threading.Lock()

    async def handle_event(self, event: Any) -> None:
        """Process a ToolCallReview from M30; forward unrelated provider events."""
        if not isinstance(event, ToolCallReview):
            if self.event_sink is None:
                return
            forwarded = self.event_sink(event)
            if inspect.isawaitable(forwarded):
                await forwarded
            return
        result = await asyncio.to_thread(self._execute_review, event)
        # Convert to a minimal provider payload here so cloud callers cannot
        # accidentally serialize context without the separate external privacy gate.
        try:
            payload = result.to_provider_payload(
                external=self.provider_mode == ProviderMode.CLOUD,
                external_context_authorizer=self.external_context_authorizer,
            )
        except RealtimeContextError:
            payload = RealtimeToolExecutionResult(
                call_id=result.call_id,
                proposal_id=result.proposal_id,
                status=result.status,
                verified=result.verified,
                error_code=result.error_code,
                duration_ms=result.duration_ms,
                context=None,
            ).to_provider_payload()
        delivered = self.result_sink(payload)
        if inspect.isawaitable(delivered):
            await delivered

    def publish_context(
        self, snapshot: RealtimeContextSnapshot, observation: DesktopObservation,
    ) -> None:
        """Publish the exact same-frame M31 snapshot for the next M30 tool call."""
        if not isinstance(snapshot, RealtimeContextSnapshot):
            raise RealtimeOperatorError("Only a typed M31 context snapshot can be published.")
        try:
            snapshot.validate_against(observation)
            self.context_cache.replace(snapshot)
        except RealtimeContextError:
            raise RealtimeOperatorError("M31 context does not match the published M22 observation.") from None

    def clear_context(self) -> None:
        self.context_cache.invalidate()

    def _build_context(self, observation: DesktopObservation) -> RealtimeContextSnapshot | None:
        try:
            cached = self.context_cache.get(
                window_id=observation.window.window_id,
                observation_id=observation.observation_id,
                fingerprint=observation.fingerprint,
            )
            cached.validate_against(observation)
            return cached
        except RealtimeContextError:
            pass
        som = None
        if self.visual_snapshot_provider is not None:
            try:
                som = self.visual_snapshot_provider(observation)
            except Exception:
                return None
        try:
            snapshot = self.context_builder.build(observation, som)
            self.context_cache.replace(snapshot)
            return snapshot
        except RealtimeContextError:
            return None

    def _tool_result(
        self, review: ToolCallReview, status: str, *,
        verified: bool = False, error_code: str | None = None,
        started: float | None = None,
        context: RealtimeContextSnapshot | None = None,
    ) -> RealtimeToolExecutionResult:
        duration = 0 if started is None else max(0, min(60000, int((time.monotonic() - started) * 1000)))
        return RealtimeToolExecutionResult(
            call_id=review.call_id,
            proposal_id=review.proposal_id,
            status=status,
            verified=verified,
            error_code=error_code,
            duration_ms=duration,
            context=context,
        )

    def _execute_review(self, review: ToolCallReview) -> RealtimeToolExecutionResult:
        started = time.monotonic()
        retained = None
        with self._execution_lock:
            try:
                retained = self.policy_bridge.take_reviewed_tool(review)
                self.controller.check()
                proposal = retained.proposal
                original_observation = retained.observation
                if not proposal.window.matches(original_observation.window):
                    return self._tool_result(review, "blocked", error_code="E_WINDOW_IDENTITY_MISMATCH", started=started)

                fresh = self.observer()
                if (
                    not isinstance(fresh, DesktopObservation) or not fresh.is_fresh()
                    or not proposal.window.matches(fresh.window)
                    or fresh.fingerprint != proposal.fingerprint
                    or (
                        proposal.action_type != "inspect_window"
                        and getattr(fresh, "tree_complete", False) is not True
                    )
                ):
                    return self._tool_result(review, "blocked", error_code="E_FRESH_EVIDENCE_REQUIRED", started=started)

                # Read-only inspection returns M31 context and does not invoke a
                # desktop dispatcher or manufacture an approval receipt.
                if proposal.action_type == "inspect_window":
                    if review.requires_human or review.risk_level != "L1_AUTO":
                        return self._tool_result(review, "blocked", error_code="E_INSPECTION_POLICY_BLOCKED", started=started)
                    self.controller.observed(fresh)
                    # Return the same observation-bound context the
                    # provider saw with its M30 frame. A second observer call
                    # receives a new observation ID and cannot reuse the M24
                    # SOM fingerprint from that frame.
                    context_source = original_observation if original_observation.is_fresh() else fresh
                    return self._tool_result(
                        review, "observed", verified=False, started=started,
                        context=self._build_context(context_source),
                    )

                self.controller.observed(fresh)
                decision = None
                if self.dispatcher.mode == ExecutionMode.LIVE:
                    if review.requires_human:
                        response = self.approval_handler(proposal, review)
                        if response is None:
                            return self._tool_result(review, "awaiting_approval", error_code="E_APPROVAL_DEFERRED", started=started)
                        if not isinstance(response, TypedApprovalResponse):
                            return self._tool_result(review, "blocked", error_code="E_APPROVAL_RESPONSE_INVALID", started=started)
                        expected = "APPROVE" if review.risk_level == "L3_EXPLICIT" else "YES"
                        approved = response.confirmation == expected
                        try:
                            latest = self.observer()
                            if (
                                not isinstance(latest, DesktopObservation) or not latest.is_fresh()
                                or not proposal.window.matches(latest.window)
                                or latest.fingerprint != proposal.fingerprint
                                or getattr(latest, "tree_complete", False) is not True
                            ):
                                return self._tool_result(review, "blocked", error_code="E_EVIDENCE_CHANGED_DURING_APPROVAL", started=started)
                            self.controller.observed(latest)
                            self.approvals.record_decision(
                                proposal.proposal_id,
                                approved=approved,
                                channel=response.channel,
                                current_observation=latest,
                                reason=(response.reason or ("user_approved" if approved else "user_denied"))[:200],
                            )
                            fresh = latest
                        except Exception:
                            return self._tool_result(review, "blocked", error_code="E_APPROVAL_RECORD_FAILED", started=started)
                        if not approved:
                            return self._tool_result(review, "denied", error_code="E_USER_DENIED", started=started)
                    else:
                        try:
                            decision = self.approvals.auto_decision_if_allowed(proposal.proposal_id)
                        except Exception:
                            return self._tool_result(review, "blocked", error_code="E_AUTO_APPROVAL_REFUSED", started=started)

                result = self.dispatcher.dispatch(
                    proposal,
                    approval=decision,
                    current_observation=fresh,
                )
                status = {
                    "executed": "verified" if result.verified else "failed",
                    "simulated": "simulated",
                    "outcome_unknown": "outcome_unknown",
                    "cancelled": "stopped",
                    "rejected": "blocked",
                }.get(result.status, "failed")
                if status == "verified":
                    context = None
                    try:
                        post = self.observer()
                        if isinstance(post, DesktopObservation) and post.is_fresh() and post.window.matches(proposal.window):
                            context = self._build_context(post)
                    except Exception:
                        context = None
                    return self._tool_result(
                        review, status, verified=True, started=started, context=context,
                    )
                safe_code = result.error_code if isinstance(result.error_code, str) and re.fullmatch(r"[A-Z0-9_]{1,80}", result.error_code) else "E_ACTION_FAILED"
                return self._tool_result(
                    review, status, verified=False, error_code=safe_code, started=started,
                )
            except Exception:
                return self._tool_result(review, "failed", error_code="E_REALTIME_COORDINATOR", started=started)
            finally:
                if retained is not None:
                    retained.discard_secret()


class RealtimeOperator:
    """Composition of the M30 session, M32 action coordinator and policy bridge."""

    def __init__(self, session: RealtimeSession, policy_bridge: CoordinatedRealtimePolicyBridge, coordinator: RealtimeActionCoordinator):
        self.session = session
        self.policy_bridge = policy_bridge
        self.coordinator = coordinator

    @property
    def state(self):
        return self.session.state

    async def start(self, **consent) -> None:
        await self.session.start(**consent)

    async def stop(self, *, reason: str = "user_stop") -> None:
        self.policy_bridge.clear_pending()
        self.coordinator.clear_context()
        await self.session.stop(reason=reason)


def make_visible_stop_approval_handler(
    stop_control, *,
    secret_preview_resolver: Callable[[ActionProposal], str] | None = None,
    timeout_seconds: float = 120.0,
):
    """Adapt the existing VisibleStopControl dialog to the M32 typed approval contract."""
    request = getattr(stop_control, "request_approval", None)
    if not callable(request):
        raise RealtimeOperatorError("VisibleStopControl approval API is required.")
    if type(timeout_seconds) not in {int, float} or not 1 <= timeout_seconds <= 300:
        raise RealtimeOperatorError("Approval timeout must be between 1 and 300 seconds.")

    if secret_preview_resolver is not None and not callable(secret_preview_resolver):
        raise RealtimeOperatorError("secret_preview_resolver must be callable.")

    def handle(proposal: ActionProposal, review: ToolCallReview):
        word = "APPROVE" if review.risk_level == "L3_EXPLICIT" else "YES"
        preview_text = None
        if proposal.action_type == "type_text":
            if secret_preview_resolver is None:
                raise RealtimeOperatorError("L3 text entry requires a capability-bound local preview.")
            try:
                preview_text = secret_preview_resolver(proposal)
            except Exception:
                raise RealtimeOperatorError("Could not safely preview M21-staged text for approval.") from None
            if not isinstance(preview_text, str) or not 1 <= len(preview_text) <= 2000:
                raise RealtimeOperatorError("M21 approval preview is empty or outside bounds.")
        entered = request(
            proposal,
            confirmation_word=word,
            preview_text=preview_text,
            timeout=float(timeout_seconds),
        )
        if entered is None:
            return None
        if not isinstance(entered, str):
            return TypedApprovalResponse("", "typed", "invalid_dialog_response")
        # Keep only the allowlisted confirmation token; never retain arbitrary text.
        confirmation = entered if entered in {"YES", "APPROVE"} else "NO"
        return TypedApprovalResponse(confirmation, "typed", "visible_stop_typed_approval")

    return handle


def build_realtime_operator(
    *, config: RealtimeSessionConfig, provider: RealtimeProvider,
    controller: TaskController, approvals: ApprovalReviewManager,
    dispatcher: HybridActionDispatcher, observer: Callable[[], DesktopObservation],
    proposal_factory: Callable, result_sink: Callable[[RealtimeToolExecutionResult], Any],
    approval_handler: Callable | None = None,
    budget_guard: RealtimeBudgetGuard | None = None,
    cloud_frame_authorizer: Callable | None = None,
    cloud_audio_authorizer: Callable | None = None,
    cloud_context_authorizer: Callable | None = None,
    context_builder: RealtimeContextBuilder | None = None,
    context_cache: RealtimeContextCache | None = None,
    visual_snapshot_provider: Callable | None = None,
    external_context_authorizer: Callable | None = None,
    event_sink: Callable | None = None,
) -> RealtimeOperator:
    """Compose M30+M31+M32 over the exact existing V4 runtime authorities."""
    if dispatcher.controller is not controller or dispatcher.approval_manager is not approvals:
        raise RealtimeOperatorError("Realtime operator must share the exact V4 controller and approval manager.")
    bridge = CoordinatedRealtimePolicyBridge(
        task_controller=controller,
        approval_manager=approvals,
        proposal_factory=proposal_factory,
    )
    holder: dict[str, RealtimeActionCoordinator] = {}

    async def on_provider_event(event):
        coordinator = holder.get("coordinator")
        if coordinator is None:
            raise RealtimeOperatorError("Realtime action coordinator was not initialized.")
        await coordinator.handle_event(event)

    session = RealtimeSession(
        config=config,
        provider=provider,
        task_controller=controller,
        policy_bridge=bridge,
        budget_guard=budget_guard,
        cloud_frame_authorizer=cloud_frame_authorizer,
        cloud_audio_authorizer=cloud_audio_authorizer,
        cloud_context_authorizer=cloud_context_authorizer,
        on_event=on_provider_event,
    )
    coordinator = RealtimeActionCoordinator(
        policy_bridge=bridge,
        controller=controller,
        approvals=approvals,
        dispatcher=dispatcher,
        observer=observer,
        approval_handler=approval_handler,
        result_sink=result_sink,
        context_builder=context_builder,
        context_cache=context_cache,
        visual_snapshot_provider=visual_snapshot_provider,
        external_context_authorizer=external_context_authorizer,
        provider_mode=config.provider_mode,
        event_sink=event_sink,
    )
    holder["coordinator"] = coordinator
    return RealtimeOperator(session, bridge, coordinator)


__all__ = [
    "RealtimeOperatorError", "TypedApprovalResponse",
    "RealtimeToolExecutionResult", "CoordinatedRealtimePolicyBridge",
    "build_realtime_proposal_factory", "RealtimeActionCoordinator",
    "RealtimeOperator", "make_visible_stop_approval_handler",
    "build_realtime_operator",
]
