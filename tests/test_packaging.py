"""Packaging/CI parity: what the code imports must be declared, and a dev setup must be self-sufficient."""
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# import name -> distribution name, where they differ (pywin32 ships several top-level modules)
IMPORT_TO_DIST = {
    # bpy is supplied by Blender only when its embedded Python runs this script.
    "cv2": "opencv-python-headless", "PIL": "pillow", "faster_whisper": "faster-whisper", "silero_vad": "silero-vad",
    "win32gui": "pywin32", "win32api": "pywin32", "win32con": "pywin32", "win32com": "pywin32",
    "win32process": "pywin32", "win32security": "pywin32", "pythoncom": "pywin32", "pywintypes": "pywin32",
    "pptx": "python-pptx",
}


def normalise(name: str) -> str:
    return re.split(r"[<>=!~\[; ]", name.strip())[0].lower().replace("_", "-")


def declared(file: str, seen=None) -> set:
    seen = seen or set()
    if file in seen:
        return set()
    seen.add(file)
    names = set()
    for line in (ROOT / file).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("-r "):
            names |= declared(line[3:].strip(), seen)
        else:
            names.add(normalise(line))
    return names


def python_sources(*, include_tests: bool = False):
    excluded = {".git", ".venv", "venv", "__pycache__"}
    for path in sorted(ROOT.rglob("*.py")):
        relative = path.relative_to(ROOT)
        if any(part in excluded for part in relative.parts):
            continue
        if not include_tests and relative.parts and relative.parts[0] == "tests":
            continue
        yield path


def third_party_imports(*, include_tests: bool = False) -> dict:
    local = {p.stem for p in ROOT.glob("*.py")}
    local |= {
        p.name for p in ROOT.iterdir()
        if p.is_dir() and (p / "__init__.py").is_file()
    }
    found = {}
    for path in python_sources(include_tests=include_tests):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                modules = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules = [node.module]
            else:
                continue
            for module in modules:
                top = module.split(".")[0]
                if top not in sys.stdlib_module_names and top not in local and top != "bpy":
                    found.setdefault(top, set()).add(path.name)
    return found


def test_every_third_party_import_is_declared_in_some_requirements_file():
    available = declared("requirements-dev.txt") | declared("requirements-voice.txt")
    missing = {m: sorted(files) for m, files in third_party_imports(include_tests=True).items()
               if normalise(IMPORT_TO_DIST.get(m, m)) not in available}
    assert not missing, f"imported but not declared: {missing}"


def test_core_runtime_imports_are_in_the_core_requirements_not_only_in_voice_or_dev():
    core = declared("requirements.txt")
    voice_only = {"faster_whisper", "silero_vad", "sounddevice", "torch"}
    missing = {m for m in third_party_imports()
               if m not in voice_only and normalise(IMPORT_TO_DIST.get(m, m)) not in core}
    assert not missing, f"needed at runtime but missing from requirements.txt: {sorted(missing)}"


def test_keyring_is_a_core_dependency():
    assert "keyring" in declared("requirements.txt")


def test_dev_requirements_pull_in_the_runtime_requirements():
    lines = [l.strip() for l in (ROOT / "requirements-dev.txt").read_text(encoding="utf-8").splitlines()]
    assert "-r requirements.txt" in lines and any(l.startswith("pytest") for l in lines)
    assert "keyring" in declared("requirements-dev.txt") and "numpy" in declared("requirements-dev.txt")


def test_windows_only_packages_that_break_other_platforms_are_marked():
    text = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    pywin32 = [l for l in text.splitlines() if l.startswith("pywin32")]
    assert pywin32 and all("sys_platform" in l for l in pywin32)


def test_ci_runs_on_windows_for_the_v4_branch_and_prints_skip_reasons():
    workflow = (ROOT / ".github" / "workflows" / "windows-tests.yml").read_text(encoding="utf-8")
    assert "windows-latest" in workflow and '"v4-*"' in workflow
    assert "-r requirements-dev.txt" in workflow and "pytest -q -rs" in workflow
