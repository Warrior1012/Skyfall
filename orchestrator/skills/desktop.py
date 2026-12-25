"""Narrow V4 UIA bridge with fresh-snapshot evidence and typed approval."""
from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any

import desktop_automation
from safety import PermissionLevel, SafetyGate

from ..contracts import OutputSpec, ParamSpec, RiskLevel, SideEffect, SkillSpec, ValueType
from .base import ExecutionContext, SkillRuntimeRegistry

_CLICKABLE_TYPES = frozenset({"Button", "Hyperlink", "TabItem", "MenuItem", "CheckBox", "RadioButton"})


class DesktopSkillError(RuntimeError):
    """The requested desktop action could not be grounded or safely completed."""


class _RiskOnlyDatabase:
    @staticmethod
    def get_blocklist():
        return ()


_RISK_CLASSIFIER = SafetyGate(_RiskOnlyDatabase(), "PRIVATE")


def _click_risk(params: Mapping[str, Any]) -> RiskLevel:
    label = params.get("control_name", "")
    if not isinstance(label, str):
        return RiskLevel.L3_EXPLICIT
    level = _RISK_CLASSIFIER.classify_permission(
        "click_control", instruction=f"click UI control {label}", target=label,
    )
    return {
        PermissionLevel.L1_AUTO: RiskLevel.L1_AUTO,
        PermissionLevel.L2_CONFIRM: RiskLevel.L2_CONFIRM,
        PermissionLevel.L3_EXPLICIT: RiskLevel.L3_EXPLICIT,
        PermissionLevel.L4_NEVER: RiskLevel.L4_NEVER,
    }[level]


def desktop_skill_specs() -> tuple[SkillSpec, ...]:
    return (
        SkillSpec(
            name="desktop_inspect_window", version=1,
            description="Inspect the active or named Windows UIA window and return bounded, sensitive control labels as local evidence.",
            params=(ParamSpec("target", ValueType.STRING, required=False, max_length=160, sensitive=True),),
            outputs=(OutputSpec("snapshot", ValueType.JSON, sensitive=True),),
            base_risk=RiskLevel.L2_CONFIRM, side_effect=SideEffect.NONE,
            idempotent=True, reads_untrusted=True, timeout_s=25,
        ),
        SkillSpec(
            name="desktop_set_edit_text", version=1,
            description=(
                "Set text only in one uniquely identified visible enabled UIA Edit control "
                "from a fresh desktop_inspect_window snapshot. Password fields are blocked."
            ),
            params=(
                ParamSpec("target", ValueType.STRING, required=False, max_length=160, sensitive=True),
                ParamSpec("control_name", ValueType.STRING, max_length=160, sensitive=True),
                ParamSpec("automation_id", ValueType.STRING, required=False, max_length=100, sensitive=True),
                ParamSpec("text", ValueType.STRING, max_length=2000, sensitive=True),
                ParamSpec("snapshot", ValueType.JSON, sensitive=True),
            ),
            outputs=(
                OutputSpec("verified", ValueType.BOOLEAN),
                OutputSpec("summary", ValueType.STRING),
            ),
            base_risk=RiskLevel.L3_EXPLICIT,
            side_effect=SideEffect.UI_INPUT,
            idempotent=False,
            reads_untrusted=True,
            risk_policy_id="desktop.set-edit-text",
            risk_policy_version=1,
            timeout_s=35,
        ),
        SkillSpec(
            name="desktop_click_control", version=1,
            description="Click one visible enabled UIA control named in a fresh desktop_inspect_window snapshot. The snapshot must be a ParamRef.",
            params=(
                ParamSpec("target", ValueType.STRING, required=False, max_length=160, sensitive=True),
                ParamSpec("control_name", ValueType.STRING, max_length=160, sensitive=True),
                ParamSpec("control_type", ValueType.STRING, required=False, choices=tuple(sorted(_CLICKABLE_TYPES))),
                ParamSpec("snapshot", ValueType.JSON, sensitive=True),
            ),
            outputs=(
                OutputSpec("verified", ValueType.BOOLEAN),
                OutputSpec("summary", ValueType.STRING),
            ),
            base_risk=RiskLevel.L2_CONFIRM, risk_fn=_click_risk,
            risk_policy_id="desktop.click-label", risk_policy_version=1,
            side_effect=SideEffect.UI_INPUT, idempotent=False, timeout_s=35,
        ),
    )


