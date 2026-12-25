"""Shared contracts for trusted V4 skill adapters.

Skill adapters may use this module, but must not import the planner, policy
engine, executor, or another skill adapter.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import threading
from typing import Any, Callable, Mapping

from ..contracts import SideEffect
from ..workspace import Workspace
from ..secret_vault import SecretParamRef, SecretSinkCapability, SecretVaultError


class SkillBindingError(RuntimeError):
    """A runtime skill adapter is missing or incompatible with its contract."""


class ExecutionCancelled(RuntimeError):
    """Cooperative cancellation requested for one task."""


class CancellationToken:
    """Independent cooperative cancellation signal for one plan execution."""

    def __init__(self):
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def check(self) -> None:
        if self._event.is_set():
            raise ExecutionCancelled("Task cancellation requested.")

    def wait(self, timeout: float | None = None) -> bool:
        return self._event.wait(timeout)


@dataclass(frozen=True)
class ExecutionContext:
    plan_id: str
    node_id: str
    workspace: Workspace
    cancellation: CancellationToken
    policy_receipt: object
    gpu_lease: object | None = None
    secret_vault: object | None = field(default=None, repr=False)
    secret_inputs: Mapping[str, SecretParamRef] = field(default_factory=dict, repr=False)
    secret_sink: str | None = field(default=None, repr=False)
    secret_capability: SecretSinkCapability | None = field(default=None, repr=False)
    task_scope: object | None = field(default=None, repr=False)
    scoped_observation: object | None = field(default=None, repr=False)
    window_identity: object | None = field(default=None, repr=False)

    def check_cancelled(self) -> None:
        self.cancellation.check()
        if self.task_scope is not None:
            self.task_scope.check_cancelled(self.cancellation)

    def bind_postcondition_action(self, action_binding: object) -> None:
        """Bind a typed M25 proposal immediately before its desktop dispatch."""
        if self.task_scope is None:
            raise SkillBindingError("M25 action binding requires an active M26 TaskScope.")
        try:
            self.task_scope.bind_postcondition_action(self.node_id, action_binding)
        except Exception as exc:
            raise SkillBindingError(
                f"M25 action binding was rejected by TaskScope ({type(exc).__name__})."
            ) from None

    def read_artifact_reference(self, reference, *, max_bytes: int | None = None) -> bytes:
        """Read a typed task artifact through the active TaskScope boundary."""
        if self.task_scope is None:
            raise SkillBindingError("Task-scoped artifact access is unavailable in this execution.")
        try:
            return self.task_scope.read_artifact_reference(reference, max_bytes=max_bytes)
        except Exception:
            raise SkillBindingError("Task artifact reference is invalid, stale or out of scope.") from None

    def read_sensitive_param(self, name: str) -> Any:
        """Read one declared sensitive input through this skill's scoped capability.

        The vault returns a transient decoded copy. Python cannot guarantee
        zeroization of that copy; skill adapters must keep its lifetime narrow.
        """
        if (
            not isinstance(name, str) or name not in self.secret_inputs
            or self.secret_vault is None
            or not isinstance(self.secret_sink, str)
            or not isinstance(self.secret_capability, SecretSinkCapability)
        ):
            raise SkillBindingError("Sensitive skill input is not available through this execution context.")
        reference = self.secret_inputs[name]
        if not isinstance(reference, SecretParamRef):
            raise SkillBindingError("Sensitive skill input reference is invalid.")
        try:
            payload = self.secret_vault.peek_for_local_sink(
                reference,
                caller_skill=self.secret_sink,
                capability=self.secret_capability,
            )
            return json.loads(payload)
        except (SecretVaultError, TypeError, ValueError):
            raise SkillBindingError("Sensitive skill input is missing, expired or invalid.") from None


@dataclass(frozen=True)
class SkillBinding:
    name: str
    version: int
    execute: Callable[[ExecutionContext, Mapping[str, Any]], Mapping[str, Any]]
    verify: Callable[[ExecutionContext, Mapping[str, Any], Mapping[str, Any]], bool] | None


class SkillRuntimeRegistry:
    """Maps frozen SkillSpecs to trusted Python implementations."""

    def __init__(self, contract_registry):
        from ..registry import SkillRegistry
        if not isinstance(contract_registry, SkillRegistry) or not contract_registry.frozen:
            raise SkillBindingError("Runtime bindings require a frozen SkillRegistry.")
        self.contract_registry = contract_registry
        self._bindings: dict[str, SkillBinding] = {}
        self._frozen = False

    def register(
        self,
        name: str,
        version: int,
        *,
        execute: Callable[[ExecutionContext, Mapping[str, Any]], Mapping[str, Any]],
        verify: Callable[[ExecutionContext, Mapping[str, Any], Mapping[str, Any]], bool] | None = None,
    ) -> None:
        if self._frozen:
            raise SkillBindingError("Runtime skill registry is frozen.")
        spec = self.contract_registry.get(name)
        if type(version) is not int or version != spec.version:
            raise SkillBindingError(f"Runtime version does not match SkillSpec for {name}.")
        if not callable(execute):
            raise SkillBindingError(f"Skill {name} requires a callable execute implementation.")
        if verify is not None and not callable(verify):
            raise SkillBindingError(f"Skill {name} verifier must be callable.")
        if spec.side_effect != SideEffect.NONE and verify is None:
            raise SkillBindingError(f"Side-effecting skill {name} requires a post-condition verifier.")
        if name in self._bindings:
            raise SkillBindingError(f"Duplicate runtime binding: {name}")
        self._bindings[name] = SkillBinding(name, version, execute, verify)

    def freeze(self) -> None:
        self._frozen = True

    @property
    def frozen(self) -> bool:
        return self._frozen

    def get(self, name: str) -> SkillBinding:
        if not self._frozen:
            raise SkillBindingError("Freeze runtime bindings before execution.")
        try:
            binding = self._bindings[name]
        except KeyError:
            raise SkillBindingError(f"No runtime implementation registered for skill {name}.") from None
        spec = self.contract_registry.get(name)
        if binding.version != spec.version:
            raise SkillBindingError(f"Runtime skill version drift detected for {name}.")
        return binding
