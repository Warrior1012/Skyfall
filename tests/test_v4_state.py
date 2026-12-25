"""M3 tests for durable state, approval replay resistance and crash recovery."""
from datetime import datetime, timedelta, timezone
import sqlite3

import pytest

from orchestrator.contracts import (
    OutputSpec, ParamSpec, RiskLevel, SideEffect, SkillSpec, ValueType,
)
from orchestrator.planning import validate_plan_json
from orchestrator.registry import SkillRegistry
from orchestrator.state import StateError, StateStore, approval_digest
from orchestrator.locking import InstanceAlreadyRunning, SingleInstanceLock


def fixture_plan():
    registry = SkillRegistry([
        SkillSpec(
            "read_local", 1, "Read a local, non-mutating input.",
            params=(ParamSpec("path", ValueType.PATH, sensitive=True),),
            outputs=(OutputSpec("text", ValueType.STRING),),
            base_risk=RiskLevel.L1_AUTO, side_effect=SideEffect.NONE, idempotent=True,
        ),
        SkillSpec(
            "publish_item", 2, "Publish to an external service.",
            params=(ParamSpec("body", ValueType.STRING),),
            outputs=(),
            base_risk=RiskLevel.L3_EXPLICIT, side_effect=SideEffect.NETWORK, idempotent=False,
            reads_untrusted=True, uses_network=True,
        ),
    ])
    registry.freeze()
    raw = """{
      "version":1,"objective":"Read a file and publish it","nodes":[
        {"id":"read","skill":"read_local","params":{"path":"notes/input.txt"}},
        {"id":"publish","skill":"publish_item",
         "params":{"body":{"$ref":{"node":"read","output":"text"}}},
         "depends_on":["read"]}
      ]
    }"""
    return registry, validate_plan_json(raw, registry)


def make_store(tmp_path, *, save_history=True):
    registry, validated = fixture_plan()
    store = StateStore(tmp_path / "skyfall.db", save_history=save_history)
    store.create_plan(validated, plan_id="plan-001", registry=registry, privacy_mode="PRIVATE")
    return store, registry, validated



def test_sensitive_parameter_metadata_is_part_of_registry_digest():
    plain = SkillRegistry([
        SkillSpec("read_file",1,"Read a file.",params=(ParamSpec("path",ValueType.STRING),))
    ])
    sensitive = SkillRegistry([
        SkillSpec("read_file",1,"Read a file.",params=(ParamSpec("path",ValueType.STRING,sensitive=True),))
    ])
    assert plain.freeze() != sensitive.freeze()


def test_v4_schema_migration_is_versioned_and_idempotent(tmp_path):
    path = tmp_path / "skyfall.db"
    StateStore(path)
    StateStore(path)
    with sqlite3.connect(path) as con:
        assert con.execute("SELECT version FROM v4_schema_migrations ORDER BY version").fetchall() == [(1,), (2,), (3,)]
        assert con.execute("SELECT name FROM sqlite_master WHERE name='v4_plans'").fetchone()


def test_create_plan_persists_schema_versions_and_dependency_order(tmp_path):
    store, registry, validated = make_store(tmp_path)
    plan = store.get_plan("plan-001")
    nodes = store.list_nodes("plan-001")
    assert plan["plan_digest"] == validated.digest
    assert plan["registry_digest"] == registry.digest
    assert plan["status"] == "validated"
    assert [n["node_id"] for n in nodes] == ["read", "publish"]
    assert [n["skill_version"] for n in nodes] == [1, 2]
    assert nodes[1]["depends_on_json"] == '["read"]'



def test_sensitive_parameters_are_redacted_even_when_history_is_enabled(tmp_path):
    store, _, _ = make_store(tmp_path, save_history=True)
    params = __import__("json").loads(store.list_nodes("plan-001")[0]["params_json"])
    assert params["path"] == "[redacted]"
    assert store.get_plan("plan-001")["objective"] == "[redacted]"


def test_save_history_false_redacts_objective_params_and_outputs(tmp_path):
    store, _, _ = make_store(tmp_path, save_history=False)
    assert store.get_plan("plan-001")["objective"] == "[redacted]"
    assert all(node["params_json"] == "[redacted]" for node in store.list_nodes("plan-001"))
    store.transition_node("plan-001", "read", "running")
    store.transition_node("plan-001", "read", "completed", output={"text":"sensitive"})
    assert store.list_nodes("plan-001")[0]["output_json"] is None


