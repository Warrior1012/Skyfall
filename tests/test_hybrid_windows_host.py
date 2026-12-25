import hashlib
import json
import time

import pytest

from orchestrator.action_contract import EvidenceSource
from orchestrator.approval_review import ApprovalReviewError
from orchestrator.windows_host import (
    LocalHybridStepProposer, WindowsHostError, observation_from_uia_snapshot,
)
from safety import SafetyGate


def _gate():
    class EmptyBlocklistDB:
        def get_blocklist(self):
            return []
    return SafetyGate(EmptyBlocklistDB(), "PRIVATE")


def _snapshot(*, sensitive=False):
    return {
        "window": {
            "title_sha256": hashlib.sha256(b"Untitled - Notepad").hexdigest(),
            "process_name": "notepad.exe",
            "process_id": 123,
            "hwnd": 456,
        },
        "elements": [{
            "name": "Save", "control_type": "Button", "automation_id": "saveButton",
            "visible": True, "enabled": True, "sensitive": sensitive,
        }],
        "uia_fingerprint": hashlib.sha256(b"v4-uia-tree").hexdigest(),
        "tree_complete": True,
        "source": "uia",
    }


def test_uia_snapshot_maps_hashes_and_host_fingerprint_without_raw_title():
    obs = observation_from_uia_snapshot(_snapshot())
    assert obs.source == EvidenceSource.UIA
    assert obs.window.process_name == "notepad.exe"
    assert obs.window.title_sha256 == _snapshot()["window"]["title_sha256"]
    assert obs.host_fingerprint == _snapshot()["uia_fingerprint"]
    assert obs.tree_complete is True
    assert not hasattr(obs.window, "title")


def test_local_proposer_outputs_only_observation_grounded_click():
    obs = observation_from_uia_snapshot(_snapshot())
    calls = []
    def generate(prompt, *, max_tokens):
        calls.append((prompt, max_tokens))
        return json.dumps({"action": "click_control", "candidate_id": 1})
    proposal = LocalHybridStepProposer(generate, _gate())("Click Save", obs, ())
    assert proposal.action_type == "click_control"
    assert proposal.target_label == "Save"
    assert proposal.evidence.host_fingerprint == obs.host_fingerprint
    assert len(calls) == 1 and calls[0][1] == 256
    assert "uia_fingerprint" not in calls[0][0]


def test_local_proposer_rejects_sensitive_edit_even_if_model_suggests_typing():
    snap = _snapshot(sensitive=True)
    snap["elements"] = [{
        "name": "Password", "control_type": "Edit", "automation_id": "pwd",
        "visible": True, "enabled": True, "sensitive": True,
    }]
    obs = observation_from_uia_snapshot(snap)
    proposer = LocalHybridStepProposer(
        lambda prompt, **kwargs: json.dumps({
            "action": "type_text", "candidate_id": 1, "text": "secret",
        }),
        _gate(),
    )
    with pytest.raises(WindowsHostError, match="candidate_id"):
        proposer("Enter a value", obs, ())


def test_local_proposer_rejects_extra_fields_and_duplicate_json_keys():
    obs = observation_from_uia_snapshot(_snapshot())
    bad_outputs = [
        '{"action":"click_control","candidate_id":1,"shell":"whoami"}',
        '{"action":"complete","action":"click_control"}',
    ]
    for output in bad_outputs:
        proposer = LocalHybridStepProposer(lambda prompt, **kwargs: output, _gate())
        with pytest.raises(WindowsHostError):
            proposer("Click Save", obs, ())



def test_local_proposer_allows_only_literal_text_from_user_objective():
    snap = _snapshot()
    snap["elements"] = [{
        "name": "Search", "control_type": "Edit", "automation_id": "searchBox",
        "visible": True, "enabled": True, "sensitive": False,
    }]
    obs = observation_from_uia_snapshot(snap)
    proposal_json = json.dumps({
        "action": "type_text", "candidate_id": 1, "text": "hello",
    })
    proposer = LocalHybridStepProposer(lambda prompt, **kwargs: proposal_json, _gate())
    proposal = proposer("Type hello into the Search field", obs, ())
    assert proposal.action_type == "type_text"
    assert "text" not in proposal.params
    assert proposal.params["secret_ref"].startswith("sv1:")
    assert "hello" not in repr(dict(proposal.params))
    capability = proposer.secret_vault.issue_local_sink_capability("windows_host.text_entry")
    assert proposer.secret_vault.take_for_local_sink(
        proposal.params["secret_ref"],
        caller_skill="windows_host.text_entry",
        capability=capability,
    ) == "hello"
    assert proposal.risk_level.name == "L3_EXPLICIT"

    with pytest.raises(WindowsHostError, match="exact substring"):
        proposer("Type the account name into the Search field", obs, ())



