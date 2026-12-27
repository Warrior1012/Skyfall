"""Frozen skill registry with a stable, versioned schema digest."""
from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Iterable

from .contracts import (
    OutputSpec, ParamSpec, RiskLevel, SideEffect, SkillSpec, ValueType,
)


_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
_POLICY_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,79}$")


class RegistryError(ValueError):
    pass


def _spec_payload(spec: SkillSpec) -> dict:
    # Include risk-policy identity/version, never the Python callable object.
    return {
        "name": spec.name,
        "version": spec.version,
        "description": spec.description,
        "params": [
            {
                "name": p.name,
                "type": p.value_type.value,
                "required": p.required,
                "description": p.description,
                "max_length": p.max_length,
                "minimum": p.minimum,
                "maximum": p.maximum,
                "choices": list(p.choices),
                "sensitive": p.sensitive,
            }
            for p in sorted(spec.params, key=lambda x: x.name)
        ],
        "outputs": [
            {
                "name": o.name,
                "type": o.value_type.value,
                "description": o.description,
                "taint_from_params": list(o.taint_from_params) if o.taint_from_params is not None else None,
                "sensitive": o.sensitive,
            }
            for o in sorted(spec.outputs, key=lambda x: x.name)
        ],
        "base_risk": int(spec.base_risk),
        "side_effect": spec.side_effect.value,
        "idempotent": spec.idempotent,
        "reads_untrusted": spec.reads_untrusted,
        "uses_network": spec.uses_network,
        "timeout_s": spec.timeout_s,
        "risk_policy_id": spec.risk_policy_id,
        "risk_policy_version": spec.risk_policy_version,
        "requires_gpu": spec.requires_gpu,
        "gpu_memory_mb": spec.gpu_memory_mb,
        "network_read_only": spec.network_read_only,
    }


