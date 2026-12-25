"""Offline native PowerPoint deck generation for Skyfall V4.

This skill accepts bounded structured text, uses fixed trusted layouts, writes
only into the task workspace, and never launches Office, a browser, or a process.
"""
from __future__ import annotations

from collections.abc import Mapping
from io import BytesIO
import re
from typing import Any

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Inches, Pt

from ..contracts import OutputSpec, ParamSpec, RiskLevel, SideEffect, SkillSpec, ValueType
from ..workspace import WorkspaceError
from .base import ExecutionContext, SkillRuntimeRegistry


MAX_DECK_SLIDES = 12
MAX_DECK_TEXT_CHARS = 12_000
MAX_PPTX_BYTES = 20 * 1024 * 1024
_FONT = "Aptos"

_THEMES = {
    "midnight": {
        "background": "101828", "surface": "1A2940", "surface_alt": "24364F",
        "text": "F7F9FC", "muted": "B7C4D6", "accent": "5EEAD4",
    },
    "paper": {
        "background": "F5F1E8", "surface": "FFFFFF", "surface_alt": "E9E1D4",
        "text": "202124", "muted": "62666B", "accent": "8F2437",
    },
    "ocean": {
        "background": "EFF6FA", "surface": "FFFFFF", "surface_alt": "DCEBF2",
        "text": "123047", "muted": "547184", "accent": "087E8B",
    },
}


class DeckSkillError(ValueError):
    """Presentation content is not compatible with the trusted deck schema."""


def deck_skill_specs() -> tuple[SkillSpec, ...]:
    return (
        SkillSpec(
            name="presentation_create",
            version=1,
            description="Create an offline editable PowerPoint deck from bounded structured text.",
            params=(
                ParamSpec("title", ValueType.STRING, max_length=100),
                ParamSpec("subtitle", ValueType.STRING, required=False, max_length=180),
                ParamSpec("slides", ValueType.JSON),
                ParamSpec("theme", ValueType.STRING, required=False, choices=tuple(_THEMES)),
            ),
            outputs=(
                OutputSpec("artifact", ValueType.ARTIFACT),
                OutputSpec("slide_count", ValueType.INTEGER),
            ),
            base_risk=RiskLevel.L2_CONFIRM,
            side_effect=SideEffect.WORKSPACE_WRITE,
            idempotent=False,
            timeout_s=45,
        ),
    )


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _plain(child) for key, child in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(child) for child in value]
    return value


def _text(value: Any, field: str, *, maximum: int, required: bool = True) -> str:
    if not isinstance(value, str):
        if not required and value is None:
            return ""
        raise DeckSkillError(f"{field} must be text.")
    cleaned = value.strip()
    if required and not cleaned:
        raise DeckSkillError(f"{field} cannot be empty.")
    if len(cleaned) > maximum:
        raise DeckSkillError(f"{field} exceeds {maximum} characters.")
    if any(ord(char) < 32 and char not in "\n\t" for char in cleaned):
        raise DeckSkillError(f"{field} contains unsupported control characters.")
    return cleaned


