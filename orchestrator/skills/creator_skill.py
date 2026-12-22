"""Thin V4 adapters over the existing V3 creator pipeline.

All output paths are scoped into the active task workspace. V3 CLI callers keep
the original global creator directory because no V4 scope is active.
"""
from __future__ import annotations

from pathlib import Path
import shutil
from typing import Any, Mapping

import creator
import creator_common

from ..contracts import (
    OutputSpec, ParamSpec, RiskLevel, SideEffect, SkillSpec, ValueType,
)
from .base import ExecutionContext, SkillBindingError, SkillRuntimeRegistry


class CreatorSkillError(RuntimeError):
    """A creator adapter failed or produced an unverifiable artifact."""


def build_creator_skill_specs() -> tuple[SkillSpec, ...]:
    """Return versioned contracts for the safe V3 creator actions."""
    source = ParamSpec("source", ValueType.ARTIFACT, description="Existing media file inside the task workspace.")
    video_specs = [
        SkillSpec(
            "creator_video_info", 1, "Inspect video metadata.",
            params=(source,), outputs=(OutputSpec("summary", ValueType.STRING, taint_from_params=("source",)),),
            base_risk=RiskLevel.L3_EXPLICIT, side_effect=SideEffect.PROCESS_EXEC,
            idempotent=True, reads_untrusted=True, timeout_s=120,
        ),
        SkillSpec(
            "creator_video_trim", 1, "Trim a video into a new workspace artifact.",
            params=(source, ParamSpec("start", ValueType.STRING), ParamSpec("end", ValueType.STRING)),
            outputs=(OutputSpec("artifact", ValueType.ARTIFACT, taint_from_params=("source",)),
                     OutputSpec("summary", ValueType.STRING)),
            base_risk=RiskLevel.L3_EXPLICIT, side_effect=SideEffect.PROCESS_EXEC,
            idempotent=False, reads_untrusted=True, timeout_s=900,
        ),
        SkillSpec(
            "creator_video_audio", 1, "Extract audio from a video.",
            params=(source,),
            outputs=(OutputSpec("artifact", ValueType.ARTIFACT, taint_from_params=("source",)),
                     OutputSpec("summary", ValueType.STRING)),
            base_risk=RiskLevel.L3_EXPLICIT, side_effect=SideEffect.PROCESS_EXEC,
            idempotent=False, reads_untrusted=True, timeout_s=900,
        ),
        SkillSpec(
            "creator_video_vertical", 1, "Create a vertical 1080 by 1920 video.",
            params=(source,),
            outputs=(OutputSpec("artifact", ValueType.ARTIFACT, taint_from_params=("source",)),
                     OutputSpec("summary", ValueType.STRING)),
            base_risk=RiskLevel.L3_EXPLICIT, side_effect=SideEffect.PROCESS_EXEC,
            idempotent=False, reads_untrusted=True, timeout_s=1800,
        ),
        SkillSpec(
            "creator_video_compress", 1, "Compress a video into a new artifact.",
            params=(source,),
            outputs=(OutputSpec("artifact", ValueType.ARTIFACT, taint_from_params=("source",)),
                     OutputSpec("summary", ValueType.STRING)),
            base_risk=RiskLevel.L3_EXPLICIT, side_effect=SideEffect.PROCESS_EXEC,
            idempotent=False, reads_untrusted=True, timeout_s=1800,
        ),
        SkillSpec(
            "creator_video_frame", 1, "Extract a still frame from a video.",
            params=(source, ParamSpec("at", ValueType.STRING)),
            outputs=(OutputSpec("artifact", ValueType.ARTIFACT, taint_from_params=("source",)),
                     OutputSpec("summary", ValueType.STRING)),
            base_risk=RiskLevel.L3_EXPLICIT, side_effect=SideEffect.PROCESS_EXEC,
            idempotent=False, reads_untrusted=True, timeout_s=300,
        ),
    ]
    return tuple(video_specs) + (
        SkillSpec(
            "creator_html_page", 1, "Generate an offline HTML page.",
            params=(
                ParamSpec("template", ValueType.STRING, choices=("landing", "portfolio", "links")),
                ParamSpec("title", ValueType.STRING, max_length=120),
                ParamSpec("tagline", ValueType.STRING, required=False, max_length=240),
                ParamSpec("accent", ValueType.STRING, required=False, max_length=7),
            ),
            outputs=(OutputSpec("artifact", ValueType.ARTIFACT), OutputSpec("summary", ValueType.STRING)),
            base_risk=RiskLevel.L2_CONFIRM, side_effect=SideEffect.WORKSPACE_WRITE,
            idempotent=False, timeout_s=30,
        ),
        SkillSpec(
            "creator_thumbnail", 1, "Render a 1280 by 720 thumbnail locally.",
            params=(
                ParamSpec("title", ValueType.STRING, max_length=120),
                ParamSpec("tagline", ValueType.STRING, required=False, max_length=240),
                ParamSpec("accent", ValueType.STRING, required=False, max_length=7),
                ParamSpec("image", ValueType.PATH, required=False),
            ),
            outputs=(OutputSpec("artifact", ValueType.ARTIFACT), OutputSpec("summary", ValueType.STRING)),
            base_risk=RiskLevel.L3_EXPLICIT, side_effect=SideEffect.PROCESS_EXEC,
            idempotent=False, timeout_s=180,
        ),
        SkillSpec(
            "creator_blender_character", 1, "Create a Blender character and export model files.",
            params=(
                ParamSpec("template", ValueType.STRING, choices=("robot", "hero", "creature")),
                ParamSpec("name", ValueType.STRING, required=False, max_length=30),
                ParamSpec("color", ValueType.STRING, required=False, max_length=20),
            ),
            outputs=(
                OutputSpec("blend", ValueType.ARTIFACT),
                OutputSpec("glb", ValueType.ARTIFACT),
                OutputSpec("preview", ValueType.ARTIFACT),
                OutputSpec("summary", ValueType.STRING),
            ),
            base_risk=RiskLevel.L3_EXPLICIT, side_effect=SideEffect.PROCESS_EXEC,
            idempotent=False, timeout_s=900,
        ),
    )