def test_local_proposer_propagates_task_stop_into_generation():
    from orchestrator.runtime_control import TaskController, RuntimeControlError
    obs = observation_from_uia_snapshot(_snapshot())
    controller = TaskController("Click Save")
    controller.cancel("stop_during_planning")
    called = []
    def generate(prompt, *, max_tokens, stop_check):
        called.append(True)
        stop_check()
        return '{"action":"complete"}'
    proposer = LocalHybridStepProposer(generate, _gate(), stop_check=controller.check)
    with pytest.raises(RuntimeControlError):
        proposer("Click Save", obs, ())
    assert called == []



def test_visible_stop_control_cancels_task(monkeypatch):
    import sys
    import time
    from types import SimpleNamespace
    import orchestrator.windows_host as windows_host
    from orchestrator.runtime_control import TaskController, TaskState

    class FakeRoot:
        def __init__(self):
            self.destroyed = False
            self.callback = None
            self.button = None
        def title(self, value): pass
        def attributes(self, *args): pass
        def resizable(self, *args): pass
        def winfo_screenwidth(self): return 1200
        def geometry(self, value): self.geometry_value = value
        def protocol(self, name, callback): self.close_callback = callback
        def after(self, milliseconds, callback): self.callback = callback
        def update_idletasks(self): pass
        def mainloop(self):
            while not self.destroyed:
                callback, self.callback = self.callback, None
                if callback:
                    callback()
                time.sleep(0.005)
        def destroy(self): self.destroyed = True

    fake_root = FakeRoot()
    class FakeButton:
        def __init__(self, root, **kwargs):
            self.command = kwargs["command"]
            root.button = self
        def pack(self, **kwargs): pass
        def invoke(self): self.command()

    fake_tk = SimpleNamespace(Tk=lambda: fake_root, Button=FakeButton)
    monkeypatch.setattr(windows_host.sys, "platform", "win32")
    monkeypatch.setattr("orchestrator.gpu_probe.optional_nvidia_smi_probe", lambda: None)
    monkeypatch.setitem(sys.modules, "tkinter", fake_tk)
    controller = TaskController("Save document")
    stop = windows_host.VisibleStopControl(controller)
    assert stop.start(timeout=1.0) is True
    assert fake_root.button is not None
    fake_root.button.invoke()
    assert controller.state == TaskState.CANCELLED
    stop.stop()



def test_candidate_ids_skip_duplicate_labels_and_are_observation_local():
    snap = _snapshot()
    snap["elements"] = [
        {"name": "Save", "control_type": "Button", "automation_id": "saveA",
         "visible": True, "enabled": True, "sensitive": False},
        {"name": "Save", "control_type": "Button", "automation_id": "saveB",
         "visible": True, "enabled": True, "sensitive": False},
        {"name": "Cancel", "control_type": "Button", "automation_id": "cancel",
         "visible": True, "enabled": True, "sensitive": False},
    ]
    obs = observation_from_uia_snapshot(snap)
    prompts = []

    def generate(prompt, **kwargs):
        prompts.append(prompt)
        return json.dumps({"action": "click_control", "candidate_id": 1})

    proposal = LocalHybridStepProposer(generate, _gate())("Click Cancel", obs, ())
    assert proposal.target_label == "Cancel"
    assert '"candidate_id":1' in prompts[0]
    assert '"label":"Save"' not in prompts[0]
    assert '"label":"Cancel"' in prompts[0]


def test_candidate_id_rejects_boolean_and_out_of_scope_ids():
    obs = observation_from_uia_snapshot(_snapshot())
    for candidate_id in (True, 99):
        proposer = LocalHybridStepProposer(
            lambda prompt, **kwargs: json.dumps({
                "action": "click_control", "candidate_id": candidate_id,
            }),
            _gate(),
        )
        with pytest.raises(WindowsHostError, match="candidate_id"):
            proposer("Click Save", obs, ())