def _bullets(value: Any, field: str, *, maximum_items: int, maximum_chars: int) -> list[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= maximum_items:
        raise DeckSkillError(f"{field} must contain between 1 and {maximum_items} bullet items.")
    return [
        _text(item, f"{field}[{index}]", maximum=maximum_chars)
        for index, item in enumerate(value)
    ]


def _normalise_slides(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_DECK_SLIDES:
        raise DeckSkillError(f"slides must contain between 1 and {MAX_DECK_SLIDES} content slides.")
    normalised: list[dict[str, Any]] = []
    total_chars = 0
    for index, entry in enumerate(raw, start=1):
        if not isinstance(entry, Mapping):
            raise DeckSkillError(f"Slide {index} must be an object.")
        slide = dict(entry)
        kind = slide.get("kind", "bullets")
        if not isinstance(kind, str):
            raise DeckSkillError(f"Slide {index} kind must be text.")
        kind = kind.casefold()

        if kind == "bullets":
            allowed = {"kind", "title", "bullets"}
            if set(slide) - allowed or not {"title", "bullets"} <= set(slide):
                raise DeckSkillError(f"Slide {index} bullets layout requires only title and bullets.")
            result = {
                "kind": kind,
                "title": _text(slide["title"], f"Slide {index} title", maximum=90),
                "bullets": _bullets(slide["bullets"], f"Slide {index} bullets", maximum_items=5, maximum_chars=190),
            }
        elif kind == "two_column":
            allowed = {"kind", "title", "left_heading", "left_bullets", "right_heading", "right_bullets"}
            required = {"title", "left_heading", "left_bullets", "right_heading", "right_bullets"}
            if set(slide) - allowed or not required <= set(slide):
                raise DeckSkillError(f"Slide {index} two_column layout has missing or unknown fields.")
            result = {
                "kind": kind,
                "title": _text(slide["title"], f"Slide {index} title", maximum=90),
                "left_heading": _text(slide["left_heading"], f"Slide {index} left heading", maximum=50),
                "left_bullets": _bullets(slide["left_bullets"], f"Slide {index} left bullets", maximum_items=4, maximum_chars=130),
                "right_heading": _text(slide["right_heading"], f"Slide {index} right heading", maximum=50),
                "right_bullets": _bullets(slide["right_bullets"], f"Slide {index} right bullets", maximum_items=4, maximum_chars=130),
            }
        elif kind == "quote":
            allowed = {"kind", "quote", "attribution"}
            if set(slide) - allowed or "quote" not in slide:
                raise DeckSkillError(f"Slide {index} quote layout requires quote and optional attribution.")
            result = {
                "kind": kind,
                "quote": _text(slide["quote"], f"Slide {index} quote", maximum=420),
                "attribution": _text(slide.get("attribution", ""), f"Slide {index} attribution", maximum=100, required=False),
            }
        elif kind == "section":
            allowed = {"kind", "title", "subtitle"}
            if set(slide) - allowed or "title" not in slide:
                raise DeckSkillError(f"Slide {index} section layout requires title and optional subtitle.")
            result = {
                "kind": kind,
                "title": _text(slide["title"], f"Slide {index} title", maximum=90),
                "subtitle": _text(slide.get("subtitle", ""), f"Slide {index} subtitle", maximum=180, required=False),
            }
        elif kind == "closing":
            allowed = {"kind", "title", "bullets"}
            if set(slide) - allowed or "title" not in slide:
                raise DeckSkillError(f"Slide {index} closing layout requires title and optional bullets.")
            values = slide.get("bullets", [])
            if not isinstance(values, list) or len(values) > 3:
                raise DeckSkillError(f"Slide {index} closing bullets may contain at most 3 items.")
            result = {
                "kind": kind,
                "title": _text(slide["title"], f"Slide {index} title", maximum=90),
                "bullets": [
                    _text(item, f"Slide {index} closing bullet {n}", maximum=160)
                    for n, item in enumerate(values, start=1)
                ],
            }
        else:
            raise DeckSkillError(f"Slide {index} uses unsupported layout '{kind}'.")

        total_chars += sum(len(value) for value in result.values() if isinstance(value, str))
        for field_value in result.values():
            if isinstance(field_value, list):
                total_chars += sum(len(item) for item in field_value)
        if total_chars > MAX_DECK_TEXT_CHARS:
            raise DeckSkillError("Presentation text exceeds the 12,000-character total limit.")
        normalised.append(result)
    return normalised


def _rgb(value: str) -> RGBColor:
    return RGBColor.from_string(value)


def _background(slide, colour: str) -> None:
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = _rgb(colour)


def _rect(slide, x: float, y: float, width: float, height: float, colour: str, *, rounded: bool = False):
    shape_type = MSO_SHAPE.ROUNDED_RECTANGLE if rounded else MSO_SHAPE.RECTANGLE
    shape = slide.shapes.add_shape(shape_type, Inches(x), Inches(y), Inches(width), Inches(height))
    shape.fill.solid()
    shape.fill.fore_color.rgb = _rgb(colour)
    shape.line.fill.background()
    if rounded:
        shape.adjustments[0] = 0.08
    return shape


def _text_box(
    slide, text: str, x: float, y: float, width: float, height: float,
    *, size: float, colour: str, bold: bool = False, align=None,
):
    shape = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(width), Inches(height))
    frame = shape.text_frame
    frame.clear()
    frame.word_wrap = True
    frame.margin_left = Inches(0.02)
    frame.margin_right = Inches(0.02)
    frame.margin_top = Inches(0.01)
    frame.margin_bottom = Inches(0.01)
    frame.vertical_anchor = MSO_ANCHOR.MIDDLE
    paragraph = frame.paragraphs[0]
    paragraph.text = text
    if align is not None:
        paragraph.alignment = align
    font = paragraph.font
    font.name = _FONT
    font.size = Pt(size)
    font.bold = bold
    font.color.rgb = _rgb(colour)
    return shape


def _footer(slide, theme: Mapping[str, str], page: int) -> None:
    _rect(slide, 0.72, 7.02, 11.88, 0.012, theme["surface_alt"])
    _text_box(slide, "SKYFALL  /  PRESENTATION", 0.78, 7.06, 4.5, 0.22,
              size=8, colour=theme["muted"])
    _text_box(slide, f"{page:02d}", 11.95, 7.04, 0.55, 0.24,
              size=9, colour=theme["muted"], align=PP_ALIGN.RIGHT)


def _new_slide(prs: Presentation, theme: Mapping[str, str]):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    _background(slide, theme["background"])
    return slide


def _cover(prs, theme, title: str, subtitle: str) -> None:
    slide = _new_slide(prs, theme)
    _rect(slide, 0.78, 0.85, 0.12, 5.68, theme["accent"])
    _text_box(slide, "SKYFALL  /  WORKSPACE ARTIFACT", 1.25, 1.25, 9.8, 0.45,
              size=11, colour=theme["accent"], bold=True)
    _text_box(slide, title, 1.2, 2.05, 10.9, 2.15,
              size=38 if len(title) < 48 else 31, colour=theme["text"], bold=True)
    if subtitle:
        _text_box(slide, subtitle, 1.25, 4.52, 10.2, 0.95,
                  size=19, colour=theme["muted"])
    _rect(slide, 1.25, 6.20, 2.1, 0.045, theme["accent"])
    _footer(slide, theme, 1)


def _slide_heading(slide, theme, title: str, page: int) -> None:
    _text_box(slide, "INSIGHT  /  " + f"{page - 1:02d}", 0.82, 0.45, 4.3, 0.28,
              size=9, colour=theme["accent"], bold=True)
    _text_box(slide, title, 0.80, 0.90, 11.6, 0.90,
              size=27 if len(title) < 54 else 23, colour=theme["text"], bold=True)
    _rect(slide, 0.83, 1.88, 0.92, 0.055, theme["accent"])


def _bullet_rows(slide, theme, items: list[str], *, x: float, y: float, width: float,
                 row_height: float, font_size: float, dot_size: float = 0.095) -> None:
    for index, item in enumerate(items):
        top = y + index * row_height
        dot = slide.shapes.add_shape(
            MSO_SHAPE.OVAL, Inches(x), Inches(top + 0.18), Inches(dot_size), Inches(dot_size)
        )
        dot.fill.solid()
        dot.fill.fore_color.rgb = _rgb(theme["accent"])
        dot.line.fill.background()
        _text_box(slide, item, x + 0.28, top, width - 0.28, row_height - 0.06,
                  size=font_size, colour=theme["text"])


def _render_bullets(prs, theme, data, page):
    slide = _new_slide(prs, theme)
    _slide_heading(slide, theme, data["title"], page)
    _bullet_rows(slide, theme, data["bullets"], x=1.00, y=2.25, width=11.0,
                 row_height=0.86, font_size=17.5)
    _footer(slide, theme, page)


def _render_two_column(prs, theme, data, page):
    slide = _new_slide(prs, theme)
    _slide_heading(slide, theme, data["title"], page)
    panel_y, panel_h, panel_w = 2.25, 4.35, 5.62
    for x, heading, bullets in (
        (0.82, data["left_heading"], data["left_bullets"]),
        (6.88, data["right_heading"], data["right_bullets"]),
    ):
        _rect(slide, x, panel_y, panel_w, panel_h, theme["surface"], rounded=True)
        _text_box(slide, heading, x + 0.34, panel_y + 0.28, panel_w - 0.68, 0.52,
                  size=18, colour=theme["accent"], bold=True)
        _bullet_rows(slide, theme, bullets, x=x + 0.38, y=panel_y + 1.05,
                     width=panel_w - 0.72, row_height=0.78, font_size=14.2, dot_size=0.08)
    _footer(slide, theme, page)


def _render_quote(prs, theme, data, page):
    slide = _new_slide(prs, theme)
    _rect(slide, 0.9, 1.25, 11.55, 4.95, theme["surface"], rounded=True)
    _text_box(slide, "“", 1.45, 1.50, 1.0, 1.0, size=64, colour=theme["accent"], bold=True)
    _text_box(slide, data["quote"], 1.62, 2.45, 10.0, 2.55,
              size=25 if len(data["quote"]) < 220 else 20, colour=theme["text"], bold=True)
    if data["attribution"]:
        _text_box(slide, data["attribution"], 1.68, 5.30, 9.8, 0.48,
                  size=13, colour=theme["muted"])
    _footer(slide, theme, page)


def _render_section(prs, theme, data, page):
    slide = _new_slide(prs, theme)
    _rect(slide, 0.84, 1.12, 0.12, 5.32, theme["accent"])
    _text_box(slide, "SECTION", 1.35, 2.08, 6.0, 0.35,
              size=11, colour=theme["accent"], bold=True)
    _text_box(slide, data["title"], 1.30, 2.72, 10.7, 1.4,
              size=36 if len(data["title"]) < 42 else 29, colour=theme["text"], bold=True)
    if data["subtitle"]:
        _text_box(slide, data["subtitle"], 1.35, 4.38, 9.8, 0.95,
                  size=18, colour=theme["muted"])
    _footer(slide, theme, page)


def _render_closing(prs, theme, data, page):
    slide = _new_slide(prs, theme)
    _rect(slide, 0.82, 1.0, 11.65, 5.6, theme["surface"], rounded=True)
    _text_box(slide, data["title"], 1.35, 1.65, 10.2, 1.25,
              size=34 if len(data["title"]) < 44 else 28, colour=theme["text"], bold=True)
    if data["bullets"]:
        _bullet_rows(slide, theme, data["bullets"], x=1.55, y=3.25, width=9.8,
                     row_height=0.72, font_size=16)
    _footer(slide, theme, page)


def _build_presentation(title: str, subtitle: str, slides: list[dict[str, Any]], theme_name: str) -> bytes:
    theme = _THEMES[theme_name]
    prs = Presentation()
    prs.slide_width = Inches(13.333333)
    prs.slide_height = Inches(7.5)
    prs.core_properties.title = title
    prs.core_properties.subject = subtitle
    prs.core_properties.author = "Skyfall"
    prs.core_properties.keywords = "Skyfall, editable, offline presentation"
    prs.core_properties.comments = "Generated locally by Skyfall V4."
    _cover(prs, theme, title, subtitle)
    renderers = {
        "bullets": _render_bullets,
        "two_column": _render_two_column,
        "quote": _render_quote,
        "section": _render_section,
        "closing": _render_closing,
    }
    for page, data in enumerate(slides, start=2):
        renderers[data["kind"]](prs, theme, data, page)
    output = BytesIO()
    prs.save(output)
    content = output.getvalue()
    if not content or len(content) > MAX_PPTX_BYTES:
        raise DeckSkillError("Generated PowerPoint exceeds the 20 MiB artifact limit.")
    return content


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")[:48] or "presentation"


def _execute(ctx: ExecutionContext, params: Mapping[str, Any]) -> Mapping[str, Any]:
    title = _text(params["title"], "Presentation title", maximum=100)
    subtitle = _text(params.get("subtitle", ""), "Presentation subtitle", maximum=180, required=False)
    theme = params.get("theme", "midnight")
    if theme not in _THEMES:
        raise DeckSkillError("Presentation theme is not supported.")
    slides = _normalise_slides(_plain(params["slides"]))
    ctx.check_cancelled()
    content = _build_presentation(title, subtitle, slides, theme)
    ctx.check_cancelled()
    relative_path = f"presentations/{ctx.node_id}/{_slug(title)}.pptx"
    artifact = ctx.workspace.write_bytes(relative_path, content)
    return {"artifact": artifact.relative_path, "slide_count": len(slides) + 1}


def _verify(ctx: ExecutionContext, params: Mapping[str, Any], outputs: Mapping[str, Any]) -> bool:
    path = outputs.get("artifact")
    if not isinstance(path, str) or type(outputs.get("slide_count")) is not int:
        return False
    try:
        data = ctx.workspace.read_bytes(path, max_bytes=MAX_PPTX_BYTES)
        if not data.startswith(b"PK"):
            return False
        presentation = Presentation(BytesIO(data))
        expected = len(_normalise_slides(_plain(params["slides"]))) + 1
        return (
            len(presentation.slides) == expected == outputs["slide_count"]
            and abs(presentation.slide_width / presentation.slide_height - 16 / 9) < 0.001
        )
    except Exception:
        return False


def register_deck_skill_bindings(runtime: SkillRuntimeRegistry) -> None:
    runtime.register("presentation_create", 1, execute=_execute, verify=_verify)
