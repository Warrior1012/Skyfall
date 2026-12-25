"""M5 tests for sequential DAG execution, approvals, verification and cancellation."""
import json
import sqlite3
import pytest

from orchestrator.contracts import (
    OutputSpec, ParamRef, ParamSpec, RiskLevel, SideEffect, SkillSpec, ValueType,
)
from orchestrator.executor import ExecutionError, Executor
from orchestrator.policy import PolicyGate
from orchestrator.planning import validate_plan_json
from orchestrator.registry import SkillRegistry
from orchestrator.skills.base import (
    CancellationToken, SkillBindingError, SkillRuntimeRegistry,
)
from orchestrator.state import StateError, StateStore
from orchestrator.workspace import Workspace


def setup_plan(tmp_path, registry, raw, plan_id="plan-001"):
    registry.freeze()
    validated=validate_plan_json(raw,registry)
    store=StateStore(tmp_path/"state.db")
    store.create_plan(validated,plan_id=plan_id,registry=registry)
    policy=PolicyGate(registry,store)
    runtime=SkillRuntimeRegistry(registry)
    return validated,store,policy,runtime,Workspace(tmp_path/"workspaces",plan_id,min_free_disk_bytes=0)


def test_executor_runs_sequentially_resolves_refs_and_verifies_artifact(tmp_path):
    registry=SkillRegistry([
        SkillSpec(
            "make_text",1,"Create text.",
            params=(ParamSpec("prompt",ValueType.STRING),),
            outputs=(OutputSpec("text",ValueType.STRING),),
            base_risk=RiskLevel.L1_AUTO,side_effect=SideEffect.NONE,
        ),
        SkillSpec(
            "write_text",1,"Write a workspace artifact.",
            params=(ParamSpec("body",ValueType.STRING),ParamSpec("path",ValueType.PATH)),
            outputs=(OutputSpec("artifact",ValueType.ARTIFACT),),
            base_risk=RiskLevel.L2_CONFIRM,side_effect=SideEffect.WORKSPACE_WRITE,
            idempotent=True,
        ),
    ])
    raw="""{
      "version":1,"objective":"Create and save a note","nodes":[
        {"id":"draft","skill":"make_text","params":{"prompt":"Hello"}},
        {"id":"save","skill":"write_text","params":{
          "body":{"$ref":{"node":"draft","output":"text"}},"path":"notes/result.txt"
        },"depends_on":["draft"]}
      ]
    }"""
    validated,store,policy,runtime,workspace=setup_plan(tmp_path,registry,raw)
    order=[]
    runtime.register("make_text",1,execute=lambda ctx,params:(order.append("draft") or {"text":params["prompt"]+" world"}))
    def write(ctx,params):
        order.append("save")
        ctx.workspace.write_bytes(params["path"],params["body"].encode("utf-8"))
        return {"artifact":params["path"]}
    def verify(ctx,params,outputs):
        return ctx.workspace.describe(outputs["artifact"]).size_bytes > 0
    runtime.register("write_text",1,execute=write,verify=verify)
    runtime.freeze()
    executor=Executor(registry,store,policy,runtime)
    def approve(decision):
        return policy.record_human_approval(decision,confirmation_channel="typed")
    result=executor.run(validated,plan_id="plan-001",workspace=workspace,approval_handler=approve)
    assert result.status=="completed"
    assert result.completed_nodes==("draft","save")
    assert order==["draft","save"]
    assert workspace.read_bytes("notes/result.txt")==b"Hello world"
    artifacts=store.list_artifacts("plan-001")
    assert len(artifacts)==1
    assert artifacts[0]["relative_path"]=="notes/result.txt"
    assert len(artifacts[0]["sha256"])==64
    assert [row["state"] for row in store.list_nodes("plan-001")]==["completed","completed"]
    assert store.get_plan("plan-001")["status"]=="completed"


def test_executor_pauses_for_approval_and_resumes_only_when_requested(tmp_path):
    registry=SkillRegistry([
        SkillSpec(
            "write_file",1,"Write a file.",
            params=(ParamSpec("path",ValueType.PATH),ParamSpec("body",ValueType.STRING)),
            outputs=(OutputSpec("artifact",ValueType.ARTIFACT),),
            base_risk=RiskLevel.L2_CONFIRM,side_effect=SideEffect.WORKSPACE_WRITE,
        )
    ])
    raw='{"version":1,"nodes":[{"id":"write","skill":"write_file","params":{"path":"a.txt","body":"hello"}}]}'
    validated,store,policy,runtime,workspace=setup_plan(tmp_path,registry,raw)
    def execute(ctx,params):
        ctx.workspace.write_bytes(params["path"],params["body"].encode())
        return {"artifact":params["path"]}
    runtime.register("write_file",1,execute=execute,verify=lambda ctx,p,o:ctx.workspace.describe(o["artifact"]).size_bytes==5)
    runtime.freeze()
    executor=Executor(registry,store,policy,runtime)
    paused=executor.run(validated,plan_id="plan-001",workspace=workspace)
    assert paused.status=="paused"
    assert store.list_nodes("plan-001")[0]["state"]=="awaiting_approval"
    assert not workspace.safe_path("a.txt").exists()
    still_paused=executor.run(validated,plan_id="plan-001",workspace=workspace)
    assert still_paused.status=="paused"
    assert not workspace.safe_path("a.txt").exists()
    approve=lambda decision:policy.record_human_approval(decision,confirmation_channel="typed")
    completed=executor.run(
        validated,plan_id="plan-001",workspace=workspace,
        approval_handler=approve,resume=True,
    )
    assert completed.status=="completed"
    assert workspace.read_bytes("a.txt")==b"hello"