def _make_snapshot(safety_gate, target: str | None, *, stop_check) -> dict[str, Any]:
    raw = desktop_automation.observe_active_window(
        safety_gate, target=target or None, max_elements=80, stop_check=stop_check,
    )
    window = raw.get("window")
    if not isinstance(window, Mapping):
        raise DesktopSkillError("UIA observation did not return a window identity.")
    title, process, process_id = (
        window.get("title"), window.get("process_name"), window.get("process_id")
    )
    fingerprint = raw.get("fingerprint")
    if (
        not isinstance(title, str) or not title.strip()
        or not isinstance(process, str) or not process.strip()
        or type(process_id) is not int or process_id <= 0
        or not isinstance(fingerprint, str) or len(fingerprint) != 64
    ):
        raise DesktopSkillError("UIA observation returned incomplete window identity.")
    raw_elements = raw.get("elements")
    if not isinstance(raw_elements, list):
        raise DesktopSkillError("UIA observation returned an invalid control list.")
    elements = []
    for record in raw_elements[:80]:
        if not isinstance(record, Mapping):
            continue
        name, control_type = record.get("name"), record.get("control_type")
        if not isinstance(name, str) or not name.strip() or not isinstance(control_type, str):
            continue
        elements.append({
            "name": name.strip()[:160],
            "control_type": control_type.strip()[:40],
            "automation_id": str(record.get("automation_id") or "")[:100],
            "enabled": record.get("enabled") is True,
            "visible": record.get("visible") is True,
        })
    # No window titles, URLs, HWNDs, bounds, OCR, or element values are persisted.
    return {
        "target": target or "",
        "window_title_sha256": hashlib.sha256(title.casefold().encode("utf-8")).hexdigest(),
        "process_name": process.casefold(),
        "process_id": process_id,
        "fingerprint": fingerprint,
        "elements": elements,
        "element_count": len(elements),
    }


def _read_sensitive(context: ExecutionContext, params: Mapping[str, Any], name: str, default=None):
    if name not in params:
        return default
    try:
        return context.read_sensitive_param(name)
    except Exception:
        raise DesktopSkillError(f"Sensitive desktop input {name!r} is unavailable.") from None


def _execute_inspect(safety_gate, context: ExecutionContext, params: Mapping[str, Any]):
    context.check_cancelled()
    target = _read_sensitive(context, params, "target")
    snapshot = _make_snapshot(
        safety_gate, target or None, stop_check=context.check_cancelled,
    )
    context.check_cancelled()
    return {"snapshot": snapshot}


def _receipt_confirmation(context: ExecutionContext) -> str | None:
    receipt = context.policy_receipt
    risk = getattr(receipt, "risk_level", None)
    approved = getattr(receipt, "approved", False)
    if risk == RiskLevel.L3_EXPLICIT:
        if approved is not True:
            raise DesktopSkillError("An approved L3 policy receipt is required.")
        return "APPROVE"
    if risk == RiskLevel.L2_CONFIRM:
        if approved is not True:
            raise DesktopSkillError("An approved L2 policy receipt is required.")
        return "YES"
    if risk == RiskLevel.L1_AUTO:
        return None
    raise DesktopSkillError("Blocked or unknown policy receipt.")


def _execute_click(safety_gate, context: ExecutionContext, params: Mapping[str, Any]):
    target = _read_sensitive(context, params, "target") or None
    control_name = _read_sensitive(context, params, "control_name")
    control_type = params.get("control_type", "")
    snapshot = _read_sensitive(context, params, "snapshot")
    if not isinstance(snapshot, Mapping):
        raise DesktopSkillError("A prior desktop snapshot is required.")
    if snapshot.get("target", "") != (target or ""):
        raise DesktopSkillError("Snapshot target does not match the requested window.")
    prior = [
        item for item in snapshot.get("elements", [])
        if isinstance(item, Mapping)
        and item.get("name") == control_name
        and item.get("control_type") in _CLICKABLE_TYPES
        and item.get("enabled") is True and item.get("visible") is True
        and (not control_type or item.get("control_type") == control_type)
    ]
    if len(prior) != 1:
        raise DesktopSkillError("Control is absent or ambiguous in the observed UIA snapshot.")

    context.check_cancelled()
    fresh = _make_snapshot(safety_gate, target, stop_check=context.check_cancelled)
    for field in ("window_title_sha256", "process_name", "process_id", "fingerprint"):
        if fresh.get(field) != snapshot.get(field):
            raise DesktopSkillError("Desktop changed after inspection; inspect again before clicking.")
    current = [
        item for item in fresh["elements"]
        if item["name"] == control_name and item["control_type"] in _CLICKABLE_TYPES
        and item["enabled"] and item["visible"]
        and (not control_type or item["control_type"] == control_type)
    ]
    if len(current) != 1:
        raise DesktopSkillError("Control is no longer uniquely available; inspect again.")

    confirmation = _receipt_confirmation(context)
    safety_gate.authorize_action(
        "click_control", instruction=f"click UI control {control_name}",
        confirmation=confirmation, target=control_name, task_id=context.plan_id,
    )
    context.check_cancelled()
    result = desktop_automation.click_control_exact(
        control_name, safety_gate, window_target=target,
        control_type=control_type, stop_check=context.check_cancelled,
    )
    context.check_cancelled()
    if not isinstance(result, Mapping) or result.get("verified") is not True:
        raise DesktopSkillError("The click was dispatched but a UIA or visual state change was not verified.")
    return {"verified": True, "summary": "The UIA tree or screen pixels changed after the click."}


