"""First-run and diagnostic checks; no cloud endpoint is contacted."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import platform
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request

from config import DATA_DIR, DB_PATH, AppConfig, load_config
from .upgrade import UpgradeSafetyError, verify_sqlite_database


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str
    message: str


@dataclass(frozen=True)
class FirstRunReport:
    checks: tuple[CheckResult, ...]

    @property
    def ok(self) -> bool:
        return all(item.status != "FAIL" for item in self.checks)

    @property
    def warnings(self) -> tuple[CheckResult, ...]:
        return tuple(item for item in self.checks if item.status == "WARN")

    def render(self) -> str:
        return "\n".join(
            f"[{item.status}] {item.name}: {item.message}" for item in self.checks
        )


def _is_loopback_ollama_url(value: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(value)
        return (
            parsed.scheme == "http"
            and parsed.hostname is not None
            and parsed.hostname.casefold() in {"localhost", "127.0.0.1", "::1"}
            and parsed.username is None
            and parsed.password is None
            and parsed.query == ""
            and parsed.fragment == ""
            and parsed.path in {"", "/"}
            and (parsed.port is None or 1 <= parsed.port <= 65535)
        )
    except ValueError:
        return False


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow a local Ollama readiness probe to a remote endpoint."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _check_ollama(config: AppConfig, timeout: float) -> CheckResult:
    if not _is_loopback_ollama_url(config.ollama_base_url):
        return CheckResult(
            "Ollama", "FAIL",
            "OLLAMA_BASE_URL must be plain HTTP on localhost/127.0.0.1/::1 only.",
        )
    url = config.ollama_base_url.rstrip("/") + "/api/tags"
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
        with opener.open(request, timeout=timeout) as response:
            if response.status != 200:
                return CheckResult("Ollama", "WARN", "Local Ollama is not ready.")
            import json
            import re
            payload = json.loads(response.read(1024 * 1024).decode("utf-8"))
            models = payload.get("models") if isinstance(payload, dict) else None
            names = {
                str(row.get("name", "")).strip()
                for row in models if isinstance(row, dict)
            } if isinstance(models, list) else set()
            selected = config.ollama_model.strip()
            if selected and selected in names:
                return CheckResult("Ollama", "PASS", f"Local model '{selected}' is available.")
            safe_model = selected if re.fullmatch(r"[A-Za-z0-9._:/-]{1,120}", selected) else "the configured model"
            return CheckResult(
                "Ollama", "WARN",
                f"Local Ollama is reachable, but {safe_model} is not installed. Run 'ollama pull {safe_model}'.",
            )
    except (OSError, urllib.error.URLError, ValueError, UnicodeError):
        return CheckResult(
            "Ollama", "WARN",
            "Local Ollama is not reachable. Install/start Ollama and pull the configured model before planning tasks.",
        )


def run_first_run_checks(
    *,
    config: AppConfig | None = None,
    data_dir: str | os.PathLike | None = None,
    db_path: str | os.PathLike | None = None,
    check_ollama: bool = True,
    ollama_timeout: float = 1.5,
    minimum_free_bytes: int = 512 * 1024 * 1024,
) -> FirstRunReport:
    """Run local checks only. Missing Ollama is a warning, not a startup blocker."""
    config = config or load_config()
    root = Path(data_dir or DATA_DIR).expanduser().absolute()
    database = Path(db_path or DB_PATH).expanduser().absolute()
    results: list[CheckResult] = []

    if sys.version_info[:2] == (3, 11):
        results.append(CheckResult("Python", "PASS", "Python 3.11 is active."))
    else:
        results.append(CheckResult(
            "Python", "FAIL",
            f"Python 3.11 is required; detected {platform.python_version()}.",
        ))

    if os.name == "nt":
        results.append(CheckResult("Windows", "PASS", "Windows desktop runtime detected."))
    else:
        results.append(CheckResult(
            "Windows", "WARN",
            "Non-Windows platform: Windows UIA, input hooks and desktop Host are unavailable.",
        ))

    try:
        root.mkdir(parents=True, exist_ok=True)
        if root.is_symlink():
            raise OSError("data directory must not be a symbolic link")
        probe = root / f".skyfall-write-check-{os.getpid()}.tmp"
        with probe.open("xb") as handle:
            handle.write(b"ok")
            handle.flush()
            os.fsync(handle.fileno())
        probe.unlink()
        free_bytes = shutil.disk_usage(root).free
        if free_bytes < minimum_free_bytes:
            results.append(CheckResult(
                "Storage", "WARN",
                f"Only {free_bytes // (1024 * 1024)} MiB is free; keep at least 512 MiB available.",
            ))
        else:
            results.append(CheckResult("Storage", "PASS", "Data directory is writable and disk space is adequate."))
    except OSError as exc:
        results.append(CheckResult(
            "Data directory", "FAIL",
            f"User data directory is not safely writable ({type(exc).__name__}).",
        ))

    if database.exists():
        try:
            if verify_sqlite_database(database):
                results.append(CheckResult("Database", "PASS", "Existing SQLite database passed quick_check."))
            else:
                results.append(CheckResult(
                    "Database", "FAIL",
                    "SQLite quick_check reported corruption; startup will not auto-replay or overwrite it.",
                ))
        except UpgradeSafetyError as exc:
            results.append(CheckResult("Database", "FAIL", str(exc)))
    else:
        results.append(CheckResult("Database", "PASS", "No existing database; it will be created on first use."))

    if check_ollama:
        results.append(_check_ollama(config, ollama_timeout))
    return FirstRunReport(tuple(results))


__all__ = [
    "CheckResult", "FirstRunReport", "run_first_run_checks",
]


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Run Skyfall's local first-run and health checks.")
    parser.add_argument(
        "--skip-ollama",
        action="store_true",
        help="Do not contact the local Ollama HTTP endpoint.",
    )
    args = parser.parse_args()
    try:
        report = run_first_run_checks(check_ollama=not args.skip_ollama)
    except Exception as exc:
        print(f"Skyfall preflight failed safely ({type(exc).__name__}).", file=sys.stderr)
        return 1
    print(report.render())
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
