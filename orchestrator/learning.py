"""Skyfall Learning Engine (SLE) local structured memory foundation.

This module stores bounded task summaries and validated knowledge metadata in
namespaced tables inside the existing V4 SQLite database. It never captures
screenshots, raw OCR, transcripts, secrets, or arbitrary task payloads.
Learning is disabled until the user explicitly enables it.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re
import hashlib
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping
from itertools import islice
from uuid import uuid4

from .secret_vault import contains_credential_material

_SCHEMA_VERSION = 8
_MAX_SUMMARY = 2000
_MAX_REASON = 1000
_MAX_TAGS = 16
_MAX_SKILL_SPEC = 12000
_MAX_EPISODES = 10000
_MAX_FACTS = 20000
_MAX_SKILLS = 5000
_BLOCKED_SOURCE_PARTS = (
    "password", "credential", "secret", "private", "incognito",
    "banking", "payment", "auth", "login",
)
_SAFE_TOKEN = re.compile(r"^[a-zA-Z0-9_.:-]{1,96}$")


class LearningError(RuntimeError):
    """Raised when SLE cannot safely accept or return learning data."""


@dataclass(frozen=True)
class Episode:
    episode_id: str
    task_kind: str
    app_id: str
    outcome: str
    summary: str
    failure_reason: str | None
    tags: tuple[str, ...]
    created_at: str
    provenance: str = "unknown"


@dataclass(frozen=True)
class SemanticFact:
    fact_id: str
    subject: str
    predicate: str
    object_text: str
    confidence: float
    provenance: str
    verified: bool
    created_at: str
    verified_at: str | None = None
    verified_by: str | None = None
    verified_content_digest: str | None = None


@dataclass(frozen=True)
class SkillRecord:
    skill_id: str
    name: str
    version: int
    status: str
    specification: Mapping[str, Any]
    confidence: float
    provenance: str
    created_at: str
    registry_digest: str | None = None
    approved_at: str | None = None
    approved_by: str | None = None
    approved_spec_digest: str | None = None


@dataclass(frozen=True)
class EpisodeFeedback:
    episode_id: str
    rating: int
    provenance: str
    created_at: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _bounded_text(value: Any, name: str, limit: int, *, optional: bool = False) -> str | None:
    if optional and value is None:
        return None
    if not isinstance(value, str):
        raise LearningError(f"{name} must be text.")
    value = value.strip()
    if not value or len(value) > limit:
        raise LearningError(f"{name} must contain 1 to {limit} characters.")
    if contains_credential_material(value):
        raise LearningError(f"{name} appears to contain credential material.")
    return value


def _safe_id(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _SAFE_TOKEN.fullmatch(value):
        raise LearningError(f"{name} must be a bounded identifier.")
    lowered = value.lower()
    if any(part in lowered for part in _BLOCKED_SOURCE_PARTS):
        raise LearningError(f"{name} refers to a privacy-sensitive source.")
    return value


_FORBIDDEN_PROCEDURE_PREFIX = re.compile(
    r"(?i)^\s*(?:"
    r"powershell(?:\.exe)?|pwsh(?:\.exe)?|cmd(?:\.exe)?|"
    r"bash|sh|zsh|python(?:\d+(?:\.\d+)*)?(?:\.exe)?|node(?:\.exe)?|"
    r"npm|npx|pip(?:\d+(?:\.\d+)*)?|curl|wget|"
    r"invoke-webrequest|invoke-expression|start-process|rundll32|reg(?:\.exe)?|"
    r"wmic|diskpart|sudo|chmod|chown|rm|rmdir|del|erase|"
    r"select\s+.+\s+from|insert\s+into|update\s+\w+\s+set|delete\s+from|drop\s+table"
    r")(?:\s|$)"
)
_FORBIDDEN_PROCEDURE_CONTENT = re.compile(
    r"(?i)(?:"
    r"\x60{1,3}|https?://|www\.|javascript:|"
    r"\$\s*[({]|"
    r"\b(?:powershell|pwsh|cmd(?:\.exe)?|bash|sh|zsh|python(?:[0-9]+(?:\.[0-9]+)*)?|node|npm|npx|pip|curl|wget|invoke-webrequest|"
    r"invoke-expression|start-process|rundll32|wmic|diskpart|sudo|chmod|chown)\b|"
    r"\b(?:import|from)\s+[A-Za-z_][A-Za-z0-9_.]*|"
    r"\b(?:def|class|function|const|let|var)\s+[A-Za-z_][A-Za-z0-9_]*|"
    r"(?<![A-Za-z0-9_])-?\d{1,5}(?:\.\d{1,3})?\s*,\s*-?\d{1,5}(?:\.\d{1,3})?(?![A-Za-z0-9_])|"
    r"^[ \t]*#!|"
    r"\b(?:select\s+.+\s+from|insert\s+into|update\s+\w+\s+set|delete\s+from|drop\s+table)\b|"
    r"\.(?:ps1|bat|cmd|sh|bash|py|js|vbs|reg)(?:\b|$)"
    r")"
)


def _fact_content_digest(
    fact_id: str, subject: str, predicate: str, object_text: str,
    confidence: float, provenance: str,
) -> str:
    payload = {
        "fact_id": fact_id,
        "subject": subject,
        "predicate": predicate,
        "object_text": object_text,
        "confidence": float(confidence),
        "provenance": provenance,
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _bounded_procedure_text(value: Any, name: str, limit: int = 240) -> str:
    text = _bounded_text(value, name, limit)
    if _FORBIDDEN_PROCEDURE_PREFIX.search(text) or _FORBIDDEN_PROCEDURE_CONTENT.search(text):
        raise LearningError(f"{name} must be descriptive text, not code, commands, URLs, or raw coordinates.")
    return text


class LearningStore:
    """SLE tables sharing the V4 StateStore SQLite file; no parallel database."""

    def __init__(self, state_store_or_path: Any, *, busy_timeout_ms: int = 5000):
        raw_path = getattr(state_store_or_path, "path", state_store_or_path)
        self.path = Path(raw_path).expanduser().absolute()
        if type(busy_timeout_ms) is not int or busy_timeout_ms < 1:
            raise LearningError("busy_timeout_ms must be a positive integer.")
        self.busy_timeout_ms = busy_timeout_ms
        self._trusted_registry = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._migrate()

    def bind_trusted_registry(self, registry: Any) -> None:
        """Bind this store once to its owning V4 session's frozen registry."""
        from .registry import SkillRegistry

        if not isinstance(registry, SkillRegistry) or not registry.frozen:
            raise LearningError("A frozen SkillRegistry is required for SLE runtime binding.")
        if self._trusted_registry is not None and self._trusted_registry is not registry:
            raise LearningError("LearningStore is already bound to a different SkillRegistry.")
        self._trusted_registry = registry
        # A registry change invalidates previously approved procedures. Demote
        # them until the user reviews and approves against the current catalog.
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                """UPDATE sle_skills SET approved_at=NULL,approved_by=NULL
                   WHERE approved_at IS NOT NULL
                     AND (registry_digest IS NULL OR registry_digest<>?)""",
                (registry.digest,),
            )
            # Legacy promoted states were not advisory approvals; demote them
            # on a registry change so no old "active" status looks executable.
            con.execute(
                """UPDATE sle_skills SET
                       status=CASE WHEN validation_evidence IS NOT NULL AND validated_at IS NOT NULL
                                   THEN 'validated' ELSE 'draft' END
                   WHERE status='active'
                     AND (registry_digest IS NULL OR registry_digest<>?)""",
                (registry.digest,),
            )

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=self.busy_timeout_ms / 1000)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        con.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        con.execute("PRAGMA synchronous=FULL")
        return con

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        con = self._connect()
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def _migrate(self) -> None:
        con = self._connect()
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("BEGIN IMMEDIATE")
            con.execute("""CREATE TABLE IF NOT EXISTS sle_schema_migrations (
                version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)""")
            current = con.execute(
                "SELECT COALESCE(MAX(version),0) FROM sle_schema_migrations"
            ).fetchone()[0]
            if current > _SCHEMA_VERSION:
                raise LearningError("Database has a newer SLE schema.")
            if current < 1:
                statements = (
                    """CREATE TABLE sle_settings (
                        key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
                    """CREATE TABLE sle_episodes (
                        episode_id TEXT PRIMARY KEY,
                        task_kind TEXT NOT NULL, app_id TEXT NOT NULL,
                        outcome TEXT NOT NULL CHECK(outcome IN ('success','failure','partial','unknown')),
                        summary TEXT NOT NULL, failure_reason TEXT,
                        tags_json TEXT NOT NULL, provenance TEXT NOT NULL,
                        created_at TEXT NOT NULL)""",
                    """CREATE INDEX idx_sle_episodes_created ON sle_episodes(created_at DESC)""",
                    """CREATE INDEX idx_sle_episodes_kind ON sle_episodes(task_kind,created_at DESC)""",
                    """CREATE TABLE sle_facts (
                        fact_id TEXT PRIMARY KEY, subject TEXT NOT NULL,
                        predicate TEXT NOT NULL, object_text TEXT NOT NULL,
                        confidence REAL NOT NULL CHECK(confidence >= 0 AND confidence <= 1),
                        provenance TEXT NOT NULL, verified INTEGER NOT NULL CHECK(verified IN (0,1)),
                        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""",
                    """CREATE TABLE sle_skills (
                        skill_id TEXT PRIMARY KEY, name TEXT NOT NULL,
                        version INTEGER NOT NULL CHECK(version > 0),
                        status TEXT NOT NULL CHECK(status IN ('draft','validated','active','retired')),
                        specification_json TEXT NOT NULL,
                        confidence REAL NOT NULL CHECK(confidence >= 0 AND confidence <= 1),
                        provenance TEXT NOT NULL, created_at TEXT NOT NULL,
                        UNIQUE(name,version))""",
                    "CREATE INDEX idx_sle_skills_status ON sle_skills(status,name,version)",
                    "INSERT INTO sle_settings(key,value) VALUES('enabled','0')",
                    "INSERT INTO sle_schema_migrations(version,applied_at) VALUES(1,'" + _now() + "')",
                )
                for statement in statements:
                    con.execute(statement)
            if current < 2:
                columns = {row["name"] for row in con.execute("PRAGMA table_info(sle_skills)")}
                if "validation_evidence" not in columns:
                    con.execute("ALTER TABLE sle_skills ADD COLUMN validation_evidence TEXT")
                if "validated_at" not in columns:
                    con.execute("ALTER TABLE sle_skills ADD COLUMN validated_at TEXT")
                con.execute("INSERT INTO sle_schema_migrations(version,applied_at) VALUES(2,?)", (_now(),))
            if current < 3:
                con.execute("""CREATE TABLE IF NOT EXISTS sle_feedback (
                    episode_id TEXT PRIMARY KEY,
                    rating INTEGER NOT NULL CHECK(rating IN (-1,0,1)),
                    provenance TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(episode_id) REFERENCES sle_episodes(episode_id) ON DELETE CASCADE
                )""")
                con.execute("CREATE INDEX IF NOT EXISTS idx_sle_feedback_rating ON sle_feedback(rating,created_at DESC)")
                con.execute("INSERT INTO sle_schema_migrations(version,applied_at) VALUES(3,?)", (_now(),))
            if current < 4:
                fact_columns = {row["name"] for row in con.execute("PRAGMA table_info(sle_facts)")}
                if "verified_at" not in fact_columns:
                    con.execute("ALTER TABLE sle_facts ADD COLUMN verified_at TEXT")
                if "verified_by" not in fact_columns:
                    con.execute("ALTER TABLE sle_facts ADD COLUMN verified_by TEXT")
                # Earlier schemas could mark facts verified without a distinct
                # user review record. Do not silently trust those legacy flags.
                con.execute(
                    "UPDATE sle_facts SET verified=0,verified_at=NULL,verified_by=NULL"
                )
                con.execute("INSERT INTO sle_schema_migrations(version,applied_at) VALUES(4,?)", (_now(),))
            if current < 5:
                skill_columns = {row["name"] for row in con.execute("PRAGMA table_info(sle_skills)")}
                if "registry_digest" not in skill_columns:
                    con.execute("ALTER TABLE sle_skills ADD COLUMN registry_digest TEXT")
                if "approved_at" not in skill_columns:
                    con.execute("ALTER TABLE sle_skills ADD COLUMN approved_at TEXT")
                if "approved_by" not in skill_columns:
                    con.execute("ALTER TABLE sle_skills ADD COLUMN approved_by TEXT")
                # Legacy "active" rows had no explicit approval metadata and
                # no registry binding. Demote them until the user reviews again.
                con.execute(
                    """UPDATE sle_skills SET
                           status=CASE WHEN validation_evidence IS NOT NULL AND validated_at IS NOT NULL
                                       THEN 'validated' ELSE 'draft' END
                       WHERE status='active'"""
                )
                con.execute(
                    "CREATE INDEX IF NOT EXISTS idx_sle_skills_recall ON sle_skills(status,registry_digest,approved_at DESC)"
                )
                con.execute("INSERT INTO sle_schema_migrations(version,applied_at) VALUES(5,?)", (_now(),))
            if current < 6:
                skill_columns = {row["name"] for row in con.execute("PRAGMA table_info(sle_skills)")}
                if "approved_spec_digest" not in skill_columns:
                    con.execute("ALTER TABLE sle_skills ADD COLUMN approved_spec_digest TEXT")
                # Earlier approvals were not cryptographically bound to the exact
                # reviewed specification. Require explicit re-review after upgrade.
                con.execute(
                    "UPDATE sle_skills SET approved_at=NULL,approved_by=NULL,approved_spec_digest=NULL"
                )
                con.execute("INSERT INTO sle_schema_migrations(version,applied_at) VALUES(6,?)", (_now(),))
            if current < 7:
                # v7 introduces stricter descriptive-only procedure text checks.
                # Candidates approved before those checks must be reviewed again.
                con.execute(
                    "UPDATE sle_skills SET approved_at=NULL,approved_by=NULL,approved_spec_digest=NULL"
                )
                con.execute("INSERT INTO sle_schema_migrations(version,applied_at) VALUES(7,?)", (_now(),))
            if current < 8:
                fact_columns = {row["name"] for row in con.execute("PRAGMA table_info(sle_facts)")}
                if "verified_content_digest" not in fact_columns:
                    con.execute("ALTER TABLE sle_facts ADD COLUMN verified_content_digest TEXT")
                # Earlier user verification did not bind the exact fact text.
                # Revoke it so each fact is reviewed against its visible content.
                con.execute(
                    """UPDATE sle_facts SET verified=0,verified_at=NULL,verified_by=NULL,
                           verified_content_digest=NULL"""
                )
                con.execute("INSERT INTO sle_schema_migrations(version,applied_at) VALUES(8,?)", (_now(),))
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    @property
    def enabled(self) -> bool:
        with self._connection() as con:
            row = con.execute("SELECT value FROM sle_settings WHERE key='enabled'").fetchone()
            return bool(row and row["value"] == "1")

    def get_stats(self) -> dict[str, int | bool]:
        """Return aggregate local-memory counts without exposing stored content."""
        with self._connection() as con:
            con.execute("BEGIN")
            enabled_row = con.execute(
                "SELECT value FROM sle_settings WHERE key='enabled'"
            ).fetchone()
            counts = {}
            for table, key in (
                ("sle_episodes", "episodes"),
                ("sle_facts", "facts"),
                ("sle_skills", "skills"),
            ):
                counts[key] = int(con.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0])
        return {
            "enabled": bool(enabled_row and enabled_row["value"] == "1"),
            **counts,
            "episode_limit": _MAX_EPISODES,
            "fact_limit": _MAX_FACTS,
            "skill_limit": _MAX_SKILLS,
        }

    def set_enabled(self, enabled: bool, *, confirmation: str) -> None:
        if type(enabled) is not bool:
            raise LearningError("enabled must be a boolean.")
        expected = "ENABLE SKYFALL LEARNING" if enabled else "DISABLE SKYFALL LEARNING"
        if confirmation != expected:
            raise LearningError(f"Type {expected!r} to change SLE consent.")
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("UPDATE sle_settings SET value=? WHERE key='enabled'",
                        ("1" if enabled else "0",))

    def erase_all(self, *, confirmation: str) -> None:
        if confirmation != "ERASE SKYFALL LEARNING":
            raise LearningError("Explicit typed confirmation is required to erase SLE data.")
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM sle_episodes")
            con.execute("DELETE FROM sle_facts")
            con.execute("DELETE FROM sle_skills")
            con.execute("UPDATE sle_settings SET value='0' WHERE key='enabled'")

    def record_episode(
        self, *, task_kind: str, app_id: str, outcome: str, summary: str,
        failure_reason: str | None = None, tags: Iterable[str] = (),
        provenance: str = "task_outcome",
    ) -> str:
        """Record a generic/manual episode; reserved trusted sources are blocked."""
        return self._record_episode_internal(
            task_kind=task_kind, app_id=app_id, outcome=outcome, summary=summary,
            failure_reason=failure_reason, tags=tags, provenance=provenance,
            trusted_registry_outcome=False,
        )

    def record_registered_skill_outcome(
        self, *, registry: Any, skill_name: str, outcome: str,
        failure_reason: str | None = None,
    ) -> str:
        """Record a planner-eligible outcome only for an entry in the frozen registry."""
        from .registry import RegistryError, SkillRegistry

        if not isinstance(registry, SkillRegistry) or not registry.frozen:
            raise LearningError("A frozen trusted SkillRegistry is required for skill outcomes.")
        if self._trusted_registry is None:
            raise LearningError("LearningStore is not bound to its owning V4 session registry.")
        if registry is not self._trusted_registry:
            raise LearningError("Skill outcome registry does not match the owning V4 session registry.")
        if not isinstance(outcome, str) or outcome not in {"success", "failure"}:
            raise LearningError("Registered skill outcomes must be terminal success/failure.")
        if not isinstance(skill_name, str) or not 1 <= len(skill_name) <= 64:
            raise LearningError("skill_name is invalid.")
        try:
            spec = registry.get(skill_name)
        except RegistryError:
            raise LearningError("Skill is not present in the frozen registry.") from None
        if spec.name != skill_name:
            raise LearningError("Skill registry resolution mismatch.")
        return self._record_episode_internal(
            task_kind=spec.name, app_id="skyfall.v4", outcome=outcome,
            summary=f"Registered skill {spec.name} {outcome} in a V4 workflow.",
            failure_reason=failure_reason,
            tags=(
                "v4", "skill", outcome,
                f"registry_{registry.digest}",
                f"version_{spec.version}",
            ),
            provenance="v4_skill_outcome",
            trusted_registry_outcome=True,
        )

    def _record_episode_internal(
        self, *, task_kind: str, app_id: str, outcome: str, summary: str,
        failure_reason: str | None, tags: Iterable[str], provenance: str,
        trusted_registry_outcome: bool,
    ) -> str:
        if not isinstance(outcome, str) or outcome not in {"success", "failure", "partial", "unknown"}:
            raise LearningError("Unsupported episode outcome.")
        kind = _safe_id(task_kind, "task_kind")
        app = _safe_id(app_id, "app_id")
        summary_text = _bounded_text(summary, "summary", _MAX_SUMMARY)
        reason = _bounded_text(failure_reason, "failure_reason", _MAX_REASON, optional=True)
        source = _safe_id(provenance, "provenance")
        if source == "v4_skill_outcome" and not trusted_registry_outcome:
            raise LearningError("Trusted skill-outcome provenance is reserved for the frozen registry collector.")
        if trusted_registry_outcome and source != "v4_skill_outcome":
            raise LearningError("Internal skill-outcome provenance mismatch.")
        clean_tags = tuple(_safe_id(tag, "tag") for tag in islice(iter(tags), _MAX_TAGS))
        if len(clean_tags) != len(set(clean_tags)):
            clean_tags = tuple(dict.fromkeys(clean_tags))
        now, episode_id = _now(), str(uuid4())
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT value FROM sle_settings WHERE key='enabled'").fetchone()
            if not row or row["value"] != "1":
                raise LearningError("SLE is disabled; explicit user consent is required.")
            con.execute(
                """INSERT INTO sle_episodes
                   (episode_id,task_kind,app_id,outcome,summary,failure_reason,tags_json,provenance,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (episode_id, kind, app, outcome, summary_text, reason,
                 json.dumps(clean_tags), source, now),
            )
            # Keep episodic storage bounded on disk. Feedback is removed by FK
            # cascade; reflection-derived facts/skills are removed with their source.
            con.execute(
                """DELETE FROM sle_facts WHERE provenance IN (
                       SELECT 'local_reflection:' || episode_id FROM sle_episodes
                       ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET ?
                   )""",
                (_MAX_EPISODES,),
            )
            con.execute(
                """DELETE FROM sle_skills WHERE provenance IN (
                       SELECT 'local_reflection:' || episode_id FROM sle_episodes
                       ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET ?
                   )""",
                (_MAX_EPISODES,),
            )
            con.execute(
                """DELETE FROM sle_episodes WHERE episode_id IN (
                       SELECT episode_id FROM sle_episodes
                       ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET ?
                   )""",
                (_MAX_EPISODES,),
            )
        return episode_id

    def get_episode(self, episode_id: str) -> Episode | None:
        if not isinstance(episode_id, str) or not 1 <= len(episode_id) <= 64:
            raise LearningError("episode_id is invalid.")
        with self._connection() as con:
            row = con.execute(
                "SELECT * FROM sle_episodes WHERE episode_id=?", (episode_id,)
            ).fetchone()
        if row is None:
            return None
        return Episode(
            row["episode_id"], row["task_kind"], row["app_id"], row["outcome"],
            row["summary"], row["failure_reason"], tuple(json.loads(row["tags_json"])),
            row["created_at"], row["provenance"],
        )

    def record_feedback(self, episode_id: str, *, rating: int,
                        provenance: str = "user_feedback") -> EpisodeFeedback:
        """Store the user's latest explicit rating for an episode (-1, 0, +1)."""
        if not isinstance(episode_id, str) or not 1 <= len(episode_id) <= 64:
            raise LearningError("episode_id is invalid.")
        if type(rating) is not int or rating not in {-1, 0, 1}:
            raise LearningError("rating must be -1 (unhelpful), 0 (neutral), or 1 (helpful).")
        source = _safe_id(provenance, "provenance")
        created_at = _now()
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            enabled = con.execute("SELECT value FROM sle_settings WHERE key='enabled'").fetchone()
            if not enabled or enabled["value"] != "1":
                raise LearningError("SLE is disabled.")
            exists = con.execute(
                "SELECT 1 FROM sle_episodes WHERE episode_id=?", (episode_id,)
            ).fetchone()
            if exists is None:
                raise LearningError("Episode does not exist.")
            con.execute(
                """INSERT INTO sle_feedback(episode_id,rating,provenance,created_at)
                   VALUES(?,?,?,?)
                   ON CONFLICT(episode_id) DO UPDATE SET
                     rating=excluded.rating, provenance=excluded.provenance,
                     created_at=excluded.created_at""",
                (episode_id, rating, source, created_at),
            )
        return EpisodeFeedback(episode_id, rating, source, created_at)

    def get_episode_feedback(self, episode_id: str) -> EpisodeFeedback | None:
        if not isinstance(episode_id, str) or not 1 <= len(episode_id) <= 64:
            raise LearningError("episode_id is invalid.")
        with self._connection() as con:
            row = con.execute(
                "SELECT * FROM sle_feedback WHERE episode_id=?", (episode_id,)
            ).fetchone()
        if row is None:
            return None
        return EpisodeFeedback(row["episode_id"], row["rating"], row["provenance"], row["created_at"])

    def forget_episode(self, episode_id: str, *, confirmation: str) -> bool:
        """Delete one episode and its feedback; allowed even while learning is disabled."""
        if not isinstance(episode_id, str) or not 1 <= len(episode_id) <= 64:
            raise LearningError("episode_id is invalid.")
        if confirmation != f"FORGET SKYFALL EPISODE {episode_id}":
            raise LearningError("Exact typed confirmation is required to forget this episode.")
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            removed = con.execute(
                "DELETE FROM sle_episodes WHERE episode_id=?", (episode_id,)
            ).rowcount
            if removed == 1:
                # Reflection outputs are causally linked to their source episode.
                # Forgetting the source removes its derived memories too.
                source = f"local_reflection:{episode_id}"
                con.execute("DELETE FROM sle_facts WHERE provenance=?", (source,))
                con.execute("DELETE FROM sle_skills WHERE provenance=?", (source,))
        return removed == 1

    def search_episodes(self, *, task_kind: str | None = None, app_id: str | None = None,
                        limit: int = 10) -> tuple[Episode, ...]:
        if type(limit) is not int or not 1 <= limit <= 50:
            raise LearningError("limit must be between 1 and 50.")
        if task_kind is not None:
            task_kind = _safe_id(task_kind, "task_kind")
        if app_id is not None:
            app_id = _safe_id(app_id, "app_id")
        with self._connection() as con:
            rows = con.execute(
                """SELECT * FROM sle_episodes
                   WHERE (? IS NULL OR task_kind=?) AND (? IS NULL OR app_id=?)
                   ORDER BY created_at DESC LIMIT ?""",
                (task_kind, task_kind, app_id, app_id, limit),
            ).fetchall()
        return tuple(Episode(
            row["episode_id"], row["task_kind"], row["app_id"], row["outcome"],
            row["summary"], row["failure_reason"], tuple(json.loads(row["tags_json"])),
            row["created_at"], row["provenance"],
        ) for row in rows)

    def add_fact(self, *, subject: str, predicate: str, object_text: str,
                 confidence: float, provenance: str, verified: bool = False) -> str:
        if type(confidence) not in {int, float} or not 0 <= confidence <= 1:
            raise LearningError("Fact confidence is invalid.")
        if type(verified) is not bool or verified:
            raise LearningError("Facts must be created unverified; review the stored fact and use verify_fact with its ID.")
        source = _safe_id(provenance, "provenance")
        if source == "local_reflection" or source.startswith("local_reflection:"):
            raise LearningError("Reflection provenance is reserved for the atomic reflection writer.")
        values = (
            _bounded_text(subject, "subject", 160),
            _bounded_text(predicate, "predicate", 120),
            _bounded_text(object_text, "object_text", 1000),
            float(confidence), source, 0, _now(),
        )
        fact_id = str(uuid4())
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT value FROM sle_settings WHERE key='enabled'").fetchone()
            if not row or row["value"] != "1":
                raise LearningError("SLE is disabled.")
            count = con.execute("SELECT COUNT(*) FROM sle_facts").fetchone()[0]
            if count >= _MAX_FACTS:
                raise LearningError("SLE fact storage is full; forget old facts or erase learning data.")
            con.execute(
                """INSERT INTO sle_facts
                   (fact_id,subject,predicate,object_text,confidence,provenance,verified,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (fact_id, *values[:6], values[6], values[6]),
            )
        return fact_id

    def get_fact(self, fact_id: str) -> SemanticFact | None:
        if not isinstance(fact_id, str) or not 1 <= len(fact_id) <= 64:
            raise LearningError("fact_id is invalid.")
        with self._connection() as con:
            row = con.execute("SELECT * FROM sle_facts WHERE fact_id=?", (fact_id,)).fetchone()
        if row is None:
            return None
        digest = _fact_content_digest(
            row["fact_id"], row["subject"], row["predicate"], row["object_text"],
            row["confidence"], row["provenance"],
        )
        trusted = bool(
            row["verified"] == 1
            and row["verified_at"] is not None
            and row["verified_by"] == "user"
            and row["verified_content_digest"] == digest
        )
        return SemanticFact(
            row["fact_id"], row["subject"], row["predicate"], row["object_text"],
            row["confidence"], row["provenance"], trusted, row["created_at"],
            row["verified_at"] if trusted else None,
            row["verified_by"] if trusted else None,
            row["verified_content_digest"] if trusted else None,
        )

    def verify_fact(
        self, fact_id: str, *, expected_fact: SemanticFact, confirmation: str,
    ) -> str:
        if not isinstance(fact_id, str) or not 1 <= len(fact_id) <= 64:
            raise LearningError("fact_id is invalid.")
        if confirmation != f"VERIFY SKYFALL FACT {fact_id}":
            raise LearningError("Exact typed fact-verification confirmation is required.")
        if not isinstance(expected_fact, SemanticFact) or expected_fact.fact_id != fact_id:
            raise LearningError("The exact fact previewed to the user is required.")
        expected_digest = _fact_content_digest(
            expected_fact.fact_id, expected_fact.subject, expected_fact.predicate,
            expected_fact.object_text, expected_fact.confidence, expected_fact.provenance,
        )
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            enabled = con.execute("SELECT value FROM sle_settings WHERE key='enabled'").fetchone()
            if not enabled or enabled["value"] != "1":
                raise LearningError("SLE is disabled.")
            row = con.execute("SELECT * FROM sle_facts WHERE fact_id=?", (fact_id,)).fetchone()
            if row is None:
                raise LearningError("Fact does not exist.")
            actual_digest = _fact_content_digest(
                row["fact_id"], row["subject"], row["predicate"], row["object_text"],
                row["confidence"], row["provenance"],
            )
            if actual_digest != expected_digest:
                raise LearningError("Fact changed after display; inspect the updated fact before verifying.")
            verified_at = _now()
            changed = con.execute(
                """UPDATE sle_facts SET verified=1,verified_at=?,verified_by='user',
                       verified_content_digest=?,updated_at=? WHERE fact_id=?""",
                (verified_at, expected_digest, verified_at, fact_id),
            ).rowcount
            if changed != 1:
                raise LearningError("Fact changed during verification; review it again.")
        return expected_digest

    def forget_fact(self, fact_id: str, *, confirmation: str) -> bool:
        """Delete one fact; permitted while learning is disabled."""
        if not isinstance(fact_id, str) or not 1 <= len(fact_id) <= 64:
            raise LearningError("fact_id is invalid.")
        if confirmation != f"FORGET SKYFALL FACT {fact_id}":
            raise LearningError("Exact typed confirmation is required to forget this fact.")
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            removed = con.execute("DELETE FROM sle_facts WHERE fact_id=?", (fact_id,)).rowcount
        return removed == 1

    def create_skill_draft(self, *, name: str, specification: Mapping[str, Any],
                           confidence: float, provenance: str) -> str:
        skill_name = _safe_id(name, "skill name")
        if not isinstance(specification, Mapping):
            raise LearningError("Skill specification must be a JSON object.")
        allowed_fields = {
            "app_scope", "preconditions", "steps", "postconditions",
            "execution_authority", "requires_policy_gate",
        }
        if not {"preconditions", "steps"}.issubset(specification) or set(specification) - allowed_fields:
            raise LearningError("Skill specification has unsupported or missing fields.")
        if specification.get("execution_authority", "none") != "none" or specification.get("requires_policy_gate", True) is not True:
            raise LearningError("Learned skills must have no execution authority and require PolicyGate.")
        normalized = dict(specification)
        normalized["execution_authority"] = "none"
        normalized["requires_policy_gate"] = True
        for field in ("preconditions", "steps", "postconditions"):
            values = normalized.get(field, [])
            if not isinstance(values, list) or (field in {"preconditions", "steps"} and not 1 <= len(values) <= 8) or len(values) > 8:
                raise LearningError(f"Skill {field} must be a bounded list.")
            normalized[field] = [
                _bounded_procedure_text(value, f"skill {field}", 240) for value in values
            ]
        if "app_scope" in normalized:
            normalized["app_scope"] = _bounded_text(normalized["app_scope"], "skill app_scope", 96)
        if contains_credential_material(normalized):
            raise LearningError("Skill specification contains credential material.")
        if type(confidence) not in {int, float} or not 0 <= confidence <= 1:
            raise LearningError("Skill confidence must be between 0 and 1.")
        source = _safe_id(provenance, "provenance")
        if source == "local_reflection" or source.startswith("local_reflection:"):
            raise LearningError("Reflection provenance is reserved for the atomic reflection writer.")
        try:
            encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            raise LearningError("Skill specification must contain JSON-safe values only.") from None
        if len(encoded.encode("utf-8")) > _MAX_SKILL_SPEC:
            raise LearningError("Skill specification exceeds its size limit.")
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT value FROM sle_settings WHERE key='enabled'").fetchone()
            if not row or row["value"] != "1":
                raise LearningError("SLE is disabled.")
            count = con.execute("SELECT COUNT(*) FROM sle_skills").fetchone()[0]
            if count >= _MAX_SKILLS:
                raise LearningError("SLE skill storage is full; forget old skill records or erase learning data before adding more.")
            version = con.execute(
                "SELECT COALESCE(MAX(version),0)+1 FROM sle_skills WHERE name=?",
                (skill_name,),
            ).fetchone()[0]
            skill_id = str(uuid4())
            con.execute(
                """INSERT INTO sle_skills
                   (skill_id,name,version,status,specification_json,confidence,provenance,created_at,registry_digest)
                   VALUES(?,?,?,'draft',?,?,?,?,?)""",
                (
                    skill_id, skill_name, version, encoded, float(confidence), source, _now(),
                    self._trusted_registry.digest if self._trusted_registry is not None else None,
                ),
            )
        return skill_id

    def persist_reflection_drafts(
        self, *, episode_id: str, facts: Iterable[Mapping[str, Any]],
        skill: Mapping[str, Any] | None = None,
    ) -> tuple[tuple[str, ...], str | None]:
        """Atomically persist one episode's sanitized reflection outputs."""
        if not isinstance(episode_id, str) or not 1 <= len(episode_id) <= 64:
            raise LearningError("episode_id is invalid.")
        source = _safe_id(f"local_reflection:{episode_id}", "provenance")
        clean_facts = []
        try:
            fact_items = tuple(facts)
        except TypeError:
            raise LearningError("Reflection facts must be an iterable.") from None
        if len(fact_items) > 4:
            raise LearningError("A reflection may store at most four facts.")
        for item in fact_items:
            if not isinstance(item, Mapping) or set(item) != {
                "subject", "predicate", "object_text", "confidence",
            }:
                raise LearningError("A reflected fact has an invalid schema.")
            confidence = item["confidence"]
            if type(confidence) not in {int, float} or not 0 <= confidence <= 1:
                raise LearningError("A reflected fact has invalid confidence.")
            clean_facts.append((
                _bounded_text(item["subject"], "subject", 160),
                _bounded_text(item["predicate"], "predicate", 120),
                _bounded_text(item["object_text"], "object_text", 1000),
                float(confidence),
            ))

        encoded_skill = None
        skill_name = None
        skill_confidence = None
        if skill is not None:
            if not isinstance(skill, Mapping) or set(skill) != {
                "name", "specification", "confidence",
            }:
                raise LearningError("A reflected skill has an invalid storage schema.")
            skill_name = _safe_id(skill["name"], "skill name")
            specification = skill["specification"]
            if not isinstance(specification, Mapping):
                raise LearningError("Skill specification must be a JSON object.")
            allowed_fields = {
                "app_scope", "preconditions", "steps", "postconditions",
                "execution_authority", "requires_policy_gate",
            }
            if not {"preconditions", "steps"}.issubset(specification) or set(specification) - allowed_fields:
                raise LearningError("Skill specification has unsupported or missing fields.")
            if specification.get("execution_authority", "none") != "none" or specification.get("requires_policy_gate", True) is not True:
                raise LearningError("Learned skills must have no execution authority and require PolicyGate.")
            normalized = dict(specification)
            normalized["execution_authority"] = "none"
            normalized["requires_policy_gate"] = True
            for field in ("preconditions", "steps", "postconditions"):
                values = normalized.get(field, [])
                if not isinstance(values, list) or (field in {"preconditions", "steps"} and not 1 <= len(values) <= 8) or len(values) > 8:
                    raise LearningError(f"Skill {field} must be a bounded list.")
                normalized[field] = [
                    _bounded_procedure_text(value, f"skill {field}", 240) for value in values
                ]
            if "app_scope" in normalized:
                normalized["app_scope"] = _bounded_text(normalized["app_scope"], "skill app_scope", 96)
            if contains_credential_material(normalized):
                raise LearningError("Skill specification contains credential material.")
            skill_confidence = skill["confidence"]
            if type(skill_confidence) not in {int, float} or not 0 <= skill_confidence <= 1:
                raise LearningError("Skill confidence must be between 0 and 1.")
            try:
                encoded_skill = json.dumps(
                    normalized, ensure_ascii=False, sort_keys=True,
                    separators=(",", ":"), allow_nan=False,
                )
            except (TypeError, ValueError):
                raise LearningError("Skill specification must contain JSON-safe values only.") from None
            if len(encoded_skill.encode("utf-8")) > _MAX_SKILL_SPEC:
                raise LearningError("Skill specification exceeds its size limit.")

        now = _now()
        fact_ids = tuple(str(uuid4()) for _ in clean_facts)
        skill_id = str(uuid4()) if encoded_skill is not None else None
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            enabled = con.execute("SELECT value FROM sle_settings WHERE key='enabled'").fetchone()
            if not enabled or enabled["value"] != "1":
                raise LearningError("SLE is disabled; reflection results were not stored.")
            source_episode = con.execute(
                "SELECT 1 FROM sle_episodes WHERE episode_id=?", (episode_id,)
            ).fetchone()
            if source_episode is None:
                raise LearningError("Source episode was deleted before reflection could commit.")
            fact_count = con.execute("SELECT COUNT(*) FROM sle_facts").fetchone()[0]
            if fact_count + len(clean_facts) > _MAX_FACTS:
                raise LearningError("SLE fact storage is full; no reflection output was stored.")
            if encoded_skill is not None:
                skill_count = con.execute("SELECT COUNT(*) FROM sle_skills").fetchone()[0]
                if skill_count >= _MAX_SKILLS:
                    raise LearningError("SLE skill storage is full; no reflection output was stored.")
            for fact_id, values in zip(fact_ids, clean_facts):
                con.execute(
                    """INSERT INTO sle_facts
                       (fact_id,subject,predicate,object_text,confidence,provenance,
                        verified,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,0,?,?)""",
                    (fact_id, *values, source, now, now),
                )
            if encoded_skill is not None and skill_name is not None and skill_confidence is not None:
                version = con.execute(
                    "SELECT COALESCE(MAX(version),0)+1 FROM sle_skills WHERE name=?",
                    (skill_name,),
                ).fetchone()[0]
                con.execute(
                    """INSERT INTO sle_skills
                       (skill_id,name,version,status,specification_json,confidence,provenance,created_at,registry_digest)
                       VALUES(?,?,?,'draft',?,?,?,?,?)""",
                    (
                        skill_id, skill_name, version, encoded_skill,
                        float(skill_confidence), source, now,
                        self._trusted_registry.digest if self._trusted_registry is not None else None,
                    ),
                )
        return fact_ids, skill_id

    def validate_skill(self, skill_id: str, *, validator, evidence: str) -> str:
        if not callable(validator):
            raise LearningError("A trusted regression validator callback is required.")
        evidence_text = _bounded_text(evidence, "validation evidence", 500)
        with self._connection() as con:
            row = con.execute(
                "SELECT specification_json,status FROM sle_skills WHERE skill_id=?",
                (skill_id,),
            ).fetchone()
            enabled = con.execute("SELECT value FROM sle_settings WHERE key='enabled'").fetchone()
            if not enabled or enabled["value"] != "1":
                raise LearningError("SLE is disabled.")
            if row is None or row["status"] != "draft":
                raise LearningError("Only a draft skill can be validated.")
            specification = json.loads(row["specification_json"])
        try:
            passed = validator(specification)
        except Exception as exc:
            raise LearningError(f"Skill regression validation failed ({type(exc).__name__}).") from None
        if passed is not True:
            raise LearningError("Skill regression validator did not return exactly True.")
        evidence_payload = json.dumps(
            {"skill_id": skill_id, "specification": specification, "evidence": evidence_text},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
        evidence_digest = hashlib.sha256(evidence_payload.encode("utf-8")).hexdigest()
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            enabled = con.execute("SELECT value FROM sle_settings WHERE key='enabled'").fetchone()
            if not enabled or enabled["value"] != "1":
                raise LearningError("SLE was disabled during validation; no state was changed.")
            changed = con.execute(
                """UPDATE sle_skills SET status='validated',validation_evidence=?,validated_at=?
                   WHERE skill_id=? AND status='draft' AND specification_json=?""",
                (evidence_digest, _now(), skill_id,
                 json.dumps(specification, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":"), allow_nan=False)),
            ).rowcount
            if changed != 1:
                raise LearningError("Skill changed during validation; retry from a fresh draft.")
        return evidence_digest

    def approve_skill_for_recall(
        self, skill_id: str, *, expected_specification: Mapping[str, Any],
        confirmation: str,
    ) -> None:
        """Approve exactly the specification previewed to the user, for advisory recall only."""
        if not isinstance(skill_id, str) or not 1 <= len(skill_id) <= 64:
            raise LearningError("skill_id is invalid.")
        if not isinstance(expected_specification, Mapping):
            raise LearningError("The reviewed skill specification is required.")
        try:
            expected_canonical = json.dumps(
                dict(expected_specification), ensure_ascii=False, sort_keys=True,
                separators=(",", ":"), allow_nan=False,
            )
        except (TypeError, ValueError):
            raise LearningError("The reviewed skill specification is invalid.") from None
        if confirmation != f"APPROVE SKYFALL SKILL FOR RECALL {skill_id}":
            raise LearningError("Exact typed skill-recall approval confirmation is required.")
        registry = self._trusted_registry
        if registry is None or not registry.frozen:
            raise LearningError("The owning V4 session's frozen registry is required.")
        now = _now()
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            enabled = con.execute("SELECT value FROM sle_settings WHERE key='enabled'").fetchone()
            if not enabled or enabled["value"] != "1":
                raise LearningError("SLE is disabled; skill recall approval is paused.")
            row = con.execute(
                "SELECT status,specification_json,registry_digest FROM sle_skills WHERE skill_id=?",
                (skill_id,),
            ).fetchone()
            if row is None:
                raise LearningError("Skill candidate does not exist.")
            if row["status"] not in {"draft", "validated"}:
                raise LearningError("Only an unapproved draft/validated candidate can be approved for recall.")
            if row["registry_digest"] != registry.digest:
                raise LearningError("Skill candidate was drafted against a different registry; regenerate it before approval.")
            try:
                specification = json.loads(row["specification_json"])
            except (json.JSONDecodeError, TypeError):
                raise LearningError("Skill candidate specification is corrupt.") from None
            allowed_fields = {
                "app_scope", "preconditions", "steps", "postconditions",
                "execution_authority", "requires_policy_gate",
            }
            if (
                not isinstance(specification, dict)
                or set(specification) - allowed_fields
                or not {"preconditions", "steps"}.issubset(specification)
                or specification.get("execution_authority") != "none"
                or specification.get("requires_policy_gate") is not True
                or contains_credential_material(specification)
            ):
                raise LearningError("Only bounded descriptive, PolicyGate-bound candidates can be approved.")
            for field in ("preconditions", "steps", "postconditions"):
                values = specification.get(field, [])
                minimum = 1 if field == "steps" else 0
                if not isinstance(values, list) or not minimum <= len(values) <= 8:
                    raise LearningError(f"Skill {field} must contain at most eight bounded items.")
                for value in values:
                    _bounded_procedure_text(value, f"skill {field}", 240)
            if specification.get("app_scope") is not None:
                _bounded_text(specification["app_scope"], "skill app_scope", 96)
            canonical_specification = json.dumps(
                specification, ensure_ascii=False, sort_keys=True,
                separators=(",", ":"), allow_nan=False,
            )
            if canonical_specification != expected_canonical:
                raise LearningError("Skill candidate changed after display; inspect the updated specification before approving.")
            approved_spec_digest = hashlib.sha256(
                canonical_specification.encode("utf-8")
            ).hexdigest()
            changed = con.execute(
                """UPDATE sle_skills SET approved_at=?,approved_by='user',
                       approved_spec_digest=?
                   WHERE skill_id=? AND status IN ('draft','validated')
                     AND registry_digest=?""",
                (now, approved_spec_digest, skill_id, registry.digest),
            ).rowcount
            if changed != 1:
                raise LearningError("Skill candidate changed during approval; review it again.")

    def retire_skill(self, skill_id: str, *, confirmation: str) -> None:
        if not isinstance(skill_id, str) or not 1 <= len(skill_id) <= 64:
            raise LearningError("skill_id is invalid.")
        if confirmation != f"RETIRE SKYFALL SKILL {skill_id}":
            raise LearningError("Exact typed confirmation is required to retire this skill.")
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            enabled = con.execute("SELECT value FROM sle_settings WHERE key='enabled'").fetchone()
            if not enabled or enabled["value"] != "1":
                raise LearningError("SLE is disabled; skill retirement is paused.")
            changed = con.execute(
                """UPDATE sle_skills SET status='retired',
                       approved_at=NULL,approved_by=NULL,approved_spec_digest=NULL
                   WHERE skill_id=? AND status IN ('draft','validated','active')""",
                (skill_id,),
            ).rowcount
            if changed != 1:
                raise LearningError("Skill does not exist or is already retired.")

    def forget_skill(self, skill_id: str, *, confirmation: str) -> bool:
        """Delete one skill record; permitted while learning is disabled."""
        if not isinstance(skill_id, str) or not 1 <= len(skill_id) <= 64:
            raise LearningError("skill_id is invalid.")
        if confirmation != f"FORGET SKYFALL SKILL {skill_id}":
            raise LearningError("Exact typed confirmation is required to forget this skill.")
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            removed = con.execute("DELETE FROM sle_skills WHERE skill_id=?", (skill_id,)).rowcount
        return removed == 1

    def promote_skill(self, skill_id: str, *, confirmation: str) -> None:
        if confirmation != f"PROMOTE SKYFALL SKILL {skill_id}":
            raise LearningError("Exact typed skill-promotion confirmation is required.")
        with self._connection() as con:
            con.execute("BEGIN IMMEDIATE")
            enabled = con.execute("SELECT value FROM sle_settings WHERE key='enabled'").fetchone()
            if not enabled or enabled["value"] != "1":
                raise LearningError("SLE is disabled.")
            changed = con.execute(
                """UPDATE sle_skills SET status='active',approved_at=?,approved_by='user'
                   WHERE skill_id=? AND status='validated'
                     AND validation_evidence IS NOT NULL AND validated_at IS NOT NULL""",
                (_now(), skill_id),
            ).rowcount
            if changed != 1:
                raise LearningError("Only a regression-validated skill can be promoted.")

    def search_facts(self, *, query: str, limit: int = 10) -> tuple[SemanticFact, ...]:
        text = _bounded_text(query, "query", 200)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise LearningError("limit must be between 1 and 50.")
        pattern = "%" + text.replace("%", "\\%").replace("_", "\\_") + "%"
        with self._connection() as con:
            rows = con.execute(
                """SELECT *,
                          CASE WHEN verified=1 AND verified_at IS NOT NULL
                                    AND verified_by='user'
                                    AND verified_content_digest IS NOT NULL
                               THEN 1 ELSE 0 END AS trusted_verified
                   FROM sle_facts
                   WHERE subject LIKE ? ESCAPE '\\' OR predicate LIKE ? ESCAPE '\\'
                      OR object_text LIKE ? ESCAPE '\\'
                   ORDER BY trusted_verified DESC, confidence DESC, updated_at DESC LIMIT ?""",
                (pattern, pattern, pattern, limit),
            ).fetchall()
        facts = []
        for row in rows:
            digest = _fact_content_digest(
                row["fact_id"], row["subject"], row["predicate"], row["object_text"],
                row["confidence"], row["provenance"],
            )
            trusted = bool(row["trusted_verified"] and row["verified_content_digest"] == digest)
            facts.append(SemanticFact(
                row["fact_id"], row["subject"], row["predicate"], row["object_text"],
                row["confidence"], row["provenance"], trusted, row["created_at"],
                row["verified_at"] if trusted else None,
                row["verified_by"] if trusted else None,
                row["verified_content_digest"] if trusted else None,
            ))
        return tuple(facts)

    def build_recall_context(self, query: str) -> str | None:
        """Build a small advisory context from verified facts and trusted skill outcomes.

        The query is used only for local matching and is never stored. Only
        user-verified facts and outcomes written by the V4 frozen-registry
        collector are eligible for planner recall.
        """
        if not isinstance(query, str) or not query.strip() or len(query) > 500:
            return None
        if contains_credential_material(query):
            return None

        stopwords = {
            "the", "and", "for", "with", "create", "make", "build", "please",
            "want", "need", "can", "you", "your", "this", "that", "from",
            "into", "about", "using", "use", "app", "file", "task", "help",
            "me", "my", "do", "run", "perform", "show", "open", "write",
        }
        aliases = {
            "powerpoint": "presentation", "ppt": "presentation",
            "slides": "presentation", "slide": "presentation",
            "excel": "spreadsheet", "xlsx": "spreadsheet",
            "word": "document", "docx": "document", "pdf": "document",
        }
        tokens = []
        for token in re.findall(r"[a-z0-9]{3,}", query.casefold()):
            token = aliases.get(token, token)
            if token not in stopwords and token not in tokens:
                tokens.append(token)
            if len(tokens) >= 8:
                break
        if not tokens:
            return None

        def relevance(*weighted_fields: tuple[Any, int]) -> tuple[int, int]:
            matched: set[str] = set()
            score = 0
            for raw_value, weight in weighted_fields:
                if raw_value is None:
                    continue
                if isinstance(raw_value, (list, tuple)):
                    value = " ".join(str(item) for item in raw_value)
                else:
                    value = str(raw_value)
                normalized = value.casefold()
                field_tokens = {
                    aliases.get(token, token)
                    for token in re.findall(r"[a-z0-9]{3,}", normalized)
                }
                for token in tokens:
                    if token in field_tokens:
                        matched.add(token)
                        score += weight * 3
                    elif token in normalized:
                        matched.add(token)
                        score += weight
            coverage = len(matched)
            return score + coverage * 2, coverage

        episode_terms = " OR ".join(
            "(LOWER(task_kind) LIKE ? OR LOWER(summary) LIKE ?)"
            for _ in tokens
        )
        fact_terms = " OR ".join(
            "(LOWER(subject) LIKE ? OR LOWER(predicate) LIKE ? OR LOWER(object_text) LIKE ?)"
            for _ in tokens
        )
        skill_terms = " OR ".join(
            "(LOWER(name) LIKE ? OR LOWER(specification_json) LIKE ?)"
            for _ in tokens
        )
        episode_params = tuple(
            pattern for token in tokens for pattern in (f"%{token}%", f"%{token}%")
        )
        fact_params = tuple(
            pattern for token in tokens for pattern in (f"%{token}%", f"%{token}%", f"%{token}%")
        )
        skill_params = tuple(
            pattern for token in tokens for pattern in (f"%{token}%", f"%{token}%")
        )
        with self._connection() as con:
            # Read consent and recall from one SQLite snapshot so a stale
            # pre-check cannot expose memory after SLE has been paused.
            con.execute("BEGIN")
            enabled = con.execute(
                "SELECT value FROM sle_settings WHERE key='enabled'"
            ).fetchone()
            if not enabled or enabled["value"] != "1":
                return None
            registry = self._trusted_registry
            if registry is not None and registry.frozen:
                registry_tag = f'"registry_{registry.digest}"'
                episode_rows = con.execute(
                    """SELECT e.task_kind,e.outcome,e.summary,e.failure_reason,e.created_at,f.rating
                       FROM sle_episodes e
                       LEFT JOIN sle_feedback f ON f.episode_id=e.episode_id
                       WHERE e.provenance='v4_skill_outcome'
                         AND e.outcome IN ('success','failure')
                         AND INSTR(e.tags_json, ?) > 0
                         AND (""" + episode_terms + """)
                       ORDER BY e.created_at DESC LIMIT 250""",
                    (registry_tag, *episode_params),
                ).fetchall()
            else:
                episode_rows = []
            fact_rows = con.execute(
                """SELECT fact_id,subject,predicate,object_text,confidence,provenance,
                          verified_content_digest,updated_at
                   FROM sle_facts
                   WHERE verified=1 AND verified_at IS NOT NULL
                     AND verified_by='user' AND verified_content_digest IS NOT NULL
                     AND (""" + fact_terms + """)
                   ORDER BY updated_at DESC LIMIT 500""",
                fact_params,
            ).fetchall()
            if registry is not None and registry.frozen:
                approved_skill_rows = con.execute(
                    """SELECT name,version,specification_json,approved_spec_digest,
                              confidence,approved_at
                       FROM sle_skills
                       WHERE approved_at IS NOT NULL AND approved_by='user'
                         AND approved_spec_digest IS NOT NULL
                         AND status IN ('draft','validated') AND registry_digest=?
                         AND (""" + skill_terms + """)
                       ORDER BY approved_at DESC LIMIT 250""",
                    (registry.digest, *skill_params),
                ).fetchall()
            else:
                approved_skill_rows = []

        episode_rows = sorted(
            episode_rows,
            key=lambda row: (
                *relevance(
                    (row["task_kind"], 5),
                    (row["summary"], 2),
                    (row["failure_reason"], 1),
                ),
                row["created_at"],
            ),
            reverse=True,
        )[:5]
        episodes = [{
            "skill": row["task_kind"],
            "outcome": row["outcome"],
            "summary": row["summary"][:240],
            "error_code": row["failure_reason"][:80] if row["failure_reason"] else None,
            "user_rating": row["rating"],
        } for row in episode_rows]
        fact_rows = sorted(
            fact_rows,
            key=lambda row: (
                *relevance(
                    (row["subject"], 5),
                    (row["predicate"], 3),
                    (row["object_text"], 1),
                ),
                float(row["confidence"]),
                row["updated_at"],
            ),
            reverse=True,
        )
        facts = []
        for row in fact_rows:
            digest = _fact_content_digest(
                row["fact_id"], row["subject"], row["predicate"], row["object_text"],
                row["confidence"], row["provenance"],
            )
            if digest != row["verified_content_digest"]:
                continue
            facts.append({
                "subject": row["subject"][:96],
                "predicate": row["predicate"][:80],
                "object": row["object_text"][:200],
                "confidence": round(float(row["confidence"]), 3),
            })
            if len(facts) >= 5:
                break
        approved_skill_rows = sorted(
            approved_skill_rows,
            key=lambda row: (
                *relevance((row["name"], 5), (row["specification_json"], 1)),
                float(row["confidence"]),
                row["approved_at"] or "",
            ),
            reverse=True,
        )
        approved_templates = []
        for row in approved_skill_rows:
            try:
                specification = json.loads(row["specification_json"])
            except (json.JSONDecodeError, TypeError):
                continue
            if (
                not isinstance(specification, dict)
                or specification.get("execution_authority") != "none"
                or specification.get("requires_policy_gate") is not True
                or contains_credential_material(specification)
            ):
                continue
            try:
                for field in ("preconditions", "steps", "postconditions"):
                    values = specification.get(field, [])
                    minimum = 1 if field == "steps" else 0
                    if not isinstance(values, list) or not minimum <= len(values) <= 8:
                        raise LearningError("Approved procedure list is invalid.")
                    for value in values:
                        _bounded_procedure_text(value, f"approved skill {field}", 240)
                if specification.get("app_scope") is not None:
                    _bounded_text(specification["app_scope"], "approved skill app_scope", 96)
            except LearningError:
                continue
            canonical_specification = json.dumps(
                specification, ensure_ascii=False, sort_keys=True,
                separators=(",", ":"), allow_nan=False,
            )
            current_spec_digest = hashlib.sha256(
                canonical_specification.encode("utf-8")
            ).hexdigest()
            if current_spec_digest != row["approved_spec_digest"]:
                continue
            approved_templates.append({
                "name": row["name"],
                "version": int(row["version"]),
                "app_scope": specification.get("app_scope"),
                "preconditions": specification.get("preconditions", []),
                "steps": specification.get("steps", []),
                "postconditions": specification.get("postconditions", []),
            })
            if len(approved_templates) >= 3:
                break
        payload = {
            "episodes": episodes,
            "verified_facts": facts,
            "approved_skill_templates": approved_templates,
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        while len(encoded.encode("utf-8")) > 3000 and (episodes or facts or approved_templates):
            if episodes:
                episodes.pop()
            elif facts:
                facts.pop()
            elif approved_templates:
                approved_templates.pop()
            payload = {
                "episodes": episodes,
                "verified_facts": facts,
                "approved_skill_templates": approved_templates,
            }
            encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return encoded if episodes or facts or approved_templates else None

    def get_skill(self, skill_id: str) -> SkillRecord | None:
        """Fetch one descriptive skill record for user review; never executable."""
        if not isinstance(skill_id, str) or not 1 <= len(skill_id) <= 64:
            raise LearningError("skill_id is invalid.")
        with self._connection() as con:
            row = con.execute(
                "SELECT * FROM sle_skills WHERE skill_id=?", (skill_id,)
            ).fetchone()
        if row is None:
            return None
        return SkillRecord(
            row["skill_id"], row["name"], row["version"], row["status"],
            json.loads(row["specification_json"]), row["confidence"],
            row["provenance"], row["created_at"],
            row["registry_digest"], row["approved_at"], row["approved_by"],
            row["approved_spec_digest"],
        )

    def list_skills(self, *, status: str | None = None, limit: int = 25) -> tuple[SkillRecord, ...]:
        if status is not None and status not in {"draft", "validated", "active", "retired"}:
            raise LearningError("Unsupported skill status.")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise LearningError("limit must be between 1 and 100.")
        with self._connection() as con:
            rows = con.execute(
                """SELECT * FROM sle_skills WHERE (? IS NULL OR status=?)
                   ORDER BY name,version DESC LIMIT ?""",
                (status, status, limit),
            ).fetchall()
        return tuple(SkillRecord(
            row["skill_id"], row["name"], row["version"], row["status"],
            json.loads(row["specification_json"]), row["confidence"],
            row["provenance"], row["created_at"],
            row["registry_digest"], row["approved_at"], row["approved_by"],
            row["approved_spec_digest"],
        ) for row in rows)
