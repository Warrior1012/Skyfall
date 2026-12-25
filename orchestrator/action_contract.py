"""Evidence-bound contracts for the Skyfall hybrid desktop runtime.

Contracts contain metadata and hashes only. They deliberately avoid storing
screenshots, typed text, clipboard contents, or full window titles.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum, IntEnum
import hashlib
import hmac
import json
import math
import re
import time
from types import MappingProxyType
from typing import Any, Mapping
from uuid import uuid4

from .contracts import RiskLevel


class TaskState(str, Enum):
    PENDING = "pending"
    PROPOSED = "proposed"
    AWAITING_APPROVAL = "awaiting_approval"
    RUNNING = "running"
    PAUSED = "paused"
    TAKEN_OVER = "taken_over"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"
    OUTCOME_UNKNOWN = "outcome_unknown"


class ExecutionMode(str, Enum):
    DRY_RUN = "DRY_RUN"
    LIVE = "LIVE"


class EvidenceSource(str, Enum):
    UIA = "uia"
    OCR = "ocr"
    VISION = "vision"
    MANUAL = "manual"


_ALLOWED_ACTIONS = frozenset({
    "inspect_window", "click_control", "type_text", "press_key", "scroll",
})
_CLICKABLE_TYPES = frozenset({"Button", "Hyperlink", "TabItem", "MenuItem", "CheckBox", "RadioButton"})
_SAFE_KEYS = frozenset({"TAB", "ESC", "HOME", "END", "LEFT", "RIGHT", "UP", "DOWN", "PAGEUP", "PAGEDOWN", "ENTER", "SPACE", "BACKSPACE"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ActionContractError(ValueError):
    """An action proposal or evidence object is malformed or unsafe."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _default_expiry() -> datetime:
    return _utc_now() + timedelta(seconds=30)


def _canonical(value: Any) -> bytes:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        raise ActionContractError("Contract fields must be finite JSON-compatible values.") from None


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def validate_bounds_rect(bounds: tuple[int, int, int, int] | None) -> None:
    if bounds is None:
        return
    if not isinstance(bounds, tuple) or len(bounds) != 4:
        raise ActionContractError("Bounds must be a four-integer rectangle.")
    left, top, right, bottom = bounds
    if any(type(x) is not int for x in bounds) or left < 0 or top < 0 or right <= left or bottom <= top:
        raise ActionContractError("Bounds rectangle is invalid.")
    if right - left > 32768 or bottom - top > 32768:
        raise ActionContractError("Bounds rectangle exceeds supported desktop dimensions.")


def point_in_bounds(point: tuple[int, int], bounds: tuple[int, int, int, int]) -> bool:
    if not isinstance(point, tuple) or len(point) != 2 or any(type(x) is not int for x in point):
        return False
    validate_bounds_rect(bounds)
    x, y = point
    left, top, right, bottom = bounds
    return left <= x < right and top <= y < bottom


def normalize_window_target(pid: int, handle: int) -> str:
    if type(pid) is not int or pid <= 0 or type(handle) is not int or handle <= 0:
        raise ActionContractError("A positive process ID and window handle are required.")
    return f"{pid}:{handle}"


