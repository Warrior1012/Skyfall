"""M4 tests for monotonic risk, BLOCK_ALL and per-output taint propagation."""
from datetime import datetime, timedelta, timezone

import pytest

from orchestrator.contracts import (
    OutputSpec, ParamRef, ParamSpec, RiskLevel, SideEffect, SkillSpec, TaskNode, ValueType,
)
from orchestrator.policy import (
    PolicyError, PolicyGate, TaintLabel, TaintLedger,
)
from orchestrator.planning import validate_plan_json
from orchestrator.registry import RegistryError, SkillRegistry
from orchestrator.state import StateStore


def test_taint_flows_through_only_declared_output_dependencies():
    registry = SkillRegistry([
        SkillSpec(
            "web_research", 1, "Read untrusted web text.",
            params=(ParamSpec("url", ValueType.STRING),),
            outputs=(OutputSpec("title", ValueType.STRING), OutputSpec("source_id", ValueType.STRING)),
            base_risk=RiskLevel.L2_CONFIRM, side_effect=SideEffect.NETWORK,
            reads_untrusted=True, uses_network=True,
        ),
        SkillSpec(
            "make_deck", 1, "Create a local deck.",
            params=(ParamSpec("title", ValueType.STRING), ParamSpec("theme", ValueType.STRING)),
            outputs=(OutputSpec("pptx", ValueType.ARTIFACT, taint_from_params=("title",)),
                     OutputSpec("theme_manifest", ValueType.JSON, taint_from_params=("theme",))),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.WORKSPACE_WRITE,
        ),
        SkillSpec(
            "upload_deck", 1, "Upload a deck.",
            params=(ParamSpec("file", ValueType.ARTIFACT),),
            base_risk=RiskLevel.L2_CONFIRM, side_effect=SideEffect.NETWORK,
            idempotent=False, uses_network=True,
        ),
    ])
    registry.freeze()
    ledger = TaintLedger()
    research = TaskNode("research", "web_research", {"url":"https://example.com"})
    deck = TaskNode("deck", "make_deck", {
        "title":ParamRef("research","title"), "theme":"corporate",
    }, ("research",))
    upload = TaskNode("upload", "upload_deck", {
        "file":ParamRef("deck","pptx"),
    }, ("deck",))
    gate = PolicyGate(registry, taint_ledger=ledger)

    research_taints = ledger.record_outputs("research", registry.get("web_research"), research.params)
    assert research_taints["title"] == frozenset({TaintLabel.UNTRUSTED})
    deck_taints = ledger.record_outputs("deck", registry.get("make_deck"), deck.params)
    assert deck_taints["pptx"] == frozenset({TaintLabel.UNTRUSTED})
    assert deck_taints["theme_manifest"] == frozenset()

    # A local workspace write does not get a blanket taint escalation.
    deck_decision = gate.assess(
        plan_digest="a"*64, plan_id="plan-1", node=deck,
        resolved_params={"title":"Research title","theme":"corporate"},
    )
    assert deck_decision.risk_level == RiskLevel.L2_CONFIRM
    assert deck_decision.tainted_inputs == ("title",)

    upload_decision = gate.assess(
        plan_digest="a"*64, plan_id="plan-1", node=upload, resolved_params={"file":"workspace/deck.pptx"},
    )
    assert upload_decision.risk_level == RiskLevel.L3_EXPLICIT
    assert upload_decision.requires_approval
    assert upload_decision.tainted_inputs == ("file",)


def test_missing_paramref_provenance_fails_closed():
    registry = SkillRegistry([
        SkillSpec("copy_text",1,"Copy",params=(ParamSpec("text",ValueType.STRING),))
    ])
    registry.freeze()
    node = TaskNode("copy","copy_text",{"text":ParamRef("missing","text")})
    gate = PolicyGate(registry)
    with pytest.raises(PolicyError,match="Missing provenance"):
        gate.assess(plan_digest="a"*64,plan_id="plan-1",node=node,resolved_params={"text":"hello"})


def test_dynamic_risk_can_raise_but_never_lower_the_contract_floor():
    registry = SkillRegistry([
        SkillSpec(
            "risky_action",1,"Risky",
            params=(ParamSpec("target",ValueType.STRING),),
            base_risk=RiskLevel.L2_CONFIRM,side_effect=SideEffect.NONE,
            risk_policy_id="target-policy",risk_policy_version=2,
            risk_fn=lambda params: RiskLevel.L1_AUTO,
        )
    ])
    registry.freeze()
    node = TaskNode("one","risky_action",{"target":"ordinary"})
    decision = PolicyGate(registry).assess(
        plan_digest="a"*64,plan_id="plan-1",node=node,resolved_params={"target":"ordinary"}
    )
    assert decision.risk_level == RiskLevel.L2_CONFIRM