def test_uncertain_network_side_effect_becomes_outcome_unknown(tmp_path):
    registry=SkillRegistry([
        SkillSpec(
            "publish",1,"Publish a remote item.",
            params=(ParamSpec("text",ValueType.STRING),),
            outputs=(),
            base_risk=RiskLevel.L3_EXPLICIT,side_effect=SideEffect.NETWORK,
            idempotent=False,uses_network=True,
        )
    ])
    raw='{"version":1,"nodes":[{"id":"publish","skill":"publish","params":{"text":"hello"}}]}'
    validated,store,policy,runtime,workspace=setup_plan(tmp_path,registry,raw)
    side_effects=[]
    runtime.register(
        "publish",1,
        execute=lambda ctx,params:(side_effects.append(params["text"]) or {}),
        verify=lambda ctx,params,outputs:False,
    )
    runtime.freeze()
    executor=Executor(registry,store,policy,runtime)
    approve=lambda decision:policy.record_human_approval(decision,confirmation_channel="typed")
    result=executor.run(validated,plan_id="plan-001",workspace=workspace,approval_handler=approve)
    assert result.status=="interrupted"
    assert side_effects==["hello"]
    assert store.list_nodes("plan-001")[0]["state"]=="outcome_unknown"
    assert store.get_plan("plan-001")["status"]=="interrupted"


def test_task_cancellation_is_per_execution_and_stops_before_skill_start(tmp_path):
    registry=SkillRegistry([
        SkillSpec("simple",1,"No-op",outputs=(),base_risk=RiskLevel.L1_AUTO,side_effect=SideEffect.NONE)
    ])
    raw='{"version":1,"nodes":[{"id":"one","skill":"simple","params":{}}]}'
    validated,store,policy,runtime,workspace=setup_plan(tmp_path,registry,raw)
    calls=[]
    runtime.register("simple",1,execute=lambda ctx,params:(calls.append(1) or {}))
    runtime.freeze()
    token=CancellationToken()
    token.cancel()
    result=Executor(registry,store,policy,runtime).run(
        validated,plan_id="plan-001",workspace=workspace,cancellation=token,
    )
    assert result.status=="cancelled"
    assert calls==[]
    assert store.list_nodes("plan-001")[0]["state"]=="cancelled"


def test_runtime_registry_requires_verifier_for_side_effecting_skill():
    registry=SkillRegistry([
        SkillSpec("write_file",1,"Write",side_effect=SideEffect.WORKSPACE_WRITE)
    ])
    registry.freeze()
    runtime=SkillRuntimeRegistry(registry)
    with pytest.raises(SkillBindingError,match="requires a post-condition verifier"):
        runtime.register("write_file",1,execute=lambda ctx,params:{})


def test_missing_runtime_binding_blocks_without_leaving_plan_running(tmp_path):
    registry=SkillRegistry([
        SkillSpec("unbound_skill",1,"No implementation",side_effect=SideEffect.NONE)
    ])
    raw='{"version":1,"nodes":[{"id":"one","skill":"unbound_skill","params":{}}]}'
    validated,store,policy,runtime,workspace=setup_plan(tmp_path,registry,raw)
    runtime.freeze()
    result=Executor(registry,store,policy,runtime).run(
        validated,plan_id="plan-001",workspace=workspace,
    )
    assert result.status=="blocked"
    assert store.get_plan("plan-001")["status"]=="blocked"
    assert store.list_nodes("plan-001")[0]["state"]=="blocked"


def test_cancellation_after_remote_side_effect_marks_outcome_unknown(tmp_path):
    registry=SkillRegistry([
        SkillSpec(
            "send_message",1,"Send one message.",
            params=(ParamSpec("body",ValueType.STRING),),
            outputs=(),base_risk=RiskLevel.L3_EXPLICIT,
            side_effect=SideEffect.NETWORK,idempotent=False,uses_network=True,
        )
    ])
    raw='{"version":1,"nodes":[{"id":"send","skill":"send_message","params":{"body":"hello"}}]}'
    validated,store,policy,runtime,workspace=setup_plan(tmp_path,registry,raw)
    sent=[]
    token=CancellationToken()
    def send(ctx,params):
        sent.append(params["body"])
        ctx.cancellation.cancel()
        return {}
    runtime.register("send_message",1,execute=send,verify=lambda ctx,p,o:False)
    runtime.freeze()
    approve=lambda decision:policy.record_human_approval(decision,confirmation_channel="typed")
    result=Executor(registry,store,policy,runtime).run(
        validated,plan_id="plan-001",workspace=workspace,
        approval_handler=approve,cancellation=token,
    )
    assert sent==["hello"]
    assert result.status=="interrupted"
    assert store.list_nodes("plan-001")[0]["state"]=="outcome_unknown"



def test_completed_sensitive_dependency_cannot_be_resumed_from_redacted_history(tmp_path):
    registry=SkillRegistry([
        SkillSpec(
            "inspect",1,"Read UI labels.",
            outputs=(OutputSpec("snapshot",ValueType.JSON,sensitive=True),),
            base_risk=RiskLevel.L1_AUTO,side_effect=SideEffect.NONE,
            reads_untrusted=True,
        ),
        SkillSpec(
            "summarise",1,"Use the inspected labels.",
            params=(ParamSpec("snapshot",ValueType.JSON,sensitive=True),),
            outputs=(OutputSpec("done",ValueType.BOOLEAN),),
            base_risk=RiskLevel.L1_AUTO,side_effect=SideEffect.NONE,
        ),
    ])
    raw='{"version":1,"nodes":[{"id":"inspect","skill":"inspect","params":{}},{"id":"summarise","skill":"summarise","depends_on":["inspect"],"params":{"snapshot":{"$ref":{"node":"inspect","output":"snapshot"}}}}]}'
    validated,store,policy,runtime,workspace=setup_plan(tmp_path,registry,raw)
    runtime.register("inspect",1,execute=lambda _ctx,_params:{"snapshot":{"window":"Private Banking"}})
    runtime.register("summarise",1,execute=lambda ctx,params:{"done":ctx.read_sensitive_param("snapshot")["window"]=="Private Banking"})
    runtime.freeze()
    executor=Executor(registry,store,policy,runtime)
    result=executor.run(validated,plan_id="plan-001",workspace=workspace)
    assert result.status=="completed"
    rows={row["node_id"]:row for row in store.list_nodes("plan-001")}
    assert rows["inspect"]["output_json"]=="{}"
    assert "Private Banking" not in rows["inspect"]["output_json"]
    with pytest.raises(ExecutionError,match="Sensitive dependency outputs were intentionally redacted"):
        executor._hydrate_completed_nodes(validated,store.list_nodes("plan-001"),{},workspace,plan_id="plan-001")


