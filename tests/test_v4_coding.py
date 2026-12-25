"""Tests for the local, review-only code edit proposal skill."""
import json

import pytest

from orchestrator.contracts import RiskLevel, SideEffect, ValueType
from orchestrator.planning import validate_plan_json
from orchestrator.registry import SkillRegistry
from orchestrator.skills.imports import import_skill_specs
from llm_provider import MAX_OLLAMA_PROMPT_BYTES, MAX_OUTPUT_TOKENS
from orchestrator.skills.base import CancellationToken, ExecutionContext
from orchestrator.skills.coding import (
    CodingSkillError,
    _execute_proposal as _execute_proposal_impl,
    _execute_bundle_proposal as _execute_bundle_proposal_impl,
    _validate_candidate,
    _validate_bundle_candidate,
    _verify_proposal as _verify_proposal_impl,
    _verify_bundle_proposal as _verify_bundle_proposal_impl,
    coding_skill_specs,
)
from tests.sensitive_helpers import bind_sensitive_values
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

def _execute_proposal(context, params, generator):
    refs = bind_sensitive_values(context, "coding_propose_edit", **dict(params))
    return _execute_proposal_impl(context, refs, generator)


def _execute_bundle_proposal(context, params, generator):
    refs = bind_sensitive_values(context, "coding_propose_bundle", **dict(params))
    return _execute_bundle_proposal_impl(context, refs, generator)


def _verify_proposal(context, params, output):
    refs = bind_sensitive_values(context, "coding_propose_edit", **dict(params))
    return _verify_proposal_impl(context, refs, output)


def _verify_bundle_proposal(context, params, output):
    refs = bind_sensitive_values(context, "coding_propose_bundle", **dict(params))
    return _verify_bundle_proposal_impl(context, refs, output)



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
    assert _verify_proposal(context, {"source": source_path}, output)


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



def test_two_file_bundle_proposal_creates_review_only_candidates_and_combined_diff(tmp_path):
    context = _context(tmp_path)
    original_a = "def add(a, b):\n    return a + b\n"
    original_b = "from service import add\n\nresult = add(2, 3)\n"
    updated_a = "def add(a, b):\n    return a + b + 1\n"
    updated_b = "from service import add\n\nresult = add(2, 3)\nprint(result)\n"
    path_a = _source(context, original_a, "imports/one/source.py")
    path_b = _source(context, original_b, "imports/two/source.py")
    calls = []

    def local_generator(prompt, **kwargs):
        calls.append((prompt, kwargs))
        assert "UNTRUSTED SOURCE FILES" in prompt
        assert '"id":"a"' in prompt and '"id":"b"' in prompt
        return json.dumps({"files": {"a": updated_a, "b": updated_b}})

    output = _execute_bundle_proposal(
        context,
        {"source_a": path_a, "source_b": path_b,
         "instruction": "Update the helper and its caller together"},
        local_generator,
    )
    assert calls[0][1]["max_tokens"] == 2048
    assert calls[0][1]["task_id"] == "code-task"
    assert context.workspace.read_bytes(path_a) == original_a.encode("utf-8")
    assert context.workspace.read_bytes(path_b) == original_b.encode("utf-8")
    assert context.workspace.read_bytes(output["candidate_a"]).decode("utf-8") == updated_a
    assert context.workspace.read_bytes(output["candidate_b"]).decode("utf-8") == updated_b
    diff = context.workspace.read_bytes(output["diff"]).decode("utf-8")
    assert "--- a/source_a.py" in diff and "+++ b/candidate_a.py" in diff
    assert "--- a/source_b.py" in diff and "+++ b/candidate_b.py" in diff
    assert diff.count("@@ ") >= 2
    assert len(output["source_sha256_a"]) == 64
    assert len(output["source_sha256_b"]) == 64
    assert len(output["candidate_sha256_a"]) == 64
    assert len(output["candidate_sha256_b"]) == 64
    assert "No original file was modified" in output["summary"]
    assert _verify_bundle_proposal(
        context,
        {"source_a": path_a, "source_b": path_b},
        output,
    )