def _relative_artifact(context: ExecutionContext, path: str | Path) -> str:
    try:
        absolute = Path(path).resolve(strict=True)
        relative = absolute.relative_to(context.workspace.root.resolve(strict=True)).as_posix()
        context.workspace.describe(relative)
        return relative
    except Exception:
        raise CreatorSkillError("Creator output was not a valid file inside the task workspace.") from None



def _new_creator_artifacts(context: ExecutionContext, before: set[str]):
    return tuple(
        artifact for artifact in context.workspace.list_artifacts()
        if artifact.relative_path.startswith("creator/") and artifact.relative_path not in before
    )


def _cleanup_creator_artifacts(context: ExecutionContext, before: set[str]) -> None:
    try:
        for artifact in _new_creator_artifacts(context, before):
            context.workspace.delete_artifact(artifact.relative_path)
    except Exception:
        # Cleanup failure must not mask the original failure. The recovery and
        # workspace audit can surface remaining files to the caller.
        pass


def _preflight_disk_space(context: ExecutionContext, action: str, args: Mapping[str, Any]) -> None:
    estimate = 8 * 1024 * 1024
    source_text = args.get("path") or args.get("image")
    if source_text:
        try:
            source_size = Path(source_text).stat().st_size
        except OSError:
            raise CreatorSkillError("Creator input file is not accessible.") from None
        if action in {"video_trim", "video_vertical", "video_compress"}:
            estimate = max(estimate, source_size * 2)
        elif action in {"video_audio", "video_info"}:
            estimate = max(estimate, source_size)
        else:
            estimate = max(estimate, min(source_size * 2, 256 * 1024 * 1024))
    elif action == "blender_character":
        estimate = 256 * 1024 * 1024
    try:
        free = shutil.disk_usage(context.workspace.root).free
    except OSError:
        raise CreatorSkillError("Could not verify free disk space for creator output.") from None
    required = context.workspace.min_free_disk_bytes + estimate
    if free < required:
        raise CreatorSkillError("Insufficient free disk space for this creator operation.")