def test_dynamic_risk_policy_invalid_return_fails_closed():
    registry = SkillRegistry([
        SkillSpec(
            "bad_policy",1,"Bad",
            base_risk=RiskLevel.L1_AUTO,side_effect=SideEffect.NONE,
            risk_policy_id="bad-policy",risk_fn=lambda _params:"L1_AUTO",
        )
    ])
    registry.freeze()
    node = TaskNode("one","bad_policy",{})
    with pytest.raises(PolicyError,match="must return a RiskLevel"):
        PolicyGate(registry).assess(plan_digest="a"*64,plan_id="plan-1",node=node,resolved_params={})


def test_block_all_rule_is_a_hard_block_even_with_confirmable_risk():
    registry = SkillRegistry([
        SkillSpec("open_url_safe",1,"Open URL",params=(ParamSpec("url",ValueType.STRING),),
                  base_risk=RiskLevel.L2_CONFIRM,side_effect=SideEffect.NETWORK,uses_network=True)
    ])
    registry.freeze()
    node=TaskNode("one","open_url_safe",{"url":"https://bank.example"})
    gate=PolicyGate(
        registry,
        blocklist_provider=lambda:[{
            "action":"BLOCK_ALL","match_type":"url_domain","pattern":"bank.example","enabled":1
        }],
    )
    decision=gate.assess(plan_digest="a"*64,plan_id="plan-1",node=node,resolved_params={"url":"https://bank.example"})
    assert decision.blocked
    assert not decision.requires_approval
    assert decision.approval_hash is None


def test_l3_requires_typed_confirmation_and_approval_is_single_use(tmp_path):
    registry = SkillRegistry([
        SkillSpec("publish_item",1,"Publish",params=(ParamSpec("body",ValueType.STRING),),
                  base_risk=RiskLevel.L3_EXPLICIT,side_effect=SideEffect.NETWORK,
                  idempotent=False,uses_network=True)
    ])
    registry.freeze()
    node=TaskNode("publish","publish_item",{"body":"hello"})
    validator = validate_plan_json(
        '{"version":1,"nodes":[{"id":"publish","skill":"publish_item","params":{"body":"hello"}}]}',
        registry,
    )
    store=StateStore(tmp_path/"state.db")
    store.create_plan(validator,plan_id="plan-1",registry=registry)
    gate=PolicyGate(registry,store)
    decision=gate.assess(plan_digest=validator.digest,plan_id="plan-1",node=node,resolved_params={"body":"hello"})
    with pytest.raises(PolicyError,match="typed confirmation"):
        gate.record_human_approval(decision,confirmation_channel="voice")
    approval_id=gate.record_human_approval(decision,confirmation_channel="typed")
    receipt=gate.consume_approval(decision,approval_id)
    assert receipt.approved and receipt.risk_level == RiskLevel.L3_EXPLICIT
    with pytest.raises(PolicyError,match="consumed"):
        gate.consume_approval(decision,approval_id)


def test_output_taint_sources_are_validated_and_versioned_in_registry_digest():
    with pytest.raises(RegistryError,match="unknown or duplicate"):
        SkillRegistry([
            SkillSpec(
                "bad_output",1,"Bad",
                params=(ParamSpec("source",ValueType.STRING),),
                outputs=(OutputSpec("result",ValueType.STRING,taint_from_params=("not_a_param",)),),
            )
        ])
    base=SkillSpec(
        "make_output",1,"Create",
        params=(ParamSpec("source",ValueType.STRING),),
        outputs=(OutputSpec("result",ValueType.STRING,taint_from_params=("source",)),),
    )
    changed=SkillSpec(
        "make_output",1,"Create",
        params=(ParamSpec("source",ValueType.STRING),),
        outputs=(OutputSpec("result",ValueType.STRING,taint_from_params=()),),
    )
    first=SkillRegistry([base]); first.freeze()
    second=SkillRegistry([changed]); second.freeze()
    assert first.digest != second.digest


def test_output_taint_ledger_is_append_only_and_prevents_declassification():
    registry=SkillRegistry([
        SkillSpec("read_web",1,"Read",outputs=(OutputSpec("text",ValueType.STRING),),reads_untrusted=True)
    ])
    registry.freeze()
    ledger=TaintLedger()
    spec=registry.get("read_web")
    ledger.record_outputs("one",spec,{})
    with pytest.raises(PolicyError,match="immutable"):
        ledger.record_outputs("one",spec,{})


def test_network_direction_is_pinned_in_registry_digest():
    inbound = SkillSpec(
        "network_task",1,"Network",side_effect=SideEffect.NETWORK,
        uses_network=True,network_read_only=True,
    )
    outbound = SkillSpec(
        "network_task",1,"Network",side_effect=SideEffect.NETWORK,
        uses_network=True,network_read_only=False,
    )
    first=SkillRegistry([inbound]); first.freeze()
    second=SkillRegistry([outbound]); second.freeze()
    assert first.digest != second.digest


