"""Shared safety helpers for the V3 creator tools (FFmpeg, HTML/thumbnail, Blender).

Rules enforced here for every creator tool:
  * inputs must be existing, regular, non-executable files with an allow-listed extension
  * UNC/device paths are rejected
  * programs run with an argument LIST (never a shell), no console window, a hard timeout,
    and a cooperative stop check
  * outputs are always NEW files inside one Skyfall folder; nothing is overwritten
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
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


# Context-local overrides let V4 runs share the V3 implementation without
# racing over a process-global output directory or executable policy.
_CREATOR_ROOT_OVERRIDE: ContextVar[Path | None] = ContextVar(
    "skyfall_creator_root_override", default=None
)
_STRICT_EXECUTABLES: ContextVar[bool] = ContextVar(
    "skyfall_strict_creator_executables", default=False
)


@contextmanager
def scoped_creator_root(root: str | os.PathLike, *, strict_executables: bool = False):
    """Temporarily scope V3 creator output and executable rules to one V4 task."""
    if type(strict_executables) is not bool:
        raise CreatorError("strict_executables must be a boolean.")
    candidate = Path(root).expanduser().absolute()
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        if _has_reparse_component(candidate):
            raise CreatorError("V4 creator workspace may not contain symlinks or reparse points.")
        trusted_root = candidate.resolve(strict=True)
    except CreatorError:
        raise
    except (OSError, RuntimeError):
        raise CreatorError("V4 creator workspace could not be safely prepared.") from None
    root_token = _CREATOR_ROOT_OVERRIDE.set(trusted_root)
    strict_token = _STRICT_EXECUTABLES.set(strict_executables)
    try:
        yield trusted_root
    finally:
        _STRICT_EXECUTABLES.reset(strict_token)
        _CREATOR_ROOT_OVERRIDE.reset(root_token)


def creator_root() -> Path:
    override = _CREATOR_ROOT_OVERRIDE.get()
    if override is not None:
        return override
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


def _is_reparse_point(path: Path) -> bool:
    if path.is_symlink():
        return True
    if os.name != "nt" or not path.exists():
        return False
    try:
        import ctypes
        get_attributes = ctypes.WinDLL("kernel32", use_last_error=True).GetFileAttributesW
        get_attributes.argtypes = (ctypes.c_wchar_p,)
        get_attributes.restype = ctypes.c_uint32
        attrs = get_attributes(str(path))
        if attrs == 0xFFFFFFFF:
            raise CreatorError("Filesystem attributes could not be checked safely.")
        return bool(attrs & 0x0400)
    except CreatorError:
        raise
    except Exception:
        raise CreatorError("Filesystem reparse-point status could not be checked safely.") from None


def _has_reparse_component(path: Path) -> bool:
    absolute = Path(os.path.abspath(path))
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current = current / part
        if (current.exists() or current.is_symlink()) and _is_reparse_point(current):
            return True
    return False


def _strict_executable_path(raw: str, env_var: str, names) -> str:
    """Resolve a creator binary to one regular file with an expected executable name."""
    if is_unc_or_device_path(raw):
        raise CreatorError(f"{env_var} may not point to a network or device path.")
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        raise CreatorError(f"{env_var} must be an absolute executable path in V4 mode.")
    if _has_reparse_component(candidate):
        raise CreatorError(f"{env_var} must not contain symlinks or filesystem reparse points.")
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        raise CreatorError(f"{env_var} points to a file that does not exist.") from None
    if not resolved.is_file() or _has_reparse_component(resolved):
        raise CreatorError(f"{env_var} must point to a regular executable file.")
    expected = {str(name).casefold() for name in names}
    if resolved.stem.casefold() not in expected:
        raise CreatorError(f"{env_var} must point to one of the approved executable names: {', '.join(sorted(expected))}.")
    if os.name != "nt" and not os.access(resolved, os.X_OK):
        raise CreatorError(f"{env_var} does not point to an executable file.")
    return str(resolved)


def find_executable(env_var: str, names, windows_candidates=()):
    override = (os.environ.get(env_var) or "").strip().strip('"')
    if override:
        if _STRICT_EXECUTABLES.get():
            return _strict_executable_path(override, env_var, names)
        path = Path(override)
        if path.is_file():
            return str(path)
        raise CreatorError(f"{env_var} points to a file that does not exist.")
    for name in names:
        found = shutil.which(name)
        if found:
            return _strict_executable_path(found, env_var, names) if _STRICT_EXECUTABLES.get() else found
    for candidate in windows_candidates:
        expanded = Path(os.path.expandvars(candidate))
        if "%" not in str(expanded) and expanded.is_file():
            return _strict_executable_path(str(expanded), env_var, names) if _STRICT_EXECUTABLES.get() else str(expanded)
    return None


_CREATE_NO_WINDOW = 0x08000000
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_OUTPUT_TAIL_BYTES = 262144
KILL_GRACE_SECONDS = 3.0      # polite terminate first, then force-kill after this long


def _is_windows() -> bool:
    return os.name == "nt"


class _WindowsJob:
    """A Windows Job Object that kills every process in the tree when terminated or closed.

    Created best-effort with ctypes; if Windows refuses (for example because Skyfall itself runs in
    a restrictive job), run_bounded falls back to `taskkill /T /F`.
    """

    def __init__(self, handle, kernel32):
        self._handle, self._k32 = handle, kernel32

    @classmethod
    def create_for(cls, pid: int):
        try:
            import ctypes
            from ctypes import wintypes

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [(n, ctypes.c_ulonglong) for n in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

            class BASIC(ctypes.Structure):
                _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                            ("SchedulingClass", wintypes.DWORD)]

            class EXTENDED(ctypes.Structure):
                _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS),
                            ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                            ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k32.TerminateJobObject.argtypes = [wintypes.HANDLE, ctypes.c_uint]
            k32.CloseHandle.argtypes = [wintypes.HANDLE]

            job = k32.CreateJobObjectW(None, None)
            if not job:
                return None
            info = EXTENDED()
            info.BasicLimitInformation.LimitFlags = 0x2000          # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                k32.CloseHandle(job)
                return None
            process = k32.OpenProcess(0x0101, False, int(pid))      # SET_QUOTA | TERMINATE
            if not process:
                k32.CloseHandle(job)
                return None
            assigned = k32.AssignProcessToJobObject(job, process)
            k32.CloseHandle(process)
            if not assigned:
                k32.CloseHandle(job)
                return None
            return cls(job, k32)
        except Exception:
            return None

    def terminate(self):
        self._k32.TerminateJobObject(self._handle, 1)

    def close(self):
        self._k32.CloseHandle(self._handle)     # KILL_ON_JOB_CLOSE also reaps stragglers


def _taskkill(pid: int):
    """Windows fallback / belt-and-braces: kill a process and all of its descendants."""
    try:
        subprocess.run(
            ["taskkill", "/PID", str(int(pid)), "/T", "/F"], stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _signal_group(pgid: int, sig):
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _kill_tree(proc, job, grace: float | None = None):
    """Terminate the child AND everything it started, then reap it. Never raises."""
    grace = KILL_GRACE_SECONDS if grace is None else grace
    try:
        if _is_windows():
            if job is not None:
                job.terminate()
            _taskkill(proc.pid)                   # also covers children started before the job existed
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                proc.kill()
        else:
            import signal
            _signal_group(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                pass
            deadline = time.monotonic() + grace
            while time.monotonic() < deadline and _group_alive(proc.pid):
                time.sleep(0.05)
            if _group_alive(proc.pid):
                _signal_group(proc.pid, signal.SIGKILL)
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                proc.kill()
    except Exception:
        pass


def _read_tail(handle) -> str:
    handle.flush()
    size = handle.seek(0, os.SEEK_END)
    handle.seek(max(0, size - _OUTPUT_TAIL_BYTES))
    return handle.read().decode("utf-8", "replace")


def run_bounded_output(args, *, timeout: float, stop_check=None, cwd=None, env=None) -> tuple[int, str, str]:
    """Run a program without a shell and return (exit_code, stdout_tail, stderr_tail).

    * stdout and stderr go to temporary files (no pipe deadlocks, bounded memory).
    * The child gets its own process group / session (POSIX) or a Job Object (Windows).
    * On a stop request, timeout, or any other exception the WHOLE process tree is killed and reaped
      before the exception propagates. After a normal exit, stragglers are cleaned up too.
    """
    argv = [str(a) for a in args]
    kwargs = {}
    if _is_windows():
        kwargs["creationflags"] = _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    with tempfile.TemporaryFile("w+b") as out, tempfile.TemporaryFile("w+b") as err:
        # Argument LIST, shell=False, validated inputs only (see module docstring).
        proc = subprocess.Popen(  # nosec B603
            argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, cwd=cwd, env=env, shell=False, **kwargs,
        )
        job = _WindowsJob.create_for(proc.pid) if _is_windows() else None
        deadline = time.monotonic() + timeout
        try:
            while proc.poll() is None:
                if stop_check:
                    stop_check()
                if time.monotonic() > deadline:
                    raise CreatorError("The tool took too long and was cancelled.")
                time.sleep(0.15)
        except BaseException:
            _kill_tree(proc, job)
            if job is not None:
                job.close()
            raise
        # Normal exit: make sure nothing the tool started is left running (e.g. browser helper processes).
        if _is_windows():
            if job is not None:
                job.close()
        elif _group_alive(proc.pid):
            _kill_tree(proc, None)
        return proc.returncode, _read_tail(out), _read_tail(err)


def run_bounded(args, *, timeout: float, stop_check=None, cwd=None, env=None) -> tuple[int, str]:
    """Compatibility wrapper: (exit_code, stderr_tail). Use run_bounded_output when stdout matters."""
    code, _out, err = run_bounded_output(args, timeout=timeout, stop_check=stop_check, cwd=cwd, env=env)
    return code, err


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
    "validate_input_file", "scoped_creator_root", "parse_timestamp", "format_timestamp", "find_executable", "run_bounded", "run_bounded_output",
    "png_dimensions", "parse_color", "hex_to_rgb",
]
