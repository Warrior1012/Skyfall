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
from tests.sensitive_helpers import bind_sensitive_values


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
            {"name": "Search query", "control_type": "Edit", "automation_id": "search-edit",
             "enabled": True, "visible": True, "bounds": [1, 2, 30, 20]},
        ],
        "element_count": 3,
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

def _inspect(runtime, context, target="Notepad"):
    params = bind_sensitive_values(
        context, "desktop_inspect_window", target=target,
    )
    return runtime.get("desktop_inspect_window").execute(context, params)["snapshot"]


def _click(runtime, context, *, target, control_name, control_type="Button", snapshot):
    params = bind_sensitive_values(
        context, "desktop_click_control",
        target=target, control_name=control_name, snapshot=snapshot,
    )
    params["control_type"] = control_type
    return runtime.get("desktop_click_control").execute(context, params)


def _set_text(runtime, context, *, target, control_name, automation_id, text, snapshot):
    params = bind_sensitive_values(
        context, "desktop_set_edit_text",
        target=target, control_name=control_name, automation_id=automation_id,
        text=text, snapshot=snapshot,
    )
    return runtime.get("desktop_set_edit_text").execute(context, params)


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
    snapshot = _inspect(runtime, context)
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
    result = _click(
        runtime, context, target="Notepad", control_name="Save",
        control_type="Button", snapshot=snapshot,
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
        _click(runtime, context, target="Notepad", control_name="Save", snapshot=snapshot)
    assert called == []


def test_risky_labels_escalate_or_block_without_weakening_the_policy_floor():
    click = {spec.name: spec for spec in desktop_skill_specs()}["desktop_click_control"]
    assert click.risk_fn({"control_name": "Save"}) == RiskLevel.L2_CONFIRM
    assert click.risk_fn({"control_name": "Delete"}) in {RiskLevel.L3_EXPLICIT, RiskLevel.L4_NEVER}


def test_set_text_contract_is_l3_sensitive_and_non_idempotent():
    specs = {spec.name: spec for spec in desktop_skill_specs()}
    spec = specs["desktop_set_edit_text"]
    assert spec.base_risk == RiskLevel.L3_EXPLICIT
    assert spec.side_effect == SideEffect.UI_INPUT
    assert spec.idempotent is False
    assert all(item.sensitive for item in spec.params if item.name in {"text", "target", "control_name", "snapshot"})


def test_set_text_requires_fresh_snapshot_l3_receipt_and_never_returns_typed_value(monkeypatch, tmp_path):
    gate = FakeSafety()
    _, runtime = _runtime(gate)
    raw = _raw_snapshot()
    monkeypatch.setattr(desktop_automation, "observe_active_window", lambda *_a, **_k: raw)
    called = []
    monkeypatch.setattr(
        desktop_automation, "set_edit_text_exact",
        lambda name, value, _gate, **kwargs: called.append((name, value, kwargs)) or {"verified": True},
    )
    context = _context(tmp_path, SimpleNamespace(risk_level=RiskLevel.L3_EXPLICIT, approved=True))
    snapshot = runtime.get("desktop_inspect_window").execute(context, {"target": "Notepad"})["snapshot"]
    result = _set_text(
        runtime, context, target="Notepad", control_name="Search query",
        automation_id="search-edit", text="Find the quarterly report", snapshot=snapshot,
    )
    assert result == {
        "verified": True,
        "summary": "The exact UIA Edit value was read back and matched in memory.",
    }
    assert called[0][0] == "Search query"
    assert called[0][1] == "Find the quarterly report"
    assert gate.action_calls[-1][1]["confirmation"] == "APPROVE"
    assert "Find the quarterly report" not in str(gate.action_calls[-1])


def test_set_text_refuses_stale_snapshot_and_wrong_control_type(monkeypatch, tmp_path):
    gate = FakeSafety()
    _, runtime = _runtime(gate)
    raw = _raw_snapshot()
    monkeypatch.setattr(desktop_automation, "observe_active_window", lambda *_a, **_k: raw)
    called = []
    monkeypatch.setattr(
        desktop_automation, "set_edit_text_exact",
        lambda *_a, **_k: called.append("typed") or {"verified": True},
    )
    context = _context(tmp_path, SimpleNamespace(risk_level=RiskLevel.L3_EXPLICIT, approved=True))
    snapshot = runtime.get("desktop_inspect_window").execute(context, {"target": "Notepad"})["snapshot"]
    raw["fingerprint"] = "b" * 64
    with pytest.raises(DesktopSkillError, match="changed after inspection"):
        _set_text(
            runtime, context, target="Notepad", control_name="Search query",
            automation_id="search-edit", text="hello world", snapshot=snapshot,
        )
    assert called == []

    raw["fingerprint"] = snapshot["fingerprint"]
    invalid_snapshot = dict(snapshot)
    invalid_snapshot["elements"] = [
        {**item, "control_type": "Button"} if item["name"] == "Search query" else item
        for item in snapshot["elements"]
    ]
    with pytest.raises(DesktopSkillError, match="absent or ambiguous"):
        _set_text(
            runtime, context, target="Notepad", control_name="Search query",
            automation_id="search-edit", text="hello world", snapshot=invalid_snapshot,
        )
    assert called == []


def test_desktop_automation_text_entry_uses_uia_setter_and_checks_password_fields(monkeypatch):
    class FakeControl:
        def __init__(self, *, password=False):
            self.value = ""
            self.element_info = SimpleNamespace(
                name="Search query", control_type="Edit", automation_id="search-edit",
                is_password=password,
            )
        def is_enabled(self): return True
        def is_visible(self): return True
        def rectangle(self): return SimpleNamespace(left=0, top=0, right=20, bottom=20)
        def set_edit_text(self, value): self.value = value
        def get_value(self): return self.value

    control = FakeControl()
    monkeypatch.setattr(desktop_automation, "_context", lambda *_a, **_k: (object(), {"hwnd": 123}))
    monkeypatch.setattr(desktop_automation, "_assert_no_password_fields", lambda *_a, **_k: None)
    monkeypatch.setattr(desktop_automation, "_iter_controls", lambda *_a, **_k: iter([control]))
    monkeypatch.setattr(desktop_automation, "_window_is_foreground", lambda *_a: True)
    monkeypatch.setattr(desktop_automation, "_assert_foreground_window", lambda *_a: None)
    monkeypatch.setattr(desktop_automation, "_is_password_edit_control", lambda _c, info: info.is_password)

    result = desktop_automation.set_edit_text_exact(
        "Search query", "quarterly report", FakeSafety(), automation_id="search-edit",
    )
    assert result["verified"] is True
    assert control.value == "quarterly report"
    assert "text" not in result and "value" not in result

    password = FakeControl(password=True)
    monkeypatch.setattr(desktop_automation, "_iter_controls", lambda *_a, **_k: iter([password]))
    with pytest.raises(desktop_automation.DesktopAutomationError, match="Password fields"):
        desktop_automation.set_edit_text_exact(
            "Search query", "secret", FakeSafety(), automation_id="search-edit",
        )


def test_set_text_low_level_primitive_rechecks_window_fingerprint_before_write(monkeypatch):
    class FakeControl:
        def __init__(self):
            self.value = ""
            self.element_info = SimpleNamespace(
                name="Search query", control_type="Edit", automation_id="search-edit",
                is_password=False,
            )
        def is_enabled(self): return True
        def is_visible(self): return True
        def rectangle(self): return SimpleNamespace(left=0, top=0, right=20, bottom=20)
        def set_edit_text(self, value): self.value = value
        def get_value(self): return self.value

    control = FakeControl()
    monkeypatch.setattr(desktop_automation, "_context", lambda *_a, **_k: (object(), {
        "hwnd": 123, "title": "Notepad", "process_name": "notepad.exe", "process_id": 5,
    }))
    monkeypatch.setattr(desktop_automation, "_assert_no_password_fields", lambda *_a, **_k: None)
    monkeypatch.setattr(desktop_automation, "_iter_controls", lambda *_a, **_k: iter([control]))
    monkeypatch.setattr(desktop_automation, "_window_is_foreground", lambda *_a: True)
    monkeypatch.setattr(desktop_automation, "_assert_foreground_window", lambda *_a: None)
    monkeypatch.setattr(desktop_automation, "_is_password_edit_control", lambda _c, info: info.is_password)
    monkeypatch.setattr(desktop_automation, "_fingerprint", lambda _records: "b" * 64)

    with pytest.raises(desktop_automation.DesktopAutomationError, match="fingerprint changed"):
        desktop_automation.set_edit_text_exact(
            "Search query", "do not write", FakeSafety(), automation_id="search-edit",
            expected_fingerprint="a" * 64,
            expected_process_name="notepad.exe", expected_process_id=5,
        )
    assert control.value == ""
