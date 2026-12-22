"""Explicitly approved import of local media/documents into a task workspace."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
import re
from typing import Any

from safety import is_unc_or_device_path

from ..contracts import OutputSpec, ParamSpec, RiskLevel, SideEffect, SkillSpec, ValueType
from ..workspace import WorkspaceError
from .base import ExecutionContext, SkillRuntimeRegistry


_ALLOWED_EXTENSIONS = frozenset({
    ".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi",
    ".mp3", ".wav", ".m4a", ".flac", ".aac", ".ogg",
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif",
    ".pdf", ".docx", ".xlsx", ".pptx", ".txt", ".md", ".csv", ".json",
})
_BLOCKED_PATH_PARTS = frozenset({
    "appdata", "windows", "system32", "program files", "program files (x86)",
    ".ssh", ".aws", ".azure", ".gnupg", "credentials", "cookies",
    "login data", "local state", "id_rsa", "id_ed25519", ".env",
    "password", "secret", "token", "private key", "wallet",
})


class ImportSkillError(ValueError):
    """A local file did not meet the explicit-import policy."""


def import_skill_specs() -> tuple[SkillSpec, ...]:
    return (
        SkillSpec(
            name="workspace_import_file",
            version=1,
            description=(
                "Copy one explicitly approved local media, image, PDF, Office, "
                "or text file into the task workspace. Returns a typed artifact "
                "that downstream creator skills can consume using ParamRef."
            ),
            params=(
                ParamSpec("source_path", ValueType.STRING, max_length=4096, sensitive=True),
                ParamSpec("filename", ValueType.STRING, required=False, max_length=120),
            ),
            outputs=(
                OutputSpec("artifact", ValueType.ARTIFACT, sensitive=True),
                OutputSpec("size_bytes", ValueType.INTEGER, sensitive=True),
            ),
            base_risk=RiskLevel.L3_EXPLICIT,
            side_effect=SideEffect.WORKSPACE_WRITE,
            idempotent=False,
            reads_untrusted=True,
            timeout_s=600,
        ),
    )


def _safe_filename(source: Path, supplied: Any) -> str:
    name = source.name if supplied is None or supplied == "" else supplied
    if not isinstance(name, str) or not name.strip() or len(name) > 120:
        raise ImportSkillError("Import filename must be 1–120 characters.")
    if name in {".", ".."} or "/" in name or "\\" in name or ":" in name:
        raise ImportSkillError("Import filename must be a plain filename, not a path.")
    candidate = Path(name)
    suffix = candidate.suffix.casefold()
    if suffix not in _ALLOWED_EXTENSIONS:
        raise ImportSkillError("This file type is not supported for import.")
    if suffix != source.suffix.casefold():
        raise ImportSkillError("Import filename must retain the source file extension.")
    stem = re.sub(r"[^A-Za-z0-9_-]+", "-", candidate.stem).strip("-_")
    if not stem:
        stem = "imported-file"
    return f"{stem[:80]}{suffix}"


def _validate_source_path(raw: Any) -> Path:
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 4096:
        raise ImportSkillError("Source path must be non-empty absolute path text.")
    if is_unc_or_device_path(raw):
        raise ImportSkillError("Network, UNC and device paths cannot be imported.")
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        raise ImportSkillError("Source path must be absolute.")
    parts = {part.casefold() for part in candidate.parts}
    if parts & _BLOCKED_PATH_PARTS:
        raise ImportSkillError("Import from protected system or credential locations is prohibited.")
    if candidate.suffix.casefold() not in _ALLOWED_EXTENSIONS:
        raise ImportSkillError("This file type is not supported for import.")
    if any(token in candidate.name.casefold() for token in _BLOCKED_PATH_PARTS):
        raise ImportSkillError("Files with credential-like names cannot be imported.")
    return candidate


def _execute_import(context: ExecutionContext, params: Mapping[str, Any]) -> Mapping[str, Any]:
    context.check_cancelled()
    source = _validate_source_path(params.get("source_path"))
    filename = _safe_filename(source, params.get("filename"))
    relative = f"imports/{context.node_id}/{filename}"
    artifact = context.workspace.import_file(
        source, relative, max_bytes=context.workspace.max_artifact_bytes,
    )
    context.check_cancelled()
    return {"artifact": artifact.relative_path, "size_bytes": artifact.size_bytes}


def _verify_import(
    context: ExecutionContext,
    _params: Mapping[str, Any],
    outputs: Mapping[str, Any],
) -> bool:
    relative = outputs.get("artifact")
    size = outputs.get("size_bytes")
    if not isinstance(relative, str) or type(size) is not int or size < 1:
        return False
    try:
        artifact = context.workspace.describe(relative)
    except WorkspaceError:
        return False
    return artifact.size_bytes == size


def register_import_skill(runtime: SkillRuntimeRegistry) -> None:
    runtime.register(
        "workspace_import_file", 1,
        execute=_execute_import,
        verify=_verify_import,
    )


__all__ = ["ImportSkillError", "import_skill_specs", "register_import_skill"]
