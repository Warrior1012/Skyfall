"""Shared safety helpers for the V3 creator tools (FFmpeg, HTML/thumbnail, Blender).

Rules enforced here for every creator tool:
  * inputs must be existing, regular, non-executable files with an allow-listed extension
  * UNC/device paths are rejected
  * programs run with an argument LIST (never a shell), no console window, a hard timeout,
    and a cooperative stop check
  * outputs are always NEW files inside one Skyfall folder; nothing is overwritten
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path

from config import DATA_DIR
from safety import SafetyError, has_executable_extension, is_unc_or_device_path


class CreatorError(RuntimeError):
    """A creator tool could not complete. The message is safe to show or speak."""


def creator_root() -> Path:
    root = Path(os.environ.get("SKYFALL_CREATOR_DIR") or (Path(DATA_DIR) / "creator"))
    root.mkdir(parents=True, exist_ok=True)
    return root


def output_dir(kind: str) -> Path:
    folder = creator_root() / re.sub(r"[^a-z0-9_-]", "", kind.casefold())
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def safe_stem(text: str, default: str = "output", limit: int = 40) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", str(text or "")).strip("._-")[:limit]
    return stem or default


def unique_output(kind: str, stem: str, suffix: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = output_dir(kind)
    base = f"{safe_stem(stem)}_{stamp}"
    candidate = folder / f"{base}{suffix}"
    counter = 1
    while candidate.exists():
        counter += 1
        candidate = folder / f"{base}_{counter}{suffix}"
    return candidate


def validate_input_file(raw: str, allowed_exts, *, kind: str = "file", max_bytes: int | None = None) -> Path:
    text = (raw or "").strip().strip('"').strip("'")
    if not text:
        raise CreatorError(f"A {kind} path is required.")
    if is_unc_or_device_path(text):
        raise SafetyError("E_SEC_03", "Network (UNC) and device paths are blocked.")
    try:
        resolved = Path(text).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        raise CreatorError(f"That {kind} does not exist.") from None
    if is_unc_or_device_path(str(resolved)):
        raise SafetyError("E_SEC_03", "Network (UNC) and device paths are blocked.")
    if not resolved.is_file():
        raise CreatorError(f"That path is not a {kind}.")
    extension = resolved.suffix.casefold()
    if has_executable_extension(str(resolved)) or extension not in allowed_exts:
        raise CreatorError(f"Unsupported {kind} type '{extension}'. Allowed: {', '.join(sorted(allowed_exts))}.")
    if max_bytes is not None and resolved.stat().st_size > max_bytes:
        raise CreatorError(f"That {kind} is larger than the {max_bytes // (1024 * 1024)} MB limit.")
    return resolved


_TIME = re.compile(r"^(?:(?:(\d{1,2}):)?(\d{1,2}):)?(\d{1,2}(?:\.\d{1,3})?)$")


def parse_timestamp(text: str, *, maximum: float = 24 * 3600) -> float:
    """'90', '1:30', '00:01:30', '00:01:30.5' -> seconds. Rejects anything else."""
    match = _TIME.match((text or "").strip())
    if not match:
        raise CreatorError(f"'{text}' is not a valid time. Use seconds, MM:SS or HH:MM:SS.")
    hours, minutes, seconds = match.groups()
    total = int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(seconds)
    if (minutes and int(minutes) > 59 and hours) or float(seconds) >= 60 and (minutes or hours):
        raise CreatorError(f"'{text}' is not a valid time.")
    if total > maximum:
        raise CreatorError("That time is longer than 24 hours.")
    return total


def format_timestamp(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 3600:02d}:{whole % 3600 // 60:02d}:{whole % 60:02d}.{int(round((seconds - whole) * 1000)):03d}"


def find_executable(env_var: str, names, windows_candidates=()):
    override = (os.environ.get(env_var) or "").strip().strip('"')
    if override:
        path = Path(override)
        if path.is_file():
            return str(path)
        raise CreatorError(f"{env_var} points to a file that does not exist.")
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    for candidate in windows_candidates:
        expanded = Path(os.path.expandvars(candidate))
        if "%" not in str(expanded) and expanded.is_file():
            return str(expanded)
    return None


def run_bounded(args, *, timeout: float, stop_check=None, cwd=None) -> tuple[int, str]:
    """Run a program without a shell. Returns (exit_code, stderr_text). Honors stop + timeout."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with tempfile.TemporaryFile("w+b") as err:
        # Argument LIST, shell=False, validated inputs only (see module docstring).
        proc = subprocess.Popen(  # nosec B603
            [str(a) for a in args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=err, cwd=cwd, creationflags=flags, shell=False,
        )
        deadline = time.monotonic() + timeout
        try:
            while proc.poll() is None:
                if stop_check:
                    stop_check()
                if time.monotonic() > deadline:
                    raise CreatorError("The tool took too long and was cancelled.")
                time.sleep(0.15)
        except BaseException:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            raise
        err.seek(0)
        return proc.returncode, err.read()[-65536:].decode("utf-8", "replace")


_COLOR_NAMES = {
    "red": "#e53935", "orange": "#fb8c00", "yellow": "#fdd835", "green": "#43a047", "teal": "#00897b",
    "cyan": "#00acc1", "blue": "#1e88e5", "purple": "#8e24aa", "pink": "#ec407a", "white": "#f5f5f5",
    "black": "#212121", "grey": "#757575", "gray": "#757575", "gold": "#f9a825", "brown": "#6d4c41",
}


def parse_color(text: str, default: str = "#ff3b30") -> str:
    """'#f80', '#ff8800' or a basic colour name -> '#rrggbb'. Anything else is rejected."""
    value = (text or "").strip().casefold()
    if not value:
        return default
    if value in _COLOR_NAMES:
        return _COLOR_NAMES[value]
    match = re.fullmatch(r"#([0-9a-f]{3}|[0-9a-f]{6})", value)
    if not match:
        raise CreatorError(f"'{text}' is not a colour. Use a name like blue or a hex code like #1e88e5.")
    digits = match.group(1)
    if len(digits) == 3:
        digits = "".join(ch * 2 for ch in digits)
    return "#" + digits


def hex_to_rgb(color: str):
    return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))


def png_dimensions(path: Path):
    """(width, height) from the PNG header, or None if it is not a PNG."""
    with open(path, "rb") as handle:
        header = handle.read(24)
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return int.from_bytes(header[16:20], "big"), int.from_bytes(header[20:24], "big")


__all__ = [
    "CreatorError", "SafetyError", "creator_root", "output_dir", "safe_stem", "unique_output",
    "validate_input_file", "parse_timestamp", "format_timestamp", "find_executable", "run_bounded",
    "png_dimensions", "parse_color", "hex_to_rgb",
]