def test_node_state_machine_rejects_illegal_transitions(tmp_path):
    store, _, _ = make_store(tmp_path)
    with pytest.raises(StateError, match="Invalid node transition"):
        store.transition_node("plan-001", "read", "completed")
    store.transition_node("plan-001", "read", "running")
    store.transition_node("plan-001", "read", "completed")
    with pytest.raises(StateError, match="Invalid node transition"):
        store.transition_node("plan-001", "read", "running")


def test_running_nodes_recover_differently_by_idempotency_and_side_effect(tmp_path):
    store, _, _ = make_store(tmp_path)
    store.transition_node("plan-001", "read", "running")
    store.transition_node("plan-001", "publish", "running")
    store.set_plan_status("plan-001", "running")
    assert store.recover_running_nodes("plan-001") == {"interrupted":1,"outcome_unknown":1}
    nodes = {n["node_id"]:n for n in store.list_nodes("plan-001")}
    assert nodes["read"]["state"] == "interrupted"
    assert nodes["publish"]["state"] == "outcome_unknown"
    assert store.get_plan("plan-001")["status"] == "interrupted"


def test_only_safe_idempotent_interrupted_nodes_can_be_requeued(tmp_path):
    store, _, _ = make_store(tmp_path)
    store.transition_node("plan-001", "read", "running")
    store.recover_running_nodes()
    store.resume_node("plan-001", "read")
    assert store.list_nodes("plan-001")[0]["state"] == "pending"
    store.transition_node("plan-001", "publish", "running")
    store.recover_running_nodes()
    with pytest.raises(StateError, match="Only an interrupted"):
        store.resume_node("plan-001", "publish")
    with pytest.raises(StateError, match="must be completed"):
        store.resolve_outcome_unknown("plan-001","publish",resolution="pending",note="retry")


def test_outcome_unknown_requires_human_reconciliation_and_never_requeues(tmp_path):
    store, _, _ = make_store(tmp_path)
    store.transition_node("plan-001", "publish", "running")
    store.recover_running_nodes()
    with pytest.raises(StateError, match="human reconciliation note"):
        store.resolve_outcome_unknown("plan-001","publish",resolution="completed",note="")
    store.resolve_outcome_unknown(
        "plan-001","publish",resolution="failed",note="Checked remote service; no publish occurred."
    )
    assert store.list_nodes("plan-001")[1]["state"] == "failed"


def test_approval_is_hash_bound_single_use_and_expiring(tmp_path):
    store, _, validated = make_store(tmp_path)
    params = {"body":"hello"}
    digest = approval_digest(validated.digest,"publish",params,RiskLevel.L3_EXPLICIT)
    expiry = datetime.now(timezone.utc) + timedelta(minutes=2)
    approval_id = store.record_approval(
        "plan-001","publish",approval_hash=digest,risk_level=RiskLevel.L3_EXPLICIT,
        expires_at=expiry,approved_by="typed_user",
    )
    with pytest.raises(StateError, match="does not match"):
        store.consume_approval(approval_id,expected_hash="0"*64)
    store.consume_approval(approval_id,expected_hash=digest)
    with pytest.raises(StateError, match="already been consumed"):
        store.consume_approval(approval_id,expected_hash=digest)


def test_expired_approval_cannot_be_consumed(tmp_path):
    store, _, _ = make_store(tmp_path)
    approval_id = store.record_approval(
        "plan-001","publish",approval_hash="a"*64,risk_level="L3_EXPLICIT",
        expires_at=datetime.now(timezone.utc)+timedelta(seconds=1),
    )
    expired_now = datetime.now(timezone.utc)+timedelta(minutes=1)
    with pytest.raises(StateError, match="expired"):
        store.consume_approval(approval_id,expected_hash="a"*64,now=expired_now)


def test_l4_never_cannot_be_approved_and_artifacts_are_validated(tmp_path):
    store, _, _ = make_store(tmp_path)
    with pytest.raises(StateError, match="cannot be approved"):
        store.record_approval("plan-001","publish",approval_hash="a"*64,
                              risk_level=RiskLevel.L4_NEVER,
                              expires_at=datetime.now(timezone.utc)+timedelta(minutes=1))
    artifact = store.add_artifact(
        "plan-001",node_id="read",relative_path="output/result.txt",
        sha256="b"*64,size_bytes=42,
    )
    assert store.list_artifacts("plan-001")[0]["artifact_id"] == artifact
    with pytest.raises(StateError, match="relative path"):
        store.add_artifact("plan-001",relative_path="../outside",sha256="b"*64,size_bytes=1)


