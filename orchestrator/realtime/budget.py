"""Crash-safe SQLite accounting for M30 realtime cloud spend.

The ledger stores only opaque session/provider identifiers and Decimal amounts.
It never stores media, prompts, transcripts, UI labels, tool arguments or API keys.
Each reservation/usage/settlement operation is serialized with BEGIN IMMEDIATE.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import os
from pathlib import Path
import re
import sqlite3
from typing import Callable, Iterator


class RealtimeBudgetError(RuntimeError):
    """The persistent realtime budget ledger could not safely account for usage."""


_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MONTH_RE = re.compile(r"^[0-9]{4}-(0[1-9]|1[0-2])$")


@dataclass(frozen=True)
class RealtimeBudgetMonthSummary:
    month: str
    monthly_cap_usd: Decimal
    spent_usd: Decimal
    reserved_usd: Decimal
    committed_usd: Decimal
    active_sessions: int
    closed_sessions: int


@dataclass(frozen=True)
class RealtimeBudgetSessionSummary:
    session_id: str
    provider_id: str
    month: str
    session_cap_usd: Decimal
    spent_usd: Decimal
    reserved_usd: Decimal
    status: str
    created_at_utc: str
    closed_at_utc: str | None


def _amount(value: Decimal, *, name: str, allow_zero: bool = True) -> Decimal:
    if type(value) is not Decimal or not value.is_finite():
        raise RealtimeBudgetError(f"{name} must be a finite Decimal.")
    if value < 0 or (not allow_zero and value == 0):
        raise RealtimeBudgetError(f"{name} is outside its allowed range.")
    # Bound the representation; the public M30 monthly/session ceilings are <= $1.
    if value > Decimal("1000"):
        raise RealtimeBudgetError(f"{name} exceeds the accounting safety bound.")
    return value


def _money(value: Decimal) -> str:
    return format(value, "f")


def _read_money(value: str) -> Decimal:
    try:
        parsed = Decimal(value)
    except Exception:
        raise RealtimeBudgetError("The persisted budget ledger contains an invalid amount.") from None
    if not parsed.is_finite() or parsed < 0:
        raise RealtimeBudgetError("The persisted budget ledger contains an invalid amount.")
    return parsed


class SQLiteRealtimeBudgetGuard:
    """Persistent implementation of M30's RealtimeBudgetGuard protocol.

    The caller supplies an explicit file path. Each operation opens its own
    SQLite connection and takes an immediate write lock, so separate processes
    cannot reserve the same remaining monthly allowance concurrently.

    Active reservations survive process termination. They are intentionally not
    auto-expired: a host must prove a session is stopped before explicitly
    calling release_abandoned_session(). This is conservative but prevents a
    crashed host from silently freeing spend that a still-running provider used.
    """

    def __init__(
        self,
        db_path: str | os.PathLike[str],
        *,
        clock: Callable[[], datetime] | None = None,
        busy_timeout_seconds: float = 10.0,
    ):
        if not isinstance(db_path, (str, os.PathLike)):
            raise RealtimeBudgetError("An explicit SQLite database file path is required.")
        raw_path = os.fspath(db_path)
        if not isinstance(raw_path, str) or not raw_path.strip() or raw_path == ":memory:":
            raise RealtimeBudgetError("Budget ledger requires a persistent file, not an in-memory database.")
        if type(busy_timeout_seconds) not in {int, float} or not 0.1 <= busy_timeout_seconds <= 60:
            raise RealtimeBudgetError("SQLite busy timeout must be between 0.1 and 60 seconds.")
        self.path = Path(raw_path).expanduser().resolve()
        if self.path.exists() and self.path.is_dir():
            raise RealtimeBudgetError("Budget ledger path must be a file.")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            raise RealtimeBudgetError("Could not create the budget ledger directory.") from None
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._busy_timeout_ms = int(float(busy_timeout_seconds) * 1000)
        self._initialize()

    def _now(self) -> datetime:
        try:
            value = self._clock()
        except Exception:
            raise RealtimeBudgetError("Budget ledger clock failed.") from None
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise RealtimeBudgetError("Budget ledger clock must return an aware datetime.")
        return value.astimezone(timezone.utc)

    def _connect(self) -> sqlite3.Connection:
        try:
            connection = sqlite3.connect(
                str(self.path), timeout=self._busy_timeout_ms / 1000,
                isolation_level=None, check_same_thread=False,
            )
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout={self._busy_timeout_ms}")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA synchronous=FULL")
            return connection
        except sqlite3.Error:
            raise RealtimeBudgetError("Could not open the persistent budget ledger.") from None

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except Exception:
            try:
                connection.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            connection.close()

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS realtime_budget_months (
                    month TEXT PRIMARY KEY,
                    monthly_cap_usd TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS realtime_budget_sessions (
                    session_id TEXT PRIMARY KEY,
                    provider_id TEXT NOT NULL,
                    month TEXT NOT NULL REFERENCES realtime_budget_months(month),
                    session_cap_usd TEXT NOT NULL,
                    spent_usd TEXT NOT NULL DEFAULT '0',
                    reserved_usd TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('active','closed','limit_exceeded','abandoned')),
                    created_at_utc TEXT NOT NULL,
                    closed_at_utc TEXT
                )
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_realtime_budget_month_status
                ON realtime_budget_sessions(month, status)
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_realtime_budget_provider
                ON realtime_budget_sessions(provider_id, status)
            """)
        except sqlite3.Error:
            raise RealtimeBudgetError("Could not initialize the persistent budget ledger.") from None
        finally:
            connection.close()

    @staticmethod
    def _validate_identity(session_id: str, provider_id: str) -> None:
        if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
            raise RealtimeBudgetError("Realtime session ID is invalid.")
        if not isinstance(provider_id, str) or not _PROVIDER_ID_RE.fullmatch(provider_id):
            raise RealtimeBudgetError("Provider ID is invalid.")

    @staticmethod
    def _month_key(now: datetime) -> str:
        return now.strftime("%Y-%m")

    @staticmethod
    def _committed_for_month(connection: sqlite3.Connection, month: str) -> tuple[Decimal, Decimal, int, int]:
        rows = connection.execute(
            "SELECT spent_usd, reserved_usd, status FROM realtime_budget_sessions WHERE month=?",
            (month,),
        ).fetchall()
        spent = sum((_read_money(row["spent_usd"]) for row in rows), Decimal("0"))
        reserved = sum((_read_money(row["reserved_usd"]) for row in rows), Decimal("0"))
        active = sum(1 for row in rows if row["status"] == "active")
        closed = len(rows) - active
        return spent, reserved, active, closed

    def reserve_session(
        self, *, session_id: str, provider_id: str,
        monthly_cap_usd: Decimal, session_cap_usd: Decimal,
    ) -> bool:
        """Atomically reserve a session's full cap against this UTC month."""
        self._validate_identity(session_id, provider_id)
        monthly = _amount(monthly_cap_usd, name="monthly_cap_usd", allow_zero=False)
        session = _amount(session_cap_usd, name="session_cap_usd", allow_zero=False)
        if monthly > Decimal("1.00") or session > monthly:
            raise RealtimeBudgetError("Monthly spend cannot exceed USD 1.00 and session cap must fit within it.")
        now = self._now()
        month, timestamp = self._month_key(now), now.isoformat()
        try:
            with self._write() as connection:
                existing = connection.execute(
                    "SELECT session_id FROM realtime_budget_sessions WHERE session_id=?",
                    (session_id,),
                ).fetchone()
                if existing is not None:
                    return False

                month_row = connection.execute(
                    "SELECT monthly_cap_usd FROM realtime_budget_months WHERE month=?",
                    (month,),
                ).fetchone()
                if month_row is None:
                    effective_monthly = monthly
                    connection.execute(
                        "INSERT INTO realtime_budget_months(month,monthly_cap_usd,created_at_utc,updated_at_utc) VALUES(?,?,?,?)",
                        (month, _money(effective_monthly), timestamp, timestamp),
                    )
                else:
                    # A later caller may tighten, but never raise, this month's cap.
                    # Do not tighten below allowance already committed to active sessions:
                    # the host cannot revoke those provider reservations atomically.
                    previous_monthly = _read_money(month_row["monthly_cap_usd"])
                    effective_monthly = min(previous_monthly, monthly)

                spent, reserved, _active, _closed = self._committed_for_month(connection, month)
                # Persist a lower policy even if existing provider sessions have
                # outstanding reservations above it. Their next usage event will
                # be checked against the tighter cap and force them to stop.
                if month_row is not None and effective_monthly < previous_monthly:
                    connection.execute(
                        "UPDATE realtime_budget_months SET monthly_cap_usd=?,updated_at_utc=? WHERE month=?",
                        (_money(effective_monthly), timestamp, month),
                    )
                if spent + reserved > effective_monthly:
                    return False
                if spent + reserved + session > effective_monthly:
                    return False
                connection.execute("""
                    INSERT INTO realtime_budget_sessions(
                        session_id,provider_id,month,session_cap_usd,spent_usd,
                        reserved_usd,status,created_at_utc,closed_at_utc
                    ) VALUES(?,?,?,?,? ,?,'active',?,NULL)
                """, (
                    session_id, provider_id, month, _money(session),
                    "0", _money(session), timestamp,
                ))
            return True
        except sqlite3.Error:
            raise RealtimeBudgetError("Atomic monthly budget reservation failed.") from None

    def record_usage(
        self, *, session_id: str, provider_id: str, cost_usd: Decimal,
    ) -> bool:
        """Persist one incremental provider usage event.

        Over-cap provider usage is still recorded for honest accounting, the
        remaining reservation is released, the session is marked limit_exceeded,
        and False tells M30 to stop rather than continue spending.
        """
        self._validate_identity(session_id, provider_id)
        cost = _amount(cost_usd, name="cost_usd")
        now = self._now()
        timestamp = now.isoformat()
        try:
            with self._write() as connection:
                row = connection.execute(
                    "SELECT * FROM realtime_budget_sessions WHERE session_id=?",
                    (session_id,),
                ).fetchone()
                if row is None or row["provider_id"] != provider_id or row["status"] != "active":
                    return False
                spent = _read_money(row["spent_usd"])
                reserved = _read_money(row["reserved_usd"])
                session_cap = _read_money(row["session_cap_usd"])
                new_spent = spent + cost
                exceeded_session = new_spent > session_cap
                candidate_reserved = max(Decimal("0"), reserved - cost)
                month_row = connection.execute(
                    "SELECT monthly_cap_usd FROM realtime_budget_months WHERE month=?",
                    (row["month"],),
                ).fetchone()
                month_cap = _read_money(month_row["monthly_cap_usd"]) if month_row else Decimal("0")
                month_spent, month_reserved, _active, _closed = self._committed_for_month(connection, row["month"])
                # Replace this session's prior spent/reserved values with its
                # post-event values. Actual spend plus remaining reservations
                # must still fit the monthly cap; do not omit candidate_reserved.
                projected = (
                    month_spent - spent + new_spent
                    + month_reserved - reserved + candidate_reserved
                )
                exceeded_month = projected > month_cap
                exceeded = exceeded_session or exceeded_month
                new_reserved = Decimal("0") if exceeded else candidate_reserved
                status = "limit_exceeded" if exceeded else "active"
                connection.execute("""
                    UPDATE realtime_budget_sessions
                    SET spent_usd=?,reserved_usd=?,status=?,closed_at_utc=?
                    WHERE session_id=?
                """, (
                    _money(new_spent), _money(new_reserved), status,
                    timestamp if exceeded else None, session_id,
                ))
            return not exceeded
        except sqlite3.Error:
            raise RealtimeBudgetError("Provider usage could not be persisted; cloud must fail closed.") from None

    def close_session(self, *, session_id: str, provider_id: str) -> None:
        """Release unused reservation and retain all provider-reported spend."""
        self._validate_identity(session_id, provider_id)
        timestamp = self._now().isoformat()
        try:
            with self._write() as connection:
                row = connection.execute(
                    "SELECT provider_id,status FROM realtime_budget_sessions WHERE session_id=?",
                    (session_id,),
                ).fetchone()
                if row is None:
                    raise RealtimeBudgetError("Cannot settle an unknown realtime session.")
                if row["provider_id"] != provider_id:
                    raise RealtimeBudgetError("Provider ID does not own this realtime session.")
                if row["status"] in {"closed", "abandoned", "limit_exceeded"}:
                    return
                connection.execute("""
                    UPDATE realtime_budget_sessions
                    SET reserved_usd='0',status='closed',closed_at_utc=?
                    WHERE session_id=?
                """, (timestamp, session_id))
        except sqlite3.Error:
            raise RealtimeBudgetError("Realtime budget settlement failed.") from None

    def release_abandoned_session(
        self, *, session_id: str, provider_id: str, confirmed_stopped: bool,
    ) -> None:
        """Manually settle an orphaned reservation after the host proves provider Stop."""
        self._validate_identity(session_id, provider_id)
        if confirmed_stopped is not True:
            raise RealtimeBudgetError("Orphaned reservation release requires confirmed provider Stop.")
        timestamp = self._now().isoformat()
        try:
            with self._write() as connection:
                row = connection.execute(
                    "SELECT provider_id,status FROM realtime_budget_sessions WHERE session_id=?",
                    (session_id,),
                ).fetchone()
                if row is None:
                    raise RealtimeBudgetError("Unknown realtime session cannot be recovered.")
                if row["provider_id"] != provider_id:
                    raise RealtimeBudgetError("Provider ID does not own this realtime session.")
                if row["status"] == "active":
                    connection.execute("""
                        UPDATE realtime_budget_sessions
                        SET reserved_usd='0',status='abandoned',closed_at_utc=?
                        WHERE session_id=?
                    """, (timestamp, session_id))
        except sqlite3.Error:
            raise RealtimeBudgetError("Orphaned realtime reservation recovery failed.") from None

    def month_summary(self, month: str | None = None) -> RealtimeBudgetMonthSummary:
        """Return accounting totals without exposing any media or user content."""
        now = self._now()
        key = self._month_key(now) if month is None else month
        if not isinstance(key, str) or not _MONTH_RE.fullmatch(key):
            raise RealtimeBudgetError("Month must use YYYY-MM UTC format.")
        connection = self._connect()
        try:
            month_row = connection.execute(
                "SELECT monthly_cap_usd FROM realtime_budget_months WHERE month=?",
                (key,),
            ).fetchone()
            spent, reserved, active, closed = self._committed_for_month(connection, key)
            cap = _read_money(month_row["monthly_cap_usd"]) if month_row else Decimal("0")
            return RealtimeBudgetMonthSummary(
                month=key, monthly_cap_usd=cap, spent_usd=spent,
                reserved_usd=reserved, committed_usd=spent + reserved,
                active_sessions=active, closed_sessions=closed,
            )
        except sqlite3.Error:
            raise RealtimeBudgetError("Could not read monthly budget summary.") from None
        finally:
            connection.close()

    def session_summary(self, session_id: str) -> RealtimeBudgetSessionSummary | None:
        if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
            raise RealtimeBudgetError("Realtime session ID is invalid.")
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM realtime_budget_sessions WHERE session_id=?",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            return RealtimeBudgetSessionSummary(
                session_id=row["session_id"], provider_id=row["provider_id"],
                month=row["month"], session_cap_usd=_read_money(row["session_cap_usd"]),
                spent_usd=_read_money(row["spent_usd"]),
                reserved_usd=_read_money(row["reserved_usd"]),
                status=row["status"], created_at_utc=row["created_at_utc"],
                closed_at_utc=row["closed_at_utc"],
            )
        except sqlite3.Error:
            raise RealtimeBudgetError("Could not read realtime session accounting.") from None
        finally:
            connection.close()


__all__ = [
    "RealtimeBudgetError", "RealtimeBudgetMonthSummary",
    "RealtimeBudgetSessionSummary", "SQLiteRealtimeBudgetGuard",
]
