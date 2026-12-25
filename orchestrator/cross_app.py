"""Task-scoped, policy-gated cross-application execution primitives for M26.

This module does not implement a platform-specific window API. A trusted host
injects enumeration, exact-HWND activation, foreground inspection and UIA
observation callbacks. Window titles are hashes only and are never used to
select or activate a window.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import math
import re
import threading
import time
from types import MappingProxyType
from typing import Callable, Iterable, Mapping
from uuid import uuid4

from .action_contract import DesktopObservation, WindowIdentity
from .contracts import (
    OutputSpec, ParamRef, ParamSpec, RiskLevel, SideEffect, SkillSpec,
    ValidatedPlan, ValueType,
)
from .policy import PolicyReceipt
from .postconditions import ActionBinding, PostconditionResult, PostconditionStatus
from .secret_vault import SecretParamRef, SessionVault
from .skills.base import CancellationToken, ExecutionCancelled, ExecutionContext
from .workspace import Workspace, WorkspaceError


_APP_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,95}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MEDIA_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9.+-]{0,63}/[a-z0-9][a-z0-9.+-]{0,63}$")
_APPLICATION_SWITCH_SKILL = "switch_application"
_MAX_ENUMERATED_WINDOWS = 512
_CHECKPOINT_PATH = ".m26/checkpoint.json"


class CrossAppError(RuntimeError):
    """A scoped cross-application operation could not be validated safely."""


class WindowIdentityError(CrossAppError):
    """A PID/HWND or application identity does not match the allowed registry."""


class UnknownDesktopOutcome(CrossAppError):
    """A consequential desktop action needs explicit human reconciliation."""


@dataclass(frozen=True)
class M26PostconditionEvidence:
    """Typed M25 result bound to one task, plan, DAG node and UI action."""

    task_id: str
    plan_digest: str
    node_id: str
    action_binding: ActionBinding
    result: PostconditionResult

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not _APP_ID_RE.fullmatch(self.task_id):
            raise CrossAppError("Postcondition evidence task ID is invalid.")
        if not isinstance(self.plan_digest, str) or not _SHA256_RE.fullmatch(self.plan_digest):
            raise CrossAppError("Postcondition evidence plan digest is invalid.")
        if not isinstance(self.node_id, str) or not _APP_ID_RE.fullmatch(self.node_id):
            raise CrossAppError("Postcondition evidence node ID is invalid.")
        if not isinstance(self.action_binding, ActionBinding):
            raise CrossAppError("Postcondition evidence requires a typed M25 ActionBinding.")
        if not isinstance(self.result, PostconditionResult):
            raise CrossAppError("Postcondition evidence requires a typed M25 PostconditionResult.")
        if (
            self.result.proposal_id != self.action_binding.proposal_id
            or self.result.observation_id is None
            or self.result.observation_id == self.action_binding.pre_observation_id
        ):
            raise CrossAppError("Postcondition result is not bound to a fresh observation for this action.")


@dataclass(frozen=True)
class ApplicationIdentity:
    """Stable application identity supplied by the trusted host.

    identity_sha256 should fingerprint a canonical executable/package identity
    (for example, normalized image path plus verified signer/package identity).
    A process name is only a secondary consistency check, never the authority.
    """

    application_id: str
    identity_sha256: str
    process_names: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.application_id, str) or not _APP_ID_RE.fullmatch(self.application_id):
            raise CrossAppError("Application ID is invalid.")
        if not isinstance(self.identity_sha256, str) or not _SHA256_RE.fullmatch(self.identity_sha256):
            raise CrossAppError("Application identity must be a lowercase SHA-256 digest.")
        if not isinstance(self.process_names, tuple) or len(self.process_names) > 16:
            raise CrossAppError("Application process-name allowlist is invalid.")
        names = []
        for name in self.process_names:
            if not isinstance(name, str) or not name.strip() or len(name) > 260:
                raise CrossAppError("Application process-name allowlist contains an invalid name.")
            names.append(name.casefold())
        if len(set(names)) != len(names):
            raise CrossAppError("Application process-name allowlist contains duplicates.")


@dataclass(frozen=True)
class WindowCandidate:
    """A top-level window returned by a trusted host enumerator.

    The title is never carried. title_sha256 is evidence metadata only and is
    not used to choose a window.
    """

    pid: int
    hwnd: int
    application_identity_sha256: str
    process_name: str
    title_sha256: str
    process_creation_time: int
    visible: bool = True
    top_level: bool = True

    def __post_init__(self) -> None:
        if type(self.pid) is not int or self.pid <= 0 or type(self.hwnd) is not int or self.hwnd <= 0:
            raise WindowIdentityError("Enumerated window must have positive PID and HWND identities.")
        for name in ("application_identity_sha256", "title_sha256"):
            value = getattr(self, name)
            if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
                raise WindowIdentityError(f"{name} must be a lowercase SHA-256 digest.")
        if not isinstance(self.process_name, str) or not self.process_name.strip() or len(self.process_name) > 260:
            raise WindowIdentityError("Enumerated window process name is invalid.")
        if type(self.process_creation_time) is not int or self.process_creation_time <= 0:
            raise WindowIdentityError("Process creation time must uniquely identify this process instance.")
        if type(self.visible) is not bool or type(self.top_level) is not bool:
            raise WindowIdentityError("Enumerated window visibility flags must be booleans.")

    @property
    def window_id(self) -> str:
        return f"{self.pid}:{self.hwnd}"

    def as_identity(self) -> WindowIdentity:
        return WindowIdentity(
            pid=self.pid,
            handle=self.hwnd,
            process_name=self.process_name,
            title_sha256=self.title_sha256,
        )

    def matches(self, other: "WindowCandidate") -> bool:
        return (
            isinstance(other, WindowCandidate)
            and self.pid == other.pid
            and self.hwnd == other.hwnd
            and hmac.compare_digest(self.application_identity_sha256, other.application_identity_sha256)
            and self.process_name.casefold() == other.process_name.casefold()
            and hmac.compare_digest(self.title_sha256, other.title_sha256)
            and self.process_creation_time == other.process_creation_time
        )


@dataclass(frozen=True)
class WindowBinding:
    application_id: str
    candidate: WindowCandidate
    generation: int

    @property
    def window_id(self) -> str:
        return self.candidate.window_id

    @property
    def identity(self) -> WindowIdentity:
        return self.candidate.as_identity()


class AllowedWindowRegistry:
    """Binds allowed app identities to exact PID/HWND pairs.

    The enumerator must return all eligible top-level windows with a trusted
    application identity hash. Bindings are explicit. Re-enumeration rejects
    destroyed/reused HWNDs, PID changes, process identity drift and title-hash
    changes. No title-only activation path exists.
    """

    def __init__(
        self,
        applications: Mapping[str, ApplicationIdentity],
        *,
        enumerate_windows: Callable[[], Iterable[WindowCandidate]],
    ):
        if not isinstance(applications, Mapping) or not applications:
            raise CrossAppError("At least one allowed application identity is required.")
        if not callable(enumerate_windows):
            raise CrossAppError("A trusted top-level window enumerator is required.")
        copied = dict(applications)
        if any(not isinstance(value, ApplicationIdentity) or key != value.application_id
               for key, value in copied.items()):
            raise CrossAppError("Application registry keys must match typed application identities.")
        self.applications = MappingProxyType(copied)
        self._enumerate = enumerate_windows
        self._bindings: dict[str, WindowBinding] = {}
        self._generation = 0
        self._lock = threading.RLock()

    def eligible_windows(self, application_id: str | None = None) -> tuple[WindowCandidate, ...]:
        if application_id is not None and application_id not in self.applications:
            raise WindowIdentityError("Application is not allowed in this task.")
        try:
            raw = self._enumerate()
            collected = []
            for candidate in raw:
                if len(collected) >= _MAX_ENUMERATED_WINDOWS:
                    raise WindowIdentityError("Window enumeration exceeded its safety limit.")
                if not isinstance(candidate, WindowCandidate):
                    raise WindowIdentityError("Window enumerator returned an untyped candidate.")
                collected.append(candidate)
        except CrossAppError:
            raise
        except Exception as exc:
            raise WindowIdentityError(f"Window enumeration failed ({type(exc).__name__}).") from None
        ids = [candidate.window_id for candidate in collected]
        if len(ids) != len(set(ids)):
            raise WindowIdentityError("Window enumeration returned duplicate PID/HWND identities.")
        eligible = []
        for candidate in collected:
            if not candidate.visible or not candidate.top_level:
                continue
            matches = [
                app for app in self.applications.values()
                if hmac.compare_digest(app.identity_sha256, candidate.application_identity_sha256)
                and (
                    not app.process_names
                    or candidate.process_name.casefold() in app.process_names
                )
            ]
            if len(matches) > 1:
                raise WindowIdentityError("A window matches more than one allowed application identity.")
            if not matches:
                continue
            if application_id is None or matches[0].application_id == application_id:
                eligible.append(candidate)
        return tuple(sorted(eligible, key=lambda item: (item.pid, item.hwnd)))

    def bind(
        self,
        application_id: str,
        *,
        window_id: str | None = None,
        candidate: WindowCandidate | None = None,
    ) -> WindowBinding:
        if application_id not in self.applications:
            raise WindowIdentityError("Cannot bind a window for an unauthorized application.")
        if (window_id is None) == (candidate is None):
            raise CrossAppError("Bind a window using exactly one explicit window_id or candidate.")
        eligible = self.eligible_windows(application_id)
        if candidate is not None:
            if not isinstance(candidate, WindowCandidate):
                raise WindowIdentityError("Explicit window candidate is invalid.")
            matches = [item for item in eligible if item.matches(candidate)]
        else:
            if not isinstance(window_id, str) or not re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*", window_id):
                raise WindowIdentityError("Explicit PID/HWND window ID is invalid.")
            matches = [item for item in eligible if item.window_id == window_id]
        if len(matches) != 1:
            raise WindowIdentityError("The requested window is missing, ambiguous or not allowlisted.")
        selected = matches[0]
        with self._lock:
            self._generation += 1
            binding = WindowBinding(application_id, selected, self._generation)
            self._bindings[selected.window_id] = binding
            return binding

    def get_binding(self, application_id: str, window_id: str | None = None) -> WindowBinding:
        if application_id not in self.applications:
            raise WindowIdentityError("Application is not allowed in this task.")
        with self._lock:
            matches = [
                binding for binding in self._bindings.values()
                if binding.application_id == application_id
                and (window_id is None or binding.window_id == window_id)
            ]
        if len(matches) != 1:
            raise WindowIdentityError("Application window binding is missing or ambiguous.")
        return matches[0]

    def assert_live(self, binding: WindowBinding) -> WindowBinding:
        if not isinstance(binding, WindowBinding):
            raise WindowIdentityError("A registered window binding is required.")
        current = [
            candidate for candidate in self.eligible_windows(binding.application_id)
            if candidate.pid == binding.candidate.pid and candidate.hwnd == binding.candidate.hwnd
        ]
        if len(current) != 1 or not binding.candidate.matches(current[0]):
            raise WindowIdentityError("The bound PID/HWND or application identity changed; refusing interaction.")
        with self._lock:
            stored = self._bindings.get(binding.window_id)
        if stored is None or stored.generation != binding.generation or not stored.candidate.matches(current[0]):
            raise WindowIdentityError("Window binding was replaced or revoked.")
        return stored


@dataclass(frozen=True)
class ArtifactReference:
    """Typed, task-bound reference to a workspace artifact, not its contents."""

    task_id: str
    relative_path: str
    sha256: str
    size_bytes: int
    media_type: str = "application/octet-stream"
    sensitive: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not _APP_ID_RE.fullmatch(self.task_id):
            raise CrossAppError("Artifact reference task ID is invalid.")
        if not isinstance(self.relative_path, str) or not self.relative_path or len(self.relative_path) > 1024:
            raise CrossAppError("Artifact reference path is invalid.")
        if not isinstance(self.sha256, str) or not _SHA256_RE.fullmatch(self.sha256):
            raise CrossAppError("Artifact reference digest is invalid.")
        if type(self.size_bytes) is not int or self.size_bytes < 0:
            raise CrossAppError("Artifact reference size is invalid.")
        if not isinstance(self.media_type, str) or not _MEDIA_TYPE_RE.fullmatch(self.media_type):
            raise CrossAppError("Artifact media type is invalid.")
        if type(self.sensitive) is not bool:
            raise CrossAppError("Artifact sensitivity flag must be boolean.")

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "relative_path": self.relative_path,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "media_type": self.media_type,
            "sensitive": self.sensitive,
        }

    @classmethod
    def from_value(cls, value) -> "ArtifactReference":
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping) or set(value) != {
            "task_id", "relative_path", "sha256", "size_bytes", "media_type", "sensitive"
        }:
            raise CrossAppError("Artifact reference does not match its explicit schema.")
        try:
            return cls(**dict(value))
        except (TypeError, ValueError):
            raise CrossAppError("Artifact reference is malformed.") from None

    def validate_workspace(self, workspace: Workspace) -> None:
        if not isinstance(workspace, Workspace) or workspace.root.name != self.task_id:
            raise CrossAppError("Artifact reference belongs to a different task workspace.")
        try:
            actual = workspace.describe(self.relative_path)
        except WorkspaceError:
            raise CrossAppError("Artifact reference no longer resolves inside its workspace.") from None
        if actual.sha256 != self.sha256 or actual.size_bytes != self.size_bytes:
            raise CrossAppError("Artifact content changed after the reference was created.")


@dataclass(frozen=True)
class ScopedObservation:
    application_id: str
    window_id: str
    observation: DesktopObservation

    def __post_init__(self) -> None:
        if not isinstance(self.application_id, str) or not _APP_ID_RE.fullmatch(self.application_id):
            raise CrossAppError("Observation application scope is invalid.")
        if not isinstance(self.observation, DesktopObservation):
            raise CrossAppError("A typed DesktopObservation is required.")
        if self.observation.window.window_id != self.window_id:
            raise WindowIdentityError("Observation was assigned to another application's window.")


class ApplicationSwitchController:
    """Switches only to explicitly bound windows and captures fresh UIA evidence.

    All callbacks are host-owned. The switch skill must be invoked by the V4
    Executor with a PolicyGate-issued, human-approved receipt. On uncertain
    activation/observation the task is suspended; the controller never guesses
    or automatically switches back.
    """

    def __init__(
        self,
        registry: AllowedWindowRegistry,
        *,
        activate_exact: Callable[[WindowBinding], object],
        foreground_window: Callable[[], WindowCandidate | None],
        observe_window: Callable[[WindowBinding], DesktopObservation],
        stop_check: Callable[[], None] | None = None,
        timeout_seconds: float = 3.0,
        poll_interval: float = 0.05,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if not isinstance(registry, AllowedWindowRegistry):
            raise CrossAppError("Application switching requires the task's allowed-window registry.")
        if not callable(activate_exact) or not callable(foreground_window) or not callable(observe_window):
            raise CrossAppError("Exact activation, foreground verification and fresh observation callbacks are required.")
        if stop_check is not None and not callable(stop_check):
            raise CrossAppError("stop_check must be callable.")
        if (
            isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds) or not 0.1 <= timeout_seconds <= 15
            or isinstance(poll_interval, bool) or not isinstance(poll_interval, (int, float))
            or not math.isfinite(poll_interval) or not 0.01 <= poll_interval <= 1
        ):
            raise CrossAppError("Application-switch timing bounds are invalid.")
        self.registry = registry
        self.activate_exact = activate_exact
        self.foreground_window = foreground_window
        self.observe_window = observe_window
        self.stop_check = stop_check
        self.timeout_seconds = float(timeout_seconds)
        self.poll_interval = float(poll_interval)
        self.clock = clock
        self.sleep = sleep

    def _check(self, context: ExecutionContext, scope: "TaskScope") -> None:
        context.check_cancelled()
        scope.check_cancelled(context.cancellation)
        if self.stop_check is not None:
            self.stop_check()

    def _foreground_matches(self, binding: WindowBinding) -> bool:
        try:
            foreground = self.foreground_window()
        except Exception:
            return False
        return (
            isinstance(foreground, WindowCandidate)
            and binding.candidate.matches(foreground)
        )

    def observe_current(self, scope: "TaskScope", application_id: str) -> DesktopObservation:
        if not isinstance(scope, TaskScope) or scope.registry is not self.registry:
            raise CrossAppError("Observation scope does not own this window registry.")
        if application_id != scope.current_application_id:
            raise WindowIdentityError("Application is not the currently selected task window.")
        binding = scope.binding_for_application(application_id)
        self.registry.assert_live(binding)
        if not self._foreground_matches(binding):
            raise WindowIdentityError("The expected task window is not foreground; a fresh switch is required.")
        observation = self.observe_window(binding)
        if (
            not isinstance(observation, DesktopObservation)
            or not observation.is_fresh()
            or not observation.window.matches(binding.identity)
        ):
            raise WindowIdentityError("Fresh observation does not match the exact bound PID/HWND.")
        self.registry.assert_live(binding)
        if not self._foreground_matches(binding):
            raise WindowIdentityError("Foreground identity changed during observation.")
        scope.record_observation(application_id, observation)
        return observation

    def switch(self, context: ExecutionContext, application_id: str) -> DesktopObservation:
        if not isinstance(context, ExecutionContext) or not isinstance(context.task_scope, TaskScope):
            raise CrossAppError("Application switching is available only inside a scoped V4 skill execution.")
        scope = context.task_scope
        if scope.registry is not self.registry:
            raise CrossAppError("Switch controller is not owned by this task scope.")
        expected_app = scope.switch_node_targets.get(context.node_id)
        if expected_app != application_id:
            raise WindowIdentityError("This DAG node is not authorized to switch to the requested application.")
        receipt = context.policy_receipt
        if (
            not isinstance(receipt, PolicyReceipt)
            or receipt.approved is not True
            or receipt.risk_level < RiskLevel.L2_CONFIRM
            or receipt.node_id != context.node_id
            or context.plan_id != scope.task_id
            or scope.plan_digest is None
            or not hmac.compare_digest(receipt.plan_digest, scope.plan_digest)
            or not isinstance(receipt.approval_id, str)
            or not receipt.approval_id
        ):
            raise CrossAppError("Application switching requires a consumed human approval receipt from PolicyGate.")
        if application_id not in scope.allowed_applications:
            raise WindowIdentityError("Target application is not allowlisted for this task.")
        binding = scope.binding_for_application(application_id)
        activation_started = False
        try:
            self._check(context, scope)
            self.registry.assert_live(binding)
            activation_started = True
            result = self.activate_exact(binding)
            if result is False:
                raise WindowIdentityError("Host refused exact-window activation.")
            deadline = self.clock() + self.timeout_seconds
            while True:
                self._check(context, scope)
                self.registry.assert_live(binding)
                if self._foreground_matches(binding):
                    break
                if self.clock() >= deadline:
                    raise WindowIdentityError("Foreground verification timed out for the requested PID/HWND.")
                self.sleep(min(self.poll_interval, max(0.0, deadline - self.clock())))
            self._check(context, scope)
            observation = self.observe_window(binding)
            if (
                not isinstance(observation, DesktopObservation)
                or not observation.is_fresh()
                or not observation.window.matches(binding.identity)
            ):
                raise WindowIdentityError("Post-switch observation is stale or belongs to another window.")
            self.registry.assert_live(binding)
            if not self._foreground_matches(binding):
                raise WindowIdentityError("Foreground identity changed during post-switch observation.")
            self._check(context, scope)
            scope._set_active_window(application_id, binding, observation)
            return observation
        except ExecutionCancelled:
            scope.cancel("cancelled_during_application_switch")
            raise
        except Exception:
            if activation_started:
                scope.mark_switch_uncertain()
            raise


class TaskScope:
    """Owns the complete authority and recovery boundary for one cross-app task."""

    def __init__(
        self,
        task_id: str,
        workspace: Workspace,
        registry: AllowedWindowRegistry,
        *,
        allowed_windows: Mapping[str, str],
        initial_application_id: str | None,
        node_application_ids: Mapping[str, str] | None = None,
        switch_node_targets: Mapping[str, str] | None = None,
        application_independent_nodes: Iterable[str] = (),
        secret_vault: SessionVault | None = None,
        postcondition_validator: Callable[[str, ActionBinding, PostconditionResult], bool] | None = None,
        cancellation: CancellationToken | None = None,
        switch_controller: ApplicationSwitchController | None = None,
        cancel_hook: Callable[[str], None] | None = None,
        plan_digest: str | None = None,
    ):
        if not isinstance(task_id, str) or not _APP_ID_RE.fullmatch(task_id):
            raise CrossAppError("Task ID is invalid.")
        if not isinstance(workspace, Workspace) or workspace.root.name != task_id:
            raise CrossAppError("TaskScope must own the matching task-scoped workspace.")
        if not isinstance(registry, AllowedWindowRegistry):
            raise CrossAppError("TaskScope requires an AllowedWindowRegistry.")
        if not isinstance(allowed_windows, Mapping) or not allowed_windows:
            raise CrossAppError("TaskScope requires explicit allowed PID/HWND bindings.")
        copied_windows = dict(allowed_windows)
        for app_id, window_id in copied_windows.items():
            if app_id not in registry.applications:
                raise WindowIdentityError("TaskScope includes an unauthorized application.")
            binding = registry.get_binding(app_id, window_id)
            registry.assert_live(binding)
        if initial_application_id is not None and initial_application_id not in copied_windows:
            raise WindowIdentityError("Initial application is not bound to an allowed window.")
        if secret_vault is not None and not isinstance(secret_vault, SessionVault):
            raise CrossAppError("TaskScope secret storage must be the existing SessionVault.")
        if cancellation is not None and not isinstance(cancellation, CancellationToken):
            raise CrossAppError("TaskScope cancellation must use the V4 CancellationToken.")
        if switch_controller is not None and (
            not isinstance(switch_controller, ApplicationSwitchController)
            or switch_controller.registry is not registry
        ):
            raise CrossAppError("Switch controller must use this exact allowed-window registry.")
        node_apps = dict(node_application_ids or {})
        switch_targets = dict(switch_node_targets or {})
        independent_nodes = frozenset(application_independent_nodes)
        if any(not isinstance(item, str) or not item for item in independent_nodes):
            raise CrossAppError("Application-independent DAG node allowlist is invalid.")
        if postcondition_validator is not None and not callable(postcondition_validator):
            raise CrossAppError("Postcondition validator must be a trusted host callback.")
        for mapping in (node_apps, switch_targets):
            if any(not isinstance(k, str) or not k or not isinstance(v, str) or v not in copied_windows
                   for k, v in mapping.items()):
                raise CrossAppError("DAG node-to-application scope contains an unauthorized mapping.")
        if set(node_apps) & set(switch_targets) or (
            (set(node_apps) | set(switch_targets)) & independent_nodes
        ):
            raise CrossAppError("A DAG node cannot have conflicting application-scope classifications.")
        if plan_digest is not None and not _SHA256_RE.fullmatch(plan_digest):
            raise CrossAppError("Task plan digest is invalid.")
        self._plan_digest = plan_digest
        self._registry_digest: str | None = None
        self.task_id = task_id
        self.workspace = workspace
        self.registry = registry
        self.allowed_windows = MappingProxyType(copied_windows)
        self.allowed_applications = registry.applications
        self.node_application_ids = MappingProxyType(node_apps)
        self.switch_node_targets = MappingProxyType(switch_targets)
        self.application_independent_nodes = independent_nodes
        self.postcondition_validator = postcondition_validator
        self.secret_vault = secret_vault or SessionVault()
        self.cancellation = cancellation or CancellationToken()
        self.switch_controller = switch_controller
        self.cancel_hook = cancel_hook
        self._current_application_id = initial_application_id
        self._current_window_id = copied_windows.get(initial_application_id) if initial_application_id else None
        self._observations: dict[tuple[str, str], ScopedObservation] = {}
        self._postcondition_actions: dict[str, ActionBinding] = {}
        self._secret_refs: dict[str, SecretParamRef] = {}
        self._artifacts: dict[str, ArtifactReference] = {}
        self._checkpoint_state: dict = {}
        self._checkpoint_error: str | None = None
        self._switch_uncertain = False
        self._cancelled_reason: str | None = None
        self._closed = False
        self._lock = threading.RLock()

    @property
    def plan_digest(self) -> str | None:
        with self._lock:
            return self._plan_digest

    def bind_plan(self, plan_digest: str, registry_digest: str) -> None:
        if not _SHA256_RE.fullmatch(plan_digest) or not _SHA256_RE.fullmatch(registry_digest):
            raise CrossAppError("Task plan or registry digest is invalid.")
        with self._lock:
            if self._plan_digest is not None and not hmac.compare_digest(self._plan_digest, plan_digest):
                raise CrossAppError("TaskScope is already bound to a different validated plan.")
            if self._registry_digest is not None and not hmac.compare_digest(self._registry_digest, registry_digest):
                raise CrossAppError("TaskScope is already bound to a different skill registry.")
            self._plan_digest = plan_digest
            self._registry_digest = registry_digest

    @property
    def current_application_id(self) -> str | None:
        with self._lock:
            return self._current_application_id

    @property
    def current_window_id(self) -> str | None:
        with self._lock:
            return self._current_window_id

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled_reason is not None or self.cancellation.cancelled

    @property
    def switch_uncertain(self) -> bool:
        with self._lock:
            return self._switch_uncertain

    @property
    def secret_references(self) -> Mapping[str, SecretParamRef]:
        with self._lock:
            return MappingProxyType(dict(self._secret_refs))

    @property
    def checkpoint_state(self) -> Mapping:
        with self._lock:
            return MappingProxyType(dict(self._checkpoint_state))

    def binding_for_application(self, application_id: str) -> WindowBinding:
        try:
            window_id = self.allowed_windows[application_id]
        except KeyError:
            raise WindowIdentityError("Application is not allowed in this task.") from None
        return self.registry.get_binding(application_id, window_id)

    def check_cancelled(self, external: CancellationToken | None = None) -> None:
        if self.cancelled or (external is not None and external.cancelled):
            raise ExecutionCancelled("Cross-application task cancellation requested.")
        if self.switch_uncertain:
            raise CrossAppError("Application switch outcome is uncertain; user takeover is required.")
        if self._closed:
            raise CrossAppError("TaskScope is closed.")

    def record_observation(self, application_id: str, observation: DesktopObservation) -> ScopedObservation:
        if application_id not in self.allowed_windows:
            raise WindowIdentityError("Observation belongs to an unauthorized application.")
        binding = self.binding_for_application(application_id)
        self.registry.assert_live(binding)
        if (
            not isinstance(observation, DesktopObservation)
            or not observation.is_fresh()
            or not observation.window.matches(binding.identity)
        ):
            raise WindowIdentityError("Observation does not match the allowed application PID/HWND.")
        scoped = ScopedObservation(application_id, binding.window_id, observation)
        with self._lock:
            self._observations[(application_id, binding.window_id)] = scoped
        return scoped

    def latest_observation(self, application_id: str, *, now_monotonic: float | None = None) -> ScopedObservation:
        binding = self.binding_for_application(application_id)
        with self._lock:
            scoped = self._observations.get((application_id, binding.window_id))
        if scoped is None or not scoped.observation.is_fresh(now_monotonic):
            raise CrossAppError("No fresh observation exists for the requested application window.")
        return scoped

    def _set_active_window(
        self, application_id: str, binding: WindowBinding, observation: DesktopObservation,
    ) -> None:
        if application_id not in self.allowed_windows or self.allowed_windows[application_id] != binding.window_id:
            raise WindowIdentityError("Switch result is not bound to the task's exact allowed PID/HWND.")
        scoped = self.record_observation(application_id, observation)
        with self._lock:
            self._current_application_id = application_id
            self._current_window_id = binding.window_id
            self._observations[(application_id, binding.window_id)] = scoped

    def mark_switch_uncertain(self) -> None:
        with self._lock:
            self._switch_uncertain = True
            self._observations.clear()

    def prepare_node(
        self,
        node_id: str,
        *,
        external_cancellation: CancellationToken | None = None,
    ) -> DesktopObservation | None:
        self.check_cancelled(external_cancellation)
        if node_id in self.switch_node_targets:
            if self._current_application_id is None:
                return None
            if self.switch_controller is None:
                raise CrossAppError("Application switch controller is not configured.")
            return self.switch_controller.observe_current(self, self._current_application_id)
        application_id = self.node_application_ids.get(node_id)
        if application_id is None:
            return None
        if application_id != self.current_application_id:
            raise WindowIdentityError("DAG node targets a different application; an explicit switch node is required.")
        if self.switch_controller is None:
            raise CrossAppError("Fresh per-node observations require a configured switch/observation controller.")
        observation = self.switch_controller.observe_current(self, application_id)
        self.check_cancelled(external_cancellation)
        return observation

    def validate_after_node(self, node_id: str) -> None:
        self.check_cancelled()
        if node_id in self.switch_node_targets:
            target = self.switch_node_targets[node_id]
            if self.current_application_id != target:
                raise CrossAppError("Switch skill returned without binding a fresh target observation.")
            self.latest_observation(target)
            return
        target = self.node_application_ids.get(node_id)
        if target is not None:
            if self.current_application_id != target:
                raise WindowIdentityError("Application-bound node changed the active task application.")
            if self.switch_controller is None:
                raise CrossAppError("Fresh post-action observation requires a configured switch controller.")
            try:
                self.switch_controller.observe_current(self, target)
            except Exception:
                self.mark_switch_uncertain()
                raise

    def publish_artifact(
        self, relative_path: str, *, media_type: str = "application/octet-stream",
        sensitive: bool = False,
    ) -> ArtifactReference:
        self.check_cancelled()
        try:
            artifact = self.workspace.describe(relative_path)
        except WorkspaceError:
            raise CrossAppError("Artifact must already exist inside this task workspace.") from None
        reference = ArtifactReference(
            task_id=self.task_id,
            relative_path=artifact.relative_path,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            media_type=media_type,
            sensitive=sensitive,
        )
        with self._lock:
            self._artifacts[reference.relative_path] = reference
        return reference

    def read_artifact_reference(
        self, reference: ArtifactReference | Mapping, *, max_bytes: int | None = None,
    ) -> bytes:
        self.check_cancelled()
        ref = ArtifactReference.from_value(reference)
        if ref.sensitive:
            raise CrossAppError("Sensitive artifact content requires a separately authorized secret sink.")
        ref.validate_workspace(self.workspace)
        try:
            return self.workspace.read_bytes(ref.relative_path, max_bytes=max_bytes)
        except WorkspaceError:
            raise CrossAppError("Artifact could not be safely read from the task workspace.") from None

    def track_secret_reference(self, name: str, reference: SecretParamRef) -> None:
        if not isinstance(name, str) or not _APP_ID_RE.fullmatch(name):
            raise CrossAppError("Secret reference name is invalid.")
        if not isinstance(reference, SecretParamRef):
            raise CrossAppError("Only SessionVault SecretParamRef handles may be attached to a task.")
        with self._lock:
            existing = self._secret_refs.get(name)
            if existing is not None and existing != reference:
                raise CrossAppError("A task secret reference cannot be silently replaced.")
            self._secret_refs[name] = reference

    def store_secret(self, name: str, value: str) -> SecretParamRef:
        self.check_cancelled()
        try:
            reference = self.secret_vault.put(value)
        except Exception as exc:
            raise CrossAppError(f"Secret could not be stored in SessionVault ({type(exc).__name__}).") from None
        self.track_secret_reference(name, reference)
        return reference

    def cancel(self, reason: str = "task_cancelled") -> None:
        with self._lock:
            if self._cancelled_reason is not None:
                return
            self._cancelled_reason = reason[:128] if isinstance(reason, str) else "task_cancelled"
            self._observations.clear()
            self._secret_refs.clear()
        self.cancellation.cancel()
        self.secret_vault.clear()
        if callable(self.cancel_hook):
            try:
                self.cancel_hook(self._cancelled_reason)
            except Exception:
                pass

    def close(self, *, clear_secrets: bool = True) -> None:
        with self._lock:
            self._closed = True
            self._observations.clear()
            if clear_secrets:
                self._secret_refs.clear()
        if clear_secrets:
            self.secret_vault.clear()

    def write_checkpoint(
        self,
        *,
        plan_digest: str,
        registry_digest: str,
        node_rows: Iterable[Mapping],
    ) -> bool:
        """Persist metadata only. Secret handles, params and output values are excluded."""
        if not _SHA256_RE.fullmatch(plan_digest) or not _SHA256_RE.fullmatch(registry_digest):
            raise CrossAppError("Checkpoint digests are invalid.")
        self.bind_plan(plan_digest, registry_digest)
        states = []
        seen = set()
        for row in node_rows:
            if not isinstance(row, Mapping):
                raise CrossAppError("Checkpoint node state is invalid.")
            node_id, state = row.get("node_id"), row.get("state")
            if not isinstance(node_id, str) or not node_id or node_id in seen or not isinstance(state, str):
                raise CrossAppError("Checkpoint node identifiers or states are invalid.")
            seen.add(node_id)
            states.append({
                "node_id": node_id,
                "state": state,
                "attempt": row.get("attempt", 0),
                "error_code": row.get("error_code"),
            })
        payload = {
            "schema_version": 1,
            "task_id": self.task_id,
            "plan_digest": plan_digest,
            "registry_digest": registry_digest,
            "updated_at_utc": datetime.now(timezone.utc).isoformat(),
            "current_application_id": self.current_application_id,
            "current_window_id": self.current_window_id,
            "switch_uncertain": self.switch_uncertain,
            "cancelled": self.cancelled,
            "node_states": states,
            "artifacts": [
                item.to_dict() for item in sorted(self._artifacts.values(), key=lambda ref: ref.relative_path)
                if not item.sensitive
            ],
        }
        data = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        try:
            self.workspace.write_bytes(_CHECKPOINT_PATH, data, overwrite=True)
        except WorkspaceError:
            with self._lock:
                self._checkpoint_error = "checkpoint_write_failed"
            return False
        with self._lock:
            self._checkpoint_state = payload
            self._checkpoint_error = None
        return True

    def load_checkpoint(
        self,
        *,
        plan_digest: str,
        registry_digest: str,
        node_rows: Iterable[Mapping] | None = None,
    ) -> Mapping:
        """Restore only non-secret metadata; old observations are never restored."""
        if not _SHA256_RE.fullmatch(plan_digest) or not _SHA256_RE.fullmatch(registry_digest):
            raise CrossAppError("Checkpoint digests are invalid.")
        self.bind_plan(plan_digest, registry_digest)
        rows = None
        if node_rows is not None:
            try:
                rows = tuple(node_rows)
                if any(not isinstance(row, Mapping) or not isinstance(row.get("node_id"), str)
                       for row in rows):
                    raise ValueError("invalid node rows")
            except Exception:
                raise CrossAppError("Durable node state is malformed; checkpoint reconciliation is unavailable.") from None
        try:
            raw = self.workspace.read_bytes(_CHECKPOINT_PATH, max_bytes=256 * 1024)
            payload = json.loads(raw.decode("utf-8"))
        except WorkspaceError:
            try:
                checkpoint_exists = self.workspace.safe_path(_CHECKPOINT_PATH).exists()
            except WorkspaceError:
                raise CrossAppError("M26 checkpoint path cannot be inspected safely.") from None
            if not checkpoint_exists:
                if rows is not None and any(row.get("state") == "outcome_unknown" for row in rows):
                    raise UnknownDesktopOutcome("A consequential node has an unknown outcome.")
                return MappingProxyType({})
            raise CrossAppError("M26 checkpoint exists but cannot be read safely.") from None
        except Exception:
            raise CrossAppError("M26 checkpoint is missing, unreadable or malformed.") from None
        if (
            not isinstance(payload, dict)
            or payload.get("schema_version") != 1
            or payload.get("task_id") != self.task_id
            or payload.get("plan_digest") != plan_digest
            or payload.get("registry_digest") != registry_digest
        ):
            raise CrossAppError("M26 checkpoint identity or digest does not match this plan.")
        if payload.get("switch_uncertain") is True or payload.get("cancelled") is True:
            raise CrossAppError("Checkpoint records cancellation or an uncertain switch; user takeover is required.")
        saved_nodes = payload.get("node_states")
        if not isinstance(saved_nodes, list):
            raise CrossAppError("M26 checkpoint node states are invalid.")
        saved_by_id = {}
        for item in saved_nodes:
            if not isinstance(item, dict) or not isinstance(item.get("node_id"), str):
                raise CrossAppError("M26 checkpoint contains an invalid node record.")
            if item["node_id"] in saved_by_id:
                raise CrossAppError("M26 checkpoint contains duplicate node records.")
            saved_by_id[item["node_id"]] = item
        if node_rows is not None:
            actual_by_id = {row["node_id"]: row for row in rows}
            if set(actual_by_id) != set(saved_by_id):
                raise CrossAppError("Checkpoint and durable StateStore node sets differ.")
            for node_id, saved in saved_by_id.items():
                actual = actual_by_id[node_id]
                # SQLite StateStore is the authority. It may be one node ahead if
                # the process stopped between its transaction and this metadata write.
                if saved.get("state") == "completed" and actual.get("state") != "completed":
                    raise CrossAppError("Checkpoint claims an uncommitted completed node.")
                if actual.get("state") == "outcome_unknown":
                    raise UnknownDesktopOutcome("A consequential node has an unknown outcome.")
        app_id, window_id = payload.get("current_application_id"), payload.get("current_window_id")
        if app_id is not None:
            if app_id not in self.allowed_windows or self.allowed_windows[app_id] != window_id:
                raise CrossAppError("Checkpoint application/window binding is no longer authorized.")
            self.registry.assert_live(self.binding_for_application(app_id))
        refs = payload.get("artifacts", [])
        if not isinstance(refs, list):
            raise CrossAppError("Checkpoint artifact references are invalid.")
        restored = {}
        for raw_ref in refs:
            ref = ArtifactReference.from_value(raw_ref)
            if ref.sensitive:
                raise CrossAppError("Sensitive artifact metadata must not be restored from a checkpoint.")
            ref.validate_workspace(self.workspace)
            restored[ref.relative_path] = ref
        with self._lock:
            self._artifacts.update(restored)
            self._current_application_id = app_id
            self._current_window_id = window_id
            self._observations.clear()
            self._checkpoint_state = payload
        return MappingProxyType(dict(payload))

    def bind_postcondition_action(self, node_id: str, action_binding: ActionBinding) -> None:
        """Register a typed M25 dispatch binding immediately before a skill's OS action.

        This records identifiers and monotonic metadata only. The host calls it
        after constructing the exact immutable proposal and immediately before
        entering the M25 dispatcher.
        """
        if not isinstance(action_binding, ActionBinding):
            raise CrossAppError("A typed M25 ActionBinding is required.")
        if self.plan_digest is None:
            raise CrossAppError("Bind TaskScope to the validated plan before registering desktop actions.")
        if not isinstance(node_id, str) or not _APP_ID_RE.fullmatch(node_id):
            raise CrossAppError("Action binding node ID is invalid.")
        application_id = self.node_application_ids.get(node_id)
        if application_id is None:
            raise CrossAppError("Only application-bound DAG nodes may bind UI postconditions.")
        self.check_cancelled()
        if self.current_application_id != application_id:
            raise WindowIdentityError("Action binding application is not the active task application.")
        binding = self.binding_for_application(application_id)
        self.registry.assert_live(binding)
        if action_binding.window_id != binding.window_id:
            raise WindowIdentityError("M25 action binding targets another task window.")
        observation = self.latest_observation(application_id).observation
        if (
            action_binding.pre_observation_id != observation.observation_id
            or action_binding.pre_fingerprint != observation.fingerprint
            or action_binding.dispatched_monotonic < observation.observed_monotonic
        ):
            raise UnknownDesktopOutcome("M25 action binding does not use the current pre-action observation.")
        with self._lock:
            previous = self._postcondition_actions.get(node_id)
            if previous is not None and previous != action_binding:
                raise CrossAppError("A DAG node cannot replace its registered action binding.")
        self._persist_postcondition_action(node_id, action_binding)
        with self._lock:
            self._postcondition_actions[node_id] = action_binding

    def _postcondition_action_path(self, node_id: str) -> str:
        name = hashlib.sha256(node_id.encode("utf-8")).hexdigest()
        return f".m26/postcondition_actions/{name}.json"

    @staticmethod
    def _action_binding_to_dict(action_binding: ActionBinding) -> dict:
        return {
            "proposal_id": action_binding.proposal_id,
            "proposal_digest": action_binding.proposal_digest,
            "window_id": action_binding.window_id,
            "pre_observation_id": action_binding.pre_observation_id,
            "pre_fingerprint": action_binding.pre_fingerprint,
            "dispatched_monotonic": action_binding.dispatched_monotonic,
        }

    def _persist_postcondition_action(self, node_id: str, action_binding: ActionBinding) -> None:
        payload = {
            "schema_version": 1,
            "task_id": self.task_id,
            "plan_digest": self.plan_digest,
            "node_id": node_id,
            "action_binding": self._action_binding_to_dict(action_binding),
        }
        data = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        relative_path = self._postcondition_action_path(node_id)
        try:
            try:
                existing = json.loads(self.workspace.read_bytes(relative_path, max_bytes=8192).decode("utf-8"))
            except WorkspaceError:
                self.workspace.write_bytes(relative_path, data, overwrite=False)
                return
            if existing != payload:
                raise CrossAppError("A durable postcondition binding already exists for a different action.")
        except WorkspaceError:
            raise CrossAppError("Could not persist the M26 action-binding recovery record.") from None

    def _restore_postcondition_action(self, node_id: str) -> ActionBinding | None:
        relative_path = self._postcondition_action_path(node_id)
        try:
            try:
                raw = self.workspace.read_bytes(relative_path, max_bytes=8192)
            except WorkspaceError:
                if not self.workspace.safe_path(relative_path).exists():
                    return None
                raise
            payload = json.loads(raw.decode("utf-8"))
            if (
                not isinstance(payload, dict)
                or set(payload) != {"schema_version", "task_id", "plan_digest", "node_id", "action_binding"}
                or payload.get("schema_version") != 1
                or payload.get("task_id") != self.task_id
                or payload.get("plan_digest") != self.plan_digest
                or payload.get("node_id") != node_id
                or not isinstance(payload.get("action_binding"), dict)
                or set(payload["action_binding"]) != {
                    "proposal_id", "proposal_digest", "window_id", "pre_observation_id",
                    "pre_fingerprint", "dispatched_monotonic",
                }
            ):
                raise CrossAppError("Durable M26 action-binding recovery record is invalid.")
            action = ActionBinding(**payload["action_binding"])
            application_id = self.node_application_ids.get(node_id)
            if application_id is None:
                raise CrossAppError("Recovered M25 binding is not associated with an application-bound DAG node.")
            expected = self.binding_for_application(application_id)
            self.registry.assert_live(expected)
            if action.window_id != expected.window_id:
                raise CrossAppError("Recovered M25 binding targets a different process/window instance.")
            with self._lock:
                self._postcondition_actions[node_id] = action
            return action
        except (WorkspaceError, ValueError, TypeError, KeyError, json.JSONDecodeError, CrossAppError):
            raise UnknownDesktopOutcome("M26 action-binding recovery failed closed.") from None

    def reconcile_unknown_action(
        self,
        state_store,
        *,
        evidence: M26PostconditionEvidence,
        human_confirmed: bool,
        note: str,
    ) -> str:
        """Reconcile typed M25 evidence bound to this exact task, plan and DAG action.

        UNKNOWN is never reconcilable. Even VERIFIED/FAILED requires a matching
        pre-dispatch ActionBinding, trusted host validation and a separate human
        confirmation before the durable V4 StateStore transition.
        """
        if not isinstance(human_confirmed, bool) or human_confirmed is not True:
            raise UnknownDesktopOutcome("Unknown desktop outcomes require explicit human confirmation.")
        if not isinstance(evidence, M26PostconditionEvidence):
            raise UnknownDesktopOutcome("Reconciliation requires typed M26PostconditionEvidence.")
        if evidence.task_id != self.task_id or self.plan_digest is None or not hmac.compare_digest(
            evidence.plan_digest, self.plan_digest
        ):
            raise UnknownDesktopOutcome("Postcondition evidence belongs to another task or plan.")
        node_id = evidence.node_id
        action_binding = evidence.action_binding
        postcondition_result = evidence.result
        if postcondition_result.status not in {PostconditionStatus.VERIFIED, PostconditionStatus.FAILED}:
            raise UnknownDesktopOutcome("M25 result is UNKNOWN; automatic or human override is not accepted.")
        if (
            postcondition_result.proposal_id != action_binding.proposal_id
            or postcondition_result.observation_id is None
            or postcondition_result.observation_id == action_binding.pre_observation_id
            or not postcondition_result.condition_id
        ):
            raise UnknownDesktopOutcome("M25 result is not bound to a fresh observation for this action.")
        if self.plan_digest is None:
            raise UnknownDesktopOutcome("TaskScope has not been bound to a validated plan.")
        application_id = self.node_application_ids.get(node_id)
        if application_id is None:
            raise UnknownDesktopOutcome("Reconciliation is restricted to application-bound DAG nodes.")
        expected = self.binding_for_application(application_id)
        self.registry.assert_live(expected)
        if action_binding.window_id != expected.window_id:
            raise UnknownDesktopOutcome("M25 action was dispatched against a different task window.")
        with self._lock:
            registered = self._postcondition_actions.get(node_id)
        if registered is None:
            registered = self._restore_postcondition_action(node_id)
        if registered is None or registered != action_binding:
            raise UnknownDesktopOutcome("No matching pre-dispatch action binding is registered for this DAG node.")
        if not callable(getattr(state_store, "resolve_outcome_unknown", None)):
            raise CrossAppError("A V4 StateStore with human outcome reconciliation is required.")
        if not isinstance(note, str) or not note.strip() or len(note) > 500:
            raise CrossAppError("Human reconciliation note must contain 1–500 characters.")
        if self.postcondition_validator is None:
            raise UnknownDesktopOutcome(
                "A trusted host validator must bind M25 evidence to this exact task, node and action."
            )
        try:
            accepted = self.postcondition_validator(node_id, action_binding, postcondition_result)
        except Exception:
            accepted = False
        if accepted is not True:
            raise UnknownDesktopOutcome("M25 evidence failed trusted host action-binding validation.")
        resolution = (
            "completed" if postcondition_result.status == PostconditionStatus.VERIFIED else "failed"
        )
        reason = postcondition_result.reason_code.value
        state_store.resolve_outcome_unknown(
            self.task_id, node_id, resolution=resolution,
            note=f"M26 {postcondition_result.status.value} via {reason}; "
                 f"observation={postcondition_result.observation_id}; {note.strip()}"[:500],
        )
        with self._lock:
            self._postcondition_actions.pop(node_id, None)
        try:
            self.workspace.delete_artifact(self._postcondition_action_path(node_id))
        except WorkspaceError:
            # Durable state is resolved; a stale metadata-only ledger record is harmless.
            pass
        return resolution


def application_switch_skill_spec() -> SkillSpec:
    """Return the generic switch skill contract to include before registry.freeze()."""
    return SkillSpec(
        name=_APPLICATION_SWITCH_SKILL,
        version=1,
        description="Switch to one task-allowlisted application window and capture fresh UIA evidence.",
        params=(ParamSpec("application_id", ValueType.STRING, max_length=96),),
        outputs=(OutputSpec("observation_id", ValueType.STRING),),
        base_risk=RiskLevel.L2_CONFIRM,
        side_effect=SideEffect.UI_INPUT,
        idempotent=False,
        timeout_s=20,
    )


def register_application_switch_binding(registry, runtime, controller: ApplicationSwitchController) -> None:
    """Register the trusted switch adapter; the V4 Executor still performs approval."""
    if not isinstance(controller, ApplicationSwitchController):
        raise CrossAppError("A trusted ApplicationSwitchController is required.")
    try:
        spec = registry.get(_APPLICATION_SWITCH_SKILL)
    except Exception:
        raise CrossAppError("Include application_switch_skill_spec() before freezing the registry.") from None
    if (
        spec.side_effect != SideEffect.UI_INPUT
        or spec.idempotent is not False
        or spec.base_risk < RiskLevel.L2_CONFIRM
        or tuple((item.name, item.value_type) for item in spec.params) != (("application_id", ValueType.STRING),)
        or tuple((item.name, item.value_type) for item in spec.outputs) != (("observation_id", ValueType.STRING),)
    ):
        raise CrossAppError("Registered switch skill does not match the M26 approval and schema contract.")

    def execute(context: ExecutionContext, params: Mapping):
        if not isinstance(context.task_scope, TaskScope):
            raise CrossAppError("Switch skill requires the active TaskScope.")
        observation = controller.switch(context, params["application_id"])
        return {"observation_id": observation.observation_id}

    def verify(context: ExecutionContext, params: Mapping, outputs: Mapping) -> bool:
        try:
            latest = context.task_scope.latest_observation(params["application_id"])
            return (
                latest.observation.observation_id == outputs["observation_id"]
                and latest.observation.is_fresh()
            )
        except Exception:
            return False

    runtime.register(
        _APPLICATION_SWITCH_SKILL, spec.version,
        execute=execute, verify=verify,
    )


def validate_cross_app_plan(validated_plan: ValidatedPlan, registry, scope: TaskScope) -> None:
    """Validate app scopes, explicit switch dependencies and V4 typed DAG dataflow."""
    if not isinstance(validated_plan, ValidatedPlan) or not isinstance(scope, TaskScope):
        raise CrossAppError("A validated V4 plan and TaskScope are required.")
    if not getattr(registry, "frozen", False):
        raise CrossAppError("Cross-application DAG validation requires a frozen SkillRegistry.")
    nodes = tuple(validated_plan.ordered_nodes)
    by_id = {node.node_id: node for node in nodes}
    if len(by_id) != len(nodes) or not nodes:
        raise CrossAppError("Validated plan contains duplicate or missing DAG node IDs.")
    mapped = set(scope.node_application_ids)
    switches = set(scope.switch_node_targets)
    independent = set(scope.application_independent_nodes)
    if (mapped | switches | independent) != set(by_id):
        raise CrossAppError(
            "Every DAG node must be explicitly classified as application-bound, a switch, or application-independent."
        )
    if mapped & switches or (mapped | switches) & independent:
        raise CrossAppError("DAG node application classifications overlap.")
    ancestors: dict[str, set[str]] = {}
    latest_switch_for: dict[str, str] = {}
    active_app = scope.current_application_id
    for node in nodes:
        node_ancestors = set()
        for dependency in node.depends_on:
            if dependency not in by_id or dependency not in ancestors:
                raise CrossAppError("DAG dependency is missing or not topologically ordered.")
            node_ancestors.add(dependency)
            node_ancestors.update(ancestors[dependency])
        ancestors[node.node_id] = node_ancestors
        spec = registry.get(node.skill_name)
        param_specs = {item.name: item for item in spec.params}
        if set(node.params) - set(param_specs):
            raise CrossAppError("DAG node supplies an undeclared input parameter.")
        for param_name, value in node.params.items():
            if not isinstance(value, ParamRef):
                continue
            if value.from_node not in node_ancestors:
                raise CrossAppError("Cross-app dataflow reference must target a declared DAG dependency.")
            source_node = by_id[value.from_node]
            source_spec = registry.get(source_node.skill_name)
            source_output = next((item for item in source_spec.outputs if item.name == value.output_name), None)
            target_param = param_specs[param_name]
            if source_output is None or source_output.value_type != target_param.value_type:
                raise CrossAppError("Cross-app DAG dependency violates its declared input/output type schema.")
            if source_output.sensitive and not target_param.sensitive:
                raise CrossAppError("Sensitive output cannot flow into a non-sensitive cross-app input.")
        if node.node_id in scope.switch_node_targets:
            target_app = scope.switch_node_targets[node.node_id]
            target_param = node.params.get("application_id")
            if (
                node.skill_name != _APPLICATION_SWITCH_SKILL
                or target_param != target_app
                or spec.side_effect != SideEffect.UI_INPUT
                or spec.idempotent is not False
                or spec.base_risk < RiskLevel.L2_CONFIRM
            ):
                raise CrossAppError("Application change must be an explicit, non-idempotent, PolicyGate-approved switch node.")
            active_app = target_app
            latest_switch_for[target_app] = node.node_id
            continue
        required_app = scope.node_application_ids.get(node.node_id)
        if required_app is None:
            continue
        if active_app != required_app:
            raise WindowIdentityError("Application-bound DAG node is out of scope; add an explicit switch node.")
        required_switch = latest_switch_for.get(required_app)
        if required_switch is not None and required_switch not in node_ancestors:
            raise CrossAppError("Cross-application action must depend on the exact switch node that selected its window.")


__all__ = [
    "AllowedWindowRegistry", "ApplicationIdentity", "ApplicationSwitchController",
    "ArtifactReference", "CrossAppError", "M26PostconditionEvidence", "ScopedObservation", "TaskScope",
    "UnknownDesktopOutcome", "WindowBinding", "WindowCandidate", "WindowIdentityError",
    "application_switch_skill_spec", "register_application_switch_binding",
    "validate_cross_app_plan",
]
