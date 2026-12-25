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
        "source": "uia",
    }


def test_uia_snapshot_maps_hashes_and_host_fingerprint_without_raw_title():
    obs = observation_from_uia_snapshot(_snapshot())
    assert obs.source == EvidenceSource.UIA
    assert obs.window.process_name == "notepad.exe"
    assert obs.window.title_sha256 == _snapshot()["window"]["title_sha256"]
    assert obs.host_fingerprint == _snapshot()["uia_fingerprint"]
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
    assert proposer.session_vault.take(proposal.params["secret_ref"]) == "hello"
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
