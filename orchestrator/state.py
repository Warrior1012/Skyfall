"""Durable V4 plan state, approvals and artifact metadata.

The V4 tables are namespaced and migrated independently. Existing V1-V3
tables and their migration version remain untouched. Critical writes use FULL
synchronous durability and BEGIN IMMEDIATE transactions.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
import sqlite3
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from .contracts import ParamRef, RiskLevel, SideEffect
from .registry import SkillRegistry
from .secret_vault import SecretParamRef, contains_credential_material

V4_SCHEMA_VERSION = 3
_PLAN_STATUSES = frozenset({
    "validated", "awaiting_approval", "running", "paused", "interrupted",
    "completed", "failed", "cancelled", "blocked", "abandoned",
})
_NODE_STATUSES = frozenset({
    "pending", "awaiting_approval", "running", "paused", "interrupted",
    "outcome_unknown", "completed", "failed", "cancelled", "blocked", "skipped",
})
_PLAN_TRANSITIONS = {
    "validated": {"awaiting_approval", "running", "blocked", "cancelled", "abandoned"},
    "awaiting_approval": {"validated", "running", "blocked", "cancelled", "abandoned"},
    "running": {"paused", "interrupted", "completed", "failed", "cancelled", "blocked"},
    "paused": {"validated", "awaiting_approval", "cancelled", "abandoned"},
    "interrupted": {"validated", "awaiting_approval", "cancelled", "abandoned"},
    "completed": set(), "failed": set(), "cancelled": set(), "blocked": set(), "abandoned": set(),
}
_NODE_TRANSITIONS = {
    "pending": {"awaiting_approval", "running", "blocked", "cancelled", "skipped"},
    "awaiting_approval": {"pending", "running", "blocked", "cancelled"},
    "running": {"paused", "interrupted", "outcome_unknown", "completed", "failed", "cancelled", "blocked"},
    "paused": {"pending", "awaiting_approval", "cancelled", "blocked"},
    "interrupted": {"pending", "failed", "cancelled"},
    "outcome_unknown": {"completed", "failed", "cancelled"},
    "completed": set(), "failed": set(), "cancelled": set(), "blocked": set(), "skipped": set(),
}
_SAFE_RETRY_EFFECTS = {SideEffect.NONE.value, SideEffect.WORKSPACE_WRITE.value}
_MIGRATIONS = {
    1: (
        """CREATE TABLE IF NOT EXISTS v4_plans (
            plan_id TEXT PRIMARY KEY,
            plan_version INTEGER NOT NULL CHECK(plan_version > 0),
            objective TEXT NOT NULL,
            plan_digest TEXT NOT NULL,
            registry_digest TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN (
                'validated','awaiting_approval','running','paused','interrupted',
                'completed','failed','cancelled','blocked','abandoned'
            )),
            privacy_mode TEXT NOT NULL CHECK(privacy_mode IN ('PRIVATE','FREE_CLOUD_OPT_IN','PAID_BYOK')),
            save_history INTEGER NOT NULL CHECK(save_history IN (0,1)),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS v4_plan_nodes (
            plan_id TEXT NOT NULL,
            node_id TEXT NOT NULL,
            ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
            skill_name TEXT NOT NULL,
            skill_version INTEGER NOT NULL CHECK(skill_version > 0),
            side_effect TEXT NOT NULL CHECK(side_effect IN (
                'none','workspace_write','external_write','ui_input','process_exec','network'
            )),
            idempotent INTEGER NOT NULL CHECK(idempotent IN (0,1)),
            depends_on_json TEXT NOT NULL,
            params_json TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN (
                'pending','awaiting_approval','running','paused','interrupted',
                'outcome_unknown','completed','failed','cancelled','blocked','skipped'
            )),
            attempt INTEGER NOT NULL DEFAULT 0 CHECK(attempt >= 0),
            output_json TEXT,
            error_code TEXT,
            started_at TEXT,
            finished_at TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY(plan_id,node_id),
            UNIQUE(plan_id,ordinal),
            FOREIGN KEY(plan_id) REFERENCES v4_plans(plan_id) ON DELETE CASCADE
        )""",
        """CREATE TABLE IF NOT EXISTS v4_approvals (
            approval_id TEXT PRIMARY KEY,
            plan_id TEXT NOT NULL,
            node_id TEXT NOT NULL,
            approval_hash TEXT NOT NULL,
            risk_level TEXT NOT NULL CHECK(risk_level IN ('L1_AUTO','L2_CONFIRM','L3_EXPLICIT','L4_NEVER')),
            expires_at TEXT NOT NULL,
            used_at TEXT,
            approved_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(plan_id,node_id) REFERENCES v4_plan_nodes(plan_id,node_id) ON DELETE CASCADE
        )""",
        """CREATE TABLE IF NOT EXISTS v4_artifacts (
            artifact_id TEXT PRIMARY KEY,
            plan_id TEXT NOT NULL,
            node_id TEXT,
            relative_path TEXT NOT NULL,
            sha256 TEXT NOT NULL CHECK(length(sha256)=64),
            size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
            created_at TEXT NOT NULL,
            FOREIGN KEY(plan_id) REFERENCES v4_plans(plan_id) ON DELETE CASCADE,
            FOREIGN KEY(plan_id,node_id) REFERENCES v4_plan_nodes(plan_id,node_id) ON DELETE CASCADE
        )""",
        """CREATE TABLE IF NOT EXISTS v4_state_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            plan_id TEXT NOT NULL,
            node_id TEXT,
            from_state TEXT,
            to_state TEXT NOT NULL,
            event_code TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(plan_id) REFERENCES v4_plans(plan_id) ON DELETE CASCADE
        )""",
        "CREATE INDEX IF NOT EXISTS idx_v4_plans_status_updated ON v4_plans(status,updated_at)",
        "CREATE INDEX IF NOT EXISTS idx_v4_nodes_state ON v4_plan_nodes(plan_id,state,ordinal)",
        "CREATE INDEX IF NOT EXISTS idx_v4_approvals_lookup ON v4_approvals(plan_id,node_id,used_at)",
        "CREATE INDEX IF NOT EXISTS idx_v4_artifacts_plan ON v4_artifacts(plan_id,created_at)",
    ),
    2: (
        """CREATE TABLE IF NOT EXISTS v4_hybrid_approval_receipts (
            approval_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            proposal_id TEXT NOT NULL,
            proposal_digest TEXT NOT NULL CHECK(length(proposal_digest)=64),
            evidence_sha256 TEXT NOT NULL CHECK(length(evidence_sha256)=64),
            risk_level TEXT NOT NULL CHECK(risk_level IN ('L1_AUTO','L2_CONFIRM','L3_EXPLICIT')),
            channel TEXT NOT NULL CHECK(channel IN ('auto','typed','voice')),
            approved INTEGER NOT NULL CHECK(approved IN (0,1)),
            expires_at TEXT NOT NULL,
            consumed_at TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(session_id,proposal_id)
        )""",
        "CREATE INDEX IF NOT EXISTS idx_v4_hybrid_receipts_session ON v4_hybrid_approval_receipts(session_id,created_at)",
        "CREATE INDEX IF NOT EXISTS idx_v4_hybrid_receipts_expiry ON v4_hybrid_approval_receipts(expires_at,consumed_at)",
    ),

    3: (
        """CREATE TABLE IF NOT EXISTS v4_approval_receipts (
            approval_id TEXT PRIMARY KEY,
            scope TEXT NOT NULL CHECK(scope IN ('dag','hybrid')),
            owner_id TEXT NOT NULL,
            step_id TEXT NOT NULL,
            proposal_id TEXT,
            task_id TEXT NOT NULL,
            plan_version INTEGER NOT NULL CHECK(plan_version > 0),
            action_type TEXT NOT NULL,
            target_pid INTEGER,
            target_hwnd INTEGER,
            approval_hash TEXT NOT NULL CHECK(length(approval_hash)=64),
            evidence_sha256 TEXT CHECK(evidence_sha256 IS NULL OR length(evidence_sha256)=64),
            risk_level TEXT NOT NULL CHECK(risk_level IN ('L1_AUTO','L2_CONFIRM','L3_EXPLICIT','L4_NEVER')),
            channel TEXT NOT NULL CHECK(channel IN ('auto','typed','voice','legacy')),
            approved INTEGER NOT NULL CHECK(approved IN (0,1)),
            expires_at TEXT NOT NULL,
            consumed_at TEXT,
            approved_by TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""",
        """INSERT OR IGNORE INTO v4_approval_receipts
           (approval_id,scope,owner_id,step_id,proposal_id,task_id,plan_version,
            action_type,target_pid,target_hwnd,approval_hash,evidence_sha256,
            risk_level,channel,approved,expires_at,consumed_at,approved_by,created_at)
           SELECT a.approval_id,'dag',a.plan_id,a.node_id,NULL,a.plan_id,p.plan_version,
                  n.skill_name,NULL,NULL,a.approval_hash,NULL,a.risk_level,
                  CASE
                    WHEN a.approved_by LIKE 'typed:%' THEN 'typed'
                    WHEN a.approved_by LIKE 'voice:%' THEN 'voice'
                    WHEN a.approved_by LIKE 'auto:%' THEN 'auto'
                    ELSE 'legacy'
                  END,
                  1,a.expires_at,a.used_at,a.approved_by,a.created_at
           FROM v4_approvals a
           JOIN v4_plans p ON p.plan_id=a.plan_id
           JOIN v4_plan_nodes n ON n.plan_id=a.plan_id AND n.node_id=a.node_id""",
        """INSERT OR IGNORE INTO v4_approval_receipts
           (approval_id,scope,owner_id,step_id,proposal_id,task_id,plan_version,
            action_type,target_pid,target_hwnd,approval_hash,evidence_sha256,
            risk_level,channel,approved,expires_at,consumed_at,approved_by,created_at)
           SELECT h.approval_id,'hybrid',h.session_id,h.proposal_id,h.proposal_id,
                  h.session_id,1,'legacy_hybrid_action',NULL,NULL,h.proposal_digest,
                  h.evidence_sha256,h.risk_level,h.channel,h.approved,h.expires_at,
                  h.consumed_at,h.channel,h.created_at
           FROM v4_hybrid_approval_receipts h""",
        "CREATE INDEX IF NOT EXISTS idx_v4_receipts_owner ON v4_approval_receipts(scope,owner_id,created_at)",
        "CREATE INDEX IF NOT EXISTS idx_v4_receipts_expiry ON v4_approval_receipts(expires_at,consumed_at)",
        "CREATE INDEX IF NOT EXISTS idx_v4_receipts_target ON v4_approval_receipts(target_pid,target_hwnd,created_at)",
    )

}


class StateError(RuntimeError):
    """Raised when a V4 state transition or persistence operation is invalid."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _timestamp(value: str | datetime) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise StateError("Approval timestamps must include a timezone.")
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds")
    if not isinstance(value, str):
        raise StateError("Timestamp must be an ISO-8601 string or aware datetime.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise StateError("Timestamp must be valid ISO-8601.") from None
    if parsed.tzinfo is None:
        raise StateError("Timestamps must include a timezone.")
    return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _json_value(value: Any) -> Any:
    if isinstance(value, ParamRef):
        return {"$ref": {"node": value.from_node, "output": value.output_name}}
    if isinstance(value, SecretParamRef):
        # Approval hashes may bind an ephemeral handle, but must never contain
        # the referenced plaintext value.
        return {"$secret_ref": value.token}
    if isinstance(value, Mapping):
        return {str(key): _json_value(child) for key, child in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(child) for child in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    raise StateError(f"Unsupported value in persisted plan: {type(value).__name__}.")


def _json_dump(value: Any) -> str:
    try:
        return json.dumps(_json_value(value), ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        raise StateError("Plan data is not valid finite JSON.") from None


def approval_digest(
    plan_digest: str, node_id: str, canonical_params: Mapping[str, Any], risk_level: RiskLevel | str
) -> str:
    """Stable hash binding approval to plan, node, exact params and risk."""
    risk = risk_level.name if isinstance(risk_level, RiskLevel) else str(risk_level)
    payload = {
        "plan_digest": plan_digest,
        "node_id": node_id,
        "params": _json_value(canonical_params),
        "risk_level": risk,
    }
    return hashlib.sha256(_json_dump(payload).encode("utf-8")).hexdigest()


class StateStore:
    """Thread-safe SQLite store for V4 plans, node states, approvals and artifacts.

    database_path may be a path or an existing db.Database instance. The V4
    schema is namespaced; this class never changes the legacy schema version.
    """

    def __init__(self, database_path, *, save_history: bool = True, busy_timeout_ms: int = 5000):
        if hasattr(database_path, "path"):
            database_path = database_path.path
        self.path = Path(database_path).expanduser().absolute()
        if type(save_history) is not bool:
            raise StateError("save_history must be a boolean.")
        if type(busy_timeout_ms) is not int or busy_timeout_ms < 1:
            raise StateError("busy_timeout_ms must be a positive integer.")
        self.save_history = save_history
        self.busy_timeout_ms = busy_timeout_ms
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._migrate()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=self.busy_timeout_ms / 1000)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        con.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        con.execute("PRAGMA synchronous=FULL")
        return con

    def _migrate(self) -> None:
        con = self._connect()
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "CREATE TABLE IF NOT EXISTS v4_schema_migrations "
                "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            current = con.execute("SELECT COALESCE(MAX(version),0) FROM v4_schema_migrations").fetchone()[0]
            if current > V4_SCHEMA_VERSION:
                raise StateError("Database has a newer V4 schema than this application supports.")
            for version in range(current + 1, V4_SCHEMA_VERSION + 1):
                statements = _MIGRATIONS.get(version)
                if statements is None:
                    raise StateError(f"Missing V4 migration {version}.")
                for statement in statements:
                    con.execute(statement)
                con.execute(
                    "INSERT INTO v4_schema_migrations(version,applied_at) VALUES (?,?)",
                    (version, utc_now()),
                )
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def _write(self, operation):
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            result = operation(con)
            con.commit()
            return result
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def _read(self, operation):
        con = self._connect()
        try:
            return operation(con)
        finally:
            con.close()

    def create_plan(
        self, validated_plan, *, plan_id: str, registry: SkillRegistry,
        privacy_mode: str = "PRIVATE", save_history: bool | None = None,
    ) -> None:
        if not isinstance(plan_id, str) or not plan_id or len(plan_id) > 128:
            raise StateError("plan_id must be a non-empty string of at most 128 characters.")
        if not isinstance(registry, SkillRegistry) or not registry.frozen:
            raise StateError("A frozen skill registry is required.")
        if privacy_mode not in {"PRIVATE", "FREE_CLOUD_OPT_IN", "PAID_BYOK"}:
            raise StateError("Invalid privacy mode.")
        persist_history = self.save_history if save_history is None else save_history
        if type(persist_history) is not bool:
            raise StateError("save_history must be a boolean.")
        plan = getattr(validated_plan, "plan", None)
        if plan is None or not isinstance(getattr(validated_plan, "digest", None), str):
            raise StateError("create_plan requires a ValidatedPlan.")
        nodes = tuple(getattr(plan, "nodes", ()))
        if not nodes:
            raise StateError("Validated plan has no nodes.")
        now = utc_now()
        has_sensitive_params = any(
            param.sensitive and param.name in node.params
            for node in nodes
            for param in registry.get(node.skill_name).params
        )
        has_credential_like_content = contains_credential_material(plan.objective) or any(
            contains_credential_material(node.params) for node in nodes
        )
        objective = (
            plan.objective
            if persist_history and not has_sensitive_params and not has_credential_like_content
            else "[redacted]"
        )

        def insert(con):
            con.execute(
                """INSERT INTO v4_plans
                   (plan_id,plan_version,objective,plan_digest,registry_digest,status,
                    privacy_mode,save_history,created_at,updated_at)
                   VALUES (?,?,?,?,?,'validated',?,?,?,?)""",
                (plan_id, plan.version, objective, validated_plan.digest,
                 validated_plan.registry_digest, privacy_mode, int(persist_history), now, now),
            )
            for ordinal, node in enumerate(nodes):
                spec = registry.get(node.skill_name)
                if persist_history:
                    safe_params = dict(node.params)
                    for param_spec in spec.params:
                        if (
                            param_spec.name in safe_params
                            and (
                                param_spec.sensitive
                                or contains_credential_material(safe_params[param_spec.name])
                            )
                        ):
                            safe_params[param_spec.name] = "[redacted]"
                    params_json = _json_dump(safe_params)
                else:
                    params_json = "[redacted]"
                depends_json = _json_dump(node.depends_on)
                con.execute(
                    """INSERT INTO v4_plan_nodes
                       (plan_id,node_id,ordinal,skill_name,skill_version,side_effect,idempotent,
                        depends_on_json,params_json,state,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,'pending',?)""",
                    (plan_id, node.node_id, ordinal, node.skill_name, spec.version,
                     spec.side_effect.value, int(spec.idempotent), depends_json, params_json, now),
                )
            con.execute(
                """INSERT INTO v4_state_events
                   (plan_id,node_id,from_state,to_state,event_code,created_at)
                   VALUES (?,NULL,NULL,'validated','PLAN_CREATED',?)""",
                (plan_id, now),
            )
        self._write(insert)

    def get_plan(self, plan_id: str) -> dict | None:
        return self._read(lambda con: (
            dict(row) if (row := con.execute("SELECT * FROM v4_plans WHERE plan_id=?", (plan_id,)).fetchone()) else None
        ))

    def list_nodes(self, plan_id: str) -> tuple[dict, ...]:
        return self._read(lambda con: tuple(
            dict(row) for row in con.execute(
                "SELECT * FROM v4_plan_nodes WHERE plan_id=? ORDER BY ordinal", (plan_id,)
            ).fetchall()
        ))

    def list_plans(self, statuses: tuple[str, ...] | list[str] | set[str] | None = None) -> tuple[dict, ...]:
        """List plan metadata, optionally restricted to known lifecycle states."""
        if statuses is None:
            return self._read(lambda con: tuple(
                dict(row) for row in con.execute(
                    "SELECT * FROM v4_plans ORDER BY updated_at DESC, plan_id"
                ).fetchall()
            ))
        selected = tuple(sorted(set(statuses)))
        if not selected:
            return ()
        if any(status not in _PLAN_STATUSES for status in selected):
            raise StateError("Unknown plan status filter.")
        placeholders = ",".join("?" for _ in selected)
        return self._read(lambda con: tuple(
            dict(row) for row in con.execute(
                f"SELECT * FROM v4_plans WHERE status IN ({placeholders}) "
                "ORDER BY updated_at DESC, plan_id", selected
            ).fetchall()
        ))

    def prepare_interrupted_plan_resume(
        self,
        plan_id: str,
        *,
        expected_plan_digest: str,
        expected_registry_digest: str,
        expected_nodes: Mapping[str, tuple[str, int, tuple[str, ...], bool, str]],
    ) -> tuple[str, ...]:
        """Atomically requeue only safe interrupted nodes and return plan to validated.

        This method changes durable state only. It never executes skills. Caller
        must invoke it only after an explicit user resume action. Executor will
        verify persisted outputs/artifacts before starting subsequent nodes.
        """
        if not isinstance(expected_plan_digest, str) or len(expected_plan_digest) != 64:
            raise StateError("Expected plan digest must be a SHA-256 digest.")
        if not isinstance(expected_registry_digest, str) or len(expected_registry_digest) != 64:
            raise StateError("Expected registry digest must be a SHA-256 digest.")
        if not isinstance(expected_nodes, Mapping) or not expected_nodes:
            raise StateError("Expected node contracts are required.")
        now = utc_now()
        safe_effects = {"none", "workspace_write"}
        def prepare(con):
            plan = con.execute("SELECT * FROM v4_plans WHERE plan_id=?", (plan_id,)).fetchone()
            if plan is None:
                raise StateError("Unknown plan.")
            if plan["status"] != "interrupted":
                raise StateError("Only an interrupted plan can be prepared for resume.")
            if plan["plan_digest"] != expected_plan_digest:
                raise StateError("Persisted plan digest changed; revalidate before resume.")
            if plan["registry_digest"] != expected_registry_digest:
                raise StateError("Registry digest changed; revalidate before resume.")
            rows = con.execute(
                "SELECT * FROM v4_plan_nodes WHERE plan_id=? ORDER BY ordinal", (plan_id,)
            ).fetchall()
            by_id = {row["node_id"]: row for row in rows}
            if set(by_id) != set(expected_nodes):
                raise StateError("Persisted node set differs from the validated plan.")
            for node_id, contract in expected_nodes.items():
                skill_name, skill_version, depends_on, idempotent, side_effect = contract
                row = by_id.get(node_id)
                if (row is None or row["skill_name"] != skill_name or
                    row["skill_version"] != skill_version or
                    bool(row["idempotent"]) is not idempotent or row["side_effect"] != side_effect):
                    raise StateError(f"Persisted skill contract changed for node {node_id}.")
                try:
                    stored_dependencies = tuple(json.loads(row["depends_on_json"]))
                except (TypeError, json.JSONDecodeError):
                    raise StateError(f"Persisted dependencies are corrupt for node {node_id}.") from None
                if stored_dependencies != tuple(depends_on):
                    raise StateError(f"Persisted dependencies changed for node {node_id}.")
                if row["state"] == "interrupted":
                    if not row["idempotent"] or row["side_effect"] not in safe_effects:
                        raise StateError(f"Node {node_id} is not safe for automatic requeue.")
                elif row["state"] not in {"pending", "awaiting_approval", "completed"}:
                    raise StateError(
                        f"Node {node_id} is {row['state']}; reconcile or abandon before resume."
                    )
            # A node that already ran must never depend on an unfinished prerequisite.
            for node_id, (_, _, dependencies, _, _) in expected_nodes.items():
                current_state = by_id[node_id]["state"]
                dependency_states = [by_id[dep]["state"] for dep in dependencies]
                if current_state == "completed" and any(value != "completed" for value in dependency_states):
                    raise StateError(f"Completed node {node_id} has an incomplete dependency.")
                if current_state == "interrupted" and any(value not in {"completed", "interrupted"} for value in dependency_states):
                    raise StateError(f"Interrupted node {node_id} has an unfinished dependency.")
            requeued = []
            for row in rows:
                if row["state"] != "interrupted":
                    continue
                node_id = row["node_id"]
                con.execute(
                    """UPDATE v4_plan_nodes SET state='pending',error_code=NULL,started_at=NULL,
                       finished_at=NULL,updated_at=? WHERE plan_id=? AND node_id=? AND state='interrupted'""",
                    (now, plan_id, node_id),
                )
                con.execute(
                    """INSERT INTO v4_state_events
                       (plan_id,node_id,from_state,to_state,event_code,created_at)
                       VALUES (?,?,'interrupted','pending','USER_CONFIRMED_SAFE_RESUME',?)""",
                    (plan_id, node_id, now),
                )
                requeued.append(node_id)
            con.execute(
                "UPDATE v4_plans SET status='validated',updated_at=? WHERE plan_id=?",
                (now, plan_id),
            )
            con.execute(
                """INSERT INTO v4_state_events
                   (plan_id,node_id,from_state,to_state,event_code,created_at)
                   VALUES (?,NULL,'interrupted','validated','USER_CONFIRMED_SAFE_RESUME',?)""",
                (plan_id, now),
            )
            return tuple(requeued)
        return self._write(prepare)

    def set_plan_status(self, plan_id: str, new_status: str, *, event_code: str = "PLAN_STATE_CHANGED") -> None:
        if new_status not in _PLAN_STATUSES:
            raise StateError(f"Invalid plan status: {new_status!r}.")
        now = utc_now()
        def update(con):
            row = con.execute("SELECT status FROM v4_plans WHERE plan_id=?", (plan_id,)).fetchone()
            if row is None:
                raise StateError("Unknown plan.")
            old = row["status"]
            if new_status not in _PLAN_TRANSITIONS[old]:
                raise StateError(f"Invalid plan transition: {old} -> {new_status}.")
            con.execute("UPDATE v4_plans SET status=?,updated_at=? WHERE plan_id=?",
                        (new_status, now, plan_id))
            con.execute(
                """INSERT INTO v4_state_events
                   (plan_id,node_id,from_state,to_state,event_code,created_at)
                   VALUES (?,NULL,?,?,?,?)""",
                (plan_id, old, new_status, event_code, now),
            )
        self._write(update)

    def transition_node(
        self, plan_id: str, node_id: str, new_state: str, *,
        error_code: str | None = None, output: Any = None,
    ) -> None:
        if new_state not in _NODE_STATUSES:
            raise StateError(f"Invalid node state: {new_state!r}.")
        now = utc_now()
        def update(con):
            row = con.execute(
                "SELECT state FROM v4_plan_nodes WHERE plan_id=? AND node_id=?",
                (plan_id, node_id),
            ).fetchone()
            if row is None:
                raise StateError("Unknown plan node.")
            old = row["state"]
            if new_state not in _NODE_TRANSITIONS[old]:
                raise StateError(f"Invalid node transition: {old} -> {new_state}.")
            if output is not None and contains_credential_material(output):
                raise StateError("Credential-like node output cannot be written to durable history.")
            output_json = _json_dump(output) if output is not None and self._history_enabled(con, plan_id) else None
            attempt_delta = 1 if new_state == "running" else 0
            started = now if new_state == "running" else None
            finished = now if new_state in {"completed","failed","cancelled","blocked","skipped","outcome_unknown"} else None
            con.execute(
                """UPDATE v4_plan_nodes SET state=?,attempt=attempt+?,output_json=COALESCE(?,output_json),
                   error_code=?,started_at=COALESCE(?,started_at),finished_at=?,updated_at=?
                   WHERE plan_id=? AND node_id=?""",
                (new_state, attempt_delta, output_json, error_code, started, finished, now, plan_id, node_id),
            )
            con.execute(
                """INSERT INTO v4_state_events
                   (plan_id,node_id,from_state,to_state,event_code,created_at)
                   VALUES (?,?,?,?,?,?)""",
                (plan_id, node_id, old, new_state, error_code or "NODE_STATE_CHANGED", now),
            )
        self._write(update)

    @staticmethod
    def _history_enabled(con: sqlite3.Connection, plan_id: str) -> bool:
        row = con.execute("SELECT save_history FROM v4_plans WHERE plan_id=?", (plan_id,)).fetchone()
        return bool(row and row["save_history"])

    def resume_node(self, plan_id: str, node_id: str) -> None:
        """Explicitly requeue only an interrupted idempotent, local-safe node."""
        now = utc_now()
        def update(con):
            row = con.execute(
                "SELECT state,idempotent,side_effect FROM v4_plan_nodes WHERE plan_id=? AND node_id=?",
                (plan_id,node_id),
            ).fetchone()
            if row is None:
                raise StateError("Unknown plan node.")
            if row["state"] != "interrupted":
                raise StateError("Only an interrupted node can be resumed.")
            if not row["idempotent"] or row["side_effect"] not in _SAFE_RETRY_EFFECTS:
                raise StateError("This node is not safe to retry; reconcile its outcome instead.")
            con.execute(
                """UPDATE v4_plan_nodes SET state='pending',error_code=NULL,started_at=NULL,
                   finished_at=NULL,updated_at=? WHERE plan_id=? AND node_id=?""",
                (now,plan_id,node_id),
            )
            con.execute(
                """INSERT INTO v4_state_events
                   (plan_id,node_id,from_state,to_state,event_code,created_at)
                   VALUES (?,?,'interrupted','pending','USER_RESUME_SAFE_RETRY',?)""",
                (plan_id,node_id,now),
            )
        self._write(update)

    def resolve_outcome_unknown(
        self, plan_id: str, node_id: str, *, resolution: str, note: str,
    ) -> None:
        """Human reconciliation only; pending/running are deliberately not valid outcomes."""
        if resolution not in {"completed","failed","cancelled"}:
            raise StateError("Outcome-unknown resolution must be completed, failed or cancelled.")
        if not isinstance(note, str) or not note.strip() or len(note) > 500:
            raise StateError("A concise human reconciliation note (1–500 characters) is required.")
        now = utc_now()
        def update(con):
            row = con.execute(
                "SELECT state FROM v4_plan_nodes WHERE plan_id=? AND node_id=?",
                (plan_id,node_id),
            ).fetchone()
            if row is None or row["state"] != "outcome_unknown":
                raise StateError("Only an outcome_unknown node can be reconciled.")
            con.execute(
                "UPDATE v4_plan_nodes SET state=?,error_code=?,updated_at=?,finished_at=? "
                "WHERE plan_id=? AND node_id=?",
                (resolution, "HUMAN_RECONCILED", now, now, plan_id, node_id),
            )
            safe_note = note.strip() if self._history_enabled(con,plan_id) else "[redacted]"
            con.execute(
                """INSERT INTO v4_state_events
                   (plan_id,node_id,from_state,to_state,event_code,created_at)
                   VALUES (?,?,'outcome_unknown',?,?,?)""",
                (plan_id,node_id,resolution,"HUMAN_RECONCILED:"+safe_note,now),
            )
        self._write(update)

    def recover_running_nodes(self, plan_id: str | None = None) -> dict[str, int]:
        """Classify nodes left running after a crash. Never queues or executes work."""
        now = utc_now()
        counts = {"interrupted": 0, "outcome_unknown": 0}
        def recover(con):
            query = "SELECT plan_id,node_id,idempotent,side_effect FROM v4_plan_nodes WHERE state='running'"
            args: tuple = ()
            if plan_id is not None:
                query += " AND plan_id=?"
                args = (plan_id,)
            rows = con.execute(query, args).fetchall()
            for row in rows:
                safe = bool(row["idempotent"]) and row["side_effect"] in _SAFE_RETRY_EFFECTS
                target = "interrupted" if safe else "outcome_unknown"
                code = "E_RECOVERY_INTERRUPTED" if safe else "E_RECOVERY_OUTCOME_UNKNOWN"
                con.execute(
                    """UPDATE v4_plan_nodes SET state=?,error_code=?,finished_at=?,updated_at=?
                       WHERE plan_id=? AND node_id=? AND state='running'""",
                    (target,code,now,now,row["plan_id"],row["node_id"]),
                )
                con.execute(
                    """INSERT INTO v4_state_events
                       (plan_id,node_id,from_state,to_state,event_code,created_at)
                       VALUES (?,?,'running',?,?,?)""",
                    (row["plan_id"],row["node_id"],target,code,now),
                )
                counts[target] += 1
            # Also catch a crash after the last node completed but before
            # the enclosing plan status was committed as completed.
            query_plans = "SELECT plan_id FROM v4_plans WHERE status='running'"
            plan_args: tuple = ()
            if plan_id is not None:
                query_plans += " AND plan_id=?"
                plan_args = (plan_id,)
            running_plans = [row["plan_id"] for row in con.execute(query_plans, plan_args).fetchall()]
            for current_plan in running_plans:
                con.execute(
                    "UPDATE v4_plans SET status='interrupted',updated_at=? "
                    "WHERE plan_id=? AND status='running'",
                    (now,current_plan),
                )
                if not any(row["plan_id"] == current_plan for row in rows):
                    con.execute(
                        """INSERT INTO v4_state_events
                           (plan_id,node_id,from_state,to_state,event_code,created_at)
                           VALUES (?,NULL,'running','interrupted','E_RECOVERY_PLAN_FINALIZE_WINDOW',?)""",
                        (current_plan, now),
                    )
        self._write(recover)
        return counts

    def record_approval(
        self, plan_id: str, node_id: str, *, approval_hash: str,
        risk_level: RiskLevel | str, expires_at: str | datetime, approved_by: str = "user",
    ) -> str:
        """Record a DAG approval in the unified V4 approval-receipt ledger."""
        risk = risk_level.name if isinstance(risk_level, RiskLevel) else str(risk_level)
        if risk not in {"L1_AUTO","L2_CONFIRM","L3_EXPLICIT","L4_NEVER"}:
            raise StateError("Invalid approval risk level.")
        if risk == "L4_NEVER":
            raise StateError("L4_NEVER operations cannot be approved.")
        if not isinstance(approval_hash,str) or len(approval_hash)!=64:
            raise StateError("approval_hash must be a SHA-256 hex digest.")
        try:
            int(approval_hash,16)
        except ValueError:
            raise StateError("approval_hash must be a SHA-256 hex digest.") from None
        expiry = _timestamp(expires_at)
        if expiry <= utc_now():
            raise StateError("Approval expiry must be in the future.")
        if not isinstance(approved_by,str) or not approved_by or len(approved_by)>80:
            raise StateError("approved_by must be a non-empty identifier of at most 80 characters.")
        channel_prefix = approved_by.split(":",1)[0].casefold()
        channel = channel_prefix if channel_prefix in {"typed","voice","auto"} else "legacy"
        # PolicyGate enforces typed-only L3 before persistence. "legacy" preserves
        # compatibility for callers that use this low-level StateStore API directly.
        if risk == "L3_EXPLICIT" and channel not in {"typed", "legacy"}:
            raise StateError("L3_EXPLICIT approval requires typed confirmation.")
        if channel == "auto" and risk != "L1_AUTO":
            raise StateError("Automatic approval is permitted only for L1_AUTO.")
        approval_id = uuid4().hex
        now = utc_now()
        def insert(con):
            plan = con.execute(
                "SELECT status,plan_version FROM v4_plans WHERE plan_id=?",(plan_id,)
            ).fetchone()
            node = con.execute(
                "SELECT state,skill_name FROM v4_plan_nodes WHERE plan_id=? AND node_id=?",
                (plan_id,node_id),
            ).fetchone()
            if plan is None or node is None:
                raise StateError("Approval must reference an existing plan node.")
            if plan["status"] in {"completed","failed","cancelled","blocked","abandoned"}:
                raise StateError("Cannot approve a node in a terminal plan.")
            if node["state"] not in {"pending","awaiting_approval","paused"}:
                raise StateError("Node is not awaiting an approval decision.")
            con.execute(
                """INSERT INTO v4_approval_receipts
                   (approval_id,scope,owner_id,step_id,proposal_id,task_id,plan_version,
                    action_type,target_pid,target_hwnd,approval_hash,evidence_sha256,
                    risk_level,channel,approved,expires_at,consumed_at,approved_by,created_at)
                   VALUES (?,'dag',?,?,NULL,?,?,?,NULL,NULL,?,NULL,?,?,1,?,NULL,?,?)""",
                (approval_id,plan_id,node_id,plan_id,plan["plan_version"],node["skill_name"],
                 approval_hash,risk,channel,expiry,approved_by,now),
            )
        self._write(insert)
        return approval_id

    def consume_approval(
        self, approval_id: str, *, expected_hash: str, now: str | datetime | None = None,
    ) -> dict:
        """Atomically consume a matching DAG receipt exactly once."""
        current = _timestamp(now or datetime.now(timezone.utc))
        def consume(con):
            row = con.execute(
                "SELECT * FROM v4_approval_receipts WHERE approval_id=? AND scope='dag'",
                (approval_id,),
            ).fetchone()
            if row is None:
                raise StateError("Unknown approval.")
            if not hmac.compare_digest(row["approval_hash"],str(expected_hash)):
                raise StateError("Approval does not match the current plan/node/parameters/risk.")
            if row["consumed_at"] is not None:
                raise StateError("Approval has already been consumed.")
            if row["expires_at"] <= current:
                raise StateError("Approval has expired.")
            updated = con.execute(
                """UPDATE v4_approval_receipts SET consumed_at=?
                   WHERE approval_id=? AND scope='dag' AND consumed_at IS NULL AND expires_at>?""",
                (current,approval_id,current),
            )
            if updated.rowcount != 1:
                raise StateError("Approval was consumed concurrently or expired.")
            result = dict(row)
            result["plan_id"] = row["owner_id"]
            result["node_id"] = row["step_id"]
            result["used_at"] = row["consumed_at"]
            return result
        return self._write(consume)

    def record_hybrid_approval(
        self,
        *,
        session_id: str,
        proposal_id: str,
        proposal_digest: str,
        evidence_sha256: str,
        risk_level: RiskLevel | str,
        channel: str,
        approved: bool,
        expires_at: str | datetime,
        task_id: str | None = None,
        step_id: str | None = None,
        plan_version: int = 1,
        action_type: str = "hybrid_action",
        target_pid: int | None = None,
        target_hwnd: int | None = None,
    ) -> str:
        """Persist a redacted hybrid receipt in the same ledger used by V4 DAG approvals.

        Only hashes, action metadata and target identity are durable. Proposal
        parameters, target labels, typed text and screenshots are never stored.
        """
        for name, value in (("session_id", session_id), ("proposal_id", proposal_id)):
            if not isinstance(value, str) or not value or len(value) > 128:
                raise StateError(f"{name} must be a non-empty identifier of at most 128 characters.")
        task_id = session_id if task_id is None else task_id
        step_id = proposal_id if step_id is None else step_id
        for name,value in (("task_id",task_id),("step_id",step_id)):
            if not isinstance(value,str) or not value or len(value)>128:
                raise StateError(f"{name} must be a non-empty identifier of at most 128 characters.")
        if type(plan_version) is not int or plan_version < 1:
            raise StateError("plan_version must be a positive integer.")
        if not isinstance(action_type,str) or not action_type or len(action_type)>80:
            raise StateError("action_type must contain 1–80 characters.")
        if (target_pid is None) != (target_hwnd is None):
            raise StateError("target_pid and target_hwnd must either both be provided or both omitted.")
        if target_pid is not None and (type(target_pid) is not int or target_pid <= 0):
            raise StateError("target_pid must be a positive integer.")
        if target_hwnd is not None and (type(target_hwnd) is not int or target_hwnd <= 0):
            raise StateError("target_hwnd must be a positive integer.")
        for name, value in (("proposal_digest", proposal_digest), ("evidence_sha256", evidence_sha256)):
            if not isinstance(value, str) or len(value) != 64:
                raise StateError(f"{name} must be a SHA-256 hex digest.")
            try:
                int(value, 16)
            except ValueError:
                raise StateError(f"{name} must be a SHA-256 hex digest.") from None
        risk = risk_level.name if isinstance(risk_level, RiskLevel) else str(risk_level)
        if risk not in {"L1_AUTO", "L2_CONFIRM", "L3_EXPLICIT"}:
            raise StateError("Hybrid approval receipt has an invalid or prohibited risk level.")
        if channel not in {"auto", "typed", "voice"}:
            raise StateError("Hybrid approval receipt has an invalid approval channel.")
        if risk == "L3_EXPLICIT" and channel != "typed":
            raise StateError("L3_EXPLICIT approval requires typed confirmation.")
        if channel == "auto" and risk != "L1_AUTO":
            raise StateError("Automatic approval is permitted only for L1_AUTO.")
        if type(approved) is not bool:
            raise StateError("Hybrid approval decision must be a boolean.")
        expiry = _timestamp(expires_at)
        now = utc_now()
        if expiry <= now:
            raise StateError("Hybrid approval expiry must be in the future.")

        approval_id = uuid4().hex
        def insert(con):
            existing = con.execute(
                """SELECT 1 FROM v4_approval_receipts
                   WHERE scope='hybrid' AND owner_id=? AND step_id=? LIMIT 1""",
                (session_id,step_id),
            ).fetchone()
            if existing is not None:
                raise StateError("A hybrid approval receipt already exists for this session proposal.")
            con.execute(
                """INSERT INTO v4_approval_receipts
                   (approval_id,scope,owner_id,step_id,proposal_id,task_id,plan_version,
                    action_type,target_pid,target_hwnd,approval_hash,evidence_sha256,
                    risk_level,channel,approved,expires_at,consumed_at,approved_by,created_at)
                   VALUES (?,'hybrid',?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?)""",
                (approval_id,session_id,step_id,proposal_id,task_id,plan_version,
                 action_type,target_pid,target_hwnd,proposal_digest,evidence_sha256,
                 risk,channel,int(approved),expiry,channel,now),
            )
        self._write(insert)
        return approval_id

    def consume_hybrid_approval(
        self,
        approval_id: str,
        *,
        session_id: str,
        proposal_id: str,
        proposal_digest: str,
        evidence_sha256: str,
        risk_level: RiskLevel | str,
        now: str | datetime | None = None,
        task_id: str | None = None,
        step_id: str | None = None,
        plan_version: int | None = None,
        action_type: str | None = None,
        target_pid: int | None = None,
        target_hwnd: int | None = None,
    ) -> dict:
        """Atomically consume one redacted hybrid receipt bound to current action evidence."""
        if not isinstance(approval_id, str) or not approval_id:
            raise StateError("A hybrid approval receipt ID is required.")
        current = _timestamp(now or datetime.now(timezone.utc))
        risk = risk_level.name if isinstance(risk_level, RiskLevel) else str(risk_level)
        expected_task = session_id if task_id is None else task_id
        expected_step = proposal_id if step_id is None else step_id

        def consume(con):
            row = con.execute(
                "SELECT * FROM v4_approval_receipts WHERE approval_id=? AND scope='hybrid'",
                (approval_id,),
            ).fetchone()
            if row is None:
                raise StateError("Unknown hybrid approval receipt.")
            if row["owner_id"] != session_id or row["proposal_id"] != proposal_id:
                raise StateError("Hybrid approval receipt belongs to another session or proposal.")
            if row["task_id"] != expected_task or row["step_id"] != expected_step:
                raise StateError("Hybrid approval receipt task or step mismatch.")
            if plan_version is not None and row["plan_version"] != plan_version:
                raise StateError("Hybrid approval receipt plan version mismatch.")
            if action_type is not None and row["action_type"] != action_type:
                raise StateError("Hybrid approval receipt action type mismatch.")
            if target_pid is not None and row["target_pid"] != target_pid:
                raise StateError("Hybrid approval receipt target PID mismatch.")
            if target_hwnd is not None and row["target_hwnd"] != target_hwnd:
                raise StateError("Hybrid approval receipt target HWND mismatch.")
            if not hmac.compare_digest(row["approval_hash"], str(proposal_digest)):
                raise StateError("Hybrid approval receipt proposal digest mismatch.")
            if not hmac.compare_digest(row["evidence_sha256"], str(evidence_sha256)):
                raise StateError("Hybrid approval receipt evidence mismatch.")
            if row["risk_level"] != risk:
                raise StateError("Hybrid approval receipt risk level mismatch.")
            if not row["approved"]:
                raise StateError("Hybrid proposal was denied by the user.")
            if row["consumed_at"] is not None:
                raise StateError("Hybrid approval receipt has already been consumed.")
            if row["expires_at"] <= current:
                raise StateError("Hybrid approval receipt has expired.")
            updated = con.execute(
                """UPDATE v4_approval_receipts SET consumed_at=?
                   WHERE approval_id=? AND scope='hybrid' AND consumed_at IS NULL AND expires_at>?""",
                (current, approval_id, current),
            )
            if updated.rowcount != 1:
                raise StateError("Hybrid approval receipt was consumed concurrently or expired.")
            return dict(row)
        return self._write(consume)

    def list_hybrid_approval_receipts(self, session_id: str) -> tuple[dict, ...]:
        """List safe hybrid receipt metadata from the unified approval ledger."""
        if not isinstance(session_id, str) or not session_id or len(session_id) > 128:
            raise StateError("A valid hybrid session ID is required.")
        return self._read(lambda con: tuple(
            dict(row) for row in con.execute(
                """SELECT approval_id,owner_id AS session_id,proposal_id,
                          approval_hash AS proposal_digest,evidence_sha256,
                          risk_level,channel,approved,expires_at,consumed_at,created_at,
                          task_id,step_id,plan_version,action_type,target_pid,target_hwnd
                   FROM v4_approval_receipts
                   WHERE scope='hybrid' AND owner_id=?
                   ORDER BY created_at,approval_id""",
                (session_id,),
            ).fetchall()
        ))

    def redact_node_outputs(self, plan_id: str, node_id: str, output_names) -> tuple[str, ...]:
        """Remove selected outputs from historical JSON without changing node state.

        Used when a newer sensitivity contract determines that older history
        contains values that must no longer remain durable.
        """
        if not isinstance(plan_id, str) or not plan_id or not isinstance(node_id, str) or not node_id:
            raise StateError("A valid plan and node ID are required.")
        if not isinstance(output_names, (set, frozenset, tuple, list)):
            raise StateError("Output names must be a collection of strings.")
        names = set(output_names)
        if not names or any(
            not isinstance(name, str) or not name or len(name) > 80 for name in names
        ):
            raise StateError("At least one valid output name is required.")
        now = utc_now()

        def redact(con):
            row = con.execute(
                "SELECT state,output_json FROM v4_plan_nodes WHERE plan_id=? AND node_id=?",
                (plan_id,node_id),
            ).fetchone()
            if row is None:
                raise StateError("Unknown plan node.")
            if not row["output_json"]:
                return ()
            try:
                outputs = json.loads(row["output_json"])
            except (TypeError, json.JSONDecodeError):
                raise StateError("Persisted node outputs are corrupt; refusing redaction.") from None
            if not isinstance(outputs, dict):
                raise StateError("Persisted node outputs have an invalid shape.")
            removed = tuple(sorted(names & set(outputs)))
            if not removed:
                return ()
            for name in removed:
                outputs.pop(name, None)
            con.execute(
                "UPDATE v4_plan_nodes SET output_json=?,updated_at=? WHERE plan_id=? AND node_id=?",
                (_json_dump(outputs),now,plan_id,node_id),
            )
            con.execute(
                """INSERT INTO v4_state_events
                   (plan_id,node_id,from_state,to_state,event_code,created_at)
                   VALUES (?,?,?,?,?,?)""",
                (plan_id,node_id,row["state"],row["state"],"SENSITIVE_OUTPUT_REDACTED",now),
            )
            return removed
        return self._write(redact)

    def redact_node_artifact_metadata(
        self, plan_id: str, node_id: str, *, relative_paths=None,
    ) -> tuple[str, ...]:
        """Replace legacy sensitive artifact metadata with a durable redaction marker.

        The artifact row identity and creation time are preserved, and the
        workspace file is never deleted. Only path/hash/size metadata that a
        newer sensitivity contract now classifies as private is overwritten.
        """
        if not isinstance(plan_id, str) or not plan_id or not isinstance(node_id, str) or not node_id:
            raise StateError("A valid plan and node ID are required.")
        if relative_paths is not None:
            if not isinstance(relative_paths, (set, frozenset, tuple, list)):
                raise StateError("Sensitive artifact paths must be a collection of relative paths.")
            if any(not isinstance(path, str) or not path for path in relative_paths):
                raise StateError("Sensitive artifact paths must be non-empty strings.")
            target_paths = {path.replace("\\", "/") for path in relative_paths}
            if not target_paths:
                raise StateError("At least one sensitive artifact path is required.")
        else:
            target_paths = None
        redacted_path = "[redacted-sensitive-artifact-metadata]"
        redacted_hash = hashlib.sha256(
            b"skyfall:redacted-sensitive-artifact-metadata:v1"
        ).hexdigest()
        now = utc_now()

        def redact(con):
            node = con.execute(
                "SELECT state FROM v4_plan_nodes WHERE plan_id=? AND node_id=?",
                (plan_id, node_id),
            ).fetchone()
            if node is None:
                raise StateError("Unknown artifact-producing node.")
            rows = con.execute(
                "SELECT artifact_id,relative_path,sha256,size_bytes FROM v4_artifacts "
                "WHERE plan_id=? AND node_id=?",
                (plan_id, node_id),
            ).fetchall()
            changed = tuple(
                row["artifact_id"] for row in rows
                if (target_paths is None or row["relative_path"] in target_paths)
                and (
                    row["relative_path"] != redacted_path
                    or row["sha256"] != redacted_hash
                    or row["size_bytes"] != 0
                )
            )
            if not changed:
                return ()
            for artifact_id in changed:
                con.execute(
                    "UPDATE v4_artifacts SET relative_path=?,sha256=?,size_bytes=0 "
                    "WHERE artifact_id=? AND plan_id=? AND node_id=?",
                    (redacted_path, redacted_hash, artifact_id, plan_id, node_id),
                )
            con.execute(
                """INSERT INTO v4_state_events
                   (plan_id,node_id,from_state,to_state,event_code,created_at)
                   VALUES (?,?,?,?,?,?)""",
                (
                    plan_id, node_id, node["state"], node["state"],
                    "SENSITIVE_ARTIFACT_METADATA_REDACTED", now,
                ),
            )
            return changed

        return self._write(redact)

    def add_artifact(
        self, plan_id: str, *, relative_path: str, sha256: str, size_bytes: int,
        node_id: str | None = None,
    ) -> str:
        normalized = relative_path.replace("\\","/") if isinstance(relative_path,str) else ""
        if contains_credential_material(normalized):
            raise StateError("Credential-like artifact path cannot be written to durable metadata.")
        parts = normalized.split("/")
        if (not normalized or normalized.startswith("/") or
            any(part in {"", ".", ".."} for part in parts) or ":" in normalized):
            raise StateError("Artifact path must be a confined relative path.")
        if not isinstance(sha256,str) or len(sha256)!=64:
            raise StateError("Artifact SHA-256 must contain 64 hexadecimal characters.")
        try:
            int(sha256,16)
        except ValueError:
            raise StateError("Artifact SHA-256 must contain 64 hexadecimal characters.") from None
        if type(size_bytes) is not int or size_bytes < 0:
            raise StateError("Artifact size must be a non-negative integer.")
        artifact_id = uuid4().hex
        def insert(con):
            if con.execute("SELECT 1 FROM v4_plans WHERE plan_id=?",(plan_id,)).fetchone() is None:
                raise StateError("Unknown plan.")
            if node_id is not None and con.execute(
                "SELECT 1 FROM v4_plan_nodes WHERE plan_id=? AND node_id=?",(plan_id,node_id)
            ).fetchone() is None:
                raise StateError("Unknown artifact-producing node.")
            con.execute(
                """INSERT INTO v4_artifacts
                   (artifact_id,plan_id,node_id,relative_path,sha256,size_bytes,created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (artifact_id,plan_id,node_id,normalized,sha256,size_bytes,utc_now()),
            )
        self._write(insert)
        return artifact_id

    def list_artifacts(self, plan_id: str) -> tuple[dict, ...]:
        return self._read(lambda con: tuple(
            dict(row) for row in con.execute(
                "SELECT * FROM v4_artifacts WHERE plan_id=? ORDER BY created_at,artifact_id",(plan_id,)
            ).fetchall()
        ))

    def list_events(self, plan_id: str) -> tuple[dict, ...]:
        return self._read(lambda con: tuple(
            dict(row) for row in con.execute(
                "SELECT * FROM v4_state_events WHERE plan_id=? ORDER BY event_id",(plan_id,)
            ).fetchall()
        ))