def _verify_click(_context: ExecutionContext, _params: Mapping[str, Any], outputs: Mapping[str, Any]) -> bool:
    return (
        isinstance(outputs, Mapping)
        and outputs.get("verified") is True
        and outputs.get("summary") == "The UIA tree or screen pixels changed after the click."
    )




def _execute_set_text(safety_gate, context: ExecutionContext, params: Mapping[str, Any]):
    target = _read_sensitive(context, params, "target") or None
    control_name = _read_sensitive(context, params, "control_name")
    automation_id = _read_sensitive(context, params, "automation_id", "")
    text_value = _read_sensitive(context, params, "text")
    snapshot = _read_sensitive(context, params, "snapshot")
    if not isinstance(snapshot, Mapping):
        raise DesktopSkillError("A prior desktop snapshot is required.")
    if snapshot.get("target", "") != (target or ""):
        raise DesktopSkillError("Snapshot target does not match the requested window.")
    if not isinstance(text_value, str) or not text_value or len(text_value) > 2000:
        raise DesktopSkillError("Text input must contain 1–2000 characters.")
    if any(ord(char) < 32 and char not in "\n\t" for char in text_value):
        raise DesktopSkillError("Text input contains unsupported control characters.")

    def matches(item):
        return (
            isinstance(item, Mapping)
            and item.get("name") == control_name
            and isinstance(item.get("control_type"), str)
            and item.get("control_type").casefold() == "edit"
            and item.get("enabled") is True and item.get("visible") is True
            and (not automation_id or item.get("automation_id") == automation_id)
        )
    prior = [item for item in snapshot.get("elements", []) if matches(item)]
    if len(prior) != 1:
        raise DesktopSkillError("Edit control is absent or ambiguous in the observed UIA snapshot.")

    context.check_cancelled()
    fresh = _make_snapshot(safety_gate, target, stop_check=context.check_cancelled)
    for field in ("window_title_sha256", "process_name", "process_id", "fingerprint"):
        if fresh.get(field) != snapshot.get(field):
            raise DesktopSkillError("Desktop changed after inspection; inspect again before entering text.")
    current = [item for item in fresh["elements"] if matches(item)]
    if len(current) != 1:
        raise DesktopSkillError("Edit control is no longer uniquely available; inspect again.")

    confirmation = _receipt_confirmation(context)
    if confirmation != "APPROVE":
        raise DesktopSkillError("Typed L3 approval is required for desktop text entry.")
    safety_gate.authorize_action(
        "set_edit_text",
        instruction=f"enter text into UIA Edit control {control_name}",
        confirmation=confirmation,
        target=control_name,
        task_id=context.plan_id,
    )
    context.check_cancelled()
    result = desktop_automation.set_edit_text_exact(
        control_name, text_value, safety_gate,
        window_target=target, automation_id=automation_id,
        expected_fingerprint=snapshot.get("fingerprint", ""),
        expected_title_sha256=snapshot.get("window_title_sha256", ""),
        expected_process_name=snapshot.get("process_name", ""),
        expected_process_id=snapshot.get("process_id"),
        stop_check=context.check_cancelled,
    )
    context.check_cancelled()
    if not isinstance(result, Mapping) or result.get("verified") is not True:
        raise DesktopSkillError("Text entry was dispatched but exact UIA value verification failed.")
    return {
        "verified": True,
        "summary": "The exact UIA Edit value was read back and matched in memory.",
    }


def _verify_set_text(_context: ExecutionContext, _params: Mapping[str, Any],
                     outputs: Mapping[str, Any]) -> bool:
    return (
        isinstance(outputs, Mapping)
        and outputs.get("verified") is True
        and outputs.get("summary") == "The exact UIA Edit value was read back and matched in memory."
    )

def register_desktop_skills(runtime: SkillRuntimeRegistry, safety_gate) -> None:
    if not callable(getattr(safety_gate, "assert_capture_allowed", None)):
        raise DesktopSkillError("A privacy SafetyGate is required.")
    if not callable(getattr(safety_gate, "authorize_action", None)):
        raise DesktopSkillError("An action SafetyGate is required.")
    runtime.register(
        "desktop_inspect_window", 1,
        execute=lambda ctx, params: _execute_inspect(safety_gate, ctx, params),
    )
    runtime.register(
        "desktop_click_control", 1,
        execute=lambda ctx, params: _execute_click(safety_gate, ctx, params),
        verify=_verify_click,
    )
    runtime.register(
        "desktop_set_edit_text", 1,
        execute=lambda ctx, params: _execute_set_text(safety_gate, ctx, params),
        verify=_verify_set_text,
    )


__all__ = ["DesktopSkillError", "desktop_skill_specs", "register_desktop_skills"]
