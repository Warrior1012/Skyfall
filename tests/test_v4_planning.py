"""M1 tests: pure contracts, frozen registry and strict untrusted-plan validation."""
from dataclasses import replace

import pytest

from orchestrator.contracts import (
    OutputSpec, ParamRef, ParamSpec, RiskLevel, SideEffect, SkillSpec,
    ValueType,
)
from orchestrator.planning import PlanValidationError, validate_plan_json
from orchestrator.registry import RegistryError, SkillRegistry


def sample_registry():
    draft = SkillSpec(
        name="draft_text",
        version=1,
        description="Create a text result without side effects.",
        params=(ParamSpec("prompt", ValueType.STRING, max_length=500),),
        outputs=(OutputSpec("text", ValueType.STRING),),
        base_risk=RiskLevel.L1_AUTO,
        side_effect=SideEffect.NONE,
        idempotent=True,
    )
    save = SkillSpec(
        name="save_text",
        version=1,
        description="Save text to a task workspace.",
        params=(ParamSpec("body", ValueType.STRING), ParamSpec("path", ValueType.PATH)),
        outputs=(OutputSpec("artifact", ValueType.ARTIFACT),),
        base_risk=RiskLevel.L2_CONFIRM,
        side_effect=SideEffect.WORKSPACE_WRITE,
        idempotent=True,
    )
    registry = SkillRegistry([draft, save])
    registry.freeze()
    return registry


def valid_plan():
    return """{
      "version": 1,
      "objective": "Draft and save a short note",
      "nodes": [
        {"id": "draft", "skill": "draft_text", "params": {"prompt": "Hello"}},
        {"id": "save", "skill": "save_text",
         "params": {
           "body": {"$ref": {"node": "draft", "output": "text"}},
           "path": "notes/output.txt"
         },
         "depends_on": ["draft"]}
      ]
    }"""


def test_valid_typed_dataflow_plan_is_validated_and_digested():
    validated = validate_plan_json(valid_plan(), sample_registry())
    assert [n.node_id for n in validated.ordered_nodes] == ["draft", "save"]
    assert validated.plan.nodes[1].params["body"] == ParamRef("draft", "text")
    assert len(validated.digest) == 64
    assert validated.registry_digest


def test_registry_must_be_frozen_before_validation():
    registry = SkillRegistry()
    with pytest.raises(PlanValidationError, match="frozen"):
        validate_plan_json(valid_plan(), registry)


def test_registry_rejects_duplicate_skills_and_mutation_after_freeze():
    spec = SkillSpec("draft_text", 1, "Draft.")
    registry = SkillRegistry([spec])
    with pytest.raises(RegistryError, match="Duplicate"):
        registry.register(spec)
    registry.freeze()
    with pytest.raises(RegistryError, match="frozen"):
        registry.register(SkillSpec("other_skill", 1, "Other."))


def test_registry_digest_includes_versioned_risk_policy_but_not_callable_identity():
    def risk_a(_params):
        return RiskLevel.L2_CONFIRM

    def risk_b(_params):
        return RiskLevel.L2_CONFIRM

    first = SkillRegistry([SkillSpec(
        "dynamic_skill", 1, "Dynamic risk.", risk_fn=risk_a,
        risk_policy_id="document_target", risk_policy_version=1,
    )])
    second = SkillRegistry([SkillSpec(
        "dynamic_skill", 1, "Dynamic risk.", risk_fn=risk_b,
        risk_policy_id="document_target", risk_policy_version=1,
    )])
    third = SkillRegistry([SkillSpec(
        "dynamic_skill", 1, "Dynamic risk.", risk_fn=risk_b,
        risk_policy_id="document_target", risk_policy_version=2,
    )])
    assert first.freeze() == second.freeze()
    assert first.digest != third.freeze()


@pytest.mark.parametrize("raw", [
    '{"version":1,"version":1,"nodes":[{"id":"one","skill":"draft_text"}]}',
    '{"version":1,"nodes":[{"id":"one","skill":"draft_text","params":{"prompt":NaN}}]}',
    '{"version":1,"risk":"L1_AUTO","nodes":[{"id":"one","skill":"draft_text","params":{"prompt":"x"}}]}',
    '{"version":1,"nodes":[{"id":"one","skill":"draft_text","params":{"prompt":"x","approved":true}}]}',
    '{"version":true,"nodes":[{"id":"one","skill":"draft_text","params":{"prompt":"x"}}]}',
    '{"version":1,"nodes":[{"id":"one","skill":"does_not_exist","params":{}}]}',
    '{"version":1,"nodes":[{"id":"one","skill":"draft_text","params":{"unknown":"x","prompt":"y"}}]}',
    '{"version":1,"nodes":[{"id":"one","skill":"draft_text","params":{}}]}',
    '{"version":1,"nodes":[{"id":"one","skill":"draft_text","params":{"prompt":false}}]}',
    '{"version":1,"nodes":[{"id":"one","skill":"draft_text","extra":1,"params":{"prompt":"x"}}]}',
])
def test_unsafe_or_malformed_plans_are_rejected(raw):
    with pytest.raises(PlanValidationError):
        validate_plan_json(raw, sample_registry())


