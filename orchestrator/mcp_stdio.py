"""stdio MCP entry point that owns the interactive Windows desktop Host.

Run with: python -m orchestrator.mcp_stdio
Protocol input/output is newline-delimited JSON-RPC. Diagnostic messages go
only to stderr; stdout is reserved for MCP responses.
"""
from __future__ import annotations

import json
import sys
from typing import TextIO

from config import DATA_DIR
from orchestrator.app import build_v4_session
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
    lock = SingleInstanceLock(DATA_DIR / "skyfall-v4.lock")
    try:
        with lock:
            session = build_v4_session()
            host = SkyfallMCPDesktopHost(session)
            try:
                return serve_stdio(host.service)
            finally:
                host.close()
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
