"""Versioned, immutable data contracts for the Skyfall V4 planner.

Contracts intentionally depend only on the Python standard library. Runtime
callables (such as risk_fn) stay in process and are never serialized.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum, Enum
from typing import Any, Callable, Mapping


class RiskLevel(IntEnum):
    L1_AUTO = 1
    L2_CONFIRM = 2
    L3_EXPLICIT = 3
    L4_NEVER = 4


class SideEffect(str, Enum):
    NONE = "none"
    WORKSPACE_WRITE = "workspace_write"
    EXTERNAL_WRITE = "external_write"
    UI_INPUT = "ui_input"
    PROCESS_EXEC = "process_exec"
    NETWORK = "network"


class ValueType(str, Enum):
    STRING = "string"
    INTEGER = "integer"
    NUMBER = "number"
    BOOLEAN = "boolean"
    PATH = "path"
    ARTIFACT = "artifact"
    ARTIFACT_REF = "artifact_ref"
    JSON = "json"


@dataclass(frozen=True)
class ParamRef:
    """Reference to a named output of a dependency node."""
    from_node: str
    output_name: str


@dataclass(frozen=True)
class ParamSpec:
    name: str
    value_type: ValueType
    required: bool = True
    description: str = ""
    max_length: int | None = None
    minimum: int | float | None = None
    maximum: int | float | None = None
    choices: tuple[str, ...] = ()
    sensitive: bool = False


@dataclass(frozen=True)
class OutputSpec:
    name: str
    value_type: ValueType
    description: str = ""
    # None conservatively inherits taint from every consumed input parameter.
    # A tuple narrows propagation to explicitly declared source parameters.
    taint_from_params: tuple[str, ...] | None = None
    # Mark outputs that may contain private user data, even when not untrusted.
    sensitive: bool = False


RiskFunction = Callable[[Mapping[str, Any]], RiskLevel]


@dataclass(frozen=True)
class SkillSpec:
    name: str
    version: int
    description: str
    params: tuple[ParamSpec, ...] = ()
    outputs: tuple[OutputSpec, ...] = ()
    base_risk: RiskLevel = RiskLevel.L2_CONFIRM
    side_effect: SideEffect = SideEffect.NONE
    idempotent: bool = True
    reads_untrusted: bool = False
    uses_network: bool = False
    timeout_s: int = 30
    risk_policy_id: str = "static"
    risk_policy_version: int = 1
    risk_fn: RiskFunction | None = field(default=None, compare=False, repr=False)
    requires_gpu: bool = False
    # True only for inbound/read-only network skills; outbound network remains a taint sink.
    network_read_only: bool = False
    # Conservative declared GPU reservation in MiB; required for GPU-bound skills.
    gpu_memory_mb: int = 0


@dataclass(frozen=True)
class TaskNode:
    node_id: str
    skill_name: str
    params: Mapping[str, Any]
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class Plan:
    version: int
    objective: str
    nodes: tuple[TaskNode, ...]


@dataclass(frozen=True)
class ValidatedPlan:
    plan: Plan
    ordered_nodes: tuple[TaskNode, ...]
    digest: str
    registry_digest: str
