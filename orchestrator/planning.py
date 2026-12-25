"""Strict, side-effect-free parser and validator for proposed task plans."""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Any
from collections.abc import Mapping

from .contracts import (
    ParamRef, Plan, RiskLevel, TaskNode, ValidatedPlan, ValueType,
)
from .registry import RegistryError, SkillRegistry


MAX_PLAN_BYTES = 64 * 1024
MAX_JSON_DEPTH = 16
MAX_NODES = 8
MAX_OBJECTIVE_CHARS = 500
MAX_NODE_ID_CHARS = 32
MAX_VALUE_CHARS = 16 * 1024
_NODE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_FORBIDDEN_KEYS = frozenset({
    "risk", "risk_level", "permission", "permission_level", "approved", "approval",
    "status", "execution_layer", "verified", "verification", "policy_receipt",
    "authorization", "authorized", "override", "shell", "shell_command",
    "command_line", "raw_command", "execute_command",
})
_WINDOWS_RESERVED = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


class PlanValidationError(ValueError):
    """A proposed plan is malformed, unsafe, or incompatible with the registry."""


def _pairs_no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PlanValidationError(f"Duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _reject_constant(value):
    raise PlanValidationError(f"Non-finite JSON number is prohibited: {value}")


def _walk_json(value: Any, depth: int = 0) -> None:
    if depth > MAX_JSON_DEPTH:
        raise PlanValidationError(f"JSON nesting exceeds {MAX_JSON_DEPTH} levels.")
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise PlanValidationError("JSON object keys must be strings.")
            normalized = key.casefold().replace("-", "_")
            if normalized in _FORBIDDEN_KEYS:
                raise PlanValidationError(f"Plan contains a reserved authority field: {key!r}")
            _walk_json(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _walk_json(child, depth + 1)
    elif isinstance(value, float) and not math.isfinite(value):
        raise PlanValidationError("Non-finite numbers are prohibited.")
    elif isinstance(value, str) and len(value) > MAX_VALUE_CHARS:
        raise PlanValidationError("A plan string exceeds the per-value size limit.")


def _parse_json(raw: str | bytes) -> dict:
    if isinstance(raw, bytes):
        if len(raw) > MAX_PLAN_BYTES:
            raise PlanValidationError("Plan JSON exceeds the 64 KiB limit.")
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise PlanValidationError("Plan JSON must be UTF-8.") from None
    if not isinstance(raw, str):
        raise PlanValidationError("Plan input must be UTF-8 text or bytes.")
    if len(raw.encode("utf-8")) > MAX_PLAN_BYTES:
        raise PlanValidationError("Plan JSON exceeds the 64 KiB limit.")
    try:
        parsed = json.loads(raw, object_pairs_hook=_pairs_no_duplicates, parse_constant=_reject_constant)
    except PlanValidationError:
        raise
    except (json.JSONDecodeError, RecursionError, UnicodeError) as exc:
        raise PlanValidationError(f"Malformed plan JSON ({type(exc).__name__}).") from None
    if not isinstance(parsed, dict):
        raise PlanValidationError("Plan root must be a JSON object.")
    _walk_json(parsed)
    return parsed


def _workspace_relative_path(value: str) -> bool:
    if not value or value.startswith(("/", "\\")) or "\\\\" in value:
        return False
    win = PureWindowsPath(value)
    posix = PurePosixPath(value)
    if win.is_absolute() or win.drive or posix.is_absolute():
        return False
    parts = list(win.parts) + list(posix.parts)
    for part in parts:
        if part in {"", ".", ".."} or part.endswith((".", " ")):
            return False
        if ":" in part:
            return False
        stem = part.split(".", 1)[0].upper()
        if stem in _WINDOWS_RESERVED:
            return False
    return True


def _type_matches(value: Any, expected: ValueType) -> bool:
    if expected in {ValueType.STRING, ValueType.ARTIFACT}:
        return isinstance(value, str)
    if expected == ValueType.ARTIFACT_REF:
        return (
            isinstance(value, dict)
            and set(value) == {
                "task_id", "relative_path", "sha256",
                "size_bytes", "media_type", "sensitive",
            }
            and isinstance(value.get("task_id"), str)
            and isinstance(value.get("relative_path"), str)
            and isinstance(value.get("sha256"), str)
            and len(value["sha256"]) == 64
            and type(value.get("size_bytes")) is int
            and value["size_bytes"] >= 0
            and isinstance(value.get("media_type"), str)
            and type(value.get("sensitive")) is bool
        )
    if expected == ValueType.PATH:
        return isinstance(value, str) and _workspace_relative_path(value)
    if expected == ValueType.INTEGER:
        return type(value) is int
    if expected == ValueType.NUMBER:
        return type(value) in (int, float) and math.isfinite(value)
    if expected == ValueType.BOOLEAN:
        return type(value) is bool
    if expected == ValueType.JSON:
        return isinstance(value, (dict, list, str, int, float, bool)) or value is None
    return False


def _compatible(source: ValueType, target: ValueType) -> bool:
    if source == target:
        return True
    return source == ValueType.INTEGER and target == ValueType.NUMBER


def _param_ref(value: Any):
    if not isinstance(value, dict) or "$ref" not in value:
        return value
    if set(value) != {"$ref"} or not isinstance(value["$ref"], dict):
        raise PlanValidationError("A ParamRef must be exactly {\\\"$ref\\\":{\\\"node\\\":...,\\\"output\\\":...}}.")
    body = value["$ref"]
    if set(body) != {"node", "output"} or not all(isinstance(body[k], str) for k in ("node", "output")):
        raise PlanValidationError("A ParamRef requires string node and output names.")
    return ParamRef(body["node"], body["output"])


def _freeze_json(value: Any):
    """Deep-copy JSON-shaped data into immutable containers before returning a plan."""
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze_json(child) for key, child in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_json(child) for child in value)
    return value


def _canonical_value(value: Any):
    if isinstance(value, ParamRef):
        return {"$ref": {"node": value.from_node, "output": value.output_name}}
    if isinstance(value, Mapping):
        return {key: _canonical_value(child) for key, child in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [_canonical_value(child) for child in value]
    return value


def _topological(nodes: tuple[TaskNode, ...]) -> tuple[TaskNode, ...]:
    by_id = {node.node_id: node for node in nodes}
    order_index = {node.node_id: i for i, node in enumerate(nodes)}
    indegree = {node.node_id: len(node.depends_on) for node in nodes}
    dependents = {node.node_id: [] for node in nodes}
    for node in nodes:
        for dependency in node.depends_on:
            if dependency not in by_id:
                raise PlanValidationError(f"Node {node.node_id!r} depends on missing node {dependency!r}.")
            if dependency == node.node_id:
                raise PlanValidationError(f"Node {node.node_id!r} cannot depend on itself.")
            dependents[dependency].append(node.node_id)
    ready = sorted((node_id for node_id, degree in indegree.items() if degree == 0), key=order_index.get)
    ordered = []
    while ready:
        node_id = ready.pop(0)
        ordered.append(by_id[node_id])
        for child in dependents[node_id]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
                ready.sort(key=order_index.get)
    if len(ordered) != len(nodes):
        raise PlanValidationError("Plan dependency graph contains a cycle.")
    return tuple(ordered)


def validate_plan_json(raw: str | bytes, registry: SkillRegistry) -> ValidatedPlan:
    """Parse and validate a proposed plan. Never imports or executes a skill."""
    if not isinstance(registry, SkillRegistry) or not registry.frozen:
        raise PlanValidationError("A frozen skill registry is required.")
    data = _parse_json(raw)
    unknown_root_fields = set(data) - {"version", "objective", "nodes"}
    if unknown_root_fields:
        raise PlanValidationError(f"Unknown plan field(s): {sorted(unknown_root_fields)}")
    if "version" not in data or "nodes" not in data:
        raise PlanValidationError("Plan must contain version and nodes.")
    if type(data["version"]) is not int or data["version"] != 1:
        raise PlanValidationError("Unsupported plan version; expected integer 1.")
    objective = data.get("objective", "")
    if not isinstance(objective, str) or len(objective) > MAX_OBJECTIVE_CHARS:
        raise PlanValidationError("Plan objective must be a string of at most 500 characters.")
    raw_nodes = data["nodes"]
    if not isinstance(raw_nodes, list) or not 1 <= len(raw_nodes) <= MAX_NODES:
        raise PlanValidationError(f"A plan must contain between 1 and {MAX_NODES} nodes.")

    nodes = []
    ids = set()
    for raw_node in raw_nodes:
        if not isinstance(raw_node, dict):
            raise PlanValidationError("Every plan node must be an object.")
        if set(raw_node) - {"id", "skill", "params", "depends_on"}:
            raise PlanValidationError(f"Node has unknown fields: {sorted(set(raw_node) - {'id', 'skill', 'params', 'depends_on'})}")
        if not {"id", "skill"} <= set(raw_node):
            raise PlanValidationError("Each node requires id and skill.")
        node_id, skill_name = raw_node["id"], raw_node["skill"]
        if not isinstance(node_id, str) or not _NODE_ID_RE.fullmatch(node_id):
            raise PlanValidationError("Node IDs must be 1–32 lowercase letters/digits/underscores and start with a letter.")
        if node_id in ids:
            raise PlanValidationError(f"Duplicate node ID: {node_id}")
        ids.add(node_id)
        if not isinstance(skill_name, str):
            raise PlanValidationError("Skill name must be a string.")
        try:
            spec = registry.get(skill_name)
        except RegistryError as exc:
            raise PlanValidationError(str(exc)) from None

        raw_params = raw_node.get("params", {})
        if not isinstance(raw_params, dict):
            raise PlanValidationError(f"Parameters for {node_id} must be an object.")
        param_specs = {param.name: param for param in spec.params}
        unknown_params = set(raw_params) - set(param_specs)
        if unknown_params:
            raise PlanValidationError(f"Unknown parameter(s) for {skill_name}: {sorted(unknown_params)}")
        missing = [p.name for p in spec.params if p.required and p.name not in raw_params]
        if missing:
            raise PlanValidationError(f"Missing required parameter(s) for {skill_name}: {sorted(missing)}")

        params = {}
        for name, raw_value in raw_params.items():
            param_spec = param_specs[name]
            value = _param_ref(raw_value)
            if isinstance(value, ParamRef):
                params[name] = value
                continue
            if not _type_matches(value, param_spec.value_type):
                raise PlanValidationError(
                    f"Parameter {skill_name}.{name} must have type {param_spec.value_type.value}."
                )
            if isinstance(value, str) and param_spec.max_length is not None and len(value) > param_spec.max_length:
                raise PlanValidationError(f"Parameter {skill_name}.{name} exceeds {param_spec.max_length} characters.")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                if param_spec.minimum is not None and value < param_spec.minimum:
                    raise PlanValidationError(f"Parameter {skill_name}.{name} is below its minimum.")
                if param_spec.maximum is not None and value > param_spec.maximum:
                    raise PlanValidationError(f"Parameter {skill_name}.{name} exceeds its maximum.")
            if param_spec.choices and value not in param_spec.choices:
                raise PlanValidationError(f"Parameter {skill_name}.{name} is not an allowed choice.")
            params[name] = _freeze_json(value)

        deps = raw_node.get("depends_on", [])
        if not isinstance(deps, list) or any(not isinstance(dep, str) for dep in deps):
            raise PlanValidationError(f"depends_on for {node_id} must be a list of node IDs.")
        if len(deps) != len(set(deps)):
            raise PlanValidationError(f"Node {node_id} contains duplicate dependencies.")
        nodes.append(TaskNode(node_id, skill_name, MappingProxyType(params), tuple(deps)))

    plan = Plan(1, objective, tuple(nodes))
    ordered = _topological(plan.nodes)
    specs = {node.node_id: registry.get(node.skill_name) for node in plan.nodes}
    for node in plan.nodes:
        spec = specs[node.node_id]
        for param_name, value in node.params.items():
            if not isinstance(value, ParamRef):
                continue
            if value.from_node not in node.depends_on:
                raise PlanValidationError(
                    f"ParamRef {node.node_id}.{param_name} must reference a declared dependency."
                )
            source_spec = specs.get(value.from_node)
            if source_spec is None:
                raise PlanValidationError(f"ParamRef references missing node {value.from_node!r}.")
            outputs = {output.name: output for output in source_spec.outputs}
            if value.output_name not in outputs:
                raise PlanValidationError(
                    f"Node {value.from_node!r} does not declare output {value.output_name!r}."
                )
            target_param = next(p for p in spec.params if p.name == param_name)
            if not _compatible(outputs[value.output_name].value_type, target_param.value_type):
                raise PlanValidationError(
                    f"ParamRef type mismatch for {node.node_id}.{param_name}: "
                    f"{outputs[value.output_name].value_type.value} -> {target_param.value_type.value}."
                )

    registry_digest = registry.digest
    digest_payload = {
        "registry_digest": registry_digest,
        "plan": {
            "version": plan.version,
            "objective": plan.objective,
            "nodes": [
                {
                    "id": node.node_id,
                    "skill": node.skill_name,
                    "params": _canonical_value(dict(node.params)),
                    "depends_on": list(node.depends_on),
                }
                for node in plan.nodes
            ],
        },
    }
    encoded = json.dumps(digest_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return ValidatedPlan(plan, ordered, digest, registry_digest)