def test_executor_rejects_wrong_output_contract_without_marking_success(tmp_path):
    registry=SkillRegistry([
        SkillSpec(
            "make_value",1,"Returns a value.",
            outputs=(OutputSpec("answer",ValueType.INTEGER),),
            base_risk=RiskLevel.L1_AUTO,side_effect=SideEffect.NONE,
        )
    ])
    raw='{"version":1,"nodes":[{"id":"one","skill":"make_value","params":{}}]}'
    validated,store,policy,runtime,workspace=setup_plan(tmp_path,registry,raw)
    runtime.register("make_value",1,execute=lambda ctx,p:{"answer":"not-an-int"})
    runtime.freeze()
    result=Executor(registry,store,policy,runtime).run(
        validated,plan_id="plan-001",workspace=workspace,
    )
    assert result.status=="failed"
    assert store.list_nodes("plan-001")[0]["state"]=="failed"
def test_keyboard_interrupt_during_non_idempotent_skill_becomes_outcome_unknown(tmp_path):
    registry=SkillRegistry([
        SkillSpec(
            "publish",1,"Publish an external item.",
            params=(ParamSpec("text",ValueType.STRING),),
            outputs=(),base_risk=RiskLevel.L3_EXPLICIT,
            side_effect=SideEffect.NETWORK,idempotent=False,uses_network=True,
        )
    ])
    raw='{"version":1,"nodes":[{"id":"publish","skill":"publish","params":{"text":"hello"}}]}'
    validated,store,policy,runtime,workspace=setup_plan(tmp_path,registry,raw)
    runtime.register("publish",1,execute=lambda _ctx,_params:(_ for _ in ()).throw(KeyboardInterrupt()),verify=lambda _ctx,_params,_outputs: True)
    runtime.freeze()
    approve=lambda decision:policy.record_human_approval(decision,confirmation_channel="typed")
    result=Executor(registry,store,policy,runtime).run(
        validated,plan_id="plan-001",workspace=workspace,approval_handler=approve,
    )
    assert result.status=="interrupted"
    assert store.list_nodes("plan-001")[0]["state"]=="outcome_unknown"
    assert store.get_plan("plan-001")["status"]=="interrupted"


def test_sensitive_outputs_are_not_persisted_in_v4_history(tmp_path):
    registry=SkillRegistry([
        SkillSpec(
            "inspect_sensitive",1,"Inspect private UI labels.",
            params=(),
            outputs=(OutputSpec("snapshot",ValueType.JSON,sensitive=True),),
            base_risk=RiskLevel.L1_AUTO,side_effect=SideEffect.NONE,
            reads_untrusted=True,
        )
    ])
    raw='{"version":1,"nodes":[{"id":"inspect","skill":"inspect_sensitive","params":{}}]}'
    validated,store,policy,runtime,workspace=setup_plan(tmp_path,registry,raw)
    runtime.register(
        "inspect_sensitive",1,
        execute=lambda _ctx,_params:{"snapshot":{"private_title":"Banking"}},
    )
    runtime.freeze()
    result=Executor(registry,store,policy,runtime).run(
        validated,plan_id="plan-001",workspace=workspace,
    )
    assert result.status=="completed"
    row=store.list_nodes("plan-001")[0]
    assert row["output_json"]=="{}"
    assert "Banking" not in row["output_json"]



