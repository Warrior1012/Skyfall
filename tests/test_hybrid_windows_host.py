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
        return json.dumps({
            "action": "click_control", "target_label": "Save",
            "control_type": "Button", "automation_id": "saveButton",
        })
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
            "action": "type_text", "target_label": "Password",
            "control_type": "Edit", "automation_id": "pwd", "text": "secret",
        }),
        _gate(),
    )
    with pytest.raises(WindowsHostError, match="sensitive"):
        proposer("Enter a value", obs, ())


def test_local_proposer_rejects_extra_fields_and_duplicate_json_keys():
    obs = observation_from_uia_snapshot(_snapshot())
    bad_outputs = [
        '{"action":"click_control","target_label":"Save","control_type":"Button","automation_id":"saveButton","shell":"whoami"}',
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
        "action": "type_text", "target_label": "Search",
        "control_type": "Edit", "automation_id": "searchBox", "text": "hello",
    })
    proposer = LocalHybridStepProposer(lambda prompt, **kwargs: proposal_json, _gate())
    proposal = proposer("Type hello into the Search field", obs, ())
    assert proposal.action_type == "type_text"
    assert proposal.params["text"] == "hello"
    assert proposal.risk_level.name == "L3_EXPLICIT"

    with pytest.raises(WindowsHostError, match="exact substring"):
        proposer("Type the account name into the Search field", obs, ())
