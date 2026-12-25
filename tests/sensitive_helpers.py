"""Helpers for direct unit calls to skills that normally run under Executor."""
import json

from orchestrator.secret_vault import SessionVault


def bind_sensitive_values(context, skill_name: str, **values):
    """Give a direct skill-unit-test call the same vault contract as Executor.

    Production code must not call skill bindings directly; Executor creates
    these scoped references and capabilities for every registered execution.
    """
    vault = getattr(context, "secret_vault", None) or SessionVault()
    sink = f"v4_skill:{skill_name}"
    capability = vault.issue_local_sink_capability(sink)
    references = {
        name: vault.put_payload(json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
        ))
        for name, value in values.items()
    }
    object.__setattr__(context, "secret_vault", vault)
    object.__setattr__(context, "secret_inputs", references)
    object.__setattr__(context, "secret_sink", sink)
    object.__setattr__(context, "secret_capability", capability)
    return references
