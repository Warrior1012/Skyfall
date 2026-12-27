"""Explicit opt-in, local-only FTS5 notes for Skyfall V4.

Memory is disabled by default. Nothing is captured automatically and notes are
never inserted into an LLM prompt. The SQLite file is plain text on disk.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
from typing import Iterator

_SCHEMA_VERSION = 1
_MAX_NOTE_CHARS = 2000
_MAX_QUERY_CHARS = 200
_MAX_RESULTS = 10
_SECRET_PATTERNS = (
    re.compile(r"(?i)\b(?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token|password|passwd|client[_ -]?secret|bearer)\s*[:=]\s*\S+"),
    re.compile(r"(?i)\bbearer\s+\S+"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bsk-[A-Za-z0-9]{16,}\b"),
    re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY-----", re.IGNORECASE),
)


class MemoryStoreError(RuntimeError):
    """Raised when opt-in local memory cannot be used safely."""


@dataclass(frozen=True)
class MemoryNote:
    note_id: int
    snippet: str
    created_at: str


class MemoryStore:
    """Manual, opt-in note memory backed by a local SQLite FTS5 index."""

    def __init__(self, database_path: str | Path):
        self.path = Path(database_path).expanduser().absolute()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._connection() as connection:
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA synchronous=FULL")
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS v4_memory_meta (
                        key TEXT PRIMARY KEY, value TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS v4_memory_notes (
                        note_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        content TEXT NOT NULL, created_at TEXT NOT NULL
                    );
                    CREATE VIRTUAL TABLE IF NOT EXISTS v4_memory_fts
                        USING fts5(content, content='v4_memory_notes', content_rowid='note_id');
                    CREATE TRIGGER IF NOT EXISTS v4_memory_ai AFTER INSERT ON v4_memory_notes BEGIN
                        INSERT INTO v4_memory_fts(rowid, content) VALUES (new.note_id, new.content);
                    END;
                    CREATE TRIGGER IF NOT EXISTS v4_memory_ad AFTER DELETE ON v4_memory_notes BEGIN
                        INSERT INTO v4_memory_fts(v4_memory_fts, rowid, content)
                        VALUES ('delete', old.note_id, old.content);
                    END;
                    CREATE TRIGGER IF NOT EXISTS v4_memory_au AFTER UPDATE ON v4_memory_notes BEGIN
                        INSERT INTO v4_memory_fts(v4_memory_fts, rowid, content)
                        VALUES ('delete', old.note_id, old.content);
                        INSERT INTO v4_memory_fts(rowid, content) VALUES (new.note_id, new.content);
                    END;
                    """
                )
                row = connection.execute(
                    "SELECT value FROM v4_memory_meta WHERE key='schema_version'"
                ).fetchone()
                if row is None:
                    connection.execute(
                        "INSERT INTO v4_memory_meta(key,value) VALUES('schema_version',?)",
                        (str(_SCHEMA_VERSION),),
                    )
                elif row["value"] != str(_SCHEMA_VERSION):
                    raise MemoryStoreError("Unsupported V4 memory schema version.")
                connection.execute(
                    "INSERT OR IGNORE INTO v4_memory_meta(key,value) VALUES('enabled','0')"
                )
        except MemoryStoreError:
            raise
        except sqlite3.OperationalError:
            raise MemoryStoreError(
                "SQLite FTS5 is unavailable or the memory database could not be initialized."
            ) from None
        except (OSError, sqlite3.DatabaseError):
            raise MemoryStoreError("The local memory database could not be initialized.") from None

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=10.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=10000")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    @staticmethod
    def _enabled(connection: sqlite3.Connection) -> bool:
        row = connection.execute(
            "SELECT value FROM v4_memory_meta WHERE key='enabled'"
        ).fetchone()
        return bool(row and row["value"] == "1")

    @property
    def enabled(self) -> bool:
        with self._connection() as connection:
            return self._enabled(connection)

    def set_enabled(self, enabled: bool, *, confirmation: str) -> None:
        if type(enabled) is not bool:
            raise MemoryStoreError("Memory enabled flag must be a boolean.")
        expected = "ENABLE MEMORY" if enabled else "DISABLE MEMORY"
        if confirmation != expected:
            raise MemoryStoreError(f"Type {expected!r} to change the memory setting.")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE v4_memory_meta SET value=? WHERE key='enabled'",
                ("1" if enabled else "0",),
            )

    def _require_enabled(self, connection: sqlite3.Connection) -> None:
        if not self._enabled(connection):
            raise MemoryStoreError("Memory is disabled. Enable it explicitly before using notes.")

    @staticmethod
    def _validate_note(content: str) -> str:
        if not isinstance(content, str):
            raise MemoryStoreError("Memory note must be text.")
        note = content.strip()
        if not note or len(note) > _MAX_NOTE_CHARS:
            raise MemoryStoreError(f"Memory note must contain 1–{_MAX_NOTE_CHARS} characters.")
        if any(ord(char) < 32 and char not in "\n\t" for char in note):
            raise MemoryStoreError("Memory note contains unsupported control characters.")
        if any(pattern.search(note) for pattern in _SECRET_PATTERNS):
            raise MemoryStoreError("This note resembles a credential or secret and was not stored.")
        return note

    def remember(self, content: str) -> int:
        note = self._validate_note(content)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_enabled(connection)
            cursor = connection.execute(
                "INSERT INTO v4_memory_notes(content,created_at) VALUES(?,?)",
                (note, self._now()),
            )
            return int(cursor.lastrowid)

    def search(self, query: str, *, limit: int = 5) -> tuple[MemoryNote, ...]:
        if not isinstance(query, str) or not query.strip() or len(query) > _MAX_QUERY_CHARS:
            raise MemoryStoreError(f"Search query must contain 1–{_MAX_QUERY_CHARS} characters.")
        if type(limit) is not int or not 1 <= limit <= _MAX_RESULTS:
            raise MemoryStoreError(f"Search limit must be between 1 and {_MAX_RESULTS}.")
        terms = re.findall(r"[\w-]{2,}", query, flags=re.UNICODE)[:20]
        if not terms:
            raise MemoryStoreError("Search query needs at least one word with two characters.")
        match_query = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
        with self._connection() as connection:
            self._require_enabled(connection)
            try:
                rows = connection.execute(
                    """
                    SELECT n.note_id,
                           snippet(v4_memory_fts, 0, '‹', '›', '…', 12) AS excerpt,
                           n.created_at
                    FROM v4_memory_fts
                    JOIN v4_memory_notes AS n ON n.note_id=v4_memory_fts.rowid
                    WHERE v4_memory_fts MATCH ?
                    ORDER BY bm25(v4_memory_fts), n.note_id DESC
                    LIMIT ?
                    """,
                    (match_query, limit),
                ).fetchall()
            except sqlite3.OperationalError:
                raise MemoryStoreError("Memory search could not be completed.") from None
            return tuple(
                MemoryNote(int(row["note_id"]), str(row["excerpt"]), str(row["created_at"]))
                for row in rows
            )

    def forget(self, note_id: int) -> bool:
        if type(note_id) is not int or note_id < 1:
            raise MemoryStoreError("Memory note ID must be a positive integer.")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_enabled(connection)
            cursor = connection.execute(
                "DELETE FROM v4_memory_notes WHERE note_id=?", (note_id,)
            )
            return cursor.rowcount == 1

    def clear(self, *, confirmation: str) -> int:
        if confirmation != "DELETE ALL MEMORY":
            raise MemoryStoreError("Type 'DELETE ALL MEMORY' to erase all saved notes.")
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._require_enabled(connection)
            cursor = connection.execute("DELETE FROM v4_memory_notes")
            return max(0, int(cursor.rowcount))
