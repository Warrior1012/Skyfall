"""stdio MCP entry point that owns the interactive Windows desktop Host.

Run with: python -m orchestrator.mcp_stdio
Protocol input/output is newline-delimited JSON-RPC. Diagnostic messages go
only to stderr; stdout is reserved for MCP responses.
"""
from __future__ import annotations

import json
import logging
import sys
from typing import TextIO

from config import DATA_DIR, load_config
from orchestrator.app import build_v4_session
from orchestrator.first_run import run_first_run_checks
from orchestrator.logging_setup import configure_logging
from orchestrator.locking import InstanceAlreadyRunning, SingleInstanceLock
from orchestrator.mcp_host import SkyfallMCPDesktopHost


def serve_stdio(service, *, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> int:
    """Serve one JSON-RPC request per line until EOF; never print banners to stdout."""
    for line in stdin:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            response = service.handle_jsonrpc(line)
            stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
            stdout.flush()
            continue

        response = service.handle_jsonrpc(line)
        # MCP notifications do not receive a response.
        if isinstance(request, dict) and "id" not in request and str(request.get("method", "")).startswith("notifications/"):
            continue
        stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
        stdout.flush()
    return 0


def main() -> int:
    if sys.platform != "win32":
        sys.stderr.write("Skyfall stdio MCP Host requires Windows 10/11.\n")
        return 2
    try:
        config = load_config()
        report = run_first_run_checks(config=config)
        if report.ok:
            configure_logging(DATA_DIR)
            logging.getLogger("skyfall.runtime").info("MCP stdio preflight checks passed")
    except Exception as exc:
        sys.stderr.write(f"Skyfall preflight failed safely ({type(exc).__name__}).\n")
        return 1
    sys.stderr.write(report.render() + "\n")
    if not report.ok:
        sys.stderr.write("Startup blocked: resolve failed local checks before continuing.\n")
        return 1

    lock = SingleInstanceLock(DATA_DIR / "skyfall-v4.lock")
    try:
        with lock:
            session = build_v4_session(config=config)
            host = None
            try:
                host = SkyfallMCPDesktopHost(session)
                logging.getLogger("skyfall.runtime").info("MCP stdio Host started")
                try:
                    return serve_stdio(host.service)
                finally:
                    logging.getLogger("skyfall.runtime").info("MCP stdio Host stopping")
            finally:
                try:
                    if host is not None:
                        host.close()
                finally:
                    session.close()
    except InstanceAlreadyRunning:
        sys.stderr.write(
            "Another Skyfall V4 desktop Host is already running. Close it before starting the MCP stdio Host.\n"
        )
        return 3
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        sys.stderr.write(f"Skyfall MCP Host stopped safely ({type(exc).__name__}).\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
