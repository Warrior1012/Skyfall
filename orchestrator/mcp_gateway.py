"""Thin MCP gateway that forwards bounded tool calls to Skyfall Central Host.

This module never instantiates PolicyGate, SessionVault, StateStore, or an
Executor. Every tool call is validated and forwarded over versioned local IPC
to the single authoritative SkyfallCentralHost.
"""
from __future__ import annotations

import argparse
import hmac
import ipaddress
import os
import re
import sys
from typing import Any, Mapping

from .host_ipc import HostIPCError, IPCResponse

GATEWAY_TOOL_OPERATIONS = {
    "skyfall_host_health": "host_health",
    "skyfall_status": "skyfall_status",
    "skyfall_observe": "skyfall_observe",
    "skyfall_propose": "skyfall_propose",
    "skyfall_execute_authorized": "skyfall_execute_authorized",
    "skyfall_stop": "skyfall_stop",
}


class MCPGatewayError(RuntimeError):
    """Raised when an MCP gateway request is invalid or rejected by the Host."""


class SkyfallMCPGateway:
    """Thin adapter forwarding MCP tool calls to one authoritative Central Host."""

    def __init__(self, ipc_client):
        if not callable(getattr(ipc_client, "call", None)):
            raise MCPGatewayError("A real IPC client connected to the Central Host is required.")
        self._client = ipc_client

    def call_tool(self, name: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(name, str) or name not in GATEWAY_TOOL_OPERATIONS:
            raise MCPGatewayError("Tool is not in the Skyfall MCP gateway allowlist.")
        args = dict(arguments or {})
        operation = GATEWAY_TOOL_OPERATIONS[name]
        try:
            response: IPCResponse = self._client.call(operation, args)
        except HostIPCError as exc:
            raise MCPGatewayError(f"Host IPC failed ({exc.code}): {exc}") from None
        if response.status != "ok":
            code = response.error_code or "E_HOST_ERROR"
            msg = response.error_message or "Central Host rejected the request."
            raise MCPGatewayError(f"{code}: {msg}")
        return dict(response.payload)


def build_official_mcp_server(gateway: SkyfallMCPGateway, *, name: str = "skyfall-central-host"):
    """Build the official MCP Python SDK v2 server backed by the Central Host gateway."""
    if not isinstance(gateway, SkyfallMCPGateway):
        raise MCPGatewayError("A SkyfallMCPGateway instance is required.")

    # In the official SDK v2, FastMCP was renamed to MCPServer and moved.
    from mcp.server import MCPServer

    server = MCPServer(name, version="4.0.0")

    @server.tool(description="Return non-sensitive Central Host health metadata.")
    def skyfall_host_health() -> dict[str, Any]:
        return gateway.call_tool("skyfall_host_health", {})

    @server.tool(description="Return non-sensitive runtime status.")
    def skyfall_status() -> dict[str, Any]:
        return gateway.call_tool("skyfall_status", {})

    @server.tool(description="Return a privacy-filtered observation summary; never a screenshot or raw field value.")
    def skyfall_observe() -> dict[str, Any]:
        return gateway.call_tool("skyfall_observe", {})

    @server.tool(description="Create a bounded task proposal. This never executes an action or approves it.")
    def skyfall_propose(objective: str) -> dict[str, Any]:
        return gateway.call_tool("skyfall_propose", {"objective": objective})

    @server.tool(description="Request visible human approval from the Central Host and execute only after its single-use receipt is consumed by PolicyGate. All MCP risk levels require a typed decision.")
    def skyfall_execute_authorized(proposal_id: str) -> dict[str, Any]:
        return gateway.call_tool("skyfall_execute_authorized", {"proposal_id": proposal_id})

    @server.tool(description="Signal high-priority Stop on the Central Host.")
    def skyfall_stop(reason: str = "mcp_stop_request") -> dict[str, Any]:
        return gateway.call_tool("skyfall_stop", {"reason": reason})

    return server


class _LoopbackBearerMiddleware:
    """ASGI guard requiring a bearer token, loopback peer and strict Host/Origin."""

    def __init__(self, app, *, token: str, port: int):
        if not isinstance(token, str) or not re.fullmatch(r"[0-9a-fA-F]{64,}", token):
            raise MCPGatewayError("HTTP transport requires a random hexadecimal bearer token of at least 256 bits.")
        self.app = app
        self.token = token
        self.port = int(port)
        self.allowed_hosts = {
            f"127.0.0.1:{self.port}",
            f"localhost:{self.port}",
        }
        self.allowed_origins = {
            f"http://127.0.0.1:{self.port}",
            f"http://localhost:{self.port}",
        }

    async def _deny(self, send, status: int, message: str, *, authenticate: bool = False):
        headers = [(b"content-type", b"application/json")]
        if authenticate:
            headers.append((b"www-authenticate", b"Bearer"))
        body = (f'{{"error":"{message}"}}').encode("utf-8")
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = {
            key.lower(): value.decode("latin-1")
            for key, value in scope.get("headers", ())
        }
        host = headers.get(b"host".decode(), "").lower()
        origin = headers.get(b"origin".decode())
        if host not in self.allowed_hosts:
            await self._deny(send, 421, "invalid_host")
            return
        if origin is not None and origin not in self.allowed_origins:
            await self._deny(send, 403, "invalid_origin")
            return
        client = scope.get("client")
        try:
            peer = ipaddress.ip_address(client[0]) if client else None
        except (ValueError, TypeError, IndexError):
            peer = None
        if peer is None or not peer.is_loopback:
            await self._deny(send, 403, "loopback_only")
            return
        authorization = headers.get("authorization", "")
        prefix = "Bearer "
        supplied = authorization[len(prefix):] if authorization.startswith(prefix) else ""
        if not supplied or not hmac.compare_digest(supplied, self.token):
            await self._deny(send, 401, "unauthorized", authenticate=True)
            return
        await self.app(scope, receive, send)


def run_official_mcp_stdio(gateway: SkyfallMCPGateway) -> None:
    """Run the official SDK v2 stdio transport. stdout is reserved for MCP frames."""
    server = build_official_mcp_server(gateway)
    server.run(transport="stdio")


def run_official_mcp_streamable_http(
    gateway: SkyfallMCPGateway,
    *,
    port: int,
    token: str,
) -> None:
    """Run authenticated Streamable HTTP on IPv4 loopback only."""
    if type(port) is not int or not 1 <= port <= 65535:
        raise MCPGatewayError("HTTP port must be between 1 and 65535.")
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-fA-F]{64,}", token):
        raise MCPGatewayError("HTTP transport requires a random hexadecimal bearer token of at least 256 bits.")
    try:
        import uvicorn
        from mcp.server.transport_security import TransportSecuritySettings
    except Exception as exc:
        raise MCPGatewayError(
            f"Streamable HTTP dependencies are unavailable ({type(exc).__name__})."
        ) from None

    server = build_official_mcp_server(gateway)
    hosts = [f"127.0.0.1:{port}", f"localhost:{port}"]
    origins = [f"http://127.0.0.1:{port}", f"http://localhost:{port}"]
    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )
    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=transport_security,
        host="127.0.0.1",
    )
    guarded = _LoopbackBearerMiddleware(app, token=token, port=port)
    # The SDK app owns its session-manager lifespan. Uvicorn runs that ASGI
    # lifespan and binds only IPv4 loopback; no wildcard/public bind is exposed.
    uvicorn.run(
        guarded,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
        server_header=False,
        proxy_headers=False,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Skyfall official MCP Gateway (Named Pipe client only).")
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--pipe-name", default=None, help="Optional explicit local pipe path for supervised deployments.")
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        sys.stderr.write("Skyfall MCP Gateway requires the Windows Central Host and Named Pipe IPC.\n")
        return 2
    try:
        from .windows_named_pipe import WindowsNamedPipeClient
        client = WindowsNamedPipeClient(pipe_name=args.pipe_name)
        gateway = SkyfallMCPGateway(client)
        if args.transport == "stdio":
            run_official_mcp_stdio(gateway)
        else:
            token = os.environ.get("SKYFALL_MCP_HTTP_TOKEN")
            if not token:
                raise MCPGatewayError(
                    "Set SKYFALL_MCP_HTTP_TOKEN; bearer credentials are never accepted on the process command line."
                )
            run_official_mcp_streamable_http(gateway, port=args.port, token=token)
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        sys.stderr.write(f"Skyfall MCP Gateway failed closed ({type(exc).__name__}): {exc}\n")
        return 1


__all__ = [
    "GATEWAY_TOOL_OPERATIONS",
    "MCPGatewayError",
    "SkyfallMCPGateway",
    "build_official_mcp_server",
    "main",
    "run_official_mcp_stdio",
    "run_official_mcp_streamable_http",
]


if __name__ == "__main__":
    raise SystemExit(main())