def test_state_events_record_transitions(tmp_path):
    store, _, _ = make_store(tmp_path)
    store.transition_node("plan-001","read","running")
    store.transition_node("plan-001","read","completed")
    events = store.list_events("plan-001")
    assert [event["to_state"] for event in events] == ["validated","running","completed"]


def test_single_instance_lock_excludes_second_holder(tmp_path):
    path = tmp_path / "skyfall.lock"
    first = SingleInstanceLock(path).acquire()
    try:
        with pytest.raises(InstanceAlreadyRunning):
            SingleInstanceLock(path).acquire()
    finally:
        first.release()
    with SingleInstanceLock(path):
        pass



def test_hybrid_approval_receipt_is_hash_only_and_single_use(tmp_path):
    store = StateStore(tmp_path / "hybrid-receipts.db")
    approval_id = store.record_hybrid_approval(
        session_id="hybrid-session-1",
        proposal_id="proposal-1",
        proposal_digest="a" * 64,
        evidence_sha256="b" * 64,
        risk_level=RiskLevel.L3_EXPLICIT,
        channel="typed",
        approved=True,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=2),
    )

    rows = store.list_hybrid_approval_receipts("hybrid-session-1")
    assert len(rows) == 1
    assert rows[0]["approval_id"] == approval_id
    assert rows[0]["approved"] == 1
    assert "secret" not in repr(rows[0]).casefold()

    consumed = store.consume_hybrid_approval(
        approval_id,
        session_id="hybrid-session-1",
        proposal_id="proposal-1",
        proposal_digest="a" * 64,
        evidence_sha256="b" * 64,
        risk_level=RiskLevel.L3_EXPLICIT,
    )
    assert consumed["approval_id"] == approval_id
    assert store.list_hybrid_approval_receipts("hybrid-session-1")[0]["consumed_at"] is not None
    with pytest.raises(StateError, match="already been consumed"):
        store.consume_hybrid_approval(
            approval_id,
            session_id="hybrid-session-1",
            proposal_id="proposal-1",
            proposal_digest="a" * 64,
            evidence_sha256="b" * 64,
            risk_level=RiskLevel.L3_EXPLICIT,
        )


def test_hybrid_approval_receipt_rejects_changed_evidence_and_l3_voice(tmp_path):
    store = StateStore(tmp_path / "hybrid-receipts.db")
    with pytest.raises(StateError, match="typed confirmation"):
        store.record_hybrid_approval(
            session_id="session",
            proposal_id="proposal",
            proposal_digest="a" * 64,
            evidence_sha256="b" * 64,
            risk_level=RiskLevel.L3_EXPLICIT,
            channel="voice",
            approved=True,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
        )

    approval_id = store.record_hybrid_approval(
        session_id="session",
        proposal_id="proposal",
        proposal_digest="a" * 64,
        evidence_sha256="b" * 64,
        risk_level=RiskLevel.L2_CONFIRM,
        channel="typed",
        approved=True,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
    )
    with pytest.raises(StateError, match="evidence mismatch"):
        store.consume_hybrid_approval(
            approval_id,
            session_id="session",
            proposal_id="proposal",
            proposal_digest="a" * 64,
            evidence_sha256="c" * 64,
            risk_level=RiskLevel.L2_CONFIRM,
        )


def test_hybrid_denied_receipt_cannot_be_consumed(tmp_path):
    store = StateStore(tmp_path / "hybrid-receipts.db")
    approval_id = store.record_hybrid_approval(
        session_id="session",
        proposal_id="proposal",
        proposal_digest="a" * 64,
        evidence_sha256="b" * 64,
        risk_level=RiskLevel.L2_CONFIRM,
        channel="typed",
        approved=False,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
    )
    with pytest.raises(StateError, match="denied"):
        store.consume_hybrid_approval(
            approval_id,
            session_id="session",
            proposal_id="proposal",
            proposal_digest="a" * 64,
            evidence_sha256="b" * 64,
            risk_level=RiskLevel.L2_CONFIRM,
        )
