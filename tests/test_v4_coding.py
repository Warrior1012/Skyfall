"""Tests for the local, review-only code edit proposal skill."""
import json

import pytest

from orchestrator.contracts import RiskLevel, SideEffect, ValueType
from orchestrator.skills.base import CancellationToken, ExecutionContext
from orchestrator.skills.coding import (
    CodingSkillError,
    _execute_proposal,
    _validate_candidate,
    _verify_proposal,
    coding_skill_specs,
)
from orchestrator.skills.imports import _ALLOWED_EXTENSIONS
from orchestrator.workspace import Workspace


def _context(tmp_path):
    workspace = Workspace(tmp_path / "workspaces", "code-task", min_free_disk_bytes=0)
    return ExecutionContext(
        plan_id="code-task",
        node_id="edit",
        workspace=workspace,
        cancellation=CancellationToken(),
        policy_receipt=object(),
    )


def _source(context, text, path="imports/manual/source.py"):
    artifact = context.workspace.write_bytes(path, text.encode("utf-8"))
    return artifact.relative_path


def test_code_proposal_is_local_review_only_and_never_overwrites_imported_source(tmp_path):
    context = _context(tmp_path)
    original = "def greet(name):\n    return 'Hello, ' + name\n"
    updated = "def greet(name):\n    return f'Hello, {name}!'\n"
    source_path = _source(context, original)
    calls = []

    def local_generator(prompt, **kwargs):
        calls.append((prompt, kwargs))
        assert "UNTRUSTED SOURCE" in prompt
        return json.dumps({"updated_text": updated})

    output = _execute_proposal(
        context,
        {"source": source_path, "instruction": "Add an exclamation mark to the greeting"},
        local_generator,
    )
    assert calls[0][1]["max_tokens"] == 4096
    assert calls[0][1]["task_id"] == "code-task"
    assert context.workspace.read_bytes(source_path) == original.encode("utf-8")
    candidate = context.workspace.read_bytes(output["candidate"]).decode("utf-8")
    diff = context.workspace.read_bytes(output["diff"]).decode("utf-8")
    assert candidate == updated
    assert diff.startswith("--- a/source.py\n+++ b/candidate.py\n")
    assert "@@" in diff
    assert output["source_sha256"]
    assert output["candidate_sha256"]
    assert "No original file was modified" in output["summary"]
    assert _verify_proposal(context, {}, output)


def test_code_proposal_rejects_non_import_paths_and_non_text_extensions(tmp_path):
    context = _context(tmp_path)
    outside = context.workspace.write_bytes("research/source.md", b"some research text")
    with pytest.raises(CodingSkillError, match="explicitly imported"):
        _execute_proposal(
            context,
            {"source": outside.relative_path, "instruction": "Improve the written explanation"},
            lambda *_a, **_k: "{}",
        )
    assert ".py" in _ALLOWED_EXTENSIONS
    assert ".ts" in _ALLOWED_EXTENSIONS
    assert ".exe" not in _ALLOWED_EXTENSIONS


def test_code_proposal_rejects_credential_material_before_local_model_call(tmp_path):
    context = _context(tmp_path)
    source_path = _source(
        context,
        'API_KEY = "ghp_1234567890123456789012345678901234567890"\n',
    )
    calls = []
    with pytest.raises(CodingSkillError, match="credential material"):
        _execute_proposal(
            context,
            {"source": source_path, "instruction": "Add a short helper function"},
            lambda *_a, **_k: calls.append("called") or "{}",
        )
    assert calls == []


def test_code_proposal_rejects_bad_python_and_duplicate_json_keys():
    with pytest.raises(CodingSkillError, match="Python, JSON or TOML syntax"):
        _validate_candidate(
            json.dumps({"updated_text": "def broken(\n"}),
            "def original():\n    return 1\n",
            ".py",
        )
    with pytest.raises(CodingSkillError, match="duplicate JSON keys"):
        _validate_candidate(
            '{"updated_text":"one","updated_text":"two"}',
            '{"old": true}\n',
            ".json",
        )


def test_code_proposal_rejects_malformed_and_oversized_model_output():
    with pytest.raises(CodingSkillError, match="strict JSON"):
        _validate_candidate("not json", "old text\n", ".txt")
    with pytest.raises(CodingSkillError, match="oversized"):
        _validate_candidate("x" * (64 * 1024 + 1), "old text\n", ".txt")


def test_code_proposal_requires_a_local_generator_and_a_real_change(tmp_path):
    context = _context(tmp_path)
    source_path = _source(context, "plain text original\n", "imports/manual/source.txt")
    with pytest.raises(CodingSkillError, match="Local Ollama is not configured"):
        _execute_proposal(
            context, {"source": source_path, "instruction": "Improve the wording here"}, None,
        )
    with pytest.raises(CodingSkillError, match="did not change"):
        _execute_proposal(
            context,
            {"source": source_path, "instruction": "Improve the wording here"},
            lambda *_a, **_k: json.dumps({"updated_text": "plain text original\n"}),
        )


def test_code_proposal_contract_is_workspace_only_and_marks_content_untrusted():
    spec = coding_skill_specs()[0]
    assert spec.name == "coding_propose_edit"
    assert spec.base_risk == RiskLevel.L2_CONFIRM
    assert spec.side_effect == SideEffect.WORKSPACE_WRITE
    assert spec.uses_network is False
    assert spec.reads_untrusted is True
    assert spec.params[0].value_type == ValueType.ARTIFACT
    assert spec.outputs[0].taint_from_params == ("source",)
