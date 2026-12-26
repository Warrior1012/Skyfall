from __future__ import annotations

import sqlite3

import pytest

from orchestrator.contracts import SkillSpec
from orchestrator.learning import LearningError, LearningStore
from orchestrator.registry import SkillRegistry
from orchestrator.state import StateStore


def make_store(tmp_path):
    state = StateStore(tmp_path / "skyfall.db")
    return state, LearningStore(state)


def test_learning_is_disabled_by_default_and_requires_explicit_consent(tmp_path):
    _, store = make_store(tmp_path)
    assert store.enabled is False
    with pytest.raises(LearningError):
        store.record_episode(
            task_kind="document_export", app_id="notepad", outcome="success",
            summary="Exported a test document.",
        )
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    assert store.enabled is True


def test_episode_records_only_bounded_structured_summary(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    episode_id = store.record_episode(
        task_kind="document_export", app_id="notepad", outcome="success",
        summary="Exported a disposable test document.",
        tags=("export", "verified"), provenance="task_outcome",
    )
    found = store.search_episodes(task_kind="document_export")
    assert len(found) == 1
    assert found[0].episode_id == episode_id
    assert found[0].tags == ("export", "verified")
    assert found[0].provenance == "task_outcome"
    assert store.get_episode(episode_id).provenance == "task_outcome"


def test_sensitive_source_and_credential_content_are_rejected(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    with pytest.raises(LearningError):
        store.record_episode(
            task_kind="password_manager", app_id="browser", outcome="success",
            summary="Visited a page.",
        )
    with pytest.raises(LearningError):
        store.record_episode(
            task_kind="document_export", app_id="notepad", outcome="success",
            summary="api_key=super-secret-value",
        )


def test_fact_search_orders_verified_and_high_confidence(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    store.add_fact(
        subject="notepad", predicate="supports", object_text="plain text export",
        confidence=0.7, provenance="user_confirmed",
    )
    store.add_fact(
        subject="notepad", predicate="supports", object_text="UTF-8 text",
        confidence=0.9, provenance="user_manual",
    )
    second_fact = next(
        fact for fact in store.search_facts(query="notepad")
        if fact.object_text == "UTF-8 text"
    )
    store.verify_fact(
        second_fact.fact_id, expected_fact=second_fact,
        confirmation=f"VERIFY SKYFALL FACT {second_fact.fact_id}",
    )
    facts = store.search_facts(query="notepad")
    assert len(facts) == 2
    assert facts[0].verified is True
    assert facts[0].provenance == "user_manual"
    assert facts[0].verified_by == "user"
    assert facts[0].verified_at is not None
    with pytest.raises(LearningError):
        store.add_fact(
            subject="notepad", predicate="supports", object_text="claimed verified",
            confidence=1.0, provenance="user_confirmed", verified=True,
        )


def test_skill_draft_is_not_active_until_explicit_promotion(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    skill_id = store.create_skill_draft(
        name="export_document",
        specification={"preconditions": ["document_open"], "steps": ["use_export_menu"]},
        confidence=0.8, provenance="verified_episode",
    )
    assert store.list_skills(status="draft")[0].skill_id == skill_id
    reviewed = store.get_skill(skill_id)
    assert reviewed is not None
    assert reviewed.specification["execution_authority"] == "none"
    assert store.get_skill("missing-skill-id") is None
    with pytest.raises(LearningError):
        store.promote_skill(skill_id, confirmation=f"PROMOTE SKYFALL SKILL {skill_id}")
    evidence = store.validate_skill(
        skill_id, validator=lambda spec: "preconditions" in spec and "steps" in spec,
        evidence="local deterministic regression suite passed",
    )
    assert len(evidence) == 64
    with pytest.raises(LearningError):
        store.promote_skill(skill_id, confirmation="PROMOTE SKYFALL SKILL")
    store.promote_skill(
        skill_id, confirmation=f"PROMOTE SKYFALL SKILL {skill_id}"
    )
    assert store.list_skills(status="active")[0].skill_id == skill_id


def test_erase_requires_confirmation_and_disables_learning(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    store.record_episode(
        task_kind="document_export", app_id="notepad", outcome="success",
        summary="Test summary.",
    )
    with pytest.raises(LearningError):
        store.erase_all(confirmation="yes")
    store.erase_all(confirmation="ERASE SKYFALL LEARNING")
    assert store.enabled is False


def test_episode_feedback_is_replaceable_and_individual_forgetting_works_while_disabled(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    episode_id = store.record_episode(
        task_kind="document_export", app_id="notepad", outcome="success",
        summary="A disposable test export completed.",
    )
    first = store.record_feedback(episode_id, rating=1)
    assert first.rating == 1
    latest = store.record_feedback(episode_id, rating=-1)
    assert latest.rating == -1
    assert store.get_episode_feedback(episode_id).rating == -1

    store.set_enabled(False, confirmation="DISABLE SKYFALL LEARNING")
    with pytest.raises(LearningError):
        store.record_feedback(episode_id, rating=1)
    assert store.get_episode(episode_id) is not None
    assert store.get_episode_feedback(episode_id).rating == -1
    assert store.search_episodes(task_kind="document_export")[0].episode_id == episode_id
    assert store.forget_episode(
        episode_id, confirmation=f"FORGET SKYFALL EPISODE {episode_id}"
    ) is True
    assert store.forget_episode(
        episode_id, confirmation=f"FORGET SKYFALL EPISODE {episode_id}"
    ) is False
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    assert store.get_episode(episode_id) is None
    assert store.get_episode_feedback(episode_id) is None


def test_fact_can_be_verified_and_forgotten_with_separate_confirmations(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    fact_id = store.add_fact(
        subject="notepad", predicate="supports", object_text="plain text",
        confidence=0.5, provenance="user_manual",
    )
    fact_preview = store.get_fact(fact_id)
    with pytest.raises(LearningError):
        store.verify_fact(
            fact_id, expected_fact=fact_preview, confirmation="yes",
        )
    store.verify_fact(
        fact_id, expected_fact=fact_preview,
        confirmation=f"VERIFY SKYFALL FACT {fact_id}",
    )
    assert store.search_facts(query="notepad")[0].verified is True
    store.set_enabled(False, confirmation="DISABLE SKYFALL LEARNING")
    assert store.search_facts(query="notepad")[0].provenance == "user_manual"
    with pytest.raises(LearningError):
        store.verify_fact(
            fact_id, expected_fact=fact_preview,
            confirmation=f"VERIFY SKYFALL FACT {fact_id}",
        )
    with pytest.raises(LearningError):
        store.forget_fact(fact_id, confirmation="yes")
    assert store.forget_fact(
        fact_id, confirmation=f"FORGET SKYFALL FACT {fact_id}"
    ) is True


def test_skill_spec_rejects_unknown_execution_fields(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    with pytest.raises(LearningError):
        store.create_skill_draft(
            name="unsafe_skill",
            specification={
                "preconditions": ["app is open"],
                "steps": ["run a script"],
                "shell_command": "do something",
            },
            confidence=0.2,
            provenance="user_manual",
        )
    with pytest.raises(LearningError):
        store.create_skill_draft(
            name="unsafe_skill",
            specification={
                "preconditions": ["app is open"],
                "steps": ["run a script"],
                "execution_authority": "execute",
            },
            confidence=0.2,
            provenance="user_manual",
        )


def test_skill_procedure_text_rejects_code_commands_urls_and_raw_coordinates(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    unsafe_steps = (
        "powershell.exe -Command Remove-Item test.txt",
        "Run python -c import os",
        "Use curl https://example.invalid",
        "Click at 120, 340",
        "Execute SELECT name FROM users",
        "Write this JavaScript: function runTask()",
        "Open www.example.invalid for the workflow",
    )
    for index, step in enumerate(unsafe_steps):
        with pytest.raises(LearningError, match="descriptive text"):
            store.create_skill_draft(
                name=f"unsafe_workflow_{index}",
                specification={"preconditions": ["app is ready"], "steps": [step]},
                confidence=0.2, provenance="user_manual",
            )

    safe_id = store.create_skill_draft(
        name="safe_workflow",
        specification={
            "preconditions": ["the presentation is open"],
            "steps": ["choose the export menu", "select PDF format"],
            "postconditions": ["the exported file is visible"],
        },
        confidence=0.7, provenance="user_manual",
    )
    assert store.get_skill(safe_id) is not None


def test_approval_revalidates_descriptive_procedure_text_from_storage(tmp_path):
    state, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    registry = SkillRegistry((
        SkillSpec(name="presentation_create", version=1, description="Create a presentation artifact."),
    ))
    registry.freeze()
    store.bind_trusted_registry(registry)
    skill_id = store.create_skill_draft(
        name="presentation_workflow",
        specification={"preconditions": ["presentation is open"], "steps": ["choose the export menu"]},
        confidence=0.5, provenance="user_manual",
    )
    reviewed_specification = store.get_skill(skill_id).specification
    with sqlite3.connect(state.path) as con:
        con.execute(
            """UPDATE sle_skills
               SET specification_json=REPLACE(
                   specification_json,
                   'choose the export menu',
                   'powershell.exe -Command Remove-Item'
               )
               WHERE skill_id=?""",
            (skill_id,),
        )
    with pytest.raises(LearningError, match="descriptive text"):
        store.approve_skill_for_recall(
            skill_id, expected_specification=reviewed_specification,
            confirmation=f"APPROVE SKYFALL SKILL FOR RECALL {skill_id}",
        )


def test_approval_rejects_safe_specification_changed_after_preview(tmp_path):
    state, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    registry = SkillRegistry((
        SkillSpec(
            name="presentation_create", version=1,
            description="Create a presentation artifact.",
        ),
    ))
    registry.freeze()
    store.bind_trusted_registry(registry)
    skill_id = store.create_skill_draft(
        name="presentation_workflow",
        specification={
            "preconditions": ["presentation is open"],
            "steps": ["choose the export menu"],
            "postconditions": ["the PDF file is visible"],
        },
        confidence=0.5,
        provenance="user_manual",
    )
    reviewed_specification = store.get_skill(skill_id).specification

    # Simulate a concurrent benign edit after the CLI has displayed the preview.
    with sqlite3.connect(state.path) as con:
        con.execute(
            """UPDATE sle_skills
               SET specification_json=REPLACE(
                   specification_json,
                   'choose the export menu',
                   'choose the document export menu'
               )
               WHERE skill_id=?""",
            (skill_id,),
        )

    with pytest.raises(LearningError, match="changed after display"):
        store.approve_skill_for_recall(
            skill_id,
            expected_specification=reviewed_specification,
            confirmation=f"APPROVE SKYFALL SKILL FOR RECALL {skill_id}",
        )
    assert store.get_skill(skill_id).approved_at is None


def test_skill_validation_rechecks_consent_before_commit(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    skill_id = store.create_skill_draft(
        name="safe_skill",
        specification={"preconditions": ["ready"], "steps": ["use a menu"]},
        confidence=0.4,
        provenance="user_manual",
    )

    def disable_during_validation(_specification):
        store.set_enabled(False, confirmation="DISABLE SKYFALL LEARNING")
        return True

    with pytest.raises(LearningError):
        store.validate_skill(
            skill_id, validator=disable_during_validation,
            evidence="deterministic check passed",
        )
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    assert store.list_skills(status="draft")[0].skill_id == skill_id


def test_sle_schema_v2_to_v8_upgrade_preserves_data_and_is_idempotent(tmp_path):
    state, first = make_store(tmp_path)
    first.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    episode_id = first.record_episode(
        task_kind="document_export", app_id="notepad", outcome="success",
        summary="Existing SLE record before the feedback migration.",
    )
    legacy_fact_id = first.add_fact(
        subject="notepad", predicate="supports", object_text="legacy verification flag",
        confidence=0.9, provenance="legacy_import",
    )
    legacy_skill_id = first.create_skill_draft(
        name="legacy_approved_candidate",
        specification={"preconditions": ["ready"], "steps": ["use registered skill"]},
        confidence=0.4, provenance="legacy_import",
    )
    first.validate_skill(
        legacy_skill_id, validator=lambda spec: True, evidence="pre-v5 validation",
    )
    first.promote_skill(
        legacy_skill_id, confirmation=f"PROMOTE SKYFALL SKILL {legacy_skill_id}",
    )
    with sqlite3.connect(state.path) as con:
        con.execute(
            "UPDATE sle_facts SET verified=1 WHERE fact_id=?", (legacy_fact_id,)
        )
        # Simulate a v2 database before feedback, verification and approval metadata.
        con.execute("DROP TABLE sle_feedback")
        con.execute("DROP INDEX idx_sle_skills_recall")
        con.execute("ALTER TABLE sle_facts DROP COLUMN verified_at")
        con.execute("ALTER TABLE sle_facts DROP COLUMN verified_by")
        con.execute("ALTER TABLE sle_facts DROP COLUMN verified_content_digest")
        con.execute("ALTER TABLE sle_skills DROP COLUMN registry_digest")
        con.execute("ALTER TABLE sle_skills DROP COLUMN approved_at")
        con.execute("ALTER TABLE sle_skills DROP COLUMN approved_by")
        con.execute("ALTER TABLE sle_skills DROP COLUMN approved_spec_digest")
        con.execute("DELETE FROM sle_schema_migrations WHERE version>=3")
    second = LearningStore(state)
    assert second.enabled is True
    assert second.get_episode(episode_id) is not None
    third = LearningStore(state)
    with third._connection() as con:
        version = con.execute(
            "SELECT MAX(version) FROM sle_schema_migrations"
        ).fetchone()[0]
        tables = {
            row["name"] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        columns = {
            row["name"] for row in con.execute("PRAGMA table_info(sle_facts)")
        }
    assert version == 8
    assert "sle_feedback" in tables
    assert {"verified_at", "verified_by", "verified_content_digest"}.issubset(columns)
    with third._connection() as con:
        skill_columns = {
            row["name"] for row in con.execute("PRAGMA table_info(sle_skills)")
        }
    assert {"registry_digest", "approved_at", "approved_by", "approved_spec_digest"}.issubset(skill_columns)
    assert third.get_episode(episode_id) is not None
    legacy_fact = next(
        fact for fact in third.search_facts(query="legacy verification flag")
    )
    assert legacy_fact.verified is False
    assert legacy_fact.verified_at is None
    assert legacy_fact.verified_by is None
    assert legacy_fact.verified_content_digest is None
    legacy_skill = third.get_skill(legacy_skill_id)
    assert legacy_skill.status == "validated"
    assert legacy_skill.approved_at is None
    assert legacy_skill.approved_by is None
    assert legacy_skill.registry_digest is None
    assert legacy_skill.approved_spec_digest is None


def test_sle_v6_to_v7_revokes_advisory_approvals_from_pre_filter_versions(tmp_path):
    state, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    registry = SkillRegistry((
        SkillSpec(
            name="presentation_create", version=1,
            description="Create a presentation artifact.",
        ),
    ))
    registry.freeze()
    store.bind_trusted_registry(registry)
    skill_id = store.create_skill_draft(
        name="legacy_procedure_candidate",
        specification={
            "preconditions": ["presentation is open"],
            "steps": ["choose the export menu"],
            "postconditions": ["the PDF file is visible"],
        },
        confidence=0.5,
        provenance="user_manual",
    )
    with sqlite3.connect(state.path) as con:
        # Simulate a v6 row approved before the stricter descriptive-only filter.
        con.execute(
            """UPDATE sle_skills
               SET specification_json=REPLACE(
                       specification_json,
                       'choose the export menu',
                       'powershell.exe -Command Remove-Item test.txt'
                   ),
                   approved_at='2026-12-26T00:00:00Z',
                   approved_by='user',
                   approved_spec_digest=? 
               WHERE skill_id=?""",
            ("a" * 64, skill_id),
        )
        # Restore the actual v6 schema: v8 added the verified-content digest.
        con.execute("ALTER TABLE sle_facts DROP COLUMN verified_content_digest")
        con.execute("DELETE FROM sle_schema_migrations WHERE version>=7")

    # The v6 schema predates the v8 fact digest column; upgrade before using
    # the current recall query implementation.
    upgraded = LearningStore(state)
    upgraded.bind_trusted_registry(registry)
    record = upgraded.get_skill(skill_id)
    assert record.status == "draft"
    assert record.approved_at is None
    assert record.approved_by is None
    assert record.approved_spec_digest is None
    assert upgraded.build_recall_context("Create a PowerPoint presentation") is None


def test_sle_migration_leaves_existing_v4_tables_and_rows_untouched(tmp_path):
    state = StateStore(tmp_path / "existing-v4.db")
    preserved_tables = (
        "v4_plans", "v4_plan_nodes", "v4_approvals",
        "v4_artifacts", "v4_approval_receipts",
    )
    with sqlite3.connect(state.path) as con:
        con.execute(
            """INSERT INTO v4_plans
               (plan_id,plan_version,objective,plan_digest,registry_digest,status,
                privacy_mode,save_history,created_at,updated_at)
               VALUES('preserved-plan',1,'[redacted]','a','b','validated',
                      'PRIVATE',0,'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"""
        )
        con.execute(
            """INSERT INTO v4_plan_nodes
               (plan_id,node_id,ordinal,skill_name,skill_version,side_effect,idempotent,
                depends_on_json,params_json,state,updated_at)
               VALUES('preserved-plan','node-1',0,'presentation_create',1,
                      'workspace_write',1,'[]','{}','completed','2026-01-01T00:00:00Z')"""
        )
        con.execute(
            """INSERT INTO v4_approvals
               (approval_id,plan_id,node_id,approval_hash,risk_level,expires_at,
                used_at,approved_by,created_at)
               VALUES('preserved-approval','preserved-plan','node-1',?,'L2_CONFIRM',
                      '2027-01-01T00:00:00Z',NULL,'typed:test','2026-01-01T00:00:00Z')""",
            ("a" * 64,),
        )
        con.execute(
            """INSERT INTO v4_artifacts
               (artifact_id,plan_id,node_id,relative_path,sha256,size_bytes,created_at)
               VALUES('preserved-artifact','preserved-plan','node-1','outputs/test.txt',?,7,
                      '2026-01-01T00:00:00Z')""",
            ("b" * 64,),
        )
        con.execute(
            """INSERT INTO v4_approval_receipts
               (approval_id,scope,owner_id,step_id,proposal_id,task_id,plan_version,
                action_type,target_pid,target_hwnd,approval_hash,evidence_sha256,
                risk_level,channel,approved,expires_at,consumed_at,approved_by,created_at)
               VALUES('preserved-receipt','dag','preserved-plan','node-1',NULL,
                      'preserved-plan',1,'presentation_create',1234,5678,?,?, 
                      'L2_CONFIRM','legacy',1,'2027-01-01T00:00:00Z',NULL,'user',
                      '2026-01-01T00:00:00Z')""",
            ("c" * 64, "d" * 64),
        )
        version_before = con.execute(
            "SELECT MAX(version) FROM v4_schema_migrations"
        ).fetchone()[0]
        v4_tables_before = {
            row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'v4_%'"
            )
        }
        rows_before = {
            table: con.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in preserved_tables
        }

    LearningStore(state)

    with sqlite3.connect(state.path) as con:
        version_after = con.execute(
            "SELECT MAX(version) FROM v4_schema_migrations"
        ).fetchone()[0]
        v4_tables_after = {
            row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'v4_%'"
            )
        }
        rows_after = {
            table: con.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in preserved_tables
        }

    assert version_after == version_before
    assert v4_tables_after == v4_tables_before
    assert rows_after == rows_before
    assert rows_after["v4_plans"][0][0] == "preserved-plan"
    assert rows_after["v4_artifacts"][0][0] == "preserved-artifact"
    assert rows_after["v4_approval_receipts"][0][0] == "preserved-receipt"


def test_skill_can_be_forgotten_while_learning_is_disabled(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    skill_id = store.create_skill_draft(
        name="temporary_skill",
        specification={"preconditions": ["ready"], "steps": ["use a menu"]},
        confidence=0.3,
        provenance="user_manual",
    )
    store.set_enabled(False, confirmation="DISABLE SKYFALL LEARNING")
    assert store.get_skill(skill_id) is not None
    assert store.list_skills(status="draft")[0].skill_id == skill_id
    with pytest.raises(LearningError, match="retirement is paused"):
        store.retire_skill(
            skill_id, confirmation=f"RETIRE SKYFALL SKILL {skill_id}"
        )
    with pytest.raises(LearningError):
        store.forget_skill(skill_id, confirmation="yes")
    assert store.forget_skill(
        skill_id, confirmation=f"FORGET SKYFALL SKILL {skill_id}"
    ) is True
    assert store.forget_skill(
        skill_id, confirmation=f"FORGET SKYFALL SKILL {skill_id}"
    ) is False


def test_fact_and_skill_storage_limits_fail_closed(tmp_path, monkeypatch):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    monkeypatch.setattr("orchestrator.learning._MAX_FACTS", 1)
    store.add_fact(
        subject="app", predicate="supports", object_text="format A",
        confidence=0.5, provenance="user_confirmed",
    )
    with pytest.raises(LearningError):
        store.add_fact(
            subject="app", predicate="supports", object_text="format B",
            confidence=0.5, provenance="user_confirmed",
        )
    monkeypatch.setattr("orchestrator.learning._MAX_SKILLS", 1)
    store.create_skill_draft(
        name="first_skill",
        specification={"preconditions": ["ready"], "steps": ["click menu"]},
        confidence=0.3, provenance="user_manual",
    )
    with pytest.raises(LearningError):
        store.create_skill_draft(
            name="second_skill",
            specification={"preconditions": ["ready"], "steps": ["click menu"]},
            confidence=0.3, provenance="user_manual",
        )


def test_episode_retention_prunes_oldest_records_and_feedback(tmp_path, monkeypatch):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    monkeypatch.setattr("orchestrator.learning._MAX_EPISODES", 2)
    episode_ids = []
    for index in range(3):
        episode_id = store.record_episode(
            task_kind="v4_plan", app_id="skyfall.v4", outcome="success",
            summary=f"Bounded retention test record {index}.",
        )
        store.record_feedback(episode_id, rating=1)
        episode_ids.append(episode_id)

    assert store.get_episode(episode_ids[0]) is None
    assert store.get_episode_feedback(episode_ids[0]) is None
    assert store.get_episode(episode_ids[1]) is not None
    assert store.get_episode(episode_ids[2]) is not None
    assert len(store.search_episodes(limit=10)) == 2


def test_recall_context_uses_only_verified_facts_and_registered_skill_outcomes(tmp_path):
    _, store = make_store(tmp_path)
    assert store.build_recall_context("PowerPoint presentation") is None
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    registry = SkillRegistry((
        SkillSpec(
            name="presentation_create", version=1,
            description="Create a presentation artifact.",
        ),
    ))
    registry.freeze()
    store.bind_trusted_registry(registry)
    episode_id = store.record_registered_skill_outcome(
        registry=registry, skill_name="presentation_create", outcome="success",
    )
    store.record_feedback(episode_id, rating=1)
    store.record_episode(
        task_kind="presentation_create", app_id="skyfall.v4", outcome="failure",
        summary="A manually entered unrelated episode.",
        provenance="manual_note",
    )
    unverified_id = store.add_fact(
        subject="presentation", predicate="uses", object_text="unverified theme preference",
        confidence=0.99, provenance="user_manual",
    )

    before_verify = store.build_recall_context("Create a PowerPoint presentation")
    assert before_verify is not None
    assert "presentation_create" in before_verify
    assert '"user_rating":1' in before_verify
    assert "unverified theme preference" not in before_verify
    assert "manually entered unrelated episode" not in before_verify
    assert len(before_verify.encode("utf-8")) <= 3000

    unverified_preview = store.get_fact(unverified_id)
    store.verify_fact(
        unverified_id, expected_fact=unverified_preview,
        confirmation=f"VERIFY SKYFALL FACT {unverified_id}",
    )
    after_verify = store.build_recall_context("Create a PowerPoint presentation")
    assert after_verify is not None
    assert "unverified theme preference" in after_verify

    store.set_enabled(False, confirmation="DISABLE SKYFALL LEARNING")
    assert store.build_recall_context("Create a PowerPoint presentation") is None


def test_generic_fact_and_skill_writers_cannot_claim_reflection_provenance(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    with pytest.raises(LearningError, match="reserved"):
        store.add_fact(
            subject="presentation", predicate="uses", object_text="spoofed reflection fact",
            confidence=0.5, provenance="local_reflection:source-episode",
        )
    with pytest.raises(LearningError, match="reserved"):
        store.create_skill_draft(
            name="spoofed_reflection_skill",
            specification={"preconditions": ["ready"], "steps": ["use a menu"]},
            confidence=0.5, provenance="local_reflection:source-episode",
        )


def test_generic_episode_cannot_claim_recall_eligible_skill_provenance(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    with pytest.raises(LearningError, match="reserved"):
        store.record_episode(
            task_kind="presentation_create", app_id="skyfall.v4",
            outcome="success", summary="Fake trusted outcome.",
            provenance="v4_skill_outcome",
        )


def test_recall_eligible_skill_outcome_requires_frozen_registered_skill(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    unfrozen = SkillRegistry((
        SkillSpec(name="presentation_create", version=1, description="Create a deck."),
    ))
    with pytest.raises(LearningError, match="frozen"):
        store.record_registered_skill_outcome(
            registry=unfrozen, skill_name="presentation_create", outcome="success",
        )

    frozen = SkillRegistry((
        SkillSpec(name="presentation_create", version=1, description="Create a deck."),
    ))
    frozen.freeze()
    store.bind_trusted_registry(frozen)
    impostor = SkillRegistry((
        SkillSpec(name="presentation_create", version=1, description="Different registry."),
    ))
    impostor.freeze()
    with pytest.raises(LearningError, match="does not match"):
        store.record_registered_skill_outcome(
            registry=impostor, skill_name="presentation_create", outcome="success",
        )
    with pytest.raises(LearningError, match="not present"):
        store.record_registered_skill_outcome(
            registry=frozen, skill_name="unknown_skill", outcome="success",
        )


def test_recall_context_rejects_credential_like_queries(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    assert store.build_recall_context(
        "Use api_key=supersecretvalue12345 for a PowerPoint"
    ) is None


def test_forgetting_episode_also_forgets_its_reflected_facts_and_skills(tmp_path):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    episode_id = store.record_episode(
        task_kind="presentation_create", app_id="skyfall.v4", outcome="success",
        summary="A source episode for reflection memory deletion.",
    )
    fact_ids, skill_id = store.persist_reflection_drafts(
        episode_id=episode_id,
        facts=[{
            "subject": "presentation", "predicate": "uses",
            "object_text": "temporary slide theme", "confidence": 0.6,
        }],
        skill={
            "name": "temporary_presentation_workflow",
            "specification": {"preconditions": ["ready"], "steps": ["use a menu"]},
            "confidence": 0.4,
        },
    )
    fact_id = fact_ids[0]
    store.set_enabled(False, confirmation="DISABLE SKYFALL LEARNING")
    assert store.forget_episode(
        episode_id, confirmation=f"FORGET SKYFALL EPISODE {episode_id}"
    ) is True
    assert store.get_episode(episode_id) is None
    assert store.search_facts(query="temporary slide theme") == ()
    assert store.get_skill(skill_id) is None


def test_episode_retention_prunes_reflection_derived_facts_and_skills(tmp_path, monkeypatch):
    _, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    monkeypatch.setattr("orchestrator.learning._MAX_EPISODES", 2)
    first_episode = store.record_episode(
        task_kind="presentation_create", app_id="skyfall.v4", outcome="success",
        summary="Oldest presentation outcome.",
    )
    fact_ids, skill_id = store.persist_reflection_drafts(
        episode_id=first_episode,
        facts=[{
            "subject": "presentation", "predicate": "uses",
            "object_text": "oldest retained layout", "confidence": 0.5,
        }],
        skill={
            "name": "oldest_presentation_skill",
            "specification": {"preconditions": ["ready"], "steps": ["select a layout"]},
            "confidence": 0.4,
        },
    )
    fact_id = fact_ids[0]
    store.record_episode(
        task_kind="document_export", app_id="skyfall.v4", outcome="success",
        summary="Second recent outcome.",
    )
    store.record_episode(
        task_kind="spreadsheet_create", app_id="skyfall.v4", outcome="success",
        summary="Third outcome prunes the oldest.",
    )
    assert store.get_episode(first_episode) is None
    assert store.search_facts(query="oldest retained layout") == ()
    assert store.get_skill(skill_id) is None


def test_fact_flag_without_user_verification_metadata_is_not_trusted(tmp_path):
    state, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    fact_id = store.add_fact(
        subject="presentation", predicate="uses", object_text="unreviewed layout",
        confidence=0.99, provenance="legacy_or_manual",
    )
    with sqlite3.connect(state.path) as con:
        # Simulate a partially corrupted/manual-edited row after schema migration.
        con.execute(
            "UPDATE sle_facts SET verified=1,verified_at=NULL,verified_by=NULL WHERE fact_id=?",
            (fact_id,),
        )

    fact = store.search_facts(query="unreviewed layout")[0]
    assert fact.verified is False
    assert fact.verified_at is None
    assert fact.verified_by is None
    recall = store.build_recall_context("Create a presentation")
    assert recall is None or "unreviewed layout" not in recall


def test_skill_outcome_recall_is_invalidated_when_registry_digest_changes(tmp_path):
    state, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    old_registry = SkillRegistry((
        SkillSpec(
            name="presentation_create", version=1,
            description="Create a presentation artifact.",
        ),
    ))
    old_registry.freeze()
    store.bind_trusted_registry(old_registry)
    store.record_registered_skill_outcome(
        registry=old_registry, skill_name="presentation_create", outcome="success",
    )
    old_recall = store.build_recall_context("Create a PowerPoint presentation")
    assert old_recall is not None
    assert "presentation_create" in old_recall

    # A new V4 process binds the same database to a changed frozen catalog.
    new_registry = SkillRegistry((
        SkillSpec(
            name="presentation_create", version=2,
            description="Create a presentation artifact with a revised contract.",
        ),
    ))
    new_registry.freeze()
    new_store = LearningStore(state)
    new_store.bind_trusted_registry(new_registry)
    assert new_store.build_recall_context("Create a PowerPoint presentation") is None


def test_skill_recall_approval_requires_the_current_registry_digest(tmp_path):
    state, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    registry_v1 = SkillRegistry((
        SkillSpec(
            name="presentation_create", version=1,
            description="Create a presentation artifact.",
        ),
    ))
    registry_v1.freeze()
    store.bind_trusted_registry(registry_v1)
    # Draft provenance is user-local, but the registry digest is recorded when saved.
    skill_id = store.create_skill_draft(
        name="presentation_workflow",
        specification={
            "app_scope": "presentation",
            "preconditions": ["presentation request validated"],
            "steps": ["use registered presentation skill"],
            "postconditions": ["artifact exists"],
        },
        confidence=0.5,
        provenance="user_manual",
    )

    registry_v2 = SkillRegistry((
        SkillSpec(
            name="presentation_create", version=2,
            description="Revised presentation contract.",
        ),
    ))
    registry_v1_approval = store.get_skill(skill_id)
    assert registry_v1_approval.status == "draft"
    store.approve_skill_for_recall(
        skill_id, expected_specification=store.get_skill(skill_id).specification,
        confirmation=f"APPROVE SKYFALL SKILL FOR RECALL {skill_id}",
    )
    assert store.get_skill(skill_id).status == "draft"

    registry_v2.freeze()
    restarted_store = LearningStore(state)
    restarted_store.bind_trusted_registry(registry_v2)
    demoted = restarted_store.get_skill(skill_id)
    assert demoted.status == "draft"
    assert demoted.approved_at is None
    assert demoted.approved_by is None
    with pytest.raises(LearningError, match="different registry"):
        restarted_store.approve_skill_for_recall(
            skill_id, expected_specification=restarted_store.get_skill(skill_id).specification,
            confirmation=f"APPROVE SKYFALL SKILL FOR RECALL {skill_id}",
        )


def test_approved_skill_recall_requires_explicit_user_approval(tmp_path):
    state, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    registry = SkillRegistry((
        SkillSpec(
            name="presentation_create", version=1,
            description="Create a presentation artifact.",
        ),
    ))
    registry.freeze()
    store.bind_trusted_registry(registry)
    skill_id = store.create_skill_draft(
        name="presentation_workflow",
        specification={
            "app_scope": "presentation",
            "preconditions": ["presentation request validated"],
            "steps": ["use registered presentation skill"],
            "postconditions": ["artifact exists"],
        },
        confidence=0.5,
        provenance="user_manual",
    )
    assert store.build_recall_context("Create a PowerPoint presentation") is None
    with pytest.raises(LearningError):
        store.approve_skill_for_recall(
            skill_id, expected_specification=store.get_skill(skill_id).specification,
            confirmation="APPROVE SKYFALL SKILL FOR RECALL wrong-id",
        )
    store.approve_skill_for_recall(
        skill_id, expected_specification=store.get_skill(skill_id).specification,
        confirmation=f"APPROVE SKYFALL SKILL FOR RECALL {skill_id}",
    )
    record = store.get_skill(skill_id)
    assert record.status == "draft"
    assert record.approved_by == "user"
    assert record.approved_at is not None
    listed = next(item for item in store.list_skills(status="draft") if item.skill_id == skill_id)
    assert listed.approved_by == "user"
    assert listed.approved_at == record.approved_at
    assert listed.approved_spec_digest == record.approved_spec_digest
    assert listed.registry_digest == record.registry_digest
    context = store.build_recall_context("Create a PowerPoint presentation")
    assert context is not None
    assert "approved_skill_templates" in context
    assert "presentation_workflow" in context


def test_approved_procedure_recall_is_invalidated_if_specification_changes(tmp_path):
    state, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    registry = SkillRegistry((
        SkillSpec(
            name="presentation_create", version=1,
            description="Create a presentation artifact.",
        ),
    ))
    registry.freeze()
    store.bind_trusted_registry(registry)
    skill_id = store.create_skill_draft(
        name="presentation_workflow",
        specification={
            "app_scope": "presentation",
            "preconditions": ["presentation request validated"],
            "steps": ["use registered presentation skill"],
            "postconditions": ["artifact exists"],
        },
        confidence=0.5,
        provenance="user_manual",
    )
    store.approve_skill_for_recall(
        skill_id, expected_specification=store.get_skill(skill_id).specification,
        confirmation=f"APPROVE SKYFALL SKILL FOR RECALL {skill_id}",
    )
    approved = store.get_skill(skill_id)
    assert approved.approved_spec_digest is not None
    before = store.build_recall_context("Create a PowerPoint presentation")
    assert before is not None and "presentation_workflow" in before

    with sqlite3.connect(state.path) as con:
        con.execute(
            """UPDATE sle_skills
               SET specification_json=REPLACE(
                   specification_json,
                   'use registered presentation skill',
                   'unreviewed replacement content'
               )
               WHERE skill_id=?""",
            (skill_id,),
        )

    after = store.build_recall_context("Create a PowerPoint presentation")
    assert after is None or "presentation_workflow" not in after


def test_sle_v5_to_v7_migration_revokes_approvals_without_content_digest(tmp_path):
    state, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    registry = SkillRegistry((
        SkillSpec(
            name="presentation_create", version=1,
            description="Create a presentation artifact.",
        ),
    ))
    registry.freeze()
    store.bind_trusted_registry(registry)
    skill_id = store.create_skill_draft(
        name="presentation_workflow",
        specification={
            "preconditions": ["request validated"],
            "steps": ["use registered presentation skill"],
        },
        confidence=0.5,
        provenance="user_manual",
    )
    store.approve_skill_for_recall(
        skill_id, expected_specification=store.get_skill(skill_id).specification,
        confirmation=f"APPROVE SKYFALL SKILL FOR RECALL {skill_id}",
    )
    approved = store.get_skill(skill_id)
    assert approved.approved_at is not None
    assert approved.approved_spec_digest is not None

    # Simulate a v5 DB: advisory approval metadata existed but had no content hash.
    with sqlite3.connect(state.path) as con:
        con.execute("ALTER TABLE sle_skills DROP COLUMN approved_spec_digest")
        con.execute("DELETE FROM sle_schema_migrations WHERE version>=6")

    upgraded = LearningStore(state)
    candidate = upgraded.get_skill(skill_id)
    assert candidate.status == "draft"
    assert candidate.approved_at is None
    assert candidate.approved_by is None
    assert candidate.approved_spec_digest is None


def test_verified_fact_is_invalidated_if_reviewed_content_changes(tmp_path):
    state, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    fact_id = store.add_fact(
        subject="presentation", predicate="uses", object_text="verified paper layout",
        confidence=0.9, provenance="user_manual",
    )
    preview = store.get_fact(fact_id)
    digest = store.verify_fact(
        fact_id, expected_fact=preview,
        confirmation=f"VERIFY SKYFALL FACT {fact_id}",
    )
    assert len(digest) == 64
    assert store.get_fact(fact_id).verified is True
    before = store.build_recall_context("Create a PowerPoint presentation")
    assert before is not None and "verified paper layout" in before

    with sqlite3.connect(state.path) as con:
        con.execute(
            "UPDATE sle_facts SET object_text='tampered layout' WHERE fact_id=?",
            (fact_id,),
        )
    reviewed = store.get_fact(fact_id)
    assert reviewed.verified is False
    assert reviewed.verified_content_digest is None
    after = store.build_recall_context("Create a PowerPoint presentation")
    assert after is None or "tampered layout" not in after


def test_fact_verification_rejects_edit_between_preview_and_confirmation(tmp_path):
    state, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    fact_id = store.add_fact(
        subject="presentation", predicate="uses", object_text="paper layout",
        confidence=0.7, provenance="user_manual",
    )
    preview = store.get_fact(fact_id)
    with sqlite3.connect(state.path) as con:
        con.execute(
            "UPDATE sle_facts SET object_text='changed after preview' WHERE fact_id=?",
            (fact_id,),
        )
    with pytest.raises(LearningError, match="changed after display"):
        store.verify_fact(
            fact_id, expected_fact=preview,
            confirmation=f"VERIFY SKYFALL FACT {fact_id}",
        )
    assert store.get_fact(fact_id).verified is False


def test_sle_v7_to_v8_migration_revokes_fact_verification_without_content_digest(tmp_path):
    state, store = make_store(tmp_path)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    fact_id = store.add_fact(
        subject="presentation", predicate="uses", object_text="reviewed paper layout",
        confidence=0.9, provenance="user_manual",
    )
    preview = store.get_fact(fact_id)
    store.verify_fact(
        fact_id, expected_fact=preview,
        confirmation=f"VERIFY SKYFALL FACT {fact_id}",
    )
    assert store.get_fact(fact_id).verified is True
    with sqlite3.connect(state.path) as con:
        con.execute("ALTER TABLE sle_facts DROP COLUMN verified_content_digest")
        con.execute("DELETE FROM sle_schema_migrations WHERE version=8")
    upgraded = LearningStore(state)
    fact = upgraded.get_fact(fact_id)
    assert fact.verified is False
    assert fact.verified_at is None
    assert fact.verified_by is None
    assert fact.verified_content_digest is None

from __future__ import annotations

import json

from orchestrator.contracts import SkillSpec
from orchestrator.learning import LearningStore
from orchestrator.registry import SkillRegistry
from orchestrator.state import StateStore


def _verify(store: LearningStore, fact_id: str) -> None:
    preview = store.get_fact(fact_id)
    assert preview is not None
    store.verify_fact(
        fact_id, expected_fact=preview,
        confirmation=f"VERIFY SKYFALL FACT {fact_id}",
    )


def test_recall_ranking_prefers_relevance_over_confidence_and_recency(tmp_path):
    """Specific lexical matches must beat generic recent/high-confidence noise."""
    state = StateStore(tmp_path / "retrieval-benchmark.db")
    store = LearningStore(state)
    store.set_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    registry = SkillRegistry(tuple(
        SkillSpec(name=name, version=1, description=f"Fixture {name}.")
        for name in (
            "presentation_create", "presentation_export",
            "presentation_layout", "presentation_review",
        )
    ))
    registry.freeze()
    store.bind_trusted_registry(registry)

    for name in ("presentation_create", "presentation_layout", "presentation_review"):
        store.record_registered_skill_outcome(registry=registry, skill_name=name, outcome="success")
    store.record_registered_skill_outcome(registry=registry, skill_name="presentation_export", outcome="success")

    noisy = []
    for index in range(7):
        noisy.append(store.add_fact(
            subject="presentation", predicate="uses",
            object_text=f"generic layout preference {index}",
            confidence=0.99, provenance="user_manual",
        ))
    relevant = store.add_fact(
        subject="presentation", predicate="supports export",
        object_text="PowerPoint export output",
        confidence=0.25, provenance="user_manual",
    )
    for fact_id in noisy + [relevant]:
        _verify(store, fact_id)

    for name, step in (
        ("presentation_layout_notes", "use the registered presentation skill"),
        ("presentation_review_notes", "inspect the registered presentation result"),
        ("presentation_create_notes", "prepare the registered presentation content"),
        ("presentation_export_workflow", "use the registered presentation export skill"),
    ):
        skill_id = store.create_skill_draft(
            name=name,
            specification={
                "app_scope": "presentation",
                "preconditions": ["the presentation request is validated"],
                "steps": [step],
                "postconditions": ["the registered presentation artifact exists"],
            },
            confidence=0.4, provenance="benchmark_fixture",
        )
        candidate = store.get_skill(skill_id)
        store.approve_skill_for_recall(
            skill_id, expected_specification=candidate.specification,
            confirmation=f"APPROVE SKYFALL SKILL FOR RECALL {skill_id}",
        )

    encoded = store.build_recall_context("PowerPoint export")
    assert encoded is not None
    payload = json.loads(encoded)
    assert payload["episodes"][0]["skill"] == "presentation_export"
    assert payload["verified_facts"][0]["predicate"] == "supports export"
    assert payload["approved_skill_templates"][0]["name"] == "presentation_export_workflow"
    assert len(encoded.encode("utf-8")) <= 3000

