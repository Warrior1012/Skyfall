"""Typed, fail-closed postcondition evaluation for M25 desktop actions.

This module is deliberately pure: it does not observe the desktop, dispatch
input, approve actions, retry operations, or persist evidence. Trusted adapters
supply bounded state facts; this evaluator binds those facts to one action and
one fresh post-action observation.

OCR/geometry/vision hints are accepted only as explicitly non-authoritative
context. They can never establish VERIFIED or FAILED on their own.
Sensitive values are never represented here. A trusted readback adapter must
compare values internally and provide only a boolean match result.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
import re
import time
from typing import Iterable, TypeAlias


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_WINDOW_ID_RE = re.compile(r"^([1-9][0-9]*):([1-9][0-9]*)$")


class PostconditionError(ValueError):
    """Raised when a postcondition contract is malformed."""


class PostconditionStatus(str, Enum):
    VERIFIED = "verified"
    FAILED = "failed"
    UNKNOWN = "unknown"


class PostconditionReason(str, Enum):
    VERIFIED_UIA_STATE = "verified_uia_state"
    VERIFIED_READBACK_MATCH = "verified_readback_match"
    FAILED_UIA_STATE = "failed_uia_state"
    FAILED_READBACK_MATCH = "failed_readback_match"
    UNKNOWN_INPUT_INVALID = "unknown_input_invalid"
    UNKNOWN_ACTION_BINDING_INVALID = "unknown_action_binding_invalid"
    UNKNOWN_OBSERVATION_MISSING = "unknown_observation_missing"
    UNKNOWN_OBSERVATION_STALE = "unknown_observation_stale"
    UNKNOWN_OBSERVATION_PRE_ACTION = "unknown_observation_pre_action"
    UNKNOWN_OBSERVATION_REUSED = "unknown_observation_reused"
    UNKNOWN_WINDOW_IDENTITY_MISMATCH = "unknown_window_identity_mismatch"
    UNKNOWN_EVIDENCE_MISSING = "unknown_evidence_missing"
    UNKNOWN_EVIDENCE_IDENTITY_MISMATCH = "unknown_evidence_identity_mismatch"
    UNKNOWN_EVIDENCE_STALE = "unknown_evidence_stale"
    UNKNOWN_ADAPTER_UNTRUSTED = "unknown_adapter_untrusted"
    UNKNOWN_VISUAL_ONLY = "unknown_visual_only"
    UNKNOWN_EVIDENCE_CONFLICT = "unknown_evidence_conflict"
    UNKNOWN_REQUIRED_STATE_UNAVAILABLE = "unknown_required_state_unavailable"


class PostconditionKind(str, Enum):
    CONTROL_PRESENT = "control_present"
    CONTROL_ABSENT = "control_absent"
    CONTROL_ENABLED = "control_enabled"
    CONTROL_DISABLED = "control_disabled"
    CONTROL_SELECTED = "control_selected"
    CONTROL_UNSELECTED = "control_unselected"
    CONTROL_INACTIVE = "control_inactive"
    READBACK_MATCH = "readback_match"


class VisualHintSource(str, Enum):
    OCR = "ocr"
    GEOMETRY = "geometry"
    VISION = "vision"


def _require_id(name: str, value: str) -> None:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise PostconditionError(f"{name} must be a bounded identifier.")


def _require_digest(name: str, value: str) -> None:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise PostconditionError(f"{name} must be a lowercase SHA-256 digest.")


def _require_monotonic(name: str, value: float) -> None:
    if type(value) not in {int, float} or not math.isfinite(value) or value < 0:
        raise PostconditionError(f"{name} must be a finite non-negative monotonic timestamp.")


def _require_window_id(value: str) -> None:
    if not isinstance(value, str) or not _WINDOW_ID_RE.fullmatch(value):
        raise PostconditionError("window_id must be the canonical '<pid>:<hwnd>' identity.")


@dataclass(frozen=True)
class ActionBinding:
    """Immutable identity of the action whose result is being checked."""

    proposal_id: str
    proposal_digest: str
    window_id: str
    pre_observation_id: str
    pre_fingerprint: str
    dispatched_monotonic: float

    def __post_init__(self) -> None:
        _require_id("proposal_id", self.proposal_id)
        _require_digest("proposal_digest", self.proposal_digest)
        _require_window_id(self.window_id)
        _require_id("pre_observation_id", self.pre_observation_id)
        _require_digest("pre_fingerprint", self.pre_fingerprint)
        _require_monotonic("dispatched_monotonic", self.dispatched_monotonic)

    @classmethod
    def from_proposal(cls, proposal: object, *, dispatched_monotonic: float) -> "ActionBinding":
        """Bind an existing ActionProposal without copying its parameter values."""
        try:
            evidence = proposal.evidence
            window = proposal.window
            return cls(
                proposal_id=proposal.proposal_id,
                proposal_digest=proposal.digest(),
                window_id=window.window_id,
                pre_observation_id=evidence.observation_id,
                pre_fingerprint=proposal.fingerprint,
                dispatched_monotonic=dispatched_monotonic,
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise PostconditionError("A valid action proposal is required for binding.") from exc


@dataclass(frozen=True)
class PostconditionSpec:
    """A bounded predicate. It contains identifiers, never expected raw values."""

    condition_id: str
    kind: PostconditionKind
    target_control_id: str | None = None
    target_control_type: str | None = None

    def __post_init__(self) -> None:
        _require_id("condition_id", self.condition_id)
        if not isinstance(self.kind, PostconditionKind):
            raise PostconditionError("kind must be a PostconditionKind.")
        if self.kind == PostconditionKind.READBACK_MATCH:
            if self.target_control_id is not None or self.target_control_type is not None:
                raise PostconditionError("READBACK_MATCH cannot carry UIA control identifiers.")
        else:
            _require_id("target_control_id", self.target_control_id)
            if not isinstance(self.target_control_type, str) or not self.target_control_type or len(self.target_control_type) > 80:
                raise PostconditionError("target_control_type must contain 1–80 characters.")


@dataclass(frozen=True)
class PostActionObservation:
    """Metadata for the exact fresh observation used to verify an action."""

    observation_id: str
    window_id: str
    fingerprint: str
    observed_monotonic: float
    ttl_seconds: float
    tree_complete: bool = False

    @classmethod
    def from_desktop_observation(cls, observation: object) -> "PostActionObservation":
        """Adapt the existing DesktopObservation contract without retaining it."""
        try:
            return cls(
                observation_id=observation.observation_id,
                window_id=observation.window.window_id,
                fingerprint=observation.fingerprint,
                observed_monotonic=observation.observed_monotonic,
                ttl_seconds=observation.ttl_seconds,
                tree_complete=getattr(observation, "tree_complete", False),
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise PostconditionError("A valid DesktopObservation is required.") from exc

    def __post_init__(self) -> None:
        _require_id("observation_id", self.observation_id)
        _require_window_id(self.window_id)
        _require_digest("fingerprint", self.fingerprint)
        _require_monotonic("observed_monotonic", self.observed_monotonic)
        if type(self.ttl_seconds) not in {int, float} or not math.isfinite(self.ttl_seconds):
            raise PostconditionError("ttl_seconds must be finite.")
        if not 0.1 <= self.ttl_seconds <= 60.0:
            raise PostconditionError("ttl_seconds must be between 0.1 and 60 seconds.")
        if type(self.tree_complete) is not bool:
            raise PostconditionError("tree_complete must be boolean.")


@dataclass(frozen=True)
class UIAControlEvidence:
    """State facts from a registered UI Automation adapter.

    No control name, accessible text, text value, password, or other content is
    stored. tree_complete is required to use an absent element as proof.
    """

    proposal_id: str
    proposal_digest: str
    window_id: str
    observation_id: str
    observation_fingerprint: str
    observed_monotonic: float
    adapter_id: str
    target_control_id: str
    control_type: str
    present: bool
    enabled: bool | None = None
    visible: bool | None = None
    selected: bool | None = None
    tree_complete: bool = False

    def __post_init__(self) -> None:
        _require_id("proposal_id", self.proposal_id)
        _require_digest("proposal_digest", self.proposal_digest)
        _require_window_id(self.window_id)
        _require_id("observation_id", self.observation_id)
        _require_digest("observation_fingerprint", self.observation_fingerprint)
        _require_monotonic("observed_monotonic", self.observed_monotonic)
        _require_id("adapter_id", self.adapter_id)
        _require_id("target_control_id", self.target_control_id)
        if not isinstance(self.control_type, str) or not self.control_type or len(self.control_type) > 80:
            raise PostconditionError("control_type must contain 1–80 characters.")
        if type(self.present) is not bool or type(self.tree_complete) is not bool:
            raise PostconditionError("present and tree_complete must be booleans.")
        if self.enabled is not None and type(self.enabled) is not bool:
            raise PostconditionError("enabled must be boolean or None.")
        if self.visible is not None and type(self.visible) is not bool:
            raise PostconditionError("visible must be boolean or None.")
        if self.selected is not None and type(self.selected) is not bool:
            raise PostconditionError("selected must be boolean or None.")


@dataclass(frozen=True)
class ReadbackEvidence:
    """Boolean-only result from a trusted readback adapter.

    The adapter compares expected and actual values inside its own controlled
    boundary. Raw values, hashes of user text, and snippets are not accepted.
    """

    proposal_id: str
    proposal_digest: str
    window_id: str
    observation_id: str
    observation_fingerprint: str
    observed_monotonic: float
    adapter_id: str
    condition_id: str
    matched: bool

    def __post_init__(self) -> None:
        _require_id("proposal_id", self.proposal_id)
        _require_digest("proposal_digest", self.proposal_digest)
        _require_window_id(self.window_id)
        _require_id("observation_id", self.observation_id)
        _require_digest("observation_fingerprint", self.observation_fingerprint)
        _require_monotonic("observed_monotonic", self.observed_monotonic)
        _require_id("adapter_id", self.adapter_id)
        _require_id("condition_id", self.condition_id)
        if type(self.matched) is not bool:
            raise PostconditionError("matched must be a boolean; raw values are not accepted.")


@dataclass(frozen=True)
class VisualHintEvidence:
    """Non-authoritative OCR/geometry/VLM hint. Never proves an outcome."""

    window_id: str
    observation_id: str
    observation_fingerprint: str
    source: VisualHintSource
    appears_satisfied: bool
    observed_monotonic: float

    def __post_init__(self) -> None:
        _require_window_id(self.window_id)
        _require_id("observation_id", self.observation_id)
        _require_digest("observation_fingerprint", self.observation_fingerprint)
        if not isinstance(self.source, VisualHintSource):
            raise PostconditionError("source must be a VisualHintSource.")
        if type(self.appears_satisfied) is not bool:
            raise PostconditionError("appears_satisfied must be a boolean.")
        _require_monotonic("observed_monotonic", self.observed_monotonic)


Evidence: TypeAlias = UIAControlEvidence | ReadbackEvidence | VisualHintEvidence


@dataclass(frozen=True)
class EvaluationPolicy:
    """Host-owned adapter allowlists and tight evidence-age limits."""

    trusted_uia_adapters: frozenset[str] = frozenset()
    trusted_readback_adapters: frozenset[str] = frozenset()
    max_observation_age_seconds: float = 3.0
    max_evidence_age_seconds: float = 3.0

    def __post_init__(self) -> None:
        if isinstance(self.trusted_uia_adapters, (str, bytes)) or isinstance(self.trusted_readback_adapters, (str, bytes)):
            raise PostconditionError("Trusted adapter allowlists must be collections of adapter IDs.")
        try:
            uia = frozenset(self.trusted_uia_adapters)
            readback = frozenset(self.trusted_readback_adapters)
        except TypeError as exc:
            raise PostconditionError("Trusted adapter allowlists must be iterable.") from exc
        for adapter_id in uia | readback:
            _require_id("adapter_id", adapter_id)
        object.__setattr__(self, "trusted_uia_adapters", uia)
        object.__setattr__(self, "trusted_readback_adapters", readback)
        for name in ("max_observation_age_seconds", "max_evidence_age_seconds"):
            value = getattr(self, name)
            if type(value) not in {int, float} or not math.isfinite(value) or not 0.1 <= value <= 10.0:
                raise PostconditionError(f"{name} must be between 0.1 and 10 seconds.")


@dataclass(frozen=True)
class PostconditionResult:
    status: PostconditionStatus
    reason_code: PostconditionReason
    condition_id: str
    proposal_id: str
    observation_id: str | None
    evaluated_monotonic: float
    evidence_sources: tuple[str, ...] = ()

    @property
    def verified(self) -> bool:
        return self.status == PostconditionStatus.VERIFIED


def _unknown(
    spec: PostconditionSpec,
    action: ActionBinding,
    reason: PostconditionReason,
    *,
    observation: PostActionObservation | None,
    now: float,
) -> PostconditionResult:
    return PostconditionResult(
        PostconditionStatus.UNKNOWN, reason, spec.condition_id, action.proposal_id,
        observation.observation_id if observation is not None else None, now, (),
    )


def _check_observation(
    action: ActionBinding,
    observation: PostActionObservation | None,
    *,
    now: float,
    policy: EvaluationPolicy,
) -> PostconditionReason | None:
    if observation is None:
        return PostconditionReason.UNKNOWN_OBSERVATION_MISSING
    if observation.window_id != action.window_id:
        return PostconditionReason.UNKNOWN_WINDOW_IDENTITY_MISMATCH
    if observation.observation_id == action.pre_observation_id:
        return PostconditionReason.UNKNOWN_OBSERVATION_REUSED
    if observation.observed_monotonic <= action.dispatched_monotonic:
        return PostconditionReason.UNKNOWN_OBSERVATION_PRE_ACTION
    age = now - observation.observed_monotonic
    if age < 0 or age > min(observation.ttl_seconds, policy.max_observation_age_seconds):
        return PostconditionReason.UNKNOWN_OBSERVATION_STALE
    return None


def _check_evidence_identity(
    evidence: UIAControlEvidence | ReadbackEvidence,
    action: ActionBinding,
    observation: PostActionObservation,
    *,
    now: float,
    policy: EvaluationPolicy,
) -> PostconditionReason | None:
    if (
        evidence.proposal_id != action.proposal_id
        or evidence.proposal_digest != action.proposal_digest
        or evidence.window_id != action.window_id
        or evidence.observation_id != observation.observation_id
        or evidence.observation_fingerprint != observation.fingerprint
    ):
        return PostconditionReason.UNKNOWN_EVIDENCE_IDENTITY_MISMATCH
    # UIA state evidence must come from the exact post-observation. A trusted
    # readback adapter may instead compare the value immediately after dispatch
    # and before the host's final metadata observation. It is still bound to that
    # post-observation's window/fingerprint by the host adapter and must be newer
    # than dispatch and within the bounded evidence age.
    if evidence.observed_monotonic < action.dispatched_monotonic:
        return PostconditionReason.UNKNOWN_EVIDENCE_IDENTITY_MISMATCH
    if (
        isinstance(evidence, UIAControlEvidence)
        and evidence.observed_monotonic < observation.observed_monotonic
    ):
        return PostconditionReason.UNKNOWN_EVIDENCE_IDENTITY_MISMATCH
    age = now - evidence.observed_monotonic
    if age < 0 or age > min(policy.max_evidence_age_seconds, observation.ttl_seconds):
        return PostconditionReason.UNKNOWN_EVIDENCE_STALE
    return None


def _uia_match(kind: PostconditionKind, evidence: UIAControlEvidence) -> bool | None:
    if kind == PostconditionKind.CONTROL_PRESENT:
        return evidence.present
    if kind == PostconditionKind.CONTROL_INACTIVE:
        # A partial tree cannot establish exact identity or absence: another
        # same-label/type control may be outside the bounded observation.
        if not evidence.tree_complete:
            return None
        if not evidence.present:
            return True
        if evidence.enabled is None or evidence.visible is None:
            return None
        return (not evidence.enabled) or (not evidence.visible)
    if kind in {PostconditionKind.CONTROL_SELECTED, PostconditionKind.CONTROL_UNSELECTED}:
        if not evidence.tree_complete:
            return None
    if kind == PostconditionKind.CONTROL_ABSENT:
        if evidence.present:
            return False
        return True if evidence.tree_complete else None
    if not evidence.present:
        return False if evidence.tree_complete else None
    if kind == PostconditionKind.CONTROL_ENABLED:
        return evidence.enabled
    if kind == PostconditionKind.CONTROL_DISABLED:
        return None if evidence.enabled is None else not evidence.enabled
    if kind == PostconditionKind.CONTROL_SELECTED:
        return evidence.selected
    if kind == PostconditionKind.CONTROL_UNSELECTED:
        return None if evidence.selected is None else not evidence.selected
    return None


def _has_current_visual_hint(
    hints: Iterable[VisualHintEvidence],
    action: ActionBinding,
    observation: PostActionObservation,
    *,
    now: float,
    policy: EvaluationPolicy,
) -> bool:
    """Hints affect only the UNKNOWN reason, never the evaluated result."""
    for item in hints:
        if (
            item.window_id != action.window_id
            or item.observation_id != observation.observation_id
            or item.observation_fingerprint != observation.fingerprint
            or item.observed_monotonic < observation.observed_monotonic
            or item.observed_monotonic < action.dispatched_monotonic
        ):
            continue
        age = now - item.observed_monotonic
        if 0 <= age <= min(policy.max_evidence_age_seconds, observation.ttl_seconds):
            return True
    return False


def evaluate_postcondition(
    spec: PostconditionSpec,
    action: ActionBinding,
    observation: PostActionObservation | None,
    evidence: Iterable[Evidence],
    *,
    policy: EvaluationPolicy,
    now_monotonic: float | None = None,
) -> PostconditionResult:
    """Evaluate one action-specific postcondition without side effects.

    Only trusted, fresh, identity-matched UIA/readback evidence can resolve the
    condition. Missing or contradictory proof returns UNKNOWN, never success.
    """
    if not isinstance(spec, PostconditionSpec) or not isinstance(action, ActionBinding) or not isinstance(policy, EvaluationPolicy):
        raise PostconditionError("spec, action, and policy must be valid typed contracts.")
    if observation is not None and not isinstance(observation, PostActionObservation):
        return _unknown(spec, action, PostconditionReason.UNKNOWN_INPUT_INVALID, observation=None, now=0.0)
    now = time.monotonic() if now_monotonic is None else now_monotonic
    if type(now) not in {int, float} or not math.isfinite(now) or now < 0:
        # An invalid clock cannot safely establish freshness.
        return _unknown(spec, action, PostconditionReason.UNKNOWN_INPUT_INVALID, observation=observation, now=0.0)
    try:
        iterator = iter(evidence)
        collected = []
        for _ in range(513):
            try:
                collected.append(next(iterator))
            except StopIteration:
                break
        if len(collected) > 512:
            return _unknown(spec, action, PostconditionReason.UNKNOWN_INPUT_INVALID, observation=observation, now=now)
        supplied = tuple(collected)
    except Exception:
        return _unknown(spec, action, PostconditionReason.UNKNOWN_INPUT_INVALID, observation=observation, now=now)
    if any(not isinstance(item, (UIAControlEvidence, ReadbackEvidence, VisualHintEvidence)) for item in supplied):
        return _unknown(spec, action, PostconditionReason.UNKNOWN_INPUT_INVALID, observation=observation, now=now)

    observation_error = _check_observation(action, observation, now=now, policy=policy)
    if observation_error is not None:
        return _unknown(spec, action, observation_error, observation=observation, now=now)

    assert observation is not None  # narrowed by _check_observation above
    if spec.kind == PostconditionKind.READBACK_MATCH:
        relevant = [item for item in supplied if isinstance(item, ReadbackEvidence) and item.condition_id == spec.condition_id]
        visual = [item for item in supplied if isinstance(item, VisualHintEvidence)]
        if not relevant:
            has_visual = _has_current_visual_hint(visual, action, observation, now=now, policy=policy)
            reason = PostconditionReason.UNKNOWN_VISUAL_ONLY if has_visual else PostconditionReason.UNKNOWN_EVIDENCE_MISSING
            return _unknown(spec, action, reason, observation=observation, now=now)
        matches: list[bool] = []
        for item in relevant:
            identity_error = _check_evidence_identity(item, action, observation, now=now, policy=policy)
            if identity_error is not None:
                return _unknown(spec, action, identity_error, observation=observation, now=now)
            if item.adapter_id not in policy.trusted_readback_adapters:
                return _unknown(spec, action, PostconditionReason.UNKNOWN_ADAPTER_UNTRUSTED, observation=observation, now=now)
            matches.append(item.matched)
        if len(set(matches)) != 1:
            return _unknown(spec, action, PostconditionReason.UNKNOWN_EVIDENCE_CONFLICT, observation=observation, now=now)
        if matches[0]:
            return PostconditionResult(PostconditionStatus.VERIFIED, PostconditionReason.VERIFIED_READBACK_MATCH,
                spec.condition_id, action.proposal_id, observation.observation_id, now, ("trusted_readback",))
        return PostconditionResult(PostconditionStatus.FAILED, PostconditionReason.FAILED_READBACK_MATCH,
            spec.condition_id, action.proposal_id, observation.observation_id, now, ("trusted_readback",))

    relevant_uia = [
        item for item in supplied
        if isinstance(item, UIAControlEvidence) and item.target_control_id == spec.target_control_id
    ]
    visual_hints = [item for item in supplied if isinstance(item, VisualHintEvidence)]
    if not relevant_uia:
        has_visual = _has_current_visual_hint(visual_hints, action, observation, now=now, policy=policy)
        reason = PostconditionReason.UNKNOWN_VISUAL_ONLY if has_visual else PostconditionReason.UNKNOWN_EVIDENCE_MISSING
        return _unknown(spec, action, reason, observation=observation, now=now)

    matches = []
    for item in relevant_uia:
        identity_error = _check_evidence_identity(item, action, observation, now=now, policy=policy)
        if identity_error is not None:
            return _unknown(spec, action, identity_error, observation=observation, now=now)
        if item.adapter_id not in policy.trusted_uia_adapters:
            return _unknown(spec, action, PostconditionReason.UNKNOWN_ADAPTER_UNTRUSTED, observation=observation, now=now)
        if item.present and item.control_type != spec.target_control_type:
            return _unknown(spec, action, PostconditionReason.UNKNOWN_EVIDENCE_IDENTITY_MISMATCH, observation=observation, now=now)
        match = _uia_match(spec.kind, item)
        if match is None:
            return _unknown(spec, action, PostconditionReason.UNKNOWN_REQUIRED_STATE_UNAVAILABLE, observation=observation, now=now)
        matches.append(match)

    if len(set(matches)) != 1:
        return _unknown(spec, action, PostconditionReason.UNKNOWN_EVIDENCE_CONFLICT, observation=observation, now=now)
    if matches[0]:
        return PostconditionResult(PostconditionStatus.VERIFIED, PostconditionReason.VERIFIED_UIA_STATE,
            spec.condition_id, action.proposal_id, observation.observation_id, now, ("trusted_uia",))
    return PostconditionResult(PostconditionStatus.FAILED, PostconditionReason.FAILED_UIA_STATE,
        spec.condition_id, action.proposal_id, observation.observation_id, now, ("trusted_uia",))


__all__ = [
    "ActionBinding", "EvaluationPolicy", "PostActionObservation", "PostconditionError",
    "PostconditionKind", "PostconditionReason", "PostconditionResult", "PostconditionSpec",
    "PostconditionStatus", "ReadbackEvidence", "UIAControlEvidence", "VisualHintEvidence",
    "VisualHintSource", "evaluate_postcondition",
]