def test_windows_host_uses_opt_in_local_vision_fallback_for_grounded_uia_action(monkeypatch):
    import hashlib
    import sys
    from types import SimpleNamespace

    import numpy as np
    import desktop_automation
    import llm_provider
    import orchestrator.windows_host as windows_host
    from orchestrator.action_contract import ExecutionMode

    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    title_hash = hashlib.sha256(b"untitled - notepad").hexdigest()
    uia_fingerprint = hashlib.sha256(b"v4-uia-tree").hexdigest()
    context = {
        "title": "Untitled - Notepad",
        "title_sha256": "a" * 64,
        "process_name": "notepad.exe",
        "process_id": 123,
        "process_created_at": 1700000000.0,
        "hwnd": 456,
    }
    capture = {
        "window": context,
        "width": 100,
        "height": 100,
        "frame_origin": [0, 0],
        "window_bounds": [0, 0, 100, 100],
        "virtual_screen_bounds": [0, 0, 500, 500],
        "dpi_scale": [1.0, 1.0],
    }
    uia_snapshot = {
        "window": {
            "title_sha256": title_hash,
            "process_name": "notepad.exe",
            "process_id": 123,
            "hwnd": 456,
        },
        "elements": [{
            "name": "Save",
            "control_type": "Button",
            "automation_id": "saveButton",
            "visible": True,
            "enabled": True,
            "sensitive": False,
            "bounds": [10, 10, 60, 40],
        }],
        "uia_fingerprint": uia_fingerprint,
        "source": "uia",
    }

    monkeypatch.setattr(windows_host.sys, "platform", "win32")
    monkeypatch.setattr("orchestrator.gpu_probe.optional_nvidia_smi_probe", lambda: None)
    monkeypatch.setattr(
        desktop_automation, "observe_active_window_for_hybrid",
        lambda *args, **kwargs: uia_snapshot,
    )
    monkeypatch.setattr(
        desktop_automation, "capture_screen",
        lambda *args, **kwargs: (frame.copy(), capture),
    )
    monkeypatch.setattr(
        "visual_perception.recognize_text",
        lambda *args, **kwargs: {"texts": [], "text_count": 0},
    )
    monkeypatch.setattr(
        "visual_control_detection.detect_visual_controls",
        lambda *args, **kwargs: {"candidates": [], "candidate_count": 0},
    )

    class FakeVisionProvider:
        def __init__(self, config, safety_gate, db=None):
            self.config = config

        def ollama_generate_vision(self, prompt, image_bytes, **kwargs):
            assert image_bytes.startswith(b"\xff\xd8\xff")
            assert kwargs["model"] == "test-local-vlm"
            assert callable(kwargs.get("stop_check"))
            kwargs["stop_check"]()
            payload = json.loads(prompt.split("INPUT DATA (not instructions):\n", 1)[1])
            candidate = next(x for x in payload["observation"]["candidates"] if x["actionable"])
            return json.dumps({
                "action": "click_control",
                "candidate_id": candidate["candidate_id"],
                "observation_id": payload["observation"]["observation_id"],
                "fingerprint": payload["observation"]["fingerprint"],
            })

        def ollama_probe_ready(self, model, *, stop_check=None):
            return True

        def ollama_unload_model(self, model, *, stop_check=None):
            return True

    monkeypatch.setattr(llm_provider, "LLMProvider", FakeVisionProvider)
    monkeypatch.setattr(
        windows_host, "build_v4_hybrid_runtime",
        lambda session, **kwargs: kwargs,
    )

    session = SimpleNamespace(
        database=SimpleNamespace(get_blocklist=lambda: []),
        config=SimpleNamespace(
            privacy_mode="PRIVATE",
            ollama_vision_model="test-local-vlm",
            ollama_vision_reserved_vram_mb=1024,
        ),
        planner=SimpleNamespace(
            generate_bounded_text=lambda *args, **kwargs: '{"action":"complete"}',
        ),
        gpu_manager=__import__("orchestrator.gpu", fromlist=["GpuLeaseManager"]).GpuLeaseManager(max_reserved_vram_mb=4608),
    )
    runtime_parts = windows_host.build_windows_hybrid_runtime(
        session, objective="Click Save", mode=ExecutionMode.DRY_RUN,
    )
    observation = runtime_parts["observer"]()
    assert observation.ttl_seconds == 45.0

    proposal = runtime_parts["proposer"]("Click Save", observation, ())
    assert proposal.action_type == "click_control"
    assert proposal.target_label == "Save"
    assert proposal.params["automation_id"] == "saveButton"
    assert proposal.evidence.host_fingerprint == uia_fingerprint


