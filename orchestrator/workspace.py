"""Task-scoped workspace with path confinement and atomic artifact writes.

This module is intentionally independent of the planner and executor. It validates
paths again at the filesystem boundary; planner-side path checks are not trusted.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import tempfile
import threading
from typing import Iterable


MIN_FREE_DISK_BYTES = 2 * 1024 ** 3
DEFAULT_WORKSPACE_QUOTA_BYTES = 512 * 1024 ** 2
DEFAULT_MAX_ARTIFACT_BYTES = 128 * 1024 ** 2
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_WINDOWS_RESERVED = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF


class WorkspaceError(RuntimeError):
    """Raised when a workspace operation violates confinement or quota rules."""


@dataclass(frozen=True)
class Artifact:
    relative_path: str
    absolute_path: Path
    size_bytes: int
    sha256: str


def _is_reparse_point(path: Path) -> bool:
    """Detect symlinks everywhere and NTFS reparse points on Windows."""
    try:
        if path.is_symlink():
            return True
        if os.name == "nt":
            get_attributes = ctypes.WinDLL("kernel32", use_last_error=True).GetFileAttributesW
            get_attributes.argtypes = (ctypes.c_wchar_p,)
            get_attributes.restype = ctypes.c_uint32
            attrs = get_attributes(str(path))
            if attrs in (_INVALID_FILE_ATTRIBUTES, -1):
                if path.exists():
                    raise WorkspaceError("Could not safely inspect an existing filesystem path.")
                return False
            return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)
        return False
    except (OSError, AttributeError):
        # Inability to inspect an existing path is a reason to fail closed.
        if path.exists():
            raise WorkspaceError("Could not safely inspect a workspace path component.")
        return False


def _check_no_reparse_components(path: Path) -> None:
    absolute = Path(os.path.abspath(path))
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current = current / part
        if (current.exists() or current.is_symlink()) and _is_reparse_point(current):
            raise WorkspaceError("Workspace paths may not contain symlinks or filesystem reparse points.")


def _relative_parts(value: str) -> tuple[str, ...]:
    if not isinstance(value, str) or not value or len(value) > 1024:
        raise WorkspaceError("Artifact path must be a non-empty relative path of at most 1024 characters.")
    if "\x00" in value or "\\" in value:
        raise WorkspaceError("Artifact path contains a prohibited character.")
    win = PureWindowsPath(value)
    posix = PurePosixPath(value)
    if win.is_absolute() or win.drive or posix.is_absolute():
        raise WorkspaceError("Absolute, drive-qualified and UNC paths are prohibited.")
    parts = posix.parts
    if not parts:
        raise WorkspaceError("Artifact path is empty.")
    for part in parts:
        if part in {"", ".", ".."} or part.endswith((".", " ")):
            raise WorkspaceError("Artifact path contains traversal or a non-portable component.")
        if ":" in part:
            raise WorkspaceError("NTFS alternate data streams are prohibited.")
        if part.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
            raise WorkspaceError("Windows device names are prohibited.")
    return parts


class Workspace:
    """One task's confined output area.

    Writes are staged in the destination directory, fsynced, and atomically linked
    into place. Existing outputs are never replaced unless overwrite=True is explicit.
    """

    def __init__(
        self,
        base_dir: str | os.PathLike,
        task_id: str,
        *,
        quota_bytes: int = DEFAULT_WORKSPACE_QUOTA_BYTES,
        max_artifact_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
        min_free_disk_bytes: int = MIN_FREE_DISK_BYTES,
        reuse_existing: bool = False,
    ):
        if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
            raise WorkspaceError("Task ID contains invalid characters.")
        for name, value in (
            ("quota_bytes", quota_bytes),
            ("max_artifact_bytes", max_artifact_bytes),
            ("min_free_disk_bytes", min_free_disk_bytes),
        ):
            if type(value) is not int or value < 0:
                raise WorkspaceError(f"{name} must be a non-negative integer.")
        if max_artifact_bytes == 0 or quota_bytes == 0:
            raise WorkspaceError("Workspace and artifact quotas must be positive.")
        raw_base = Path(base_dir).expanduser().absolute()
        _check_no_reparse_components(raw_base)
        raw_base.mkdir(parents=True, exist_ok=True)
        _check_no_reparse_components(raw_base)
        self.base_dir = raw_base.resolve(strict=True)
        self.root = self.base_dir / task_id
        if self.root.exists():
            _check_no_reparse_components(self.root)
            if not self.root.is_dir():
                raise WorkspaceError("Task workspace path is not a directory.")
            if not reuse_existing:
                raise WorkspaceError("Task workspace already exists; reuse must be explicit.")
        else:
            self.root.mkdir()
        _check_no_reparse_components(self.root)
        self.root = self.root.resolve(strict=True)
        self.quota_bytes = quota_bytes
        self.max_artifact_bytes = max_artifact_bytes
        self.min_free_disk_bytes = min_free_disk_bytes
        self._lock = threading.RLock()

    def safe_path(self, relative_path: str) -> Path:
        parts = _relative_parts(relative_path)
        candidate = self.root.joinpath(*parts)
        try:
            candidate.relative_to(self.root)
        except ValueError:
            raise WorkspaceError("Artifact path escapes its task workspace.") from None
        _check_no_reparse_components(candidate)
        return candidate

    def _used_bytes(self) -> int:
        total = 0
        for path in self.root.rglob("*"):
            if _is_reparse_point(path):
                raise WorkspaceError("Workspace contains a symlink or reparse point.")
            if path.is_file() and not path.name.startswith(".skyfall-tmp-"):
                total += path.stat().st_size
        return total

    def _check_capacity(self, additional_bytes: int, replacing_bytes: int = 0) -> None:
        if additional_bytes > self.max_artifact_bytes:
            raise WorkspaceError("Artifact exceeds the per-file size limit.")
        used = self._used_bytes()
        projected = used - replacing_bytes + additional_bytes
        if projected > self.quota_bytes:
            raise WorkspaceError("Task workspace quota would be exceeded.")
        try:
            free = shutil.disk_usage(self.root).free
        except OSError:
            raise WorkspaceError("Could not check free disk space.") from None
        # Replacements need a full temporary copy until atomic swap completes.
        required = self.min_free_disk_bytes + additional_bytes
        if free < required:
            raise WorkspaceError("Insufficient free disk space for a safe atomic write.")

    @staticmethod
    def _hash_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def write_bytes(self, relative_path: str, data: bytes, *, overwrite: bool = False) -> Artifact:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise WorkspaceError("Artifact content must be bytes.")
        content = bytes(data)
        if len(content) > self.max_artifact_bytes:
            raise WorkspaceError("Artifact exceeds the per-file size limit.")
        with self._lock:
            target = self.safe_path(relative_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            _check_no_reparse_components(target.parent)
            if target.exists() and not overwrite:
                raise WorkspaceError("Artifact already exists; overwriting requires explicit permission.")
            replacing = target.stat().st_size if target.is_file() and overwrite else 0
            self._check_capacity(len(content), replacing_bytes=replacing)
            fd, temporary_name = tempfile.mkstemp(prefix=".skyfall-tmp-", dir=str(target.parent))
            temporary = Path(temporary_name)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
                _check_no_reparse_components(target.parent)
                if overwrite:
                    if target.exists() and _is_reparse_point(target):
                        raise WorkspaceError("Refusing to replace a reparse-point target.")
                    os.replace(temporary, target)
                else:
                    # link() is an atomic no-clobber operation on the same volume.
                    # Do not fall back to a non-atomic overwrite-capable rename.
                    try:
                        os.link(temporary, target)
                    except FileExistsError:
                        raise WorkspaceError("Artifact appeared during the write; refusing to overwrite.") from None
                    temporary.unlink(missing_ok=True)
            except WorkspaceError:
                raise
            except OSError as exc:
                raise WorkspaceError(f"Atomic artifact write failed ({type(exc).__name__}).") from None
            finally:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
            if not target.is_file() or _is_reparse_point(target):
                raise WorkspaceError("Artifact verification failed after write.")
            size = target.stat().st_size
            if size != len(content):
                raise WorkspaceError("Artifact size verification failed after write.")
            return Artifact(
                relative_path="/".join(_relative_parts(relative_path)),
                absolute_path=target,
                size_bytes=size,
                sha256=self._hash_file(target),
            )

    def import_file(
        self,
        source_path: str | os.PathLike,
        relative_path: str,
        *,
        max_bytes: int | None = None,
    ) -> Artifact:
        """Stream one regular local file into the workspace without overwriting.

        The source is checked for network/device paths, symlinks and reparse
        points before and after opening. Copying is bounded, hashed while
        streaming, fsynced, and atomically linked into a new destination.
        """
        if not isinstance(source_path, (str, os.PathLike)):
            raise WorkspaceError("Import source must be a filesystem path.")
        raw_source = os.fspath(source_path)
        if not isinstance(raw_source, str) or not raw_source.strip() or len(raw_source) > 4096:
            raise WorkspaceError("Import source path must be non-empty text of at most 4096 characters.")
        # UNC and Win32 device namespaces are intentionally outside the import trust boundary.
        normalised_source = raw_source.replace("/", "\\")
        if normalised_source.startswith("\\\\") or raw_source.startswith("//"):
            raise WorkspaceError("Network, UNC and device paths cannot be imported.")
        if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1):
            raise WorkspaceError("max_bytes must be a positive integer.")
        limit = self.max_artifact_bytes if max_bytes is None else min(max_bytes, self.max_artifact_bytes)

        source = Path(raw_source).expanduser()
        if not source.is_absolute():
            raise WorkspaceError("Import source must be an absolute path.")
        try:
            _check_no_reparse_components(source)
            resolved_source = source.resolve(strict=True)
            _check_no_reparse_components(resolved_source)
            before = resolved_source.stat()
        except WorkspaceError:
            raise
        except (OSError, RuntimeError):
            raise WorkspaceError("Import source could not be safely resolved.") from None
        if not stat.S_ISREG(before.st_mode) or _is_reparse_point(resolved_source):
            raise WorkspaceError("Only regular non-reparse files can be imported.")
        if before.st_size < 1 or before.st_size > limit:
            raise WorkspaceError("Import source is empty or exceeds the configured file-size limit.")

        with self._lock:
            target = self.safe_path(relative_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            _check_no_reparse_components(target.parent)
            if target.exists():
                raise WorkspaceError("Artifact already exists; import never overwrites.")
            self._check_capacity(before.st_size)
            fd, temporary_name = tempfile.mkstemp(prefix=".skyfall-tmp-", dir=str(target.parent))
            temporary = Path(temporary_name)
            digest = hashlib.sha256()
            copied = 0
            try:
                # O_NOFOLLOW protects platforms that expose it; Windows receives
                # the pre/post reparse checks and identity/size/mtime comparison.
                flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                source_fd = os.open(str(resolved_source), flags)
                try:
                    opened = os.fstat(source_fd)
                    if not stat.S_ISREG(opened.st_mode):
                        raise WorkspaceError("Import source changed to a non-regular file.")
                    if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (
                        before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns
                    ):
                        raise WorkspaceError("Import source changed while being opened.")
                    with os.fdopen(fd, "wb") as destination, os.fdopen(source_fd, "rb") as origin:
                        fd = -1
                        source_fd = -1
                        while True:
                            chunk = origin.read(1024 * 1024)
                            if not chunk:
                                break
                            copied += len(chunk)
                            if copied > limit or copied > self.max_artifact_bytes:
                                raise WorkspaceError("Import source exceeded the configured size limit while copying.")
                            destination.write(chunk)
                            digest.update(chunk)
                        destination.flush()
                        os.fsync(destination.fileno())
                        after_open = os.fstat(origin.fileno())
                finally:
                    if source_fd >= 0:
                        os.close(source_fd)

                try:
                    after_path = resolved_source.stat()
                    _check_no_reparse_components(resolved_source)
                except (OSError, RuntimeError):
                    raise WorkspaceError("Import source changed or became inaccessible during copying.") from None
                identity_before = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                identity_after = (after_open.st_dev, after_open.st_ino, after_open.st_size, after_open.st_mtime_ns)
                path_after = (after_path.st_dev, after_path.st_ino, after_path.st_size, after_path.st_mtime_ns)
                if copied != before.st_size or identity_after != identity_before or path_after != identity_before:
                    raise WorkspaceError("Import source changed during copying; partial import discarded.")

                _check_no_reparse_components(target.parent)
                try:
                    os.link(temporary, target)
                except FileExistsError:
                    raise WorkspaceError("Artifact appeared during import; refusing to overwrite.") from None
                temporary.unlink(missing_ok=True)

                if not target.is_file() or _is_reparse_point(target):
                    raise WorkspaceError("Imported artifact failed post-write verification.")
                if target.stat().st_size != copied or self._hash_file(target) != digest.hexdigest():
                    raise WorkspaceError("Imported artifact hash or size verification failed.")
                return Artifact(
                    relative_path="/".join(_relative_parts(relative_path)),
                    absolute_path=target,
                    size_bytes=copied,
                    sha256=digest.hexdigest(),
                )
            except WorkspaceError:
                raise
            except OSError as exc:
                raise WorkspaceError(f"Atomic file import failed ({type(exc).__name__}).") from None
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def read_bytes(self, relative_path: str, *, max_bytes: int | None = None) -> bytes:
        target = self.safe_path(relative_path)
        if not target.is_file() or _is_reparse_point(target):
            raise WorkspaceError("Requested artifact does not exist as a regular file.")
        if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0):
            raise WorkspaceError("max_bytes must be a non-negative integer.")
        limit = self.max_artifact_bytes if max_bytes is None else min(max_bytes, self.max_artifact_bytes)
        if target.stat().st_size > limit:
            raise WorkspaceError("Artifact exceeds the read size limit.")
        _check_no_reparse_components(target)
        try:
            return target.read_bytes()
        except OSError:
            raise WorkspaceError("Could not read workspace artifact.") from None

    def describe(self, relative_path: str) -> Artifact:
        target = self.safe_path(relative_path)
        if not target.is_file() or _is_reparse_point(target):
            raise WorkspaceError("Requested artifact does not exist as a regular file.")
        return Artifact(
            relative_path="/".join(_relative_parts(relative_path)),
            absolute_path=target,
            size_bytes=target.stat().st_size,
            sha256=self._hash_file(target),
        )

    def list_artifacts(self) -> tuple[Artifact, ...]:
        artifacts = []
        for path in sorted(self.root.rglob("*")):
            if path.name.startswith(".skyfall-tmp-"):
                continue
            if _is_reparse_point(path):
                raise WorkspaceError("Workspace contains a symlink or reparse point.")
            if path.is_file():
                relative = path.relative_to(self.root).as_posix()
                artifacts.append(self.describe(relative))
        return tuple(artifacts)

    def delete_artifact(self, relative_path: str) -> None:
        with self._lock:
            target = self.safe_path(relative_path)
            if not target.exists():
                return
            if _is_reparse_point(target) or not target.is_file():
                raise WorkspaceError("Only regular files inside the task workspace can be deleted.")
            target.unlink()