def test_sensitive_paramref_uses_vault_handle_and_escalates_external_write(tmp_path):
    from orchestrator.secret_vault import SecretParamRef

    registry = SkillRegistry([
        SkillSpec(
            "read_private", 1, "Read private local content.",
            outputs=(OutputSpec("content", ValueType.STRING, sensitive=True),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        ),
        SkillSpec(
            "send_private", 1, "Send approved private content externally.",
            params=(ParamSpec("body", ValueType.STRING, sensitive=True),),
            outputs=(OutputSpec("sent", ValueType.BOOLEAN, taint_from_params=()),),
            base_risk=RiskLevel.L2_CONFIRM, side_effect=SideEffect.NETWORK,
            idempotent=False, uses_network=True,
        ),
    ])
    raw = """{
      "version":1,"objective":"Read and send approved private content","nodes":[
        {"id":"read","skill":"read_private","params":{}},
        {"id":"send","skill":"send_private","params":{
          "body":{"$ref":{"node":"read","output":"content"}}
        },"depends_on":["read"]}
      ]
    }"""
    validated, store, policy, runtime, workspace = setup_plan(tmp_path, registry, raw)
    observed = []
    secret_refs = []
    runtime.register(
        "read_private", 1,
        execute=lambda _ctx, _params: {"content": "PRIVATE-CUSTOMER-NOTE"},
    )

    def send(ctx, params):
        assert isinstance(params["body"], SecretParamRef)
        secret_refs.append(params["body"])
        assert "PRIVATE-CUSTOMER-NOTE" not in repr(params)
        assert "body" in ctx.secret_inputs
        value = ctx.read_sensitive_param("body")
        observed.append(value)
        return {"sent": value == "PRIVATE-CUSTOMER-NOTE"}

    runtime.register(
        "send_private", 1, execute=send,
        verify=lambda _ctx, _params, outputs: outputs.get("sent") is True,
    )
    runtime.freeze()
    executor = Executor(registry, store, policy, runtime)

    approvals = []
    def approve(decision):
        approvals.append(decision.risk_level)
        return policy.record_human_approval(
            decision, confirmation_channel="typed", approved_by="test",
        )

    result = executor.run(
        validated, plan_id="plan-001", workspace=workspace,
        approval_handler=approve,
    )
    assert result.status == "completed"
    assert observed == ["PRIVATE-CUSTOMER-NOTE"]
    assert approvals == [RiskLevel.L3_EXPLICIT]

    rows = {row["node_id"]: row for row in store.list_nodes("plan-001")}
    assert rows["read"]["output_json"] == "{}"
    assert "PRIVATE-CUSTOMER-NOTE" not in repr(rows)
    assert len(secret_refs) == 1 and isinstance(secret_refs[0], SecretParamRef)
    assert "plan-001" not in executor._session_outputs
    assert "plan-001" not in executor._plan_vaults
    assert "plan-001" not in executor._session_outputs
    assert "plan-001" not in executor._plan_vaults


def test_direct_sensitive_skill_input_is_replaced_before_skill_boundary(tmp_path):
    from orchestrator.secret_vault import SecretParamRef

    registry = SkillRegistry([
        SkillSpec(
            "send_token", 1, "Send a user-approved token.",
            params=(ParamSpec("token", ValueType.STRING, sensitive=True),),
            outputs=(OutputSpec("sent", ValueType.BOOLEAN, taint_from_params=()),),
            base_risk=RiskLevel.L3_EXPLICIT, side_effect=SideEffect.NETWORK,
            idempotent=False, uses_network=True,
        )
    ])
    raw = (
        '{"version":1,"nodes":[{"id":"send","skill":"send_token",'
        '"params":{"token":"DO-NOT-PERSIST-TOKEN"}}]}'
    )
    validated, store, policy, runtime, workspace = setup_plan(tmp_path, registry, raw)
    seen = []

    def execute(ctx, params):
        assert isinstance(params["token"], SecretParamRef)
        assert "DO-NOT-PERSIST-TOKEN" not in repr(params)
        seen.append(ctx.read_sensitive_param("token"))
        return {"sent": True}

    runtime.register("send_token", 1, execute=execute, verify=lambda _c, _p, out: out["sent"] is True)
    runtime.freeze()
    executor = Executor(registry, store, policy, runtime)
    result = executor.run(
        validated, plan_id="plan-001", workspace=workspace,
        approval_handler=lambda decision: policy.record_human_approval(
            decision, confirmation_channel="typed",
        ),
    )

    assert result.status == "completed"
    assert seen == ["DO-NOT-PERSIST-TOKEN"]
    assert store.list_nodes("plan-001")[0]["params_json"] != raw
    assert "DO-NOT-PERSIST-TOKEN" not in repr(store.list_nodes("plan-001"))
    assert "DO-NOT-PERSIST-TOKEN" not in repr(executor._session_outputs)
    assert "plan-001" not in executor._session_outputs
    assert "plan-001" not in executor._plan_vaults


def test_credential_like_value_on_plain_skill_param_is_rejected_before_skill_call(tmp_path):
    from orchestrator.contracts import ParamSpec, ValueType
    credential = "ghp_abcdefghijklmnopqrstuvwxyz1234567890"
    registry = SkillRegistry([
        SkillSpec(
            "plain_sink", 1, "Accept ordinary text only.",
            params=(ParamSpec("payload", ValueType.STRING),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        )
    ])
    raw = (
        '{"version":1,"objective":"Use token ' + credential + '",'
        '"nodes":[{"id":"sink","skill":"plain_sink","params":{"payload":"' + credential + '"}}]}'
    )
    validated, store, policy, runtime, workspace = setup_plan(tmp_path, registry, raw)
    calls = []
    runtime.register(
        "plain_sink", 1,
        execute=lambda _ctx, _params: calls.append("called") or {},
    )
    runtime.freeze()
    result = Executor(registry, store, policy, runtime).run(
        validated, plan_id="plan-001", workspace=workspace,
    )

    assert result.status == "blocked"
    assert result.error_code == "E_EXEC_POLICY"
    assert calls == []
    with sqlite3.connect(store.path) as con:
        objective = con.execute(
            "SELECT objective FROM v4_plans WHERE plan_id='plan-001'"
        ).fetchone()[0]
        params_json = con.execute(
            "SELECT params_json FROM v4_plan_nodes WHERE plan_id='plan-001'"
        ).fetchone()[0]
    assert objective == "[redacted]"
    assert credential not in params_json
    assert "[redacted]" in params_json


def test_state_store_rejects_credential_like_artifact_path_metadata(tmp_path):
    credential = "ghp_abcdefghijklmnopqrstuvwxyz1234567890"
    registry = SkillRegistry([
        SkillSpec(
            "safe", 1, "No-op.",
            outputs=(OutputSpec("done", ValueType.BOOLEAN),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        )
    ])
    _validated, store, _policy, _runtime, _workspace = setup_plan(
        tmp_path, registry,
        '{"version":1,"nodes":[{"id":"safe","skill":"safe","params":{}}]}',
    )
    with pytest.raises(StateError, match="Credential-like artifact path"):
        store.add_artifact(
            "plan-001",
            relative_path="exports/" + credential + ".txt",
            sha256="a" * 64,
            size_bytes=123,
            node_id="safe",
        )


def test_sensitive_artifact_is_not_registered_in_durable_artifact_metadata(tmp_path):
    registry = SkillRegistry([
        SkillSpec(
            "import_private", 1, "Import one private local artifact.",
            outputs=(OutputSpec("artifact", ValueType.ARTIFACT, sensitive=True),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        )
    ])
    raw = '{"version":1,"nodes":[{"id":"import","skill":"import_private","params":{}}]}'
    validated, store, policy, runtime, workspace = setup_plan(tmp_path, registry, raw)

    def execute(ctx, _params):
        artifact = ctx.workspace.write_bytes(
            "private/customer-data.txt", b"local private content",
        )
        return {"artifact": artifact.relative_path}

    runtime.register("import_private", 1, execute=execute)
    runtime.freeze()
    result = Executor(registry, store, policy, runtime).run(
        validated, plan_id="plan-001", workspace=workspace,
    )

    assert result.status == "completed"
    assert workspace.describe("private/customer-data.txt").size_bytes > 0
    assert store.list_artifacts("plan-001") == ()
    with sqlite3.connect(store.path) as con:
        output_json = con.execute(
            "SELECT output_json FROM v4_plan_nodes WHERE plan_id='plan-001' AND node_id='import'"
        ).fetchone()[0]
    assert output_json == "{}"


def test_credential_like_skill_output_is_tainted_and_never_persisted(tmp_path):
    from orchestrator.policy import TaintLabel

    credential = "ghp_abcdefghijklmnopqrstuvwxyz1234567890"
    registry = SkillRegistry([
        SkillSpec(
            "produce_text", 1, "Return a string output.",
            outputs=(OutputSpec("summary", ValueType.STRING),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        )
    ])
    raw = '{"version":1,"nodes":[{"id":"producer","skill":"produce_text","params":{}}]}'
    validated, store, policy, runtime, workspace = setup_plan(tmp_path, registry, raw)
    runtime.register("produce_text", 1, execute=lambda _ctx, _params: {"summary": credential})
    runtime.freeze()

    result = Executor(registry, store, policy, runtime).run(
        validated, plan_id="plan-001", workspace=workspace,
    )

    assert result.status == "completed"
    assert TaintLabel.SENSITIVE in policy.taint_ledger.get("producer", "summary")
    with sqlite3.connect(store.path) as con:
        output_json = con.execute(
            "SELECT output_json FROM v4_plan_nodes WHERE plan_id='plan-001' AND node_id='producer'"
        ).fetchone()[0]
    assert output_json == "{}"


def test_state_store_rejects_credential_like_output_even_when_called_directly(tmp_path):
    credential = "ghp_abcdefghijklmnopqrstuvwxyz1234567890"
    registry = SkillRegistry([
        SkillSpec(
            "plain", 1, "Test output persistence.",
            outputs=(OutputSpec("summary", ValueType.STRING),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        )
    ])
    validated, store, _policy, _runtime, _workspace = setup_plan(
        tmp_path, registry,
        '{"version":1,"nodes":[{"id":"plain","skill":"plain","params":{}}]}',
    )
    store.transition_node("plan-001", "plain", "running")
    with pytest.raises(StateError, match="Credential-like node output"):
        store.transition_node(
            "plan-001", "plain", "completed",
            output={"summary": credential},
        )


def test_sensitive_inputs_are_staged_before_policy_callbacks_and_reused_on_resume(tmp_path, monkeypatch):
    import orchestrator.policy as policy_module
    from orchestrator.secret_vault import SecretParamRef

    literal = "POLICY-MUST-NEVER-SEE-THIS-SECRET"
    policy_refs = []
    blocklist_contexts = []

    def risk_fn(params):
        value = params["token"]
        assert isinstance(value, SecretParamRef)
        assert literal not in repr(params)
        policy_refs.append(value)
        return RiskLevel.L2_CONFIRM

    registry = SkillRegistry([
        SkillSpec(
            "consume_token", 1, "Consume an approved local token.",
            params=(ParamSpec("token", ValueType.STRING, sensitive=True),),
            outputs=(OutputSpec("accepted", ValueType.BOOLEAN, taint_from_params=()),),
            base_risk=RiskLevel.L2_CONFIRM, side_effect=SideEffect.NONE,
            risk_policy_id="test-sensitive-staging-v1",
            risk_fn=risk_fn,
        )
    ])
    raw = (
        '{"version":1,"nodes":[{"id":"consume","skill":"consume_token",'
        '"params":{"token":"' + literal + '"}}]}'
    )
    validated, store, _policy, runtime, workspace = setup_plan(tmp_path, registry, raw)
    monkeypatch.setattr(
        policy_module, "_matches_block_all",
        lambda entries, context: blocklist_contexts.append(context) or None,
    )
    policy = PolicyGate(registry, store, blocklist_provider=lambda: ())
    seen_by_skill = []

    def execute(ctx, params):
        assert isinstance(params["token"], SecretParamRef)
        assert literal not in repr(params)
        seen_by_skill.append(ctx.read_sensitive_param("token"))
        return {"accepted": True}

    runtime.register("consume_token", 1, execute=execute)
    runtime.freeze()
    executor = Executor(registry, store, policy, runtime)

    first = executor.run(
        validated, plan_id="plan-001", workspace=workspace,
        approval_handler=lambda _decision: None,
    )
    assert first.status == "paused"
    first_ref = executor._staged_secret_inputs["plan-001"][("consume", "token")]
    vault = executor._plan_vaults["plan-001"]
    assert vault.contains(first_ref)
    assert literal not in repr(policy_refs)
    assert literal not in " ".join(blocklist_contexts)

    second = executor.run(
        validated, plan_id="plan-001", workspace=workspace,
        approval_handler=lambda decision: policy.record_human_approval(
            decision, confirmation_channel="typed",
        ),
        resume=True,
    )
    assert second.status == "completed"
    assert policy_refs == [first_ref, first_ref]
    assert seen_by_skill == [literal]
    assert literal not in " ".join(blocklist_contexts)
    assert "plan-001" not in executor._staged_secret_inputs
    assert "plan-001" not in executor._plan_vaults


def test_sensitive_param_cannot_flow_to_non_sensitive_paramref_consumer(tmp_path):
    registry = SkillRegistry([
        SkillSpec(
            "read_secret", 1, "Read a secret.",
            outputs=(OutputSpec("content", ValueType.STRING, sensitive=True),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        ),
        SkillSpec(
            "bad_sink", 1, "Unsafe consumer.",
            params=(ParamSpec("body", ValueType.STRING, sensitive=False),),
            outputs=(), base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        ),
    ])
    raw = """{
      "version":1,"nodes":[
        {"id":"read","skill":"read_secret","params":{}},
        {"id":"sink","skill":"bad_sink","params":{
          "body":{"$ref":{"node":"read","output":"content"}}
        },"depends_on":["read"]}
      ]
    }"""
    validated, store, policy, runtime, workspace = setup_plan(tmp_path, registry, raw)
    calls = []
    runtime.register("read_secret", 1, execute=lambda _c, _p: {"content": "SECRET"})
    runtime.register("bad_sink", 1, execute=lambda _c, _p: (calls.append(True) or {}))
    runtime.freeze()
    executor = Executor(registry, store, policy, runtime)
    result = executor.run(validated, plan_id="plan-001", workspace=workspace)

    assert result.status == "blocked"
    assert calls == []
    assert store.list_nodes("plan-001")[1]["state"] == "blocked"
    executor.clear_plan_secrets("plan-001")


def test_executor_redacts_legacy_output_that_becomes_sensitive_by_input_taint(tmp_path):
    registry = SkillRegistry([
        SkillSpec(
            "read_user_file", 1, "Read private file.",
            params=(ParamSpec("path", ValueType.STRING, sensitive=True),),
            outputs=(OutputSpec("content", ValueType.STRING),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        )
    ])
    raw = (
        '{"version":1,"nodes":[{"id":"read","skill":"read_user_file",'
        '"params":{"path":"C:/private/customer-notes.txt"}}]}'
    )
    validated, store, policy, runtime, workspace = setup_plan(tmp_path, registry, raw)
    runtime.register(
        "read_user_file", 1,
        execute=lambda ctx, params: {"content": ctx.read_sensitive_param("path") + ":private"},
    )
    runtime.freeze()
    executor = Executor(registry, store, policy, runtime)
    result = executor.run(validated, plan_id="plan-001", workspace=workspace)

    assert result.status == "completed"
    row = store.list_nodes("plan-001")[0]
    assert row["output_json"] == "{}"
    assert "customer-notes.txt" not in repr(row)
    assert "customer-notes.txt" not in repr(executor._session_outputs)
    executor.clear_plan_secrets("plan-001")


def test_resume_redacts_legacy_sensitive_artifact_metadata_without_deleting_file(tmp_path):
    import hashlib

    registry = SkillRegistry([
        SkillSpec(
            "import_private", 1, "Import a private local artifact.",
            outputs=(OutputSpec("artifact", ValueType.ARTIFACT, sensitive=True),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        )
    ])
    raw = '{"version":1,"nodes":[{"id":"import","skill":"import_private","params":{}}]}'
    validated, store, policy, runtime, workspace = setup_plan(tmp_path, registry, raw)

    artifact_bytes = b"customer private artifact bytes"
    artifact = workspace.write_bytes("private/legacy-customer-data.txt", artifact_bytes)
    store.transition_node("plan-001", "import", "running")
    store.transition_node(
        "plan-001", "import", "completed",
        output={"artifact": artifact.relative_path},
    )
    store.add_artifact(
        "plan-001",
        relative_path=artifact.relative_path,
        sha256=artifact.sha256,
        size_bytes=artifact.size_bytes,
        node_id="import",
    )
    before = store.list_artifacts("plan-001")[0]
    runtime.register("import_private", 1, execute=lambda _ctx, _params: {})
    runtime.freeze()
    executor = Executor(registry, store, policy, runtime)

    executor._hydrate_completed_nodes(
        validated, store.list_nodes("plan-001"), {}, workspace,
        plan_id="plan-001",
    )

    after_rows = store.list_artifacts("plan-001")
    assert len(after_rows) == 1
    after = after_rows[0]
    assert after["artifact_id"] == before["artifact_id"]
    assert after["created_at"] == before["created_at"]
    assert after["relative_path"] == "[redacted-sensitive-artifact-metadata]"
    assert after["sha256"] == hashlib.sha256(
        b"skyfall:redacted-sensitive-artifact-metadata:v1"
    ).hexdigest()
    assert after["size_bytes"] == 0
    assert workspace.read_bytes("private/legacy-customer-data.txt") == artifact_bytes
    assert store.list_nodes("plan-001")[0]["output_json"] == "{}"
    assert any(
        event["event_code"] == "SENSITIVE_ARTIFACT_METADATA_REDACTED"
        for event in store.list_events("plan-001")
    )


def test_resume_redacts_only_sensitive_artifact_metadata_and_preserves_safe_sibling(tmp_path):
    import hashlib

    registry = SkillRegistry([
        SkillSpec(
            "import_two", 1, "Import a private and a public artifact.",
            outputs=(
                OutputSpec("private_artifact", ValueType.ARTIFACT, sensitive=True),
                OutputSpec("public_artifact", ValueType.ARTIFACT),
            ),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        )
    ])
    raw = '{"version":1,"nodes":[{"id":"import","skill":"import_two","params":{}}]}'
    validated, store, policy, runtime, workspace = setup_plan(tmp_path, registry, raw)
    private_bytes = b"private customer content"
    public_bytes = b"public sample content"
    private_file = workspace.write_bytes("private/customer.bin", private_bytes)
    public_file = workspace.write_bytes("public/sample.bin", public_bytes)

    store.transition_node("plan-001", "import", "running")
    store.transition_node(
        "plan-001", "import", "completed",
        output={
            "private_artifact": private_file.relative_path,
            "public_artifact": public_file.relative_path,
        },
    )
    store.add_artifact(
        "plan-001", relative_path=private_file.relative_path,
        sha256=private_file.sha256, size_bytes=private_file.size_bytes,
        node_id="import",
    )
    store.add_artifact(
        "plan-001", relative_path=public_file.relative_path,
        sha256=public_file.sha256, size_bytes=public_file.size_bytes,
        node_id="import",
    )
    runtime.register("import_two", 1, execute=lambda _ctx, _params: {})
    runtime.freeze()
    executor = Executor(registry, store, policy, runtime)

    executor._hydrate_completed_nodes(
        validated, store.list_nodes("plan-001"), {}, workspace,
        plan_id="plan-001",
    )

    artifacts = {row["relative_path"]: row for row in store.list_artifacts("plan-001")}
    redacted = artifacts["[redacted-sensitive-artifact-metadata]"]
    public = artifacts["public/sample.bin"]
    assert redacted["size_bytes"] == 0
    assert redacted["sha256"] == hashlib.sha256(
        b"skyfall:redacted-sensitive-artifact-metadata:v1"
    ).hexdigest()
    assert public["sha256"] == public_file.sha256
    assert public["size_bytes"] == public_file.size_bytes
    assert workspace.read_bytes("private/customer.bin") == private_bytes
    assert workspace.read_bytes("public/sample.bin") == public_bytes
    persisted = json.loads(store.list_nodes("plan-001")[0]["output_json"])
    assert "private_artifact" not in persisted
    assert persisted["public_artifact"] == "public/sample.bin"


def test_recovery_reclassifies_and_redacts_legacy_credential_like_output(tmp_path):
    from orchestrator.policy import TaintLabel

    credential = "ghp_abcdefghijklmnopqrstuvwxyz1234567890"
    registry = SkillRegistry([
        SkillSpec(
            "produce_text", 1, "Return a string output.",
            outputs=(OutputSpec("summary", ValueType.STRING),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        ),
        SkillSpec(
            "consume_text", 1, "Consume a text dependency.",
            params=(ParamSpec("body", ValueType.STRING),),
            outputs=(OutputSpec("accepted", ValueType.BOOLEAN),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        ),
    ])
    raw = (
        '{"version":1,"nodes":['
        '{"id":"producer","skill":"produce_text","params":{}},'
        '{"id":"consumer","skill":"consume_text","params":{"body":{"$ref":{"node":"producer","output":"summary"}}},'
        '"depends_on":["producer"]}]}'
    )
    validated, store, policy, runtime, workspace = setup_plan(tmp_path, registry, raw)
    runtime.register("produce_text", 1, execute=lambda _ctx, _params: {"summary": "safe-old"})
    runtime.register("consume_text", 1, execute=lambda _ctx, _params: {"accepted": True})
    runtime.freeze()

    store.transition_node("plan-001", "producer", "running")
    store.transition_node(
        "plan-001", "producer", "completed", output={"summary": "legacy-placeholder"},
    )
    # Simulate a pre-hardening database whose older writer persisted the value.
    with sqlite3.connect(store.path) as con:
        con.execute(
            "UPDATE v4_plan_nodes SET output_json=? WHERE plan_id=? AND node_id=?",
            (json.dumps({"summary": credential}), "plan-001", "producer"),
        )

    executor = Executor(registry, store, policy, runtime)
    with pytest.raises(ExecutionError, match="Sensitive dependency outputs"):
        executor._hydrate_completed_nodes(
            validated, store.list_nodes("plan-001"), {}, workspace, plan_id="plan-001",
        )

    assert TaintLabel.SENSITIVE in policy.taint_ledger.get("producer", "summary")
    assert store.list_nodes("plan-001")[0]["output_json"] == "{}"


def test_cancellation_during_secret_retrieval_wipes_vault_buffer(tmp_path, monkeypatch):
    from orchestrator.secret_vault import SecretParamRef, SessionVault

    secret = "cancel-during-secret-read"
    registry = SkillRegistry([
        SkillSpec(
            "read_secret", 1, "Read one approved local input.",
            params=(ParamSpec("token", ValueType.STRING, sensitive=True),),
            outputs=(OutputSpec("done", ValueType.BOOLEAN, taint_from_params=()),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        )
    ])
    raw = '{"version":1,"nodes":[{"id":"read","skill":"read_secret","params":{"token":"' + secret + '"}}]}'
    validated, store, policy, runtime, workspace = setup_plan(tmp_path, registry, raw)
    cancellation = CancellationToken()
    captured = {}
    original_peek = SessionVault.peek_for_local_sink

    def cancel_inside_secret_retrieval(vault, reference, *, caller_skill, capability):
        assert isinstance(reference, SecretParamRef)
        captured["buffer"] = vault._values[reference.token][0]
        decoded = original_peek(
            vault, reference, caller_skill=caller_skill, capability=capability,
        )
        cancellation.cancel()
        return decoded

    monkeypatch.setattr(SessionVault, "peek_for_local_sink", cancel_inside_secret_retrieval)

    def execute(ctx, params):
        assert isinstance(params["token"], SecretParamRef)
        assert ctx.read_sensitive_param("token") == secret
        ctx.check_cancelled()
        return {"done": True}

    runtime.register("read_secret", 1, execute=execute)
    runtime.freeze()
    executor = Executor(registry, store, policy, runtime)
    result = executor.run(
        validated, plan_id="plan-001", workspace=workspace,
        cancellation=cancellation,
    )

    assert result.status == "cancelled"
    assert result.error_code == "E_EXEC_CANCELLED"
    assert captured["buffer"] and not any(captured["buffer"])
    assert "plan-001" not in executor._plan_vaults
    assert secret not in repr(result)
    assert secret not in store.list_nodes("plan-001")[0]["params_json"]


def test_skill_failure_after_secret_read_wipes_vault_and_hides_exception_text(tmp_path):
    from orchestrator.secret_vault import SecretParamRef

    secret = "failure-after-sensitive-read"
    registry = SkillRegistry([
        SkillSpec(
            "fail_secret", 1, "Read a secret then fail.",
            params=(ParamSpec("token", ValueType.STRING, sensitive=True),),
            outputs=(OutputSpec("done", ValueType.BOOLEAN, taint_from_params=()),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        )
    ])
    raw = '{"version":1,"nodes":[{"id":"fail","skill":"fail_secret","params":{"token":"' + secret + '"}}]}'
    validated, store, policy, runtime, workspace = setup_plan(tmp_path, registry, raw)
    captured = {}

    def execute(ctx, params):
        assert isinstance(params["token"], SecretParamRef)
        reference = params["token"]
        captured["buffer"] = ctx.secret_vault._values[reference.token][0]
        value = ctx.read_sensitive_param("token")
        raise RuntimeError("provider rejected " + value)

    runtime.register("fail_secret", 1, execute=execute)
    runtime.freeze()
    executor = Executor(registry, store, policy, runtime)
    result = executor.run(validated, plan_id="plan-001", workspace=workspace)

    assert result.status == "failed"
    assert secret not in repr(result)
    assert captured["buffer"] and not any(captured["buffer"])
    assert "plan-001" not in executor._plan_vaults
    assert secret not in store.list_nodes("plan-001")[0]["params_json"]


def test_v4_session_shutdown_clears_all_session_vaults(tmp_path):
    from orchestrator.app import V4Session
    from orchestrator.secret_vault import SessionVault

    registry = SkillRegistry([
        SkillSpec(
            "safe", 1, "No-op.",
            outputs=(OutputSpec("done", ValueType.BOOLEAN),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        )
    ])
    validated, store, policy, runtime, workspace = setup_plan(
        tmp_path, registry,
        '{"version":1,"nodes":[{"id":"safe","skill":"safe","params":{}}]}',
    )
    runtime.freeze()
    executor = Executor(registry, store, policy, runtime)
    vault = SessionVault()
    reference = vault.put("session-close-secret")
    buffer = vault._values[reference.token][0]
    executor._plan_vaults["session-plan"] = vault
    executor._session_outputs["session-plan"] = {"node": {"secret": reference}}

    session = V4Session.__new__(V4Session)
    session.executor = executor
    session.close()

    assert not any(buffer)
    assert not executor._plan_vaults
    assert not executor._session_outputs


def test_paused_sensitive_paramref_retains_vault_only_for_same_process_resume(tmp_path):
    registry = SkillRegistry([
        SkillSpec(
            "read_private", 1, "Read private local content.",
            outputs=(OutputSpec("content", ValueType.STRING, sensitive=True),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE,
        ),
        SkillSpec(
            "send_private", 1, "Send approved private content externally.",
            params=(ParamSpec("body", ValueType.STRING, sensitive=True),),
            outputs=(OutputSpec("sent", ValueType.BOOLEAN, taint_from_params=()),),
            base_risk=RiskLevel.L2_CONFIRM, side_effect=SideEffect.NETWORK,
            idempotent=False, uses_network=True,
        ),
    ])
    raw = """{
      "version":1,"objective":"Read and send approved private content","nodes":[
        {"id":"read","skill":"read_private","params":{}},
        {"id":"send","skill":"send_private","params":{
          "body":{"$ref":{"node":"read","output":"content"}}
        },"depends_on":["read"]}
      ]
    }"""
    validated, store, policy, runtime, workspace = setup_plan(tmp_path, registry, raw)
    from orchestrator.secret_vault import SecretParamRef
    seen = []
    runtime.register(
        "read_private", 1,
        execute=lambda _ctx, _params: {"content": "PRIVATE-RESUME-PAYLOAD"},
    )
    def send(ctx, params):
        assert isinstance(params["body"], SecretParamRef)
        seen.append(ctx.read_sensitive_param("body"))
        return {"sent": True}
    runtime.register(
        "send_private", 1, execute=send,
        verify=lambda _ctx, _params, outputs: outputs.get("sent") is True,
    )
    runtime.freeze()
    executor = Executor(registry, store, policy, runtime)

    paused = executor.run(
        validated, plan_id="plan-001", workspace=workspace,
        approval_handler=lambda _decision: None,
    )
    assert paused.status == "paused"
    assert "plan-001" in executor._session_outputs
    assert "plan-001" in executor._plan_vaults
    assert isinstance(
        executor._session_outputs["plan-001"]["read"]["content"], SecretParamRef,
    )

    resumed = executor.run(
        validated, plan_id="plan-001", workspace=workspace,
        approval_handler=lambda decision: policy.record_human_approval(
            decision, confirmation_channel="typed",
        ),
        resume=True,
    )
    assert resumed.status == "completed"
    assert seen == ["PRIVATE-RESUME-PAYLOAD"]
    assert "plan-001" not in executor._session_outputs
    assert "plan-001" not in executor._plan_vaults
