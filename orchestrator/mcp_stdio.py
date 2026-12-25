"""Deprecated compatibility alias for the official M27 stdio MCP Gateway.

Use python -m orchestrator.mcp_gateway --transport stdio. This module never
constructs a V4Session or a second in-process desktop Host.
"""

from __future__ import annotations

import json
import sys
from typing import TextIO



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
    """Compatibility alias for the official SDK gateway; never creates a local Host."""
    from .mcp_gateway import main as gateway_main
    return gateway_main(["--transport", "stdio"])


if __name__ == "__main__":
    raise SystemExit(main())