def _run_creator(
    context: ExecutionContext,
    action: str,
    args: Mapping[str, Any],
    *,
    output_keys: tuple[str, ...],
    folder_outputs: bool = False,
) -> dict[str, Any]:
    context.check_cancelled()
    root = context.workspace.safe_path("creator")
    root.mkdir(parents=True, exist_ok=True)
    _preflight_disk_space(context, action, args)
    before = {artifact.relative_path for artifact in context.workspace.list_artifacts()}
    try:
        with creator_common.scoped_creator_root(root, strict_executables=True):
            result = creator.run(action, dict(args), stop_check=context.check_cancelled, opener=lambda _path: None)
        context.check_cancelled()
        new_artifacts = _new_creator_artifacts(context, before)
        total = sum(item.size_bytes for item in context.workspace.list_artifacts())
        if any(item.size_bytes > context.workspace.max_artifact_bytes for item in new_artifacts):
            raise CreatorSkillError("Creator output exceeds the task workspace per-artifact limit.")
        if total > context.workspace.quota_bytes:
            raise CreatorSkillError("Creator output exceeds the task workspace quota.")
    except Exception as exc:
        _cleanup_creator_artifacts(context, before)
        if isinstance(exc, CreatorSkillError):
            raise
        if type(exc).__name__ in {"SafetyError", "CreatorError"}:
            raise CreatorSkillError(str(exc)) from None
        raise CreatorSkillError(f"Creator action failed ({type(exc).__name__}).") from None
    if not isinstance(result, Mapping) or result.get("verification") != "passed":
        raise CreatorSkillError("Creator tool did not verify its output.")
    details = result.get("details")
    if not isinstance(details, Mapping):
        raise CreatorSkillError("Creator tool returned incomplete artifact metadata.")
    outputs: dict[str, Any] = {"summary": str(result.get("result", ""))[:4000]}
    if output_keys == ("summary",):
        return outputs
    if folder_outputs:
        folder = Path(str(details.get("folder", "")))
        expected = {".blend": "blend", ".glb": "glb", ".png": "preview"}
        candidates = {}
        try:
            for path in folder.iterdir():
                if path.suffix.casefold() in expected and path.is_file():
                    candidates[expected[path.suffix.casefold()]] = path
        except OSError:
            raise CreatorSkillError("Blender output folder is unavailable.") from None
        artifact_keys = set(output_keys) - {"summary"}
        if set(candidates) != artifact_keys:
            raise CreatorSkillError("Blender did not produce all required model artifacts.")
        for key in output_keys:
            if key == "summary":
                continue
            outputs[key] = _relative_artifact(context, candidates[key])
    else:
        output = details.get("output")
        if not isinstance(output, str) or not output:
            raise CreatorSkillError("Creator tool did not return an output file.")
        outputs[output_keys[0]] = _relative_artifact(context, output)
    return outputs


def _verify_outputs(context: ExecutionContext, _params: Mapping[str, Any], outputs: Mapping[str, Any]) -> bool:
    try:
        for key, value in outputs.items():
            if key == "summary":
                continue
            context.workspace.describe(value)
        return True
    except Exception:
        return False


def register_creator_skills(runtime: SkillRuntimeRegistry) -> tuple[str, ...]:
    """Register only the V3 creator adapters represented by the supplied contract registry."""
    if not isinstance(runtime, SkillRuntimeRegistry) or runtime.frozen:
        raise SkillBindingError("A mutable SkillRuntimeRegistry is required for creator registration.")
    names = tuple(spec.name for spec in build_creator_skill_specs())
    for name in names:
        spec = runtime.contract_registry.get(name)
        if spec.version != 1:
            raise SkillBindingError(f"Unsupported creator skill contract version for {name}.")

    actions = {
        "creator_video_info": ("video_info", ("summary",), False),
        "creator_video_trim": ("video_trim", ("artifact", "summary"), False),
        "creator_video_audio": ("video_audio", ("artifact", "summary"), False),
        "creator_video_vertical": ("video_vertical", ("artifact", "summary"), False),
        "creator_video_compress": ("video_compress", ("artifact", "summary"), False),
        "creator_video_frame": ("video_frame", ("artifact", "summary"), False),
        "creator_html_page": ("html_page", ("artifact", "summary"), False),
        "creator_thumbnail": ("make_thumbnail", ("artifact", "summary"), False),
        "creator_blender_character": ("blender_character", ("blend", "glb", "preview", "summary"), True),
    }

    def handler(skill_name: str, action: str, output_keys: tuple[str, ...], folder_outputs: bool):
        def execute(context: ExecutionContext, params: Mapping[str, Any]):
            args = dict(params)
            if "source" in args:
                args["path"] = str(context.workspace.describe(args.pop("source")).absolute_path)
            if "image" in args:
                args["image"] = str(context.workspace.safe_path(args["image"]))
            if action == "blender_character":
                args["open"] = False
            if action == "html_page":
                args["preview"] = False
            return _run_creator(
                context, action, args, output_keys=output_keys, folder_outputs=folder_outputs,
            )
        return execute

    for name, (action, output_keys, folder_outputs) in actions.items():
        runtime.register(
            name, 1,
            execute=handler(name, action, output_keys, folder_outputs),
            verify=_verify_outputs,
        )
    return names
