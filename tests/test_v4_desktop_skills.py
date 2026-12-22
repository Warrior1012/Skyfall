"""M8b tests for UIA snapshot evidence and policy-gated exact clicks."""
from types import SimpleNamespace

import pytest

import desktop_automation
from orchestrator.contracts import RiskLevel, SideEffect
from orchestrator.policy import TaintLabel, TaintLedger
from orchestrator.registry import SkillRegistry
from orchestrator.skills.base import CancellationToken, ExecutionContext, SkillRuntimeRegistry
from orchestrator.skills.desktop import DesktopSkillError, desktop_skill_specs, register_desktop_skills
from orchestrator.workspace import Workspace


class FakeSafety:
    def __init__(self):
        self.action_calls = []

    def assert_capture_allowed(self, *_args, **_kwargs):
        return None

    def authorize_action(self, *args, **kwargs):
        self.action_calls.append((args, kwargs))


def _raw_snapshot(*, title="Notepad - Notes", fingerprint="a" * 64):
    return {
        "window": {
            "title": title, "process_name": "notepad.exe",
            "process_id": 1234, "hwnd": 9876, "url": "",
        },
        "fingerprint": fingerprint,
        "elements": [
            {"name": "Save", "control_type": "Button", "automation_id": "save",
             "enabled": True, "visible": True, "bounds": [1, 2, 30, 20]},
            {"name": "Document title", "control_type": "Text", "automation_id": "doc-title",
             "enabled": True, "visible": True, "bounds": [1, 2, 30, 20]},
        ],
        "element_count": 2,
    }


def _runtime(gate):
    registry = SkillRegistry(desktop_skill_specs())
    registry.freeze()
    runtime = SkillRuntimeRegistry(registry)
    register_desktop_skills(runtime, gate)
    runtime.freeze()
    return registry, runtime


def _context(tmp_path, receipt):
    workspace = Workspace(tmp_path / "workspaces", "desktop-task", min_free_disk_bytes=0)
    return ExecutionContext(
        plan_id="desktop-task", node_id="inspect", workspace=workspace,
        cancellation=CancellationToken(), policy_receipt=receipt,
    )


def test_desktop_contracts_mark_snapshot_sensitive_and_click_non_idempotent():
    specs = {spec.name: spec for spec in desktop_skill_specs()}
    assert specs["desktop_inspect_window"].outputs[0].sensitive is True
    assert specs["desktop_inspect_window"].reads_untrusted is True
    click = specs["desktop_click_control"]
    assert click.side_effect == SideEffect.UI_INPUT
    assert click.idempotent is False
    assert click.risk_policy_id == "desktop.click-label"


def test_inspect_snapshot_does_not_retain_url_hwnd_bounds_or_ocr(monkeypatch, tmp_path):
    gate = FakeSafety()
    _, runtime = _runtime(gate)
    monkeypatch.setattr(desktop_automation, "observe_active_window", lambda *_a, **_k: _raw_snapshot())
    context = _context(tmp_path, SimpleNamespace(risk_level=RiskLevel.L2_CONFIRM, approved=True))
    snapshot = runtime.get("desktop_inspect_window").execute(context, {"target": "Notepad"})["snapshot"]
    assert snapshot["target"] == "Notepad"
    assert snapshot["process_name"] == "notepad.exe"
    assert snapshot["elements"][0]["name"] == "Save"
    assert "url" not in snapshot and "hwnd" not in snapshot
    assert "bounds" not in snapshot["elements"][0]
    assert "Document title" in [item["name"] for item in snapshot["elements"]]


def test_snapshot_output_is_tainted_and_sensitive():
    registry = SkillRegistry(desktop_skill_specs())
    registry.freeze()
    ledger = TaintLedger()
    labels = ledger.record_outputs(
        "inspect", registry.get("desktop_inspect_window"), {"target": "Notepad"},
    )
    assert TaintLabel.UNTRUSTED in labels["snapshot"]
    assert TaintLabel.SENSITIVE in labels["snapshot"]


def test_click_uses_fresh_snapshot_and_typed_l3_receipt(monkeypatch, tmp_path):
    gate = FakeSafety()
    _, runtime = _runtime(gate)
    raw = _raw_snapshot()
    monkeypatch.setattr(desktop_automation, "observe_active_window", lambda *_a, **_k: raw)
    called = []
    monkeypatch.setattr(
        desktop_automation, "click_control_exact",
        lambda name, _gate, **kwargs: called.append((name, kwargs)) or {"verified": True},
    )
    context = _context(tmp_path, SimpleNamespace(risk_level=RiskLevel.L3_EXPLICIT, approved=True))
    snapshot = runtime.get("desktop_inspect_window").execute(context, {"target": "Notepad"})["snapshot"]
    result = runtime.get("desktop_click_control").execute(
        context,
        {"target": "Notepad", "control_name": "Save", "control_type": "Button", "snapshot": snapshot},
    )
    assert result["verified"] is True
    assert called[0][0] == "Save"
    assert gate.action_calls[0][1]["confirmation"] == "APPROVE"
    assert gate.action_calls[0][1]["task_id"] == "desktop-task"


def test_click_refuses_stale_snapshot_before_dispatch(monkeypatch, tmp_path):
    gate = FakeSafety()
    _, runtime = _runtime(gate)
    raw = _raw_snapshot()
    monkeypatch.setattr(desktop_automation, "observe_active_window", lambda *_a, **_k: raw)
    called = []
    monkeypatch.setattr(
        desktop_automation, "click_control_exact",
        lambda *_a, **_k: called.append("clicked") or {"verified": True},
    )
    context = _context(tmp_path, SimpleNamespace(risk_level=RiskLevel.L3_EXPLICIT, approved=True))
    snapshot = runtime.get("desktop_inspect_window").execute(context, {"target": "Notepad"})["snapshot"]
    raw["fingerprint"] = "b" * 64
    with pytest.raises(DesktopSkillError, match="changed after inspection"):
        runtime.get("desktop_click_control").execute(
            context, {"target": "Notepad", "control_name": "Save", "snapshot": snapshot},
        )
    assert called == []


def test_risky_labels_escalate_or_block_without_weakening_the_policy_floor():
    click = {spec.name: spec for spec in desktop_skill_specs()}["desktop_click_control"]
    assert click.risk_fn({"control_name": "Save"}) == RiskLevel.L2_CONFIRM
    assert click.risk_fn({"control_name": "Delete"}) in {RiskLevel.L3_EXPLICIT, RiskLevel.L4_NEVER}
