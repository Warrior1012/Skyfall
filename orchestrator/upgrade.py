"""Crash-safe SQLite backup and verification helpers for upgrades."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import os
import sqlite3
import uuid


class UpgradeSafetyError(RuntimeError):
    """An upgrade cannot safely proceed because the database is not protected."""


def verify_sqlite_database(path: str | os.PathLike) -> bool:
    """Return true when an existing SQLite database passes PRAGMA quick_check."""
    database = Path(path).expanduser().absolute()
    if not database.exists():
        return True
    if database.is_symlink() or not database.is_file():
        raise UpgradeSafetyError("Database path must be a regular, non-symlink file.")
    try:
        connection = sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True, timeout=5.0)
        try:
            row = connection.execute("PRAGMA quick_check").fetchone()
            return bool(row and row[0] == "ok")
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise UpgradeSafetyError(
            f"Existing database could not be verified ({type(exc).__name__})."
        ) from None


def backup_sqlite_database(
    path: str | os.PathLike,
    *,
    backup_dir: str | os.PathLike | None = None,
    keep: int = 5,
) -> Path | None:
    """Make and verify an online SQLite backup before schema migrations.

    The SQLite backup API handles live WAL databases. The temporary backup is
    verified before it is atomically promoted; older backups are pruned only
    after the new backup has passed integrity checking.
    """
    if isinstance(keep, bool) or not isinstance(keep, int) or keep < 1:
        raise ValueError("keep must be a positive integer.")
    source = Path(path).expanduser().absolute()
    if not source.exists():
        return None
    if source.is_symlink() or not source.is_file():
        raise UpgradeSafetyError("Database path must be a regular, non-symlink file.")

    destination_dir = Path(backup_dir).expanduser().absolute() if backup_dir else source.parent / "backups"
    destination_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    destination = destination_dir / f"skyfall-preupgrade-{timestamp}.sqlite3"
    temporary = destination_dir / f".{destination.name}.{uuid.uuid4().hex}.tmp"

    source_connection = None
    target_connection = None
    try:
        source_connection = sqlite3.connect(str(source), timeout=10.0)
        source_connection.execute("PRAGMA query_only=ON")
        target_connection = sqlite3.connect(str(temporary), timeout=10.0)
        source_connection.backup(target_connection)
        check = target_connection.execute("PRAGMA quick_check").fetchone()
        if not check or check[0] != "ok":
            raise UpgradeSafetyError("SQLite backup failed its integrity check.")
        target_connection.close()
        target_connection = None
        source_connection.close()
        source_connection = None
        os.replace(temporary, destination)
        try:
            os.chmod(destination, 0o600)
        except OSError:
            # Windows access is governed by the per-user LocalAppData ACL.
            pass
    except UpgradeSafetyError:
        raise
    except Exception as exc:
        raise UpgradeSafetyError(
            f"Pre-upgrade database backup failed ({type(exc).__name__})."
        ) from None
    finally:
        if target_connection is not None:
            target_connection.close()
        if source_connection is not None:
            source_connection.close()
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass

    backups = sorted(
        destination_dir.glob("skyfall-preupgrade-*.sqlite3"),
        key=lambda item: item.stat().st_mtime_ns,
        reverse=True,
    )
    for old in backups[keep:]:
        try:
            old.unlink()
        except OSError:
            # Retaining extra backups is safer than failing after a successful backup.
            pass
    return destination


__all__ = ["UpgradeSafetyError", "backup_sqlite_database", "verify_sqlite_database"]