def test_path_traversal_absolute_paths_and_windows_device_names_are_rejected():
    for path in ("../secret.txt", r"..\secret.txt", r"C:\Windows\win.ini",
                 r"\\server\share\x.txt", "CON.txt", "folder/../secret.txt", "notes.txt:secret"):
        raw = valid_plan().replace("notes/output.txt", path)
        with pytest.raises(PlanValidationError):
            validate_plan_json(raw, sample_registry())


def test_param_ref_must_be_declared_dependency():
    raw = valid_plan().replace('"depends_on": ["draft"]', '"depends_on": []')
    with pytest.raises(PlanValidationError, match="declared dependency"):
        validate_plan_json(raw, sample_registry())


def test_param_ref_requires_an_existing_output_and_compatible_type():
    raw = valid_plan().replace('"output": "text"', '"output": "not_declared"')
    with pytest.raises(PlanValidationError, match="does not declare output"):
        validate_plan_json(raw, sample_registry())


def test_cycles_are_rejected():
    raw = """{"version":1,"nodes":[
      {"id":"first","skill":"draft_text","params":{"prompt":"x"},"depends_on":["second"]},
      {"id":"second","skill":"draft_text","params":{"prompt":"y"},"depends_on":["first"]}
    ]}"""
    with pytest.raises(PlanValidationError, match="cycle"):
        validate_plan_json(raw, sample_registry())


def test_plan_size_depth_and_node_count_limits_are_enforced():
    with pytest.raises(PlanValidationError, match="64 KiB"):
        validate_plan_json(" " + ("x" * 70000), sample_registry())
    nested = '{"version":1,"nodes":[{"id":"one","skill":"draft_text","params":{"prompt":' + ("[" * 20) + '"x"' + ("]" * 20) + '}}]}'
    with pytest.raises(PlanValidationError, match="nesting"):
        validate_plan_json(nested, sample_registry())
    nodes = ",".join(f'{{"id":"node{i}","skill":"draft_text","params":{{"prompt":"x"}}}}' for i in range(9))
    with pytest.raises(PlanValidationError, match="between 1 and 8"):
        validate_plan_json('{"version":1,"nodes":[' + nodes + ']}', sample_registry())


def test_risk_and_authority_fields_cannot_be_nested_inside_json_parameters():
    spec = SkillSpec(
        "json_input", 1, "Accept data.",
        params=(ParamSpec("payload", ValueType.JSON),),
    )
    registry = SkillRegistry([spec])
    registry.freeze()
    raw = '{"version":1,"nodes":[{"id":"one","skill":"json_input","params":{"payload":{"nested":{"permission":"L1_AUTO"}}}}]}'
    with pytest.raises(PlanValidationError, match="reserved authority"):
        validate_plan_json(raw, registry)


def test_integer_never_accepts_bool_and_path_parameter_is_workspace_relative():
    spec = SkillSpec(
        "number_input", 1, "Accept strict values.",
        params=(ParamSpec("count", ValueType.INTEGER), ParamSpec("path", ValueType.PATH)),
    )
    registry = SkillRegistry([spec])
    registry.freeze()
    raw = '{"version":1,"nodes":[{"id":"one","skill":"number_input","params":{"count":true,"path":"ok.txt"}}]}'
    with pytest.raises(PlanValidationError, match="integer"):
        validate_plan_json(raw, registry)


def test_registry_risk_policy_callable_requires_stable_identifier():
    with pytest.raises(RegistryError, match="risk_policy_id"):
        SkillRegistry([SkillSpec("dynamic_skill", 1, "x", risk_fn=lambda _p: RiskLevel.L2_CONFIRM)])


def test_json_parameters_are_deeply_immutable_after_validation():
    spec = SkillSpec(
        "json_input", 1, "Accept structured input.",
        params=(ParamSpec("payload", ValueType.JSON),),
    )
    registry = SkillRegistry([spec])
    registry.freeze()
    raw = '{"version":1,"nodes":[{"id":"one","skill":"json_input","params":{"payload":{"items":["a","b"]}}}]}'
    validated = validate_plan_json(raw, registry)
    payload = validated.plan.nodes[0].params["payload"]
    with pytest.raises(TypeError):
        payload["new"] = "mutation"
    assert payload["items"] == ("a", "b")
    with pytest.raises(TypeError):
        payload["items"][0] = "changed"


def test_registry_rejects_malformed_contract_types_and_boolean_versions():
    with pytest.raises(RegistryError, match="positive integer"):
        SkillRegistry([SkillSpec("draft_text", True, "Bad version.")])
    with pytest.raises(RegistryError, match="ValueType"):
        SkillRegistry([SkillSpec(
            "draft_text", 1, "Bad parameter.",
            params=(ParamSpec("text", "string"),),
        )])
    with pytest.raises(RegistryError, match="booleans"):
        SkillRegistry([SkillSpec("draft_text", 1, "Bad flag.", idempotent=1)])