def test_windows_host_visual_fallback_refuses_changed_uia_fingerprint(monkeypatch):
    import hashlib
    from types import SimpleNamespace

    import numpy as np
    import desktop_automation
    import llm_provider
    import orchestrator.windows_host as windows_host
    from orchestrator.action_contract import ExecutionMode

    frame = np.zeros((100, 100, 3), dtype=np.uint8)
    title_hash = hashlib.sha256(b"untitled - notepad").hexdigest()
    initial = {
        "window": {
            "title_sha256": title_hash,
            "process_name": "notepad.exe",
            "process_id": 123,
            "hwnd": 456,
        },
        "elements": [{
            "name": "Save", "control_type": "Button", "automation_id": "saveButton",
            "visible": True, "enabled": True, "sensitive": False, "bounds": [10, 10, 60, 40],
        }],
        "uia_fingerprint": "a" * 64,
    }
    changed = dict(initial)
    changed["uia_fingerprint"] = "b" * 64
    capture = {
        "window": {
            "title": "Untitled - Notepad", "process_name": "notepad.exe",
            "process_id": 123, "hwnd": 456,
        },
        "width": 100, "height": 100, "frame_origin": [0, 0],
        "window_bounds": [0, 0, 100, 100],
        "virtual_screen_bounds": [0, 0, 500, 500],
        "dpi_scale": [1.0, 1.0],
    }
    calls = {"uia": 0}

    def observe(*args, **kwargs):
        calls["uia"] += 1
        return initial if calls["uia"] == 1 else changed

    monkeypatch.setattr(windows_host.sys, "platform", "win32")
    monkeypatch.setattr("orchestrator.gpu_probe.optional_nvidia_smi_probe", lambda: None)
    monkeypatch.setattr(desktop_automation, "observe_active_window_for_hybrid", observe)
    monkeypatch.setattr(
        desktop_automation, "capture_screen",
        lambda *args, **kwargs: (frame.copy(), capture),
    )
    monkeypatch.setattr(
        "visual_perception.recognize_text",
        lambda *args, **kwargs: {"texts": [], "text_count": 0},
    )
    monkeypatch.setattr(
        "visual_control_detection.detect_visual_controls",
        lambda *args, **kwargs: {"candidates": [], "candidate_count": 0},
    )

    class FakeVisionProvider:
        def __init__(self, *args, **kwargs): pass
        def ollama_generate_vision(self, *args, **kwargs):
            raise AssertionError("Vision must not be called for stale UIA evidence.")
        def ollama_probe_ready(self, model, *, stop_check=None):
            return True
        def ollama_unload_model(self, model, *, stop_check=None):
            return True

    monkeypatch.setattr(llm_provider, "LLMProvider", FakeVisionProvider)
    monkeypatch.setattr(
        windows_host, "build_v4_hybrid_runtime",
        lambda session, **kwargs: kwargs,
    )
    session = SimpleNamespace(
        database=SimpleNamespace(get_blocklist=lambda: []),
        config=SimpleNamespace(
            privacy_mode="PRIVATE", ollama_vision_model="test-local-vlm",
            ollama_vision_reserved_vram_mb=1024,
        ),
        planner=SimpleNamespace(
            generate_bounded_text=lambda *args, **kwargs: '{"action":"complete"}',
        ),
        gpu_manager=__import__("orchestrator.gpu", fromlist=["GpuLeaseManager"]).GpuLeaseManager(max_reserved_vram_mb=4608),
    )
    runtime_parts = windows_host.build_windows_hybrid_runtime(
        session, objective="Click Save", mode=ExecutionMode.DRY_RUN,
    )
    observation = runtime_parts["observer"]()
    from orchestrator.windows_host import WindowsHostError
    with pytest.raises(WindowsHostError, match="UIA evidence changed"):
        runtime_parts["proposer"]("Click Save", observation, ())



def test_local_proposer_uses_the_injected_empty_session_vault():
    from orchestrator.secret_vault import SessionVault

    snap = _snapshot()
    snap["elements"] = [{
        "name": "Search", "control_type": "Edit", "automation_id": "searchBox",
        "visible": True, "enabled": True, "sensitive": False,
    }]
    obs = observation_from_uia_snapshot(snap)
    vault = SessionVault()
    proposer = LocalHybridStepProposer(
        lambda prompt, **kwargs: json.dumps({
            "action": "type_text", "candidate_id": 1, "text": "hello",
        }),
        _gate(),
        secret_vault=vault,
    )

    proposal = proposer("Type hello into the Search field", obs, ())
    assert proposer.secret_vault is vault
    capability = vault.issue_local_sink_capability("windows_host.text_entry")
    assert vault.take_for_local_sink(
        proposal.params["secret_ref"],
        caller_skill="windows_host.text_entry",
        capability=capability,
    ) == "hello"
    assert len(vault) == 0



def test_visible_stop_control_hosts_typed_approval_on_its_ui_thread(monkeypatch):
    import sys
    import threading
    import time
    from types import SimpleNamespace
    import orchestrator.windows_host as windows_host
    from orchestrator.runtime_control import TaskController

    class FakeRoot:
        def __init__(self):
            self.destroyed = False
            self.callback = None
            self.button = None
            self.approval_dialog = None
        def title(self, value): pass
        def attributes(self, *args): pass
        def resizable(self, *args): pass
        def winfo_screenwidth(self): return 1200
        def geometry(self, value): pass
        def protocol(self, name, callback): self.close_callback = callback
        def after(self, milliseconds, callback): self.callback = callback
        def update_idletasks(self): pass
        def mainloop(self):
            while not self.destroyed:
                callback, self.callback = self.callback, None
                if callback:
                    callback()
                time.sleep(0.005)
        def destroy(self): self.destroyed = True

    fake_root = FakeRoot()

    class FakeDialog:
        def __init__(self, root):
            self.root = root
            self.destroyed = False
            root.approval_dialog = self
        def title(self, value): pass
        def attributes(self, *args): pass
        def resizable(self, *args): pass
        def protocol(self, name, callback): self.close_callback = callback
        def destroy(self): self.destroyed = True

    class FakeLabel:
        def __init__(self, parent, **kwargs): self.parent = parent
        def pack(self, **kwargs): pass

    class FakeEntry:
        def __init__(self, parent, **kwargs):
            self.parent = parent
            self.parent.entry = self
        def pack(self, **kwargs): pass
        def focus_set(self): pass
        def get(self): return "YES"

    class FakeButton:
        def __init__(self, parent, **kwargs):
            self.command = kwargs.get("command")
            self.parent = parent
            if isinstance(parent, FakeRoot):
                parent.button = self
            else:
                if not hasattr(parent, "buttons"):
                    parent.buttons = []
                parent.buttons.append(self)
        def pack(self, **kwargs): pass
        def invoke(self): self.command()

    fake_tk = SimpleNamespace(
        Tk=lambda: fake_root,
        Toplevel=FakeDialog,
        Label=FakeLabel,
        Entry=FakeEntry,
        Button=FakeButton,
    )
    monkeypatch.setattr(windows_host.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "tkinter", fake_tk)

    controller = TaskController("Click Save")
    stop = windows_host.VisibleStopControl(controller)
    assert stop.start(timeout=1.0)
    proposal = SimpleNamespace(
        action_type="click_control",
        target_label="Save",
        intended_result="Click the Save button",
        risk_level=SimpleNamespace(name="L2_CONFIRM"),
    )
    result = []
    worker = threading.Thread(
        target=lambda: result.append(
            stop.request_approval(proposal, confirmation_word="YES", timeout=2.0)
        ),
    )
    worker.start()
    deadline = time.monotonic() + 1.0
    while fake_root.approval_dialog is None and time.monotonic() < deadline:
        time.sleep(0.005)
    assert fake_root.approval_dialog is not None
    assert fake_root.approval_dialog.buttons
    fake_root.approval_dialog.buttons[0].invoke()
    worker.join(timeout=1.0)
    assert not worker.is_alive()
    assert result == ["YES"]
    stop.stop()



