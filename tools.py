"""Safe Windows application and filesystem tools for Skyfall V2."""
from pathlib import Path
import os
import re
import shutil
from urllib.parse import urlparse
import webbrowser

from safety import SafetyError, has_executable_extension, is_unc_or_device_path

KNOWN_APPS = {
    "notepad": "notepad.exe", "calculator": "calc.exe", "paint": "mspaint.exe",
    "file explorer": "explorer.exe", "explorer": "explorer.exe", "task manager": "taskmgr.exe",
    "chrome": "chrome.exe", "google chrome": "chrome.exe",
    "microsoft edge": "msedge.exe", "edge": "msedge.exe", "firefox": "firefox.exe",
    "vs code": "code.exe", "vscode": "code.exe", "visual studio code": "code.exe",
    "discord": "Discord.exe", "spotify": "Spotify.exe", "blender": "blender.exe",
}
RESTRICTED_APPS = frozenset({
    "cmd", "command prompt", "command prompt (admin)", "cmd.exe",
    "powershell", "windows powershell", "powershell ise", "windows powershell ise",
    "powershell 7", "pwsh", "windows terminal", "windows terminal (admin)", "terminal",
    "registry editor", "registry editor (admin)", "regedit", "regedit.exe",
    "diskpart", "disk management", "computer management", "wscript", "cscript",
    "mshta", "rundll32", "regsvr32", "schtasks", "taskkill", "shutdown", "bcdedit", "wmic",
})
SKIP_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "__pycache__", "$recycle.bin",
    "system volume information", "appdata", "windows", "program files", "program files (x86)",
})
APP_INSTALL_PATHS = {
    "chrome.exe": (
        ("PROGRAMFILES", "Google", "Chrome", "Application", "chrome.exe"),
        ("PROGRAMFILES(X86)", "Google", "Chrome", "Application", "chrome.exe"),
        ("LOCALAPPDATA", "Google", "Chrome", "Application", "chrome.exe"),
    ),
    "msedge.exe": (
        ("PROGRAMFILES(X86)", "Microsoft", "Edge", "Application", "msedge.exe"),
        ("PROGRAMFILES", "Microsoft", "Edge", "Application", "msedge.exe"),
    ),
    "firefox.exe": (
        ("PROGRAMFILES", "Mozilla Firefox", "firefox.exe"),
        ("PROGRAMFILES(X86)", "Mozilla Firefox", "firefox.exe"),
    ),
    "code.exe": (
        ("LOCALAPPDATA", "Programs", "Microsoft VS Code", "Code.exe"),
        ("PROGRAMFILES", "Microsoft VS Code", "Code.exe"),
    ),
    "spotify.exe": (
        ("LOCALAPPDATA", "Microsoft", "WindowsApps", "Spotify.exe"),
        ("PROGRAMFILES", "Spotify", "Spotify.exe"),
    ),
    "blender.exe": (("PROGRAMFILES", "Blender Foundation", "Blender", "blender.exe"),),
}


class ToolError(RuntimeError):
    pass

class SelectionCancelled(ToolError):
    """Raised when the user explicitly cancels a choice."""


class AmbiguousPathError(ToolError):
    """Raised when a name resolves to multiple safe folder candidates."""

    def __init__(self, name: str, matches):
        self.name = name
        self.matches = tuple(str(Path(item)) for item in matches)
        choices = "\n".join(f"  [{index}] {path}" for index, path in enumerate(self.matches, 1))
        super().__init__(f"More than one folder named '{name}' was found. Choose one:\n{choices}")


def _normalize_name(value: str) -> str:
    cleaned = (value or "").strip().strip('"').strip("'").casefold()
    if cleaned.endswith(".exe"):
        cleaned = cleaned[:-4]
    return re.sub(r"\s+", " ", cleaned)


def _resolve_system_app(exe_name: str) -> str:
    sys_root = os.environ.get("SystemRoot") or r"C:\Windows"
    for candidate in (Path(sys_root) / "System32" / exe_name, Path(sys_root) / exe_name):
        if candidate.is_file():
            return str(candidate)
    resolved = shutil.which(exe_name)
    if resolved:
        return resolved
    raise ToolError(f"Could not locate {exe_name} in System32 or PATH.")


