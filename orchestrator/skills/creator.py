"""Safe offline HTML creator skills for the V4 task workspace.

These adapters deliberately use the existing escaped, CSP-restricted HTML
builders. They do not launch a browser, read arbitrary files, execute a process,
or write outside the task workspace.
"""
from __future__ import annotations

import re
from typing import Any, Mapping

from creator_html import build_page, build_thumbnail_html

from ..contracts import OutputSpec, ParamSpec, RiskLevel, SideEffect, SkillSpec, ValueType
from ..workspace import WorkspaceError
from .base import ExecutionContext, SkillRuntimeRegistry


_MAX_HTML_BYTES = 2 * 1024 * 1024


def creator_skill_specs() -> tuple[SkillSpec, ...]:
    """Return the static HTML skill contracts to register before registry.freeze()."""
    return (
        SkillSpec(
            name="creator_html_page",
            version=1,
            description="Create a static landing, portfolio, or links page in the task workspace.",
            params=(
                ParamSpec("template", ValueType.STRING, choices=("landing", "portfolio", "links")),
                ParamSpec("title", ValueType.STRING, max_length=80),
                ParamSpec("tagline", ValueType.STRING, required=False, max_length=140),
                ParamSpec("accent", ValueType.STRING, required=False, max_length=7),
            ),
            outputs=(OutputSpec("artifact", ValueType.ARTIFACT),),
            base_risk=RiskLevel.L2_CONFIRM,
            side_effect=SideEffect.WORKSPACE_WRITE,
            idempotent=False,
            timeout_s=15,
        ),
        SkillSpec(
            name="creator_thumbnail_html",
            version=1,
            description="Create a static 1280x720 thumbnail layout as CSP-restricted HTML.",
            params=(
                ParamSpec("title", ValueType.STRING, max_length=80),
                ParamSpec("tagline", ValueType.STRING, required=False, max_length=100),
                ParamSpec("accent", ValueType.STRING, required=False, max_length=7),
            ),
            outputs=(OutputSpec("artifact", ValueType.ARTIFACT),),
            base_risk=RiskLevel.L2_CONFIRM,
            side_effect=SideEffect.WORKSPACE_WRITE,
            idempotent=False,
            timeout_s=15,
        ),
    )


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")[:48] or "output"


def _write_html(ctx: ExecutionContext, title: str, content: str) -> Mapping[str, Any]:
    ctx.check_cancelled()
    relative_path = f"creator/{ctx.node_id}/{_slug(title)}.html"
    artifact = ctx.workspace.write_bytes(relative_path, content.encode("utf-8"))
    return {"artifact": artifact.relative_path}


def _execute_page(ctx: ExecutionContext, params: Mapping[str, Any]) -> Mapping[str, Any]:
    content = build_page(
        str(params["template"]),
        str(params["title"]),
        str(params.get("tagline", "")),
        str(params.get("accent", "#ff3b30")),
    )
    return _write_html(ctx, str(params["title"]), content)


def _execute_thumbnail(ctx: ExecutionContext, params: Mapping[str, Any]) -> Mapping[str, Any]:
    content = build_thumbnail_html(
        str(params["title"]),
        str(params.get("tagline", "")),
        str(params.get("accent", "#ff3b30")),
    )
    return _write_html(ctx, str(params["title"]), content)


def _verify_html(
    ctx: ExecutionContext,
    _params: Mapping[str, Any],
    outputs: Mapping[str, Any],
) -> bool:
    relative_path = outputs.get("artifact")
    if not isinstance(relative_path, str):
        return False
    try:
        content = ctx.workspace.read_bytes(relative_path, max_bytes=_MAX_HTML_BYTES).decode("utf-8")
    except (OSError, UnicodeError, WorkspaceError):
        return False
    lowered = content.casefold()
    return (
        content.startswith("<!doctype html>")
        and "</html>" in lowered
        and "content-security-policy" in lowered
        and "default-src 'none'" in lowered
        and "<script" not in lowered
    )


def register_creator_skill_bindings(runtime: SkillRuntimeRegistry) -> None:
    """Bind the trusted implementations after contracts are registered and frozen."""
    runtime.register(
        "creator_html_page", 1, execute=_execute_page, verify=_verify_html,
    )
    runtime.register(
        "creator_thumbnail_html", 1, execute=_execute_thumbnail, verify=_verify_html,
    )