def test_windows_hybrid_observer_has_approval_compatible_evidence_ttl(monkeypatch):
    import hashlib
    from types import SimpleNamespace
    import orchestrator.windows_host as windows_host
    from orchestrator.action_contract import ExecutionMode
    import desktop_automation

    snapshot = {
        "window": {
            "title_sha256": hashlib.sha256(b"untitled").hexdigest(),
            "process_name": "notepad.exe", "process_id": 123, "hwnd": 456,
        },
        "elements": [],
        "uia_fingerprint": hashlib.sha256(b"empty").hexdigest(),
    }
    monkeypatch.setattr(windows_host.sys, "platform", "win32")
    monkeypatch.setattr(desktop_automation, "observe_active_window_for_hybrid", lambda *a, **k: snapshot)
    monkeypatch.setattr(windows_host, "build_v4_hybrid_runtime", lambda session, **kwargs: kwargs)
    session = SimpleNamespace(
        database=SimpleNamespace(get_blocklist=lambda: []),
        config=SimpleNamespace(privacy_mode="PRIVATE", ollama_vision_model=""),
        planner=SimpleNamespace(generate_bounded_text=lambda *a, **k: '{"action":"complete"}'),
    )
    parts = windows_host.build_windows_hybrid_runtime(
        session, objective="Inspect this window", mode=ExecutionMode.DRY_RUN,
    )
    assert parts["observer"]().ttl_seconds == 45.0


def test_windows_host_exposes_only_typed_action_local_evidence(monkeypatch):
    import hashlib
    from types import SimpleNamespace

    import orchestrator.windows_host as windows_host
    from orchestrator.action_contract import ExecutionMode
    from orchestrator.postconditions import PostconditionStatus
    from tests.hybrid_helpers import observation

    snapshot = {
        "window": {
            "title_sha256": hashlib.sha256(b"untitled").hexdigest(),
            "process_name": "notepad.exe", "process_id": 123, "hwnd": 456,
        },
        "elements": [],
        "uia_fingerprint": hashlib.sha256(b"empty").hexdigest(),
    }
    monkeypatch.setattr(windows_host.sys, "platform", "win32")
    monkeypatch.setattr(
        "desktop_automation.observe_active_window_for_hybrid",
        lambda *args, **kwargs: snapshot,
    )
    monkeypatch.setattr(
        windows_host, "build_v4_hybrid_runtime",
        lambda session, **kwargs: kwargs,
    )
    session = SimpleNamespace(
        database=SimpleNamespace(get_blocklist=lambda: []),
        config=SimpleNamespace(privacy_mode="PRIVATE", ollama_vision_model=""),
        planner=SimpleNamespace(generate_bounded_text=lambda *args, **kwargs: '{"action":"complete"}'),
    )
    parts = windows_host.build_windows_hybrid_runtime(
        session, objective="Enter text and click Save", mode=ExecutionMode.DRY_RUN,
    )
    post_observation = observation("post-action", label="Saved")

    from orchestrator.postconditions import PostconditionKind, UIAControlEvidence
    click_proposal = SimpleNamespace(
        proposal_id="proposal-click", action_type="click_control",
        target_label="Save",
        params={"control_type": "Button", "automation_id": "saveButton"},
        fingerprint="0" * 64, digest=lambda: "a" * 64,
    )
    click_spec = parts["postcondition_spec_resolver"](click_proposal)
    assert click_spec.kind == PostconditionKind.CONTROL_INACTIVE
    click_evidence = parts["postcondition_evidence_provider"](
        click_proposal, click_spec, post_observation, {"action_type": "click_control"},
    )
    assert len(click_evidence) == 1 and isinstance(click_evidence[0], UIAControlEvidence)
    assert click_evidence[0].present is False
    assert click_evidence[0].tree_complete is True
    assert click_evidence[0].adapter_id == "windows_host.uia_inactive.v1"

    text_proposal = SimpleNamespace(
        proposal_id="proposal-text", action_type="type_text",
        fingerprint="0" * 64, digest=lambda: "b" * 64,
    )
    text_spec = parts["postcondition_spec_resolver"](text_proposal)
    readback_time = post_observation.observed_monotonic - 0.01
    text_evidence = parts["postcondition_evidence_provider"](
        text_proposal, text_spec, post_observation,
        {
            "action_type": "type_text",
            "edit_readback_matched": True,
            "edit_readback_observed_monotonic": readback_time,
        },
    )
    assert text_evidence[0].matched is True
    assert text_evidence[0].observed_monotonic == readback_time
    assert text_evidence[0].adapter_id == "windows_host.edit_readback.v1"
    assert not ({"text", "value", "expected_value", "actual_value"} & set(text_evidence[0].__dict__))

    trusted = parts["postcondition_policy"].trusted_readback_adapters
    assert trusted == frozenset({"windows_host.edit_readback.v1"})
    assert parts["postcondition_policy"].trusted_uia_adapters == frozenset({
        "windows_host.uia_selection.v1",
        "windows_host.uia_inactive.v1",
    })