def test_two_file_bundle_rejects_same_source_and_non_import_sources_before_model_call(tmp_path):
    context = _context(tmp_path)
    path_a = _source(context, "print('a')\n", "imports/one/source.py")
    calls = []
    with pytest.raises(CodingSkillError, match="two different imported artifacts"):
        _execute_bundle_proposal(
            context,
            {"source_a": path_a, "source_b": path_a,
             "instruction": "Make a coordinated change to both files"},
            lambda *_a, **_k: calls.append("called") or "{}",
        )
    outside = context.workspace.write_bytes("research/source.py", b"print('b')\n")
    with pytest.raises(CodingSkillError, match="explicitly imported"):
        _execute_bundle_proposal(
            context,
            {"source_a": path_a, "source_b": outside.relative_path,
             "instruction": "Make a coordinated change to both files"},
            lambda *_a, **_k: calls.append("called") or "{}",
        )
    assert calls == []


def test_two_file_bundle_rejects_partial_or_extra_model_outputs():
    sources = {
        "a": ("imports/a/source.py", "print('a')\n", b"print('a')\n"),
        "b": ("imports/b/source.py", "print('b')\n", b"print('b')\n"),
    }
    with pytest.raises(CodingSkillError, match="exactly one candidate"):
        _validate_bundle_candidate(
            json.dumps({"files": {"a": "print('changed')\n"}}), sources,
        )
    with pytest.raises(CodingSkillError, match="exactly one candidate"):
        _validate_bundle_candidate(
            json.dumps({"files": {"a": "print('changed')\n", "b": "print('changed')\n", "c": "bad"}}),
            sources,
        )


def test_two_file_bundle_rejects_duplicate_artifact_and_credential_content(tmp_path):
    context = _context(tmp_path)
    path_a = _source(context, "print('safe')\n", "imports/one/source.py")
    path_b = _source(
        context,
        'TOKEN = "ghp_1234567890123456789012345678901234567890"\n',
        "imports/two/source.py",
    )
    calls = []
    with pytest.raises(CodingSkillError, match="credential material"):
        _execute_bundle_proposal(
            context,
            {"source_a": path_a, "source_b": path_b,
             "instruction": "Make a coordinated change to both files"},
            lambda *_a, **_k: calls.append("called") or "{}",
        )
    assert calls == []


def test_two_file_bundle_skill_contract_is_local_untrusted_and_workspace_only():
    spec = next(item for item in coding_skill_specs() if item.name == "coding_propose_bundle")
    assert spec.base_risk == RiskLevel.L2_CONFIRM
    assert spec.side_effect == SideEffect.WORKSPACE_WRITE
    assert spec.uses_network is False
    assert spec.reads_untrusted is True
    assert {param.name for param in spec.params} == {"source_a", "source_b", "instruction"}
    assert {output.name for output in spec.outputs} >= {"candidate_a", "candidate_b", "diff"}



def test_two_file_bundle_plan_accepts_only_top_level_artifact_refs_and_provider_limits():
    specs = (*import_skill_specs(), *coding_skill_specs())
    registry = SkillRegistry(specs)
    registry.freeze()
    raw = json.dumps({
        "version": 1,
        "objective": "Propose a coordinated two-file code change",
        "nodes": [
            {
                "id": "import_a",
                "skill": "workspace_import_file",
                "params": {"source_path": "C:/Projects/demo/service.py"},
            },
            {
                "id": "import_b",
                "skill": "workspace_import_file",
                "params": {"source_path": "C:/Projects/demo/client.py"},
            },
            {
                "id": "bundle",
                "skill": "coding_propose_bundle",
                "params": {
                    "source_a": {"$ref": {"node": "import_a", "output": "artifact"}},
                    "source_b": {"$ref": {"node": "import_b", "output": "artifact"}},
                    "instruction": "Update the service and its client consistently",
                },
                "depends_on": ["import_a", "import_b"],
            },
        ],
    })
    validated = validate_plan_json(raw, registry)
    bundle = next(node for node in validated.ordered_nodes if node.node_id == "bundle")
    assert bundle.params["source_a"].from_node == "import_a"
    assert bundle.params["source_b"].from_node == "import_b"
    from orchestrator.skills.coding import MAX_BUNDLE_PROMPT_BYTES
    assert MAX_BUNDLE_PROMPT_BYTES <= MAX_OLLAMA_PROMPT_BYTES
    assert 2048 <= MAX_OUTPUT_TOKENS