class SkillRegistry:
    """Mutable during startup registration, permanently immutable after freeze()."""

    def __init__(self, skills: Iterable[SkillSpec] = ()):
        self._skills: dict[str, SkillSpec] = {}
        self._frozen = False
        self._digest: str | None = None
        for skill in skills:
            if isinstance(skill, SkillSpec) and skill.requires_gpu:
                if type(skill.gpu_memory_mb) is not int or skill.gpu_memory_mb < 128:
                    raise RegistryError("GPU-bound skills must declare a reservation of at least 128 MiB.")
            self.register(skill)

    def register(self, spec: SkillSpec) -> None:
        if self._frozen:
            raise RegistryError("Skill registry is frozen.")
        if not isinstance(spec, SkillSpec):
            raise RegistryError("Only SkillSpec instances can be registered.")
        if not isinstance(spec.base_risk, RiskLevel):
            raise RegistryError("base_risk must be a RiskLevel.")
        if not isinstance(spec.side_effect, SideEffect):
            raise RegistryError("side_effect must be a SideEffect.")
        if type(spec.idempotent) is not bool or type(spec.reads_untrusted) is not bool:
            raise RegistryError("Skill safety flags must be booleans.")
        if type(spec.uses_network) is not bool or type(spec.requires_gpu) is not bool:
            raise RegistryError("Skill capability flags must be booleans.")
        if type(spec.gpu_memory_mb) is not int or spec.gpu_memory_mb < 0:
            raise RegistryError("GPU memory reservation must be a non-negative integer.")
        if spec.requires_gpu is True and (type(spec.gpu_memory_mb) is not int or spec.gpu_memory_mb < 128):
            raise RegistryError("GPU-bound skills must reserve at least 128 MiB.")
        if not spec.requires_gpu and spec.gpu_memory_mb != 0:
            raise RegistryError("Non-GPU skills cannot declare a GPU memory reservation.")
        if not isinstance(spec.name, str) or not _NAME_RE.fullmatch(spec.name):
            raise RegistryError(f"Invalid skill name: {spec.name!r}")
        if type(spec.version) is not int or spec.version < 1:
            raise RegistryError("Skill version must be a positive integer.")
        if type(spec.timeout_s) is not int or not 1 <= spec.timeout_s <= 3600:
            raise RegistryError("Skill timeout must be between 1 and 3600 seconds.")
        if type(spec.risk_policy_version) is not int or spec.risk_policy_version < 1:
            raise RegistryError("Risk policy version must be a positive integer.")
        if spec.risk_fn is not None and spec.risk_policy_id == "static":
            raise RegistryError("Dynamic risk functions require an explicit stable risk_policy_id.")
        if not isinstance(spec.risk_policy_id, str) or not _POLICY_ID_RE.fullmatch(spec.risk_policy_id):
            raise RegistryError("Risk policy ID must be a stable 1–80 character identifier.")
        if spec.risk_fn is not None and not callable(spec.risk_fn):
            raise RegistryError("risk_fn must be callable when supplied.")
        if not isinstance(spec.description, str) or len(spec.description) > 1000:
            raise RegistryError("Skill description must be a string of at most 1000 characters.")
        if spec.name in self._skills:
            raise RegistryError(f"Duplicate skill registration: {spec.name}")
        if not isinstance(spec.params, tuple) or not isinstance(spec.outputs, tuple):
            raise RegistryError("Skill params and outputs must be immutable tuples.")
        for param in spec.params:
            if not isinstance(param, ParamSpec) or not isinstance(param.value_type, ValueType):
                raise RegistryError("Every skill parameter must be a ParamSpec with a ValueType.")
            if type(param.required) is not bool:
                raise RegistryError(f"Parameter {param.name!r} required must be a boolean.")
            if type(param.sensitive) is not bool:
                raise RegistryError(f"Parameter {param.name!r} sensitive must be a boolean.")
            if param.max_length is not None and (type(param.max_length) is not int or param.max_length < 1):
                raise RegistryError(f"Parameter {param.name!r} max_length must be a positive integer.")
            for bound in (param.minimum, param.maximum):
                if bound is not None and (type(bound) not in (int, float) or not math.isfinite(bound)):
                    raise RegistryError(f"Parameter {param.name!r} numeric bounds must be finite numbers.")
            if param.minimum is not None and param.maximum is not None and param.minimum > param.maximum:
                raise RegistryError(f"Parameter {param.name!r} minimum exceeds maximum.")
            if not isinstance(param.choices, tuple) or any(not isinstance(choice, str) for choice in param.choices):
                raise RegistryError(f"Parameter {param.name!r} choices must be a tuple of strings.")
        for output in spec.outputs:
            if not isinstance(output, OutputSpec) or not isinstance(output.value_type, ValueType):
                raise RegistryError("Every skill output must be an OutputSpec with a ValueType.")
            if type(output.sensitive) is not bool:
                raise RegistryError("Output sensitive flag must be a boolean.")
            if output.taint_from_params is not None and (
                not isinstance(output.taint_from_params, tuple)
                or any(not isinstance(name, str) for name in output.taint_from_params)
            ):
                raise RegistryError("Output taint sources must be None or a tuple of parameter names.")
        param_names = [p.name for p in spec.params]
        output_names = [o.name for o in spec.outputs]
        for output in spec.outputs:
            if output.taint_from_params is not None and (
                len(output.taint_from_params) != len(set(output.taint_from_params))
                or not set(output.taint_from_params) <= set(param_names)
            ):
                raise RegistryError(f"Output {output.name!r} references unknown or duplicate taint sources.")
        if len(param_names) != len(set(param_names)):
            raise RegistryError(f"Duplicate parameter in skill {spec.name}.")
        if len(output_names) != len(set(output_names)):
            raise RegistryError(f"Duplicate output in skill {spec.name}.")
        if set(param_names) & set(output_names):
            # Not intrinsically dangerous, but makes audit/trace records ambiguous.
            raise RegistryError(f"Parameter/output names overlap in skill {spec.name}.")
        for name in param_names + output_names:
            if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
                raise RegistryError(f"Invalid contract field name {name!r} in {spec.name}.")
        self._skills[spec.name] = spec

    def freeze(self) -> str:
        if not self._frozen:
            payload = [_spec_payload(self._skills[name]) for name in sorted(self._skills)]
            encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
            self._digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            self._frozen = True
        return self._digest  # type: ignore[return-value]

    @property
    def frozen(self) -> bool:
        return self._frozen

    @property
    def digest(self) -> str:
        if not self._frozen or self._digest is None:
            raise RegistryError("Freeze the registry before reading its digest.")
        return self._digest

    def get(self, name: str) -> SkillSpec:
        try:
            return self._skills[name]
        except KeyError:
            raise RegistryError(f"Unknown skill: {name}") from None

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._skills))
