"""Build a low-poly game character in Blender from a vetted, parameter-only script.

Skyfall never asks a model to write Blender code. It runs ONE shipped script
(blender_scripts/build_character.py) in a separate background Blender process. The script is
statically validated before every run, receives only sanitised parameters, and writes a .blend,
a .glb (game-ready) and a preview PNG into a fresh folder.
"""
from __future__ import annotations

import ast
import base64
import json
import os
import re
from datetime import datetime
from pathlib import Path

from creator_common import (
    CreatorError, find_executable, hex_to_rgb, output_dir, parse_color, png_dimensions,
    run_bounded, safe_stem,
)

SCRIPT_PATH = Path(__file__).resolve().parent / "blender_scripts" / "build_character.py"
TEMPLATES = ("robot", "hero", "creature")
DEFAULT_COLORS = {"robot": "#1e88e5", "hero": "#c62828", "creature": "#43a047"}
ALLOWED_IMPORTS = frozenset({"bpy", "json", "math", "sys", "base64"})
ALLOWED_OPS = frozenset({
    "bpy.ops.object.select_all", "bpy.ops.object.delete", "bpy.ops.mesh.primitive_cube_add",
    "bpy.ops.mesh.primitive_uv_sphere_add", "bpy.ops.mesh.primitive_cylinder_add",
    "bpy.ops.mesh.primitive_cone_add", "bpy.ops.wm.save_as_mainfile",
    "bpy.ops.export_scene.gltf", "bpy.ops.render.render",
})
FORBIDDEN_NAMES = frozenset({
    "eval", "exec", "compile", "__import__", "open", "input", "globals", "locals", "getattr",
    "setattr", "delattr", "vars", "breakpoint", "exit", "quit",
})
FORBIDDEN_BPY_ROOTS = frozenset({"app", "utils", "path", "types"})
_WINDOWS_CANDIDATES = (r"%ProgramFiles(x86)%\Steam\steamapps\common\Blender\blender.exe",)
_PNG_SIZE = (800, 800)


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return ""


def validate_script(source: str) -> None:
    """Reject any script that does more than build geometry and write the three output files."""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise CreatorError(f"The Blender script is not valid Python ({exc.msg}).") from exc
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] not in ALLOWED_IMPORTS:
                    raise CreatorError(f"Blender script imports a blocked module: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] not in ALLOWED_IMPORTS:
                raise CreatorError(f"Blender script imports a blocked module: {node.module}")
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_NAMES or (node.id.startswith("__") and node.id != "__name__"):
                raise CreatorError(f"Blender script uses a blocked name: {node.id}")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__"):
                raise CreatorError(f"Blender script uses a blocked attribute: {node.attr}")
            dotted = _dotted(node)
            if dotted.startswith("bpy.") and dotted.split(".")[1] in FORBIDDEN_BPY_ROOTS:
                raise CreatorError(f"Blender script uses a blocked API: {dotted}")
        elif isinstance(node, ast.Call):
            dotted = _dotted(node.func)
            if dotted.startswith("bpy.ops.") and dotted not in ALLOWED_OPS:
                raise CreatorError(f"Blender script calls a blocked operator: {dotted}")


def find_blender() -> str:
    found = find_executable("SKYFALL_BLENDER", ("blender",), _WINDOWS_CANDIDATES)
    if found:
        return found
    versions = []
    for base in filter(None, (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432"))):
        for candidate in (Path(base) / "Blender Foundation").glob("Blender */blender.exe"):
            numbers = tuple(int(n) for n in re.findall(r"\d+", candidate.parent.name))
            versions.append((numbers, str(candidate)))
    if versions:
        return max(versions)[1]
    raise CreatorError("Blender was not found. Install it from blender.org, or set SKYFALL_BLENDER to blender.exe.")


def _check_outputs(blend: Path, glb: Path, png: Path):
    problems = []
    if not blend.exists() or blend.stat().st_size == 0:
        problems.append("the .blend file")
    if not glb.exists() or glb.stat().st_size < 20 or glb.read_bytes()[:4] != b"glTF":
        problems.append("the .glb model")
    if not png.exists() or png_dimensions(png) != _PNG_SIZE:
        problems.append("the preview image")
    return problems


def build_character(args: dict, *, stop_check=None, opener=None) -> dict:
    template = str(args.get("template", "")).casefold()
    if template not in TEMPLATES:
        raise CreatorError(f"Unknown character. Choose one of: {', '.join(TEMPLATES)}.")
    name = safe_stem(args.get("name") or template.title(), default=template.title(), limit=30)
    color = parse_color(args.get("color", ""), DEFAULT_COLORS[template])
    blender = find_blender()
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    validate_script(source)

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = output_dir("blender") / f"{name}_{stamp}"
    counter = 1
    while folder.exists():
        counter += 1
        folder = output_dir("blender") / f"{name}_{stamp}_{counter}"
    folder.mkdir(parents=True)
    script_copy = folder / "build_character.py"
    script_copy.write_text(source, encoding="utf-8")
    blend, glb, png = folder / f"{name}.blend", folder / f"{name}.glb", folder / f"{name}_preview.png"
    params = {
        "template": template, "name": name, "blend_path": str(blend), "glb_path": str(glb),
        "preview_path": str(png), "color": [round(c / 255, 4) for c in hex_to_rgb(color)],
    }
    encoded = base64.b64encode(json.dumps(params).encode("utf-8")).decode("ascii")
    code, err = run_bounded(
        [blender, "--background", "--factory-startup", "--python-exit-code", "1",
         "--python", str(script_copy), "--", encoded],
        timeout=600, stop_check=stop_check,
    )
    problems = _check_outputs(blend, glb, png)
    if code != 0 and problems:
        last = (err.strip().splitlines() or ["unknown error"])[-1][:160]
        raise CreatorError(f"Blender exited with an error ({last}).")
    if opener and blend.exists():
        opener(str(blend))
    verification = "passed" if not problems else "failed"
    note = "" if not problems else f" Missing or invalid: {', '.join(problems)}."
    return {
        "result": f"Built the {template} character '{name}' in {color}.{note}\nFolder: {folder}\n"
                  f"Model for games: {glb.name}   Blender file: {blend.name}   Preview: {png.name}",
        "verification": verification,
        "details": {"template": template, "color": color, "folder": str(folder), "problems": problems},
    }