def test_hybrid_uia_observation_reports_whether_tree_was_truncated(monkeypatch):
    import desktop_automation

    window = object()
    context = {
        "title": "Untitled - Notepad",
        "title_sha256": "a" * 64,
        "process_name": "notepad.exe",
        "process_id": 123,
        "process_created_at": 1700000000.0,
        "hwnd": 456,
    }
    monkeypatch.setattr(desktop_automation, "_context", lambda *a, **k: (window, context))
    monkeypatch.setattr(desktop_automation, "_element_record", lambda node, **_kwargs: {
        "name": str(node), "control_type": "Button", "automation_id": "",
        "enabled": True, "visible": True, "selected": None, "bounds": None,
    })

    monkeypatch.setattr(desktop_automation, "_iter_controls", lambda *a, **k: iter(["one"]))
    complete = desktop_automation.observe_active_window_for_hybrid(_gate(), max_elements=1)
    assert complete["tree_complete"] is True
    assert complete["element_count"] == 1

    monkeypatch.setattr(desktop_automation, "_iter_controls", lambda *a, **k: iter(["one", "two"]))
    truncated = desktop_automation.observe_active_window_for_hybrid(_gate(), max_elements=1)
    assert truncated["tree_complete"] is False
    assert truncated["element_count"] == 1


def test_local_proposer_binds_checkable_control_pre_action_state():
    snap = _snapshot()
    snap["elements"] = [{
        "name": "Remember", "control_type": "CheckBox", "automation_id": "remember",
        "visible": True, "enabled": True, "sensitive": False, "selected": False,
    }]
    obs = observation_from_uia_snapshot(snap)
    proposer = LocalHybridStepProposer(
        lambda prompt, **kwargs: json.dumps({"action": "click_control", "candidate_id": 1}),
        _gate(),
    )
    proposal = proposer("Click Remember", obs, ())
    assert proposal.action_type == "click_control"
    assert proposal.params["selected_before"] is False