@dataclass(frozen=True)
class WindowIdentity:
    pid: int
    handle: int
    process_name: str
    title_sha256: str
    bounds: tuple[int, int, int, int] | None = None
    process_created_at: float | None = None

    def __post_init__(self) -> None:
        normalize_window_target(self.pid, self.handle)
        if not isinstance(self.process_name, str) or not self.process_name or len(self.process_name) > 260:
            raise ActionContractError("Window process name is invalid.")
        if not isinstance(self.title_sha256, str) or not _SHA256_RE.fullmatch(self.title_sha256):
            raise ActionContractError("Window title must be represented by a SHA-256 hash.")
        if self.process_created_at is not None and (
            isinstance(self.process_created_at, bool)
            or not isinstance(self.process_created_at, (int, float))
            or not math.isfinite(self.process_created_at)
            or self.process_created_at <= 0
        ):
            raise ActionContractError("Window process creation identity is invalid.")
        validate_bounds_rect(self.bounds)

    @property
    def window_id(self) -> str:
        return normalize_window_target(self.pid, self.handle)

    @property
    def focus_token(self) -> str:
        return f"{self.handle}:{self.pid}"

    def matches(self, other: "WindowIdentity") -> bool:
        return (
            isinstance(other, WindowIdentity)
            and self.pid == other.pid
            and self.handle == other.handle
            and hmac.compare_digest(self.title_sha256, other.title_sha256)
            and self.process_name.casefold() == other.process_name.casefold()
            and (
                (self.process_created_at is None and other.process_created_at is None)
                or (
                    self.process_created_at is not None
                    and other.process_created_at is not None
                    and math.isclose(
                        float(self.process_created_at), float(other.process_created_at),
                        rel_tol=0.0, abs_tol=1e-6,
                    )
                )
            )
        )


@dataclass(frozen=True)
class ObservedElement:
    label: str
    control_type: str
    automation_id: str = ""
    visible: bool = True
    enabled: bool = True
    bounds: tuple[int, int, int, int] | None = None
    sensitive: bool = False
    selected: bool | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.label, str) or not self.label or len(self.label) > 256:
            raise ActionContractError("Observed element label must contain 1–256 characters.")
        if not isinstance(self.control_type, str) or not self.control_type or len(self.control_type) > 80:
            raise ActionContractError("Observed element control type is invalid.")
        if not isinstance(self.automation_id, str) or len(self.automation_id) > 128:
            raise ActionContractError("Automation ID is invalid.")
        if type(self.visible) is not bool or type(self.enabled) is not bool or type(self.sensitive) is not bool:
            raise ActionContractError("Element visibility/enabled/sensitive flags must be boolean.")
        if self.selected is not None and type(self.selected) is not bool:
            raise ActionContractError("Element selected state must be boolean or None.")
        validate_bounds_rect(self.bounds)

    @property
    def label_sha256(self) -> str:
        return hashlib.sha256(self.label.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DesktopObservation:
    observation_id: str
    source: EvidenceSource
    window: WindowIdentity
    elements: tuple[ObservedElement, ...]
    observed_monotonic: float
    ttl_seconds: float
    fingerprint: str = ""
    host_fingerprint: str = ""
    tree_complete: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.observation_id, str) or not self.observation_id or len(self.observation_id) > 128:
            raise ActionContractError("Observation ID is invalid.")
        if not isinstance(self.source, EvidenceSource):
            raise ActionContractError("Evidence source is invalid.")
        if not isinstance(self.window, WindowIdentity):
            raise ActionContractError("Observation requires a window identity.")
        if not isinstance(self.elements, tuple) or len(self.elements) > 500:
            raise ActionContractError("Observation must contain at most 500 elements.")
        if any(not isinstance(e, ObservedElement) for e in self.elements):
            raise ActionContractError("Observation contains an invalid element.")
        if not isinstance(self.observed_monotonic, (int, float)) or not math.isfinite(self.observed_monotonic):
            raise ActionContractError("Observation timestamp is invalid.")
        if not isinstance(self.ttl_seconds, (int, float)) or not 0.1 <= self.ttl_seconds <= 60:
            raise ActionContractError("Observation TTL must be between 0.1 and 60 seconds.")
        if self.host_fingerprint and not _SHA256_RE.fullmatch(self.host_fingerprint):
            raise ActionContractError("Host fingerprint must be a SHA-256 hash.")
        if type(self.tree_complete) is not bool:
            raise ActionContractError("Observation tree_complete must be boolean.")
        expected = self.calculate_fingerprint()
        if self.fingerprint and not hmac.compare_digest(self.fingerprint, expected):
            raise ActionContractError("Observation fingerprint does not match its contents.")
        object.__setattr__(self, "fingerprint", expected)

    def calculate_fingerprint(self) -> str:
        return _digest({
            "window": [self.window.window_id, self.window.process_name, self.window.title_sha256, self.window.bounds],
            "source": self.source.value,
            "host_fingerprint": self.host_fingerprint,
            "tree_complete": self.tree_complete,
            "elements": [
                [e.label_sha256, e.control_type, e.automation_id, e.visible, e.enabled, e.bounds, e.sensitive, e.selected]
                for e in self.elements
            ],
        })

    def is_fresh(self, now_monotonic: float | None = None) -> bool:
        now = time.monotonic() if now_monotonic is None else now_monotonic
        return now >= self.observed_monotonic and now - self.observed_monotonic <= self.ttl_seconds


