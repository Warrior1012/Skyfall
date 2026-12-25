"""Local-first SQLite DBMS layer for Skyfall V2."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import sqlite3
import threading

SCHEMA_VERSION = 3

BUILTIN_BLOCKLIST = (
    # Password managers / 2FA (process names)
    ("process_name", "keepass.exe", "SKIP_CAPTURE"),
    ("process_name", "keepassxc.exe", "SKIP_CAPTURE"),
    ("process_name", "bitwarden.exe", "SKIP_CAPTURE"),
    ("process_name", "1password.exe", "SKIP_CAPTURE"),
    ("process_name", "dashlane.exe", "SKIP_CAPTURE"),
    ("process_name", "lastpass.exe", "SKIP_CAPTURE"),
    ("process_name", "enpass.exe", "SKIP_CAPTURE"),
    ("process_name", "authy desktop.exe", "SKIP_CAPTURE"),
    # Banking / UPI / passwords / private browsing (window titles)
    ("title_contains", "netbanking", "SKIP_CAPTURE"),
    ("title_contains", "internet banking", "SKIP_CAPTURE"),
    ("title_contains", "hdfc bank", "SKIP_CAPTURE"),
    ("title_contains", "icici bank", "SKIP_CAPTURE"),
    ("title_contains", "sbi online", "SKIP_CAPTURE"),
    ("title_contains", "state bank of india", "SKIP_CAPTURE"),
    ("title_contains", "axis bank", "SKIP_CAPTURE"),
    ("title_contains", "kotak", "SKIP_CAPTURE"),
    ("title_contains", "upi", "SKIP_CAPTURE"),
    ("title_contains", "phonepe", "SKIP_CAPTURE"),
    ("title_contains", "google pay", "SKIP_CAPTURE"),
    ("title_contains", "gpay", "SKIP_CAPTURE"),
    ("title_contains", "paytm", "SKIP_CAPTURE"),
    ("title_contains", "bhim", "SKIP_CAPTURE"),
    ("title_contains", "razorpay", "SKIP_CAPTURE"),
    ("title_contains", "keepass", "SKIP_CAPTURE"),
    ("title_contains", "bitwarden", "SKIP_CAPTURE"),
    ("title_contains", "1password", "SKIP_CAPTURE"),
    ("title_contains", "password", "SKIP_CAPTURE"),
    ("title_contains", "inprivate", "SKIP_CAPTURE"),
    ("title_contains", "incognito", "SKIP_CAPTURE"),
    ("title_contains", "private browsing", "SKIP_CAPTURE"),
    # Domains
    ("url_domain", "hdfcbank.com", "SKIP_CAPTURE"),
    ("url_domain", "icicibank.com", "SKIP_CAPTURE"),
    ("url_domain", "onlinesbi.sbi", "SKIP_CAPTURE"),
    ("url_domain", "axisbank.com", "SKIP_CAPTURE"),
    ("url_domain", "kotak.com", "SKIP_CAPTURE"),
    ("url_domain", "paytm.com", "SKIP_CAPTURE"),
    ("url_domain", "phonepe.com", "SKIP_CAPTURE"),
    ("url_domain", "pay.google.com", "SKIP_CAPTURE"),
    ("url_domain", "razorpay.com", "SKIP_CAPTURE"),
    ("url_domain", "bitwarden.com", "SKIP_CAPTURE"),
    ("url_domain", "1password.com", "SKIP_CAPTURE"),
    ("url_domain", "lastpass.com", "SKIP_CAPTURE"),
    ("url_domain", "dashlane.com", "SKIP_CAPTURE"),
    ("url_domain", "login.microsoftonline.com", "SKIP_CAPTURE"),
    ("url_domain", "accounts.google.com", "SKIP_CAPTURE"),
)

DEFAULT_SETTINGS = {
    "privacy_mode": "PRIVATE",
    "monthly_budget_usd": 1.00,
    "max_steps_per_task": 15,
    "retention_days": 14,
    "save_history": True,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS privacy_blocklist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_type TEXT NOT NULL CHECK(match_type IN ('title_contains','process_name','url_domain')),
    pattern TEXT NOT NULL COLLATE NOCASE,
    action TEXT NOT NULL DEFAULT 'SKIP_CAPTURE' CHECK(action IN ('SKIP_CAPTURE','BLOCK_ALL')),
    is_builtin INTEGER NOT NULL DEFAULT 0 CHECK(is_builtin IN (0,1)),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    created_at TEXT NOT NULL,
    UNIQUE(match_type, pattern)
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    instruction TEXT NOT NULL,
    privacy_mode_snapshot TEXT NOT NULL DEFAULT 'PRIVATE'
        CHECK(privacy_mode_snapshot IN ('PRIVATE','FREE_CLOUD_OPT_IN','PAID_BYOK')),
    status TEXT NOT NULL CHECK(status IN (
        'pending','awaiting_approval','running','paused',
        'completed','failed','cancelled','blocked'
    )),
    checkpoint_json TEXT NOT NULL DEFAULT '{}',
    last_error_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_steps (
    step_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
    step_number INTEGER NOT NULL,
    action_name TEXT NOT NULL,
    execution_layer TEXT NOT NULL CHECK(execution_layer IN (
        'WIN_API','PYTHON_SCRIPT','SHORTCUT','UIA',
        'VISUAL_AI','KB_MOUSE','LOCAL_LLM','CLOUD_LLM',
        'INPUT','VISUAL_INPUT','VOICE_LOCAL','CREATOR'
    )),
    permission_level TEXT NOT NULL CHECK(permission_level IN (
        'L1_AUTO','L2_CONFIRM','L3_EXPLICIT','L4_NEVER'
    )),
    status TEXT NOT NULL DEFAULT 'ok' CHECK(status IN (
        'pending','running','ok','failed','skipped','denied','blocked'
    )),
    verification_status TEXT NOT NULL CHECK(verification_status IN (
        'passed','failed','not_checked'
    )),
    error_code TEXT,
    undo_meta_json TEXT NOT NULL DEFAULT '{}',
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    UNIQUE(task_id, step_number)
);
CREATE TABLE IF NOT EXISTS llm_calls (
    call_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT REFERENCES tasks(task_id) ON DELETE SET NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    privacy_mode TEXT NOT NULL DEFAULT 'PRIVATE'
        CHECK(privacy_mode IN ('PRIVATE','FREE_CLOUD_OPT_IN','PAID_BYOK')),
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    latency_ms INTEGER,
    http_status INTEGER,
    rate_limit_type TEXT NOT NULL DEFAULT 'NONE'
        CHECK(rate_limit_type IN ('NONE','RPM','TPM','TPD','RPD','CREDIT')),
    payload_cropped INTEGER NOT NULL DEFAULT 0 CHECK(payload_cropped IN (0,1)),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT REFERENCES tasks(task_id) ON DELETE SET NULL,
    file_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS security_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT REFERENCES tasks(task_id) ON DELETE SET NULL,
    event_code TEXT NOT NULL,
    severity TEXT NOT NULL,
    sanitized_message TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

_UNSET = object()

INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_tasks_status_created ON tasks(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_steps_task_num ON task_steps(task_id, step_number);
CREATE INDEX IF NOT EXISTS idx_steps_layer ON task_steps(execution_layer);
CREATE INDEX IF NOT EXISTS idx_llm_calls_created_prov ON llm_calls(created_at DESC, provider);
CREATE INDEX IF NOT EXISTS idx_security_events_created ON security_events(created_at DESC);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path, retention_days: int = 14):
        self.path = Path(path)
        self.retention_days = max(1, int(retention_days))
        self._write_lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    def connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=5.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("PRAGMA busy_timeout=5000")
        con.execute("PRAGMA synchronous=NORMAL")
        return con

    @staticmethod
    def _table_columns(con: sqlite3.Connection, table_name: str) -> set:
        return {row[1] for row in con.execute(f"PRAGMA table_info({table_name})").fetchall()}

    def _migrate_v1_if_needed(self, con: sqlite3.Connection):
        """Upgrade an existing V1 skydive.db to V2 schema without losing user rows."""
        pb_cols = self._table_columns(con, "privacy_blocklist")
        if pb_cols and ("action" not in pb_cols or "is_builtin" not in pb_cols):
            con.execute(
                """CREATE TABLE privacy_blocklist_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    match_type TEXT NOT NULL CHECK(match_type IN ('title_contains','process_name','url_domain')),
                    pattern TEXT NOT NULL COLLATE NOCASE,
                    action TEXT NOT NULL DEFAULT 'SKIP_CAPTURE' CHECK(action IN ('SKIP_CAPTURE','BLOCK_ALL')),
                    is_builtin INTEGER NOT NULL DEFAULT 0 CHECK(is_builtin IN (0,1)),
                    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
                    created_at TEXT NOT NULL,
                    UNIQUE(match_type, pattern)
                )"""
            )
            con.execute(
                """INSERT OR IGNORE INTO privacy_blocklist_new
                   (match_type, pattern, action, is_builtin, enabled, created_at)
                   SELECT match_type, pattern, 'SKIP_CAPTURE', 0, enabled, created_at
                   FROM privacy_blocklist"""
            )
            con.execute("DROP TABLE privacy_blocklist")
            con.execute("ALTER TABLE privacy_blocklist_new RENAME TO privacy_blocklist")

        task_cols = self._table_columns(con, "tasks")
        if task_cols and "privacy_mode_snapshot" not in task_cols:
            con.execute(
                """ALTER TABLE tasks ADD COLUMN privacy_mode_snapshot TEXT NOT NULL DEFAULT 'PRIVATE'
                   CHECK(privacy_mode_snapshot IN ('PRIVATE','FREE_CLOUD_OPT_IN','PAID_BYOK'))"""
            )

        step_cols = self._table_columns(con, "task_steps")
        if step_cols:
            if "status" not in step_cols:
                con.execute(
                    """ALTER TABLE task_steps ADD COLUMN status TEXT NOT NULL DEFAULT 'ok'
                       CHECK(status IN ('pending','running','ok','failed','skipped','denied','blocked'))"""
                )
            if "error_code" not in step_cols:
                con.execute("ALTER TABLE task_steps ADD COLUMN error_code TEXT")

        llm_cols = self._table_columns(con, "llm_calls")
        if llm_cols:
            if "privacy_mode" not in llm_cols:
                con.execute(
                    """ALTER TABLE llm_calls ADD COLUMN privacy_mode TEXT NOT NULL DEFAULT 'PRIVATE'
                       CHECK(privacy_mode IN ('PRIVATE','FREE_CLOUD_OPT_IN','PAID_BYOK'))"""
                )
            if "cached_tokens" not in llm_cols:
                con.execute("ALTER TABLE llm_calls ADD COLUMN cached_tokens INTEGER NOT NULL DEFAULT 0")
            if "latency_ms" not in llm_cols:
                con.execute("ALTER TABLE llm_calls ADD COLUMN latency_ms INTEGER")
            if "http_status" not in llm_cols:
                con.execute("ALTER TABLE llm_calls ADD COLUMN http_status INTEGER")

    def _migrate_step_layers_if_needed(self, con: sqlite3.Connection):
        """Rebuild task_steps when an older database rejects layers the agent really uses."""
        row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='task_steps'").fetchone()
        if not row or "'VOICE_LOCAL'" in (row[0] or ""):
            return
        columns = (
            "step_id, task_id, step_number, action_name, execution_layer, permission_level, "
            "status, verification_status, error_code, undo_meta_json, details_json, created_at"
        )
        match = re.search(r"CREATE TABLE IF NOT EXISTS task_steps \(.*?\n\);\n", SCHEMA, re.S)
        con.execute("ALTER TABLE task_steps RENAME TO task_steps_old")
        con.execute(match.group(0).replace("CREATE TABLE IF NOT EXISTS", "CREATE TABLE"))
        # `columns` is the fixed literal defined above, never user input.
        con.execute(f"INSERT INTO task_steps ({columns}) SELECT {columns} FROM task_steps_old")  # nosec B608
        con.execute("DROP TABLE task_steps_old")

    def initialize(self):
        with self._write_lock:
            with closing(self.connect()) as con:
                con.execute("PRAGMA journal_mode=WAL")
                con.executescript(SCHEMA)
                self._migrate_v1_if_needed(con)
                self._migrate_step_layers_if_needed(con)
                con.executescript(INDEXES_SQL)
                with con:
                    found = con.execute(
                        "SELECT version FROM schema_migrations WHERE version=?",
                        (SCHEMA_VERSION,),
                    ).fetchone()
                    if not found:
                        con.execute(
                            "INSERT INTO schema_migrations(version, applied_at) VALUES (?,?)",
                            (SCHEMA_VERSION, utc_now()),
                        )
                    now = utc_now()
                    for key, value in DEFAULT_SETTINGS.items():
                        con.execute(
                            "INSERT OR IGNORE INTO settings(key, value_json, updated_at) VALUES (?,?,?)",
                            (key, json.dumps(value), now),
                        )
                    for match_type, pattern, action in BUILTIN_BLOCKLIST:
                        con.execute(
                            """INSERT OR IGNORE INTO privacy_blocklist
                               (match_type, pattern, action, is_builtin, enabled, created_at)
                               VALUES (?,?,?,1,1,?)""",
                            (match_type, pattern, action, now),
                        )
        self.cleanup_expired(self.retention_days)

    def get_setting(self, key: str, default=None):
        with closing(self.connect()) as con:
            row = con.execute("SELECT value_json FROM settings WHERE key=?", (key,)).fetchone()
            return json.loads(row["value_json"]) if row else default

    def set_setting(self, key: str, value):
        with self._write_lock:
            with closing(self.connect()) as con:
                with con:
                    con.execute(
                        """INSERT INTO settings(key, value_json, updated_at)
                           VALUES (?,?,?)
                           ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at""",
                        (key, json.dumps(value), utc_now()),
                    )

    def create_task(self, task_id: str, instruction: str, privacy_mode: str = "PRIVATE", save_history: bool = True):
        now = utc_now()
        stored_instruction = instruction if save_history else "[redacted]"
        with self._write_lock:
            with closing(self.connect()) as con:
                with con:
                    con.execute(
                        """INSERT INTO tasks(task_id,instruction,privacy_mode_snapshot,status,created_at,updated_at)
                           VALUES(?,?,?,?,?,?)""",
                        (task_id, stored_instruction, privacy_mode, "running", now, now),
                    )

    def update_task(self, task_id: str, status: str, error_code=_UNSET, checkpoint=_UNSET):
        """Update task state while respecting per-task history privacy."""
        with self._write_lock:
            with closing(self.connect()) as con:
                row = con.execute(
                    "SELECT instruction FROM tasks WHERE task_id=?", (task_id,)
                ).fetchone()
                history_disabled = bool(row and row["instruction"] == "[redacted]")
                sets, params = ["status=?", "updated_at=?"], [status, utc_now()]
                if error_code is not _UNSET:
                    sets.append("last_error_code=?")
                    params.append(error_code)
                if checkpoint is not _UNSET:
                    # A task with history disabled must not retain URLs, paths,
                    # window titles, OCR, or other caller-supplied checkpoint data.
                    safe_checkpoint = {} if history_disabled else (checkpoint or {})
                    sets.append("checkpoint_json=?")
                    params.append(json.dumps(safe_checkpoint, ensure_ascii=False))
                params.append(task_id)
                with con:
                    # Column fragments above are fixed literals; every value is bound as a parameter.
                    con.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE task_id=?", params)  # nosec B608

    def log_step(
        self,
        task_id: str,
        step_number: int,
        action_name: str,
        execution_layer: str,
        permission_level: str,
        verification_status: str,
        status: str = "ok",
        error_code=None,
        details=None,
        undo_meta=None,
    ):
        with self._write_lock:
            with closing(self.connect()) as con:
                task = con.execute(
                    "SELECT instruction FROM tasks WHERE task_id=?", (task_id,)
                ).fetchone()
                history_disabled = bool(task and task["instruction"] == "[redacted]")
                # Keep structural execution status, but never persist caller data from a
                # task whose history setting is off.
                safe_details = {} if history_disabled else (details or {})
                safe_undo_meta = {} if history_disabled else (undo_meta or {})
                with con:
                    con.execute(
                        """INSERT INTO task_steps
                           (task_id,step_number,action_name,execution_layer,permission_level,
                            status,verification_status,error_code,undo_meta_json,details_json,created_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            task_id,
                            step_number,
                            action_name,
                            execution_layer.upper(),
                            permission_level,
                            status,
                            verification_status,
                            error_code,
                            json.dumps(safe_undo_meta, ensure_ascii=False),
                            json.dumps(safe_details, ensure_ascii=False),
                            utc_now(),
                        ),
                    )

    def reserve_llm_call(
        self, *, provider: str, model: str, budget_usd: float, reserve_cost_usd: float,
        estimated_input_tokens: int, reserve_output_tokens: int, payload_cropped: bool = True,
    ) -> int:
        """Atomically reserve a paid API charge before sending the request.

        An unfinalized reservation remains in monthly spend totals after a crash.
        This is deliberately conservative: uncertainty must not allow budget bypass.
        """
        budget = float(budget_usd)
        reserve = float(reserve_cost_usd)
        if not math.isfinite(budget) or budget <= 0 or budget > 1.0:
            raise ValueError("Paid API budget must be greater than 0 and at most $1.00.")
        if not math.isfinite(reserve) or reserve <= 0:
            raise ValueError("A positive, finite spend reservation is required.")
        with self._write_lock:
            with closing(self.connect()) as con:
                con.execute("BEGIN IMMEDIATE")
                try:
                    month = datetime.now(timezone.utc).strftime("%Y-%m")
                    row = con.execute(
                        "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM llm_calls WHERE substr(created_at, 1, 7) = ?",
                        (month,),
                    ).fetchone()
                    spent = float(row["total"]) if row else 0.0
                    if spent + reserve > budget + 1e-12:
                        raise ValueError("Monthly paid API budget would be exceeded.")
                    cur = con.execute(
                        """INSERT INTO llm_calls
                           (provider,model,privacy_mode,input_tokens,output_tokens,cost_usd,
                            payload_cropped,created_at)
                           VALUES(?,?,'PAID_BYOK',?,?,?,?,?)""",
                        (
                            str(provider)[:80], str(model)[:160],
                            max(0, int(estimated_input_tokens)),
                            max(0, int(reserve_output_tokens)), reserve,
                            1 if payload_cropped else 0, utc_now(),
                        ),
                    )
                    call_id = int(cur.lastrowid)
                    con.commit()
                    return call_id
                except Exception:
                    con.rollback()
                    raise

    def finalize_reserved_llm_call(
        self, call_id: int, *, input_tokens: int, cached_tokens: int, output_tokens: int,
        cost_usd: float, latency_ms: int | None, http_status: int,
    ) -> None:
        """Replace a conservative reservation with the provider-reported usage."""
        cost = float(cost_usd)
        if not math.isfinite(cost) or cost < 0:
            raise ValueError("Final usage cost must be finite and non-negative.")
        with self._write_lock:
            with closing(self.connect()) as con:
                with con:
                    cur = con.execute(
                        """UPDATE llm_calls SET input_tokens=?,cached_tokens=?,output_tokens=?,
                           cost_usd=?,latency_ms=?,http_status=?
                           WHERE call_id=? AND privacy_mode='PAID_BYOK'""",
                        (
                            max(0, int(input_tokens)), max(0, int(cached_tokens)),
                            max(0, int(output_tokens)), cost,
                            int(latency_ms) if latency_ms is not None else None,
                            int(http_status), int(call_id),
                        ),
                    )
                    if cur.rowcount != 1:
                        raise ValueError("Paid API reservation was not found.")
    def log_llm_call(
        self,
        *,
        provider: str,
        model: str,
        privacy_mode: str = "PRIVATE",
        task_id=None,
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
        latency_ms=None,
        http_status=None,
        rate_limit_type: str = "NONE",
        payload_cropped: bool = False,
    ):
        rl = rate_limit_type if rate_limit_type in {"NONE", "RPM", "TPM", "TPD", "RPD", "CREDIT"} else "NONE"
        with self._write_lock:
            with closing(self.connect()) as con:
                with con:
                    con.execute(
                        """INSERT INTO llm_calls
                           (task_id,provider,model,privacy_mode,input_tokens,cached_tokens,output_tokens,
                            cost_usd,latency_ms,http_status,rate_limit_type,payload_cropped,created_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            task_id,
                            provider,
                            model,
                            privacy_mode,
                            max(0, int(input_tokens or 0)),
                            max(0, int(cached_tokens or 0)),
                            max(0, int(output_tokens or 0)),
                            max(0.0, float(cost_usd or 0.0)),
                            int(latency_ms) if latency_ms is not None else None,
                            int(http_status) if http_status is not None else None,
                            rl,
                            1 if payload_cropped else 0,
                            utc_now(),
                        ),
                    )

    def get_monthly_spend_usd(self, year_month: str = None) -> float:
        ym = year_month or datetime.now(timezone.utc).strftime("%Y-%m")
        with closing(self.connect()) as con:
            row = con.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) AS total FROM llm_calls WHERE substr(created_at, 1, 7) = ?",
                (ym,),
            ).fetchone()
            return float(row["total"]) if row else 0.0

    def log_security_event(self, event_code: str, severity: str, message: str, task_id=None):
        """Callers must pass sanitized messages only. Never pass screen text, keys or file contents."""
        with self._write_lock:
            with closing(self.connect()) as con:
                with con:
                    con.execute(
                        """INSERT INTO security_events(task_id,event_code,severity,sanitized_message,created_at)
                           VALUES(?,?,?,?,?)""",
                        (task_id, event_code, severity, str(message)[:300], utc_now()),
                    )

    def get_blocklist(self):
        with closing(self.connect()) as con:
            return [
                dict(r)
                for r in con.execute(
                    "SELECT match_type, pattern, action, is_builtin FROM privacy_blocklist WHERE enabled=1"
                ).fetchall()
            ]

    def add_blocklist_entry(self, match_type: str, pattern: str, action: str = "SKIP_CAPTURE"):
        cleaned = (pattern or "").strip()
        if match_type not in ("title_contains", "process_name", "url_domain") or not cleaned:
            raise ValueError("Invalid blocklist entry")
        if action not in ("SKIP_CAPTURE", "BLOCK_ALL"):
            raise ValueError("Invalid blocklist action")
        with self._write_lock:
            with closing(self.connect()) as con:
                with con:
                    con.execute(
                        """INSERT OR IGNORE INTO privacy_blocklist
                           (match_type, pattern, action, is_builtin, enabled, created_at)
                           VALUES(?,?,?,0,1,?)""",
                        (match_type, cleaned, action, utc_now()),
                    )

    def cleanup_expired(self, retention_days: int = None):
        days = self.retention_days if retention_days is None else max(1, int(retention_days))
        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(days=days)).isoformat()
        # Cost rows hold no prompt content; keep them for the whole current month so
        # get_monthly_spend_usd() cannot forget spend that happened earlier this month.
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        cost_cutoff = min(cutoff, month_start)
        with self._write_lock:
            with closing(self.connect()) as con:
                with con:
                    con.execute(
                        """DELETE FROM tasks
                           WHERE status IN ('completed','failed','cancelled','blocked')
                             AND updated_at < ?""",
                        (cutoff,),
                    )
                    con.execute(
                        "DELETE FROM llm_calls WHERE task_id IS NULL AND created_at < ?",
                        (cost_cutoff,),
                    )
                    con.execute(
                        "DELETE FROM security_events WHERE created_at < ?",
                        (cutoff,),
                    )