def test_two_file_bundle_enforces_combined_source_and_candidate_budgets(tmp_path):
    context = _context(tmp_path)
    path_a = _source(context, "a" * 2500, "imports/a/source.txt")
    path_b = _source(context, "b" * 2500, "imports/b/source.txt")
    calls = []
    with pytest.raises(CodingSkillError, match="model context budget"):
        _execute_bundle_proposal(
            context,
            {"source_a": path_a, "source_b": path_b,
             "instruction": "Coordinate these two text documents"},
            lambda *_a, **_k: calls.append("called") or "{}",
        )
    assert calls == []

    sources = {
        "a": ("imports/a/source.txt", "old a", b"old a"),
        "b": ("imports/b/source.txt", "old b", b"old b"),
    }
    oversized = json.dumps({
        "files": {"a": "a" * 3500, "b": "b" * 3500}
    })
    with pytest.raises(CodingSkillError, match="Combined candidate text exceeds"):
        _validate_bundle_candidate(oversized, sources)



def test_single_file_verifier_binds_source_hash_and_exact_diff(tmp_path):
    context = _context(tmp_path)
    original = "def value():\n    return 1\n"
    updated = "def value():\n    return 2\n"
    source_path = _source(context, original)
    output = _execute_proposal(
        context,
        {"source": source_path, "instruction": "Change the return value from one to two"},
        lambda *_a, **_k: json.dumps({"updated_text": updated}),
    )
    assert _verify_proposal(context, {"source": source_path}, output)
    forged_diff = context.workspace.write_bytes(
        "coding/proposals/edit/forged.diff",
        b"--- a/source.py\n+++ b/candidate.py\n@@ -1 +1 @@\n+unrelated\n",
    )
    forged = {**output, "diff": forged_diff.relative_path}
    assert not _verify_proposal(context, {"source": source_path}, forged)


def test_bundle_verifier_rejects_a_forged_but_well_shaped_diff(tmp_path):
    context = _context(tmp_path)
    path_a = _source(context, "print('a')\n", "imports/a/source.py")
    path_b = _source(context, "print('b')\n", "imports/b/source.py")
    output = _execute_bundle_proposal(
        context,
        {"source_a": path_a, "source_b": path_b,
         "instruction": "Update the output messages consistently"},
        lambda *_a, **_k: json.dumps({
            "files": {"a": "print('A')\n", "b": "print('B')\n"}
        }),
    )
    assert _verify_bundle_proposal(
        context, {"source_a": path_a, "source_b": path_b}, output,
    )
    forged = context.workspace.write_bytes(
        "coding/bundles/edit/forged.diff",
        (
            "--- a/source_a.py\n+++ b/candidate_a.py\n@@ -1 +1 @@\n+forged\n"
            "--- a/source_b.py\n+++ b/candidate_b.py\n@@ -1 +1 @@\n+forged\n"
        ).encode("utf-8"),
    )
    assert not _verify_bundle_proposal(
        context,
        {"source_a": path_a, "source_b": path_b},
        {**output, "diff": forged.relative_path},
    )


def test_code_proposal_hash_outputs_are_sensitive_metadata():
    specs = {item.name: item for item in coding_skill_specs()}
    single = {item.name: item for item in specs["coding_propose_edit"].outputs}
    bundle = {item.name: item for item in specs["coding_propose_bundle"].outputs}
    for name in ("source_sha256", "candidate_sha256"):
        assert single[name].sensitive is True
    for name in ("source_sha256_a", "candidate_sha256_a", "source_sha256_b", "candidate_sha256_b"):
        assert bundle[name].sensitive is True