@dataclass(frozen=True)
class EvidenceReference:
    evidence_id: str
    source: EvidenceSource
    observation_id: str
    window_id: str
    fingerprint: str
    target_label_sha256: str
    target_bounds: tuple[int, int, int, int] | None
    captured_at_utc: datetime
    expires_at_utc: datetime
    sha256: str = ""
    host_fingerprint: str = ""

    def __post_init__(self) -> None:
        for name in ("evidence_id", "observation_id", "window_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value or len(value) > 128:
                raise ActionContractError(f"{name} is invalid.")
        for name in ("fingerprint", "target_label_sha256"):
            if not isinstance(getattr(self, name), str) or not _SHA256_RE.fullmatch(getattr(self, name)):
                raise ActionContractError(f"{name} must be a SHA-256 hash.")
        if not isinstance(self.source, EvidenceSource):
            raise ActionContractError("Evidence source is invalid.")
        validate_bounds_rect(self.target_bounds)
        if self.host_fingerprint and not _SHA256_RE.fullmatch(self.host_fingerprint):
            raise ActionContractError("Host evidence fingerprint must be a SHA-256 hash.")
        if not isinstance(self.captured_at_utc, datetime) or not isinstance(self.expires_at_utc, datetime):
            raise ActionContractError("Evidence timestamps must be datetimes.")
        if self.captured_at_utc.tzinfo is None or self.expires_at_utc.tzinfo is None:
            raise ActionContractError("Evidence timestamps must be timezone-aware.")
        if self.expires_at_utc <= self.captured_at_utc:
            raise ActionContractError("Evidence expiry must follow capture time.")
        expected = _digest(self.payload())
        if self.sha256 and not hmac.compare_digest(self.sha256, expected):
            raise ActionContractError("Evidence SHA-256 integrity check failed.")
        object.__setattr__(self, "sha256", expected)

    def payload(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "source": self.source.value,
            "observation_id": self.observation_id,
            "window_id": self.window_id,
            "fingerprint": self.fingerprint,
            "target_label_sha256": self.target_label_sha256,
            "target_bounds": self.target_bounds,
            "host_fingerprint": self.host_fingerprint,
            "captured_at_utc": self.captured_at_utc.astimezone(timezone.utc).isoformat(),
            "expires_at_utc": self.expires_at_utc.astimezone(timezone.utc).isoformat(),
        }

    def is_expired(self, now_utc: datetime | None = None) -> bool:
        now = _utc_now() if now_utc is None else now_utc
        return now >= self.expires_at_utc


@dataclass(frozen=True)
class ExecutionBounds:
    max_chars: int = 2000
    max_clicks: int = 1
    max_key_presses: int = 1
    max_scroll_steps: int = 5
    require_postcondition: bool = True

    def __post_init__(self) -> None:
        limits = (self.max_chars, self.max_clicks, self.max_key_presses, self.max_scroll_steps)
        if any(type(x) is not int for x in limits):
            raise ActionContractError("Execution bounds must be integers.")
        if not 0 <= self.max_chars <= 2000 or not 0 <= self.max_clicks <= 1 or not 0 <= self.max_key_presses <= 2 or not 0 <= self.max_scroll_steps <= 5:
            raise ActionContractError("Execution bounds exceed the V4 safety ceiling.")
        if type(self.require_postcondition) is not bool:
            raise ActionContractError("require_postcondition must be boolean.")


@dataclass(frozen=True)
class ActionProposal:
    proposal_id: str
    action_type: str
    target_label: str
    intended_result: str
    postcondition: str
    params: Mapping[str, Any]
    window: WindowIdentity
    fingerprint: str
    evidence: EvidenceReference
    risk_level: RiskLevel
    bounds: ExecutionBounds = field(default_factory=ExecutionBounds)
    created_at_utc: datetime = field(default_factory=_utc_now)
    expires_at_utc: datetime = field(default_factory=_default_expiry)

    def __post_init__(self) -> None:
        if not isinstance(self.proposal_id, str) or not self.proposal_id or len(self.proposal_id) > 128:
            raise ActionContractError("Proposal ID is invalid.")
        if self.action_type not in _ALLOWED_ACTIONS:
            raise ActionContractError("Action type is not in the bounded desktop allowlist.")
        for name in ("target_label", "intended_result", "postcondition"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip() or len(value) > 300:
                raise ActionContractError(f"{name} must contain 1–300 characters.")
        if not isinstance(self.params, Mapping):
            raise ActionContractError("Action parameters must be a mapping.")
        plain = dict(self.params)
        _canonical(plain)
        if any(type(value) not in {str, int, float, bool, type(None)} for value in plain.values()):
            raise ActionContractError("Action parameters must be flat scalar values; nested payloads are forbidden.")
        if any(isinstance(value, float) and not math.isfinite(value) for value in plain.values()):
            raise ActionContractError("Action parameters must not contain non-finite numbers.")
        object.__setattr__(self, "params", MappingProxyType(plain))
        if not isinstance(self.window, WindowIdentity) or not isinstance(self.evidence, EvidenceReference):
            raise ActionContractError("Proposal requires valid window and evidence references.")
        if not isinstance(self.risk_level, RiskLevel):
            raise ActionContractError("Proposal risk level must be a trusted RiskLevel.")
        if not isinstance(self.bounds, ExecutionBounds):
            raise ActionContractError("Proposal requires bounded execution limits.")
        if not isinstance(self.created_at_utc, datetime) or not isinstance(self.expires_at_utc, datetime):
            raise ActionContractError("Proposal timestamps must be datetimes.")
        if self.created_at_utc.tzinfo is None or self.expires_at_utc.tzinfo is None or self.expires_at_utc <= self.created_at_utc:
            raise ActionContractError("Proposal expiry must follow its timezone-aware creation time.")
        if not _SHA256_RE.fullmatch(self.fingerprint):
            raise ActionContractError("Proposal fingerprint is invalid.")

    def digest(self) -> str:
        return _digest({
            "proposal_id": self.proposal_id, "action_type": self.action_type,
            "target_label": self.target_label, "intended_result": self.intended_result,
            "postcondition": self.postcondition, "params": dict(self.params),
            "window_id": self.window.window_id, "fingerprint": self.fingerprint,
            "evidence_sha256": self.evidence.sha256, "risk_level": int(self.risk_level),
            "bounds": self.bounds.__dict__,
            "created_at_utc": self.created_at_utc.astimezone(timezone.utc).isoformat(),
            "expires_at_utc": self.expires_at_utc.astimezone(timezone.utc).isoformat(),
        })


@dataclass(frozen=True)
class ApprovalDecision:
    decision_id: str
    proposal_id: str
    proposal_digest: str
    evidence_sha256: str
    approved: bool
    risk_level: RiskLevel
    channel: str
    decided_at_utc: datetime
    expires_at_utc: datetime
    reason: str = ""

    def __post_init__(self) -> None:
        for name in ("decision_id", "proposal_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value or len(value) > 128:
                raise ActionContractError(f"{name} is invalid.")
        for name in ("proposal_digest", "evidence_sha256"):
            if not _SHA256_RE.fullmatch(getattr(self, name)):
                raise ActionContractError(f"{name} is invalid.")
        if type(self.approved) is not bool or not isinstance(self.risk_level, RiskLevel):
            raise ActionContractError("Approval result or risk level is invalid.")
        if self.channel not in {"auto", "typed", "voice"}:
            raise ActionContractError("Approval channel is invalid.")
        if self.risk_level == RiskLevel.L3_EXPLICIT and self.channel != "typed":
            raise ActionContractError("L3_EXPLICIT approval requires typed confirmation.")
        if self.decided_at_utc.tzinfo is None or self.expires_at_utc.tzinfo is None or self.expires_at_utc <= self.decided_at_utc:
            raise ActionContractError("Approval timestamps are invalid.")
        if not isinstance(self.reason, str) or len(self.reason) > 200:
            raise ActionContractError("Approval reason is invalid.")

    def is_expired(self, now_utc: datetime | None = None) -> bool:
        return (datetime.now(timezone.utc) if now_utc is None else now_utc) >= self.expires_at_utc


@dataclass(frozen=True)
class ActionResult:
    proposal_id: str
    mode: ExecutionMode
    status: str
    executed: bool
    verified: bool
    verification_reason: str
    released_inputs: tuple[str, ...] = ()
    error_code: str | None = None
    summary: str = ""
    duration_ms: int = 0


def validate_action_proposal(
    proposal: ActionProposal,
    *,
    current_observation: DesktopObservation | None = None,
    approval: ApprovalDecision | None = None,
    require_approval: bool = True,
    now_monotonic: float | None = None,
    now_utc: datetime | None = None,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(proposal, ActionProposal):
        return ["E_PROPOSAL_INVALID"]
    now_mono = time.monotonic() if now_monotonic is None else now_monotonic
    now = _utc_now() if now_utc is None else now_utc
    if proposal.expires_at_utc <= now:
        errors.append("E_PROPOSAL_EXPIRED")
    if proposal.evidence.is_expired(now):
        errors.append("E_EVIDENCE_EXPIRED")
    if proposal.evidence.window_id != proposal.window.window_id:
        errors.append("E_WINDOW_EVIDENCE_MISMATCH")
    if proposal.evidence.fingerprint != proposal.fingerprint:
        errors.append("E_EVIDENCE_FINGERPRINT_MISMATCH")
    allowed_params = {
        "inspect_window": {"target"},
        "click_control": {"control_type", "automation_id", "selected_before"},
        "type_text": {"text", "secret_ref", "automation_id"},
        "press_key": {"key"},
        "scroll": {"direction", "amount"},
    }[proposal.action_type]
    if not set(proposal.params).issubset(allowed_params):
        errors.append("E_ACTION_PARAM_NOT_ALLOWED")
    if proposal.action_type == "type_text":
        has_text = "text" in proposal.params
        has_secret_ref = "secret_ref" in proposal.params
        if has_text == has_secret_ref:
            errors.append("E_TEXT_PARAM_INVALID")
        elif has_secret_ref:
            secret_ref = proposal.params.get("secret_ref")
            if not isinstance(secret_ref, str) or not re.fullmatch(r"sv1:[0-9a-f]{32}", secret_ref):
                errors.append("E_SECRET_REF_INVALID")
        else:
            text_value = proposal.params.get("text")
            if not isinstance(text_value, str) or not text_value or len(text_value) > proposal.bounds.max_chars:
                errors.append("E_TEXT_EXCEEDS_BOUNDS")
    if proposal.action_type == "click_control":
        if proposal.bounds.max_clicks != 1:
            errors.append("E_CLICK_BOUNDS_INVALID")
        control_type = proposal.params.get("control_type")
        if control_type is not None and control_type not in _CLICKABLE_TYPES:
            errors.append("E_CONTROL_TYPE_NOT_ALLOWED")
        selected_before = proposal.params.get("selected_before")
        if selected_before is not None and type(selected_before) is not bool:
            errors.append("E_CONTROL_SELECTION_INVALID")
    if proposal.action_type == "press_key":
        key = proposal.params.get("key")
        if not isinstance(key, str) or key.upper() not in _SAFE_KEYS:
            errors.append("E_KEY_NOT_ALLOWED")
    if proposal.action_type == "scroll":
        if proposal.params.get("direction") not in {"up", "down"} or type(proposal.params.get("amount")) is not int or not 1 <= proposal.params.get("amount") <= proposal.bounds.max_scroll_steps:
            errors.append("E_SCROLL_BOUNDS_INVALID")
    if current_observation is not None:
        if not isinstance(current_observation, DesktopObservation):
            errors.append("E_OBSERVATION_INVALID")
            return errors
        if not current_observation.is_fresh(now_mono):
            errors.append("E_OBSERVATION_EXPIRED")
        if not current_observation.window.matches(proposal.window):
            errors.append("E_WINDOW_CHANGED")
        if not hmac.compare_digest(current_observation.fingerprint, proposal.fingerprint):
            errors.append("E_FINGERPRINT_CHANGED")
        if proposal.action_type != "inspect_window":
            targets = [element for element in current_observation.elements if element.label == proposal.target_label]
            if len(targets) != 1:
                errors.append("E_TARGET_NOT_UNIQUE")
            else:
                target = targets[0]
                if not target.visible or not target.enabled:
                    errors.append("E_TARGET_NOT_ACTIONABLE")
                if target.sensitive:
                    errors.append("E_TARGET_SENSITIVE")
                if not hmac.compare_digest(target.label_sha256, proposal.evidence.target_label_sha256):
                    errors.append("E_TARGET_EVIDENCE_MISMATCH")
                if proposal.action_type == "click_control" and target.control_type not in _CLICKABLE_TYPES:
                    errors.append("E_TARGET_TYPE_NOT_CLICKABLE")
                selected_before = proposal.params.get("selected_before")
                if selected_before is not None and target.selected != selected_before:
                    errors.append("E_CONTROL_SELECTION_CHANGED")
                if proposal.action_type == "type_text" and target.control_type.casefold() != "edit":
                    errors.append("E_TARGET_TYPE_NOT_EDIT")
                expected_control = proposal.params.get("control_type")
                if expected_control is not None and target.control_type != expected_control:
                    errors.append("E_CONTROL_TYPE_CHANGED")
                expected_automation = proposal.params.get("automation_id")
                if expected_automation is not None and target.automation_id != expected_automation:
                    errors.append("E_AUTOMATION_ID_CHANGED")
        if proposal.evidence.target_bounds and current_observation.window.bounds:
            left, top, right, bottom = proposal.evidence.target_bounds
            wl, wt, wr, wb = current_observation.window.bounds
            if left < wl or top < wt or right > wr or bottom > wb:
                errors.append("E_TARGET_OUT_OF_WINDOW")
    if require_approval and proposal.risk_level >= RiskLevel.L2_CONFIRM:
        if approval is None:
            errors.append("E_APPROVAL_MISSING")
        elif not approval.approved:
            errors.append("E_APPROVAL_DENIED")
        elif approval.is_expired(now):
            errors.append("E_APPROVAL_EXPIRED")
        elif approval.proposal_id != proposal.proposal_id:
            errors.append("E_APPROVAL_PROPOSAL_MISMATCH")
        elif not hmac.compare_digest(approval.proposal_digest, proposal.digest()):
            errors.append("E_APPROVAL_DIGEST_MISMATCH")
        elif not hmac.compare_digest(approval.evidence_sha256, proposal.evidence.sha256):
            errors.append("E_APPROVAL_EVIDENCE_MISMATCH")
        elif approval.risk_level != proposal.risk_level:
            errors.append("E_APPROVAL_RISK_MISMATCH")
        elif proposal.risk_level == RiskLevel.L3_EXPLICIT and approval.channel != "typed":
            errors.append("E_APPROVAL_CHANNEL_INVALID")
    return errors


__all__ = [
    "ActionContractError", "ActionProposal", "ActionResult", "ApprovalDecision",
    "DesktopObservation", "EvidenceReference", "EvidenceSource", "ExecutionBounds",
    "ExecutionMode", "ObservedElement", "TaskState", "WindowIdentity",
    "normalize_window_target", "point_in_bounds", "validate_action_proposal",
    "validate_bounds_rect",
]
