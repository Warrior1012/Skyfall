"""Allow-listed Windows tools for Skydive-Lite V1.1. No arbitrary shell execution."""
from difflib import get_close_matches
import os
from pathlib import Path
import shutil
from urllib.parse import urlparse
import webbrowser
from safety import SafetyError, has_executable_extension, is_unc_or_device_path

KNOWN_APPS = {
    "notepad": "notepad.exe",
    "calculator": "calc.exe",
    "paint": "mspaint.exe",
    "file explorer": "explorer.exe",
    "explorer": "explorer.exe",
    "task manager": "taskmgr.exe",
}

SKIP_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "__pycache__",
    "$recycle.bin", "system volume information",
})


class ToolError(RuntimeError):
    pass


def _resolve_system_app(exe_name: str) -> str:
    sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidates = [
        Path(sys_root) / "System32" / exe_name,
        Path(sys_root) / exe_name,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    resolved = shutil.which(exe_name)
    if resolved:
        return resolved
    raise ToolError(f"Could not locate {exe_name} in System32 or PATH.")


def open_app(name: str) -> str:
    key = (name or "").strip().casefold()
    if key not in KNOWN_APPS:
        matches = get_close_matches(key, KNOWN_APPS.keys(), n=3, cutoff=0.55)
        hint = f" Known apps: {', '.join(matches)}." if matches else ""
        raise ToolError("App is not in the V1 allow-list." + hint)
    exe_path = _resolve_system_app(KNOWN_APPS[key])
    os.startfile(exe_path)
    return f"Opened {key}."


def open_path(target: str, expected_kind: str = None, allow_executable: bool = False) -> str:
    raw = (target or "").strip()
    if not raw:
        raise ToolError("Path cannot be empty.")

    # Check UNC / device paths BEFORE exists()/resolve() to prevent SMB/NTLM leaks.
    if is_unc_or_device_path(raw):
        raise SafetyError("E_SEC_03", "UNC and device paths are blocked.")

    if has_executable_extension(raw) and not allow_executable:
        raise SafetyError("E_SAFE_03", "Executable or script files require explicit L3 approval.")

    path = Path(raw).expanduser()
    if not path.exists():
        raise ToolError("That file or folder does not exist.")

    resolved = path.resolve()
    resolved_str = str(resolved)
    if is_unc_or_device_path(resolved_str):
        raise SafetyError("E_SEC_03", "Resolved target points to a blocked UNC/device path.")
    if has_executable_extension(resolved_str) and not allow_executable:
        raise SafetyError("E_SAFE_03", "Resolved target is an executable/script requiring explicit L3 approval.")

    if expected_kind == "folder" and not resolved.is_dir():
        raise ToolError("Target exists, but it is not a folder.")
    if expected_kind == "file" and not resolved.is_file():
        raise ToolError("Target exists, but it is not a file.")

    os.startfile(resolved_str)
    return f"Opened: {resolved}"


def open_url(url: str) -> str:
    raw = (url or "").strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise ToolError("Invalid URL.")
    try:
        parsed = urlparse(raw)
    except ValueError as exc:
        raise ToolError("Invalid URL.") from exc
    if parsed.scheme.casefold() not in {"http", "https"}:
        raise ToolError("Only http/https URLs are allowed.")
    if not parsed.netloc or parsed.username or parsed.password:
        raise ToolError("Only standard http/https URLs without embedded credentials are allowed.")
    webbrowser.open(raw, new=2)
    return "Opened URL in the default browser."


def search_files(target: str, roots=None, limit: int = 30, stop_check=None):
    query = (target or "").strip().casefold()
    if not query:
        raise ToolError("Search query cannot be empty.")
    capped_limit = max(1, min(int(limit), 100))
    roots = roots if roots is not None else [
        Path.home() / "Desktop",
        Path.home() / "Documents",
        Path.home() / "Downloads",
    ]
    results = []
    seen_count = 0

    def _ignore_os_error(_err):
        return None

    for root in roots:
        root_path = Path(root)
        try:
            if not root_path.exists():
                continue
        except (PermissionError, OSError):
            continue

        for dirpath, dirnames, filenames in os.walk(
            root_path, topdown=True, onerror=_ignore_os_error, followlinks=False
        ):
            if stop_check:
                stop_check()
            dirnames[:] = [
                d for d in dirnames if d.casefold() not in SKIP_DIRS
            ]
            # Match folder names too (mirrors previous rglob behavior safely).
            for dname in dirnames:
                seen_count += 1
                if stop_check and seen_count % 100 == 0:
                    stop_check()
                if query in dname.casefold():
                    results.append(str(Path(dirpath) / dname))
                    if len(results) >= capped_limit:
                        return results
            for fname in filenames:
                seen_count += 1
                if stop_check and seen_count % 100 == 0:
                    stop_check()
                if query in fname.casefold():
                    results.append(str(Path(dirpath) / fname))
                    if len(results) >= capped_limit:
                        return results
    return results