def _start_menu_roots():
    roots = []
    for variable in ("PROGRAMDATA", "APPDATA"):
        base = os.environ.get(variable)
        if base:
            roots.append(Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    return roots


def _find_start_menu_shortcut(app_name: str):
    wanted = _normalize_name(app_name)
    for root in _start_menu_roots():
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            depth = len(Path(dirpath).relative_to(root).parts)
            if depth >= 5:
                dirnames[:] = []
            else:
                dirnames[:] = [d for d in dirnames if d.casefold() not in SKIP_DIRS]
            for filename in filenames:
                if Path(filename).suffix.casefold() == ".lnk" and _normalize_name(Path(filename).stem) == wanted:
                    return str(Path(dirpath) / filename)
    return None


def _resolve_app_executable(app_name: str) -> str:
    key = _normalize_name(app_name)
    exe_name = KNOWN_APPS.get(key)
    if not exe_name:
        if not key or any(ch in key for ch in r"\\/:") or any(ch in key for ch in "&|<>"):
            raise ToolError("Enter an application name, not a command or executable path.")
        exe_name = key if key.endswith(".exe") else f"{key}.exe"

    if exe_name.casefold() in {"notepad.exe", "calc.exe", "mspaint.exe", "explorer.exe", "taskmgr.exe"}:
        return _resolve_system_app(exe_name)

    for env_parts in APP_INSTALL_PATHS.get(exe_name.casefold(), ()):
        base = os.environ.get(env_parts[0])
        if base:
            candidate = Path(base).joinpath(*env_parts[1:])
            if candidate.is_file():
                return str(candidate)

    found = shutil.which(exe_name)
    if found and Path(found).suffix.casefold() == ".exe":
        resolved = Path(found).resolve()
        trusted_roots = []
        for variable in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA", "SystemRoot"):
            base = os.environ.get(variable)
            if base:
                try:
                    trusted_roots.append(Path(base).resolve())
                except (OSError, RuntimeError):
                    pass
        if any(resolved.is_relative_to(root) for root in trusted_roots):
            return str(resolved)

    shortcut = _find_start_menu_shortcut(app_name)
    if shortcut:
        return shortcut
    raise ToolError(
        f"Couldn't find an installed application named '{app_name}'. "
        "Try its exact Start Menu name or executable name."
    )


def open_app(name: str) -> str:
    key = _normalize_name(name)
    if not key:
        raise ToolError("Application name cannot be empty.")
    restricted_prefixes = ("powershell ", "windows powershell ", "command prompt ", "windows terminal ")
    if key in RESTRICTED_APPS or key.startswith(restricted_prefixes):
        raise SafetyError("E_SAFE_04", "This system/command application is restricted in V1.")
    resolved = _resolve_app_executable(name)
    os.startfile(resolved)
    return f"Opened {key}."


def _find_named_folders(name: str, roots=None, max_depth: int = 6, max_matches: int = 10, stop_check=None, max_dirs: int = 20000):
    wanted = (name or "").strip().strip('"').strip("'").casefold()
    if not wanted:
        return []
    if roots is None:
        roots = [Path.home(), Path.cwd()]

    unique_roots, seen_roots = [], set()
    for root in roots:
        try:
            resolved = Path(root).expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        marker = str(resolved).casefold()
        if resolved.is_dir() and marker not in seen_roots:
            unique_roots.append(resolved)
            seen_roots.add(marker)

    matches, seen_matches = [], set()

    def _ignore_os_error(_err):
        return None

    visited_dirs = 0
    for root in unique_roots:
        for dirpath, dirnames, _filenames in os.walk(
            root, topdown=True, onerror=_ignore_os_error, followlinks=False
        ):
            if stop_check:
                stop_check()
            visited_dirs += 1
            if visited_dirs > max_dirs:
                raise ToolError("Folder search reached its safety limit. Use the full folder path.")
            current = Path(dirpath)
            depth = len(current.relative_to(root).parts)
            if depth >= max_depth:
                dirnames[:] = []
            else:
                dirnames[:] = [d for d in dirnames if d.casefold() not in SKIP_DIRS]
            for dirname in dirnames:
                if dirname.casefold() == wanted:
                    candidate = str(current / dirname)
                    marker = candidate.casefold()
                    if marker not in seen_matches:
                        matches.append(candidate)
                        seen_matches.add(marker)
                        if len(matches) >= max_matches:
                            return matches
    return matches


def open_path(target: str, expected_kind: str = None, allow_executable: bool = False, search_roots=None, stop_check=None) -> str:
    raw = (target or "").strip().strip('"').strip("'")
    if not raw:
        raise ToolError("Path cannot be empty.")
    if is_unc_or_device_path(raw):
        raise SafetyError("E_SEC_03", "UNC and device paths are blocked.")
    if has_executable_extension(raw) and not allow_executable:
        raise SafetyError("E_SAFE_03", "Executable or script files require explicit L3 approval.")

    path = Path(raw).expanduser()
    if not path.exists() and expected_kind == "folder" and not any(sep in raw for sep in ("/", "\\")):
        matches = _find_named_folders(raw, roots=search_roots, stop_check=stop_check)
        if len(matches) == 1:
            path = Path(matches[0])
        elif len(matches) > 1:
            raise AmbiguousPathError(raw, matches)
    elif not path.exists():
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


def default_search_roots(home=None, environ=None):
    """Desktop/Documents/Downloads, including folders redirected into OneDrive."""
    home = Path(home) if home is not None else Path.home()
    env = environ if environ is not None else os.environ
    bases = [home]
    for variable in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        value = (env.get(variable) or "").strip()
        if value:
            bases.append(Path(value))
    roots, seen = [], set()
    for base in bases:
        for name in ("Desktop", "Documents", "Downloads"):
            candidate = base / name
            try:
                if not candidate.is_dir():
                    continue
                marker = str(candidate.resolve()).casefold()
            except OSError:
                continue
            if marker not in seen:
                seen.add(marker)
                roots.append(candidate)
    return roots or [home / "Desktop", home / "Documents", home / "Downloads"]


def search_files(target: str, roots=None, limit: int = 30, stop_check=None):
    query = (target or "").strip().casefold()
    if not query:
        raise ToolError("Search query cannot be empty.")
    capped_limit = max(1, min(int(limit), 100))
    roots = roots if roots is not None else default_search_roots()
    results, seen_count = [], 0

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
            dirnames[:] = [d for d in dirnames if d.casefold() not in SKIP_DIRS]
            for fname in filenames:
                seen_count += 1
                if stop_check and seen_count % 100 == 0:
                    stop_check()
                if query in fname.casefold():
                    results.append(str(Path(dirpath) / fname))
                    if len(results) >= capped_limit:
                        return results
    return results