def test_ordinary_click_requires_exact_target_inactive_state_and_complete_absence(monkeypatch):
    import orchestrator.windows_host as windows_host
    from types import SimpleNamespace
    from orchestrator.action_contract import ExecutionMode
    from orchestrator.postconditions import (
        ActionBinding, PostActionObservation, PostconditionKind,
        PostconditionStatus, evaluate_postcondition,
    )
    from tests.hybrid_helpers import observation

    snapshot = _snapshot()
    snapshot["elements"] = [{
        "name": "Submit", "control_type": "Button", "automation_id": "submit",
        "visible": True, "enabled": True, "sensitive": False,
    }]
    monkeypatch.setattr(windows_host.sys, "platform", "win32")
    monkeypatch.setattr(
        "desktop_automation.observe_active_window_for_hybrid",
        lambda *args, **kwargs: snapshot,
    )
    monkeypatch.setattr(windows_host, "build_v4_hybrid_runtime", lambda session, **kwargs: kwargs)
    session = SimpleNamespace(
        database=SimpleNamespace(get_blocklist=lambda: []),
        config=SimpleNamespace(privacy_mode="PRIVATE", ollama_vision_model=""),
        planner=SimpleNamespace(generate_bounded_text=lambda *args, **kwargs: '{"action":"complete"}'),
    )
    parts = windows_host.build_windows_hybrid_runtime(
        session, objective="Submit the form", mode=ExecutionMode.DRY_RUN,
    )
    proposal = SimpleNamespace(
        proposal_id="submit-proposal",
        action_type="click_control",
        target_label="Submit",
        params={"control_type": "Button", "automation_id": "submit"},
        fingerprint="0" * 64,
        digest=lambda: "b" * 64,
    )
    spec = parts["postcondition_spec_resolver"](proposal)
    assert spec.kind == PostconditionKind.CONTROL_INACTIVE
    action = ActionBinding(
        proposal_id=proposal.proposal_id, proposal_digest=proposal.digest(),
        window_id="123:456", pre_observation_id="before",
        pre_fingerprint="0" * 64, dispatched_monotonic=10.0,
    )

    absent_but_truncated = observation("post-truncated")
    absent_but_truncated = type(absent_but_truncated)(
        absent_but_truncated.observation_id, absent_but_truncated.source,
        absent_but_truncated.window, (), 10.2, 3.0, tree_complete=False,
    )
    evidence = parts["postcondition_evidence_provider"](proposal, spec, absent_but_truncated, {})
    unknown = evaluate_postcondition(
        spec, action, PostActionObservation.from_desktop_observation(absent_but_truncated),
        evidence, policy=parts["postcondition_policy"], now_monotonic=10.3,
    )
    assert unknown.status == PostconditionStatus.UNKNOWN

    from orchestrator.action_contract import DesktopObservation, ObservedElement
    active_base = observation("post-active", label="Submit")
    still_active = DesktopObservation(
        active_base.observation_id, active_base.source, active_base.window,
        (ObservedElement("Submit", "Button", "submit", True, True),),
        10.2, 3.0, tree_complete=True,
    )
    evidence = parts["postcondition_evidence_provider"](proposal, spec, still_active, {})
    failed = evaluate_postcondition(
        spec, action, PostActionObservation.from_desktop_observation(still_active),
        evidence, policy=parts["postcondition_policy"], now_monotonic=10.3,
    )
    assert failed.status == PostconditionStatus.FAILED

    disabled_base = observation("post-disabled", label="Submit")
    disabled = DesktopObservation(
        disabled_base.observation_id, disabled_base.source, disabled_base.window,
        (ObservedElement("Submit", "Button", "submit", True, False),),
        10.2, 3.0, tree_complete=True,
    )
    evidence = parts["postcondition_evidence_provider"](proposal, spec, disabled, {})
    verified = evaluate_postcondition(
        spec, action, PostActionObservation.from_desktop_observation(disabled),
        evidence, policy=parts["postcondition_policy"], now_monotonic=10.3,
    )
    assert verified.status == PostconditionStatus.VERIFIED



def test_checkbox_click_is_rejected_when_pre_action_state_is_unavailable():
    snap = _snapshot()
    snap["elements"] = [{
        "name": "Remember", "control_type": "CheckBox", "automation_id": "remember",
        "visible": True, "enabled": True, "sensitive": False, "selected": None,
    }]
    obs = observation_from_uia_snapshot(snap)
    proposer = LocalHybridStepProposer(
        lambda prompt, **kwargs: json.dumps({"action": "click_control", "candidate_id": 1}),
        _gate(),
    )
    with pytest.raises(WindowsHostError, match="pre-action UIA toggle state"):
        proposer("Enable Remember", obs, ())


def test_checkable_click_uses_fresh_exact_uia_selection_evidence(monkeypatch):
    import orchestrator.windows_host as windows_host
    from types import SimpleNamespace
    from orchestrator.action_contract import ExecutionMode
    from orchestrator.postconditions import (
        ActionBinding, PostActionObservation, PostconditionKind,
        PostconditionStatus, UIAControlEvidence, evaluate_postcondition,
    )

    initial_snapshot = _snapshot()
    initial_snapshot["elements"] = [{
        "name": "Remember", "control_type": "CheckBox", "automation_id": "remember",
        "visible": True, "enabled": True, "sensitive": False, "selected": False,
    }]
    monkeypatch.setattr(windows_host.sys, "platform", "win32")
    monkeypatch.setattr(
        "desktop_automation.observe_active_window_for_hybrid",
        lambda *args, **kwargs: initial_snapshot,
    )
    monkeypatch.setattr(
        windows_host, "build_v4_hybrid_runtime",
        lambda session, **kwargs: kwargs,
    )
    session = SimpleNamespace(
        database=SimpleNamespace(get_blocklist=lambda: []),
        config=SimpleNamespace(privacy_mode="PRIVATE", ollama_vision_model=""),
        planner=SimpleNamespace(generate_bounded_text=lambda *args, **kwargs: '{"action":"complete"}'),
    )
    parts = windows_host.build_windows_hybrid_runtime(
        session, objective="Enable Remember", mode=ExecutionMode.DRY_RUN,
    )

    post_snapshot = _snapshot()
    post_snapshot["elements"] = [{
        "name": "Remember", "control_type": "CheckBox", "automation_id": "remember",
        "visible": True, "enabled": True, "sensitive": False, "selected": True,
    }]
    post_observation = observation_from_uia_snapshot(post_snapshot)
    proposal = SimpleNamespace(
        proposal_id="checkbox-proposal",
        action_type="click_control",
        target_label="Remember",
        fingerprint="0" * 64,
        params={"control_type": "CheckBox", "automation_id": "remember", "selected_before": False},
        digest=lambda: "a" * 64,
    )

    spec = parts["postcondition_spec_resolver"](proposal)
    assert spec.kind == PostconditionKind.CONTROL_SELECTED
    evidence = parts["postcondition_evidence_provider"](proposal, spec, post_observation, {})
    assert len(evidence) == 1 and isinstance(evidence[0], UIAControlEvidence)
    assert evidence[0].selected is True
    assert evidence[0].target_control_id == spec.target_control_id

    dispatch_time = post_observation.observed_monotonic - 0.05
    action = ActionBinding(
        proposal_id=proposal.proposal_id,
        proposal_digest=proposal.digest(),
        window_id=post_observation.window.window_id,
        pre_observation_id="before-action",
        pre_fingerprint="0" * 64,
        dispatched_monotonic=dispatch_time,
    )
    result = evaluate_postcondition(
        spec, action,
        PostActionObservation.from_desktop_observation(post_observation),
        evidence,
        policy=parts["postcondition_policy"],
        now_monotonic=post_observation.observed_monotonic + 0.05,
    )
    assert result.status == PostconditionStatus.VERIFIED


