"""Build a low-poly game character in Blender from a vetted, parameter-only script.

Skyfall never asks a model to write Blender code. It runs ONE shipped script
(blender_scripts/build_character.py) in a separate background Blender process, with
PYTHON*/BLENDER_USER_*/BLENDER_SYSTEM_* variables removed and the output folder as working directory.
validate_script() is a tripwire that refuses any edit of the shipped script that goes beyond the exact
API surface it needs; it is NOT a sandbox. The script receives only sanitised parameters and writes a
.blend, a .glb (game-ready) and a preview PNG into a fresh folder.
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
ALLOWED_OPS = frozenset({
    "bpy.ops.object.select_all", "bpy.ops.object.delete", "bpy.ops.mesh.primitive_cube_add",
    "bpy.ops.mesh.primitive_uv_sphere_add", "bpy.ops.mesh.primitive_cylinder_add",
    "bpy.ops.mesh.primitive_cone_add", "bpy.ops.wm.save_as_mainfile",
    "bpy.ops.export_scene.gltf", "bpy.ops.render.render",
})
_WINDOWS_CANDIDATES = (r"%ProgramFiles(x86)%\Steam\steamapps\common\Blender\blender.exe",)
_PNG_SIZE = (800, 800)

# --- Validator allow-lists -------------------------------------------------------------------
# These describe EXACTLY the Python/bpy surface build_character.py uses. Anything else is refused.
# This is a tripwire against edits to the bundled script, NOT a Python sandbox (see README).
MAX_SCRIPT_BYTES = 64 * 1024
ALLOWED_MODULES = frozenset({"bpy", "json", "math", "sys", "base64"})
ALLOWED_MODULE_ATTRS = frozenset({("json", "loads"), ("math", "radians"), ("sys", "argv"), ("base64", "b64decode")})
ALLOWED_BUILTINS = frozenset({"Exception", "max", "min", "tuple"})
ALLOWED_NODE_TYPES = frozenset({
    "Add", "Assign", "Attribute", "BinOp", "Break", "Call", "Compare", "Constant", "Dict", "Eq", "ExceptHandler",
    "Expr", "For", "FunctionDef", "GeneratorExp", "If", "Import", "In", "IsNot", "Load", "Module", "Mult", "Name",
    "Pass", "Return", "Store", "Subscript", "Try", "Tuple", "USub", "UnaryOp", "alias", "arg", "arguments",
    "comprehension", "keyword",
})
ALLOWED_ATTRIBUTES = frozenset({
    "active_object", "append", "argv", "b64decode", "camera", "cameras", "collection", "color", "color_type",
    "constraints", "context", "data", "decode", "default_value", "delete", "diffuse_color", "display", "engine",
    "export_scene", "file_format", "filepath", "get", "gltf", "image_settings", "index", "inputs", "light", "lights",
    "link", "loads", "location", "materials", "mesh", "name", "new", "node_tree", "nodes", "object", "objects", "ops",
    "parent", "primitive_cone_add", "primitive_cube_add", "primitive_cylinder_add", "primitive_uv_sphere_add",
    "radians", "render", "resolution_percentage", "resolution_x", "resolution_y", "rotation_euler",
    "save_as_mainfile", "scale", "scene", "select_all", "shading", "target", "track_axis", "up_axis", "use_nodes",
    "wm", "world", "worlds",
})
BPY_DATA_COLLECTIONS = ("materials", "objects", "cameras", "lights", "worlds")
BPY_PREFIXES = ("bpy.context.scene", "bpy.context.active_object") + tuple(f"bpy.data.{n}" for n in BPY_DATA_COLLECTIONS)
FILE_PARAMS_FOR_OPS = frozenset({"blend_path", "glb_path"})
FILE_PARAM_FOR_RENDER = "preview_path"


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return ""


def _reject(message: str):
    raise CreatorError(f"Blender script {message}.")


def _defined_names(tree) -> set:
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.FunctionDef):
            names.add(node.name)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
    return names


def _is_param_ref(node, allowed_keys) -> bool:
    return (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "P"
            and isinstance(node.slice, ast.Constant) and node.slice.value in allowed_keys)


def _bpy_chain_allowed(dotted: str) -> bool:
    return dotted in ALLOWED_OPS or any(dotted == p or dotted.startswith(p + ".") for p in BPY_PREFIXES)


def _check_name(node, parents, defined):
    if node.id.startswith("__"):
        _reject(f"uses a blocked name: {node.id}")
    if node.id in ALLOWED_MODULES:
        parent = parents.get(node)
        if isinstance(node.ctx, ast.Store) or not (isinstance(parent, ast.Attribute) and parent.value is node):
            _reject(f"uses the module '{node.id}' as a value (aliasing is not allowed)")
    elif isinstance(node.ctx, ast.Load) and node.id not in defined and node.id not in ALLOWED_BUILTINS:
        _reject(f"uses an unknown or blocked name: {node.id}")


def _check_attribute(node, parents):
    if node.attr.startswith("__"):
        _reject(f"uses a blocked attribute: {node.attr}")
    if node.attr not in ALLOWED_ATTRIBUTES:
        _reject(f"uses a blocked API: .{node.attr}")
    base = node.value
    if isinstance(base, ast.Name) and base.id in ALLOWED_MODULES - {"bpy"}:
        if (base.id, node.attr) not in ALLOWED_MODULE_ATTRS:
            _reject(f"uses a blocked API: {base.id}.{node.attr}")
    if isinstance(base, ast.Name) and base.id == "bpy":
        top = node
        while isinstance(parents.get(top), ast.Attribute) and parents[top].value is top:
            top = parents[top]
        dotted = _dotted(top)
        if not _bpy_chain_allowed(dotted):
            _reject(f"uses a blocked API: {dotted}")


def _check_call(node, defined):
    func = node.func
    dispatch = (isinstance(func, ast.Subscript) and isinstance(func.value, ast.Name)
                and func.value.id in defined and func.value.id not in ALLOWED_MODULES)
    if not (isinstance(func, (ast.Name, ast.Attribute)) or dispatch):
        _reject("calls something that is not a plain function, a method, or the script's own dispatch table")
    for keyword in node.keywords:
        if keyword.arg is None:
            _reject("uses **kwargs")
        if keyword.arg == "filepath" and not _is_param_ref(keyword.value, FILE_PARAMS_FOR_OPS):
            _reject("passes a file path that does not come from the sanitised parameters")
    if not isinstance(func, ast.Attribute):
        return
    receiver, first = func.value, (node.args[0] if node.args else None)
    if func.attr == "new":
        trusted = _dotted(receiver) in {f"bpy.data.{n}" for n in BPY_DATA_COLLECTIONS}
        constraint = (isinstance(receiver, ast.Attribute) and receiver.attr == "constraints"
                      and isinstance(first, ast.Constant) and first.value == "TRACK_TO")
        if not (trusted or constraint):
            _reject("calls .new() on something other than the allowed Blender data collections")
    elif func.attr == "get":
        if not (isinstance(receiver, ast.Attribute) and receiver.attr == "nodes"
                and isinstance(first, ast.Constant) and first.value == "Principled BSDF"):
            _reject("calls .get() on something other than the Principled BSDF node")
    elif func.attr == "link":
        if not ast.unparse(receiver).endswith("collection.objects"):
            _reject("links something other than objects into the scene collection")


def validate_script(source: str) -> None:
    """Refuse any script that uses more than the exact Python/bpy surface the bundled builder needs.

    This is an integrity tripwire for the shipped file, NOT a sandbox: Blender runs with your user's
    privileges, and a determined attacker who can edit this repository can also edit this validator.
    """
    if len(source.encode("utf-8")) > MAX_SCRIPT_BYTES:
        _reject("is unexpectedly large")
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise CreatorError(f"The Blender script is not valid Python ({exc.msg}).") from exc
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    defined = _defined_names(tree)
    for node in ast.walk(tree):
        kind = type(node).__name__
        if kind not in ALLOWED_NODE_TYPES:
            _reject(f"uses a blocked Python construct: {kind}")
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in ALLOWED_MODULES or alias.asname:
                    _reject(f"imports a blocked module: {alias.name}" + (" (aliases are not allowed)" if alias.asname else ""))
        elif isinstance(node, ast.Name):
            _check_name(node, parents, defined)
        elif isinstance(node, ast.Attribute):
            _check_attribute(node, parents)
        elif isinstance(node, ast.Call):
            _check_call(node, defined)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute) and target.attr == "filepath":
                    if not _is_param_ref(node.value, {FILE_PARAM_FOR_RENDER}):
                        _reject("sets a render path that does not come from the sanitised parameters")


def _blender_env() -> dict:
    """Environment for Blender: drop variables that can make it load Python code from elsewhere."""
    blocked = ("PYTHON", "BLENDER_USER", "BLENDER_SYSTEM")
    return {k: v for k, v in os.environ.items() if not k.upper().startswith(blocked)}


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
        [blender, "--background", "--factory-startup", "--disable-autoexec", "--python-exit-code", "1",
         "--python", str(script_copy), "--", encoded],
        timeout=600, stop_check=stop_check, cwd=str(folder), env=_blender_env(),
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