def test_policy_rejects_plan_registry_or_skill_version_drift(tmp_path):
    original=SkillRegistry([
        SkillSpec("safe_read",1,"Read",base_risk=RiskLevel.L1_AUTO,side_effect=SideEffect.NONE)
    ])
    original.freeze()
    validated=validate_plan_json(
        '{"version":1,"nodes":[{"id":"read","skill":"safe_read","params":{}}]}',
        original,
    )
    store=StateStore(tmp_path/"state.db")
    store.create_plan(validated,plan_id="pinned-plan",registry=original)
    changed=SkillRegistry([
        SkillSpec("safe_read",2,"Read v2",base_risk=RiskLevel.L1_AUTO,side_effect=SideEffect.NONE)
    ])
    changed.freeze()
    node=TaskNode("read","safe_read",{})
    with pytest.raises(PolicyError,match="Registry schema"):
        PolicyGate(changed,store).assess(
            plan_digest=validated.digest,plan_id="pinned-plan",node=node,resolved_params={}
        )


def test_sensitive_output_taint_escalates_external_network_write():
    registry=SkillRegistry([
        SkillSpec(
            "read_private",1,"Read private local content.",
            params=(ParamSpec("path",ValueType.PATH),),
            outputs=(OutputSpec("content",ValueType.STRING,sensitive=True),),
            base_risk=RiskLevel.L1_AUTO,side_effect=SideEffect.NONE,
        ),
        SkillSpec(
            "send_content",1,"Send content externally.",
            params=(ParamSpec("body",ValueType.STRING),),
            base_risk=RiskLevel.L2_CONFIRM,side_effect=SideEffect.NETWORK,
            idempotent=False,uses_network=True,
        ),
    ])
    registry.freeze()
    ledger=TaintLedger()
    source=TaskNode("source","read_private",{"path":"notes/private.txt"})
    send=TaskNode("send","send_content",{"body":ParamRef("source","content")},("source",))
    ledger.record_outputs("source",registry.get("read_private"),source.params)
    assert ledger.get("source","content") == frozenset({TaintLabel.SENSITIVE})
    decision=PolicyGate(registry,taint_ledger=ledger).assess(
        plan_digest="e"*64,plan_id="p-sensitive",node=send,resolved_params={"body":"private"}
    )
    assert decision.risk_level == RiskLevel.L3_EXPLICIT
    assert decision.tainted_inputs == ("body",)


def test_network_read_only_receives_untrusted_outputs_without_exfiltration_escalation():
    registry=SkillRegistry([
        SkillSpec(
            "read_web",1,"Fetch remote content.",
            outputs=(OutputSpec("content",ValueType.STRING),),
            base_risk=RiskLevel.L2_CONFIRM,side_effect=SideEffect.NETWORK,
            reads_untrusted=True,uses_network=True,network_read_only=True,
        )
    ])
    registry.freeze()
    node=TaskNode("read","read_web",{})
    decision=PolicyGate(registry).assess(
        plan_digest="f"*64,plan_id="p-web",node=node,resolved_params={}
    )
    assert decision.risk_level == RiskLevel.L2_CONFIRM
    assert decision.approval_hash is not None


def test_sensitive_param_contract_taints_only_declared_output_dependencies():
    registry = SkillRegistry([
        SkillSpec(
            "read_private", 1, "Read a private local input.",
            params=(ParamSpec("path", ValueType.STRING, sensitive=True),),
            outputs=(
                OutputSpec("content", ValueType.STRING, taint_from_params=("path",)),
                OutputSpec("public_marker", ValueType.BOOLEAN, taint_from_params=()),
            ),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        )
    ])
    registry.freeze()
    node = TaskNode("read", "read_private", {"path": "C:/private/notes.txt"})
    ledger = TaintLedger()
    recorded = ledger.record_outputs("read", registry.get("read_private"), node.params)

    assert recorded["content"] == frozenset({TaintLabel.SENSITIVE})
    assert recorded["public_marker"] == frozenset()


def test_sensitive_literal_param_escalates_external_write_to_l3():
    registry = SkillRegistry([
        SkillSpec(
            "send_private", 1, "Send private data externally.",
            params=(ParamSpec("body", ValueType.STRING, sensitive=True),),
            base_risk=RiskLevel.L2_CONFIRM, side_effect=SideEffect.NETWORK,
            uses_network=True, idempotent=False,
        )
    ])
    registry.freeze()
    node = TaskNode("send", "send_private", {"body": "private customer details"})
    decision = PolicyGate(registry).assess(
        plan_digest="c" * 64,
        plan_id="sensitive-plan",
        node=node,
        resolved_params={"body": "private customer details"},
    )
    assert decision.risk_level == RiskLevel.L3_EXPLICIT
    assert decision.requires_approval
    assert decision.tainted_inputs == ("body",)