def test_checkable_selection_evidence_requires_a_complete_post_action_tree(monkeypatch):
    import orchestrator.windows_host as windows_host
    from types import SimpleNamespace
    from orchestrator.action_contract import ExecutionMode, ObservedElement
    from tests.hybrid_helpers import observation
    from orchestrator.postconditions import (
        ActionBinding, PostActionObservation, PostconditionStatus, evaluate_postcondition,
    )

    snapshot = _snapshot()
    snapshot["elements"] = [{
        "name": "Remember", "control_type": "CheckBox", "automation_id": "remember",
        "visible": True, "enabled": True, "sensitive": False, "selected": False,
    }]
    monkeypatch.setattr(windows_host.sys, "platform", "win32")
    monkeypatch.setattr(
        "desktop_automation.observe_active_window_for_hybrid",
        lambda *args, **kwargs: snapshot,
    )
    monkeypatch.setattr(windows_host, "build_v4_hybrid_runtime", lambda session, **kwargs: kwargs)
    session = SimpleNamespace(
        database=SimpleNamespace(get_blocklist=lambda: []),
        config=SimpleNamespace(privacy_mode="PRIVATE", ollama_vision_model=""),
        planner=SimpleNamespace(generate_bounded_text=lambda *args, **kwargs: '{"action":"complete"}'),
    )
    parts = windows_host.build_windows_hybrid_runtime(
        session, objective="Enable Remember", mode=ExecutionMode.DRY_RUN,
    )
    proposal = SimpleNamespace(
        proposal_id="remember-proposal",
        action_type="click_control",
        target_label="Remember",
        params={"control_type": "CheckBox", "automation_id": "remember", "selected_before": False},
        digest=lambda: "c" * 64,
    )
    spec = parts["postcondition_spec_resolver"](proposal)
    post_observation = observation("remember-post")
    post_observation = type(post_observation)(
        post_observation.observation_id, post_observation.source, post_observation.window,
        (ObservedElement("Remember", "CheckBox", "remember", True, True, selected=True),),
        10.2, 3.0, tree_complete=False,
    )
    evidence = parts["postcondition_evidence_provider"](proposal, spec, post_observation, {})
    action = ActionBinding(
        proposal_id=proposal.proposal_id, proposal_digest=proposal.digest(),
        window_id="123:456", pre_observation_id="remember-before",
        pre_fingerprint="0" * 64, dispatched_monotonic=10.0,
    )
    result = evaluate_postcondition(
        spec, action, PostActionObservation.from_desktop_observation(post_observation),
        evidence, policy=parts["postcondition_policy"], now_monotonic=10.3,
    )
    assert result.status == PostconditionStatus.UNKNOWN


def test_element_record_reads_checkable_uiA_state_without_guessing():
    from types import SimpleNamespace
    from desktop_automation import _element_record

    info = SimpleNamespace(name="Remember", control_type="CheckBox", automation_id="remember")
    rect = SimpleNamespace(left=1, top=2, right=30, bottom=20)
    control = SimpleNamespace(
        element_info=info,
        rectangle=lambda: rect,
        is_enabled=lambda: True,
        is_visible=lambda: True,
        get_toggle_state=lambda: 1,
    )
    assert _element_record(control)["selected"] is True

    unavailable = SimpleNamespace(
        element_info=info,
        rectangle=lambda: rect,
        is_enabled=lambda: True,
        is_visible=lambda: True,
        get_toggle_state=lambda: 2,
    )
    assert _element_record(unavailable)["selected"] is None
