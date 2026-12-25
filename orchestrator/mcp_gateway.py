"""Thin MCP gateway that forwards bounded tool calls to Skyfall Central Host.

This module never instantiates PolicyGate, SessionVault, StateStore, or an
Executor. Every tool call is validated and forwarded over versioned local IPC
to the single authoritative SkyfallCentralHost.
"""
from __future__ import annotations

from typing import Any, Mapping

from .host_ipc import HostIPCError, IPCResponse, LocalIPCClient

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

    def __init__(self, ipc_client: LocalIPCClient):
        if not isinstance(ipc_client, LocalIPCClient):
            raise MCPGatewayError("A LocalIPCClient bound to the Central Host is required.")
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

    @server.tool(description="Execute one proposal only when the host has already recorded a human approval.")
    def skyfall_execute_authorized(proposal_id: str) -> dict[str, Any]:
        return gateway.call_tool("skyfall_execute_authorized", {"proposal_id": proposal_id})

    @server.tool(description="Signal high-priority Stop on the Central Host.")
    def skyfall_stop(reason: str = "mcp_stop_request") -> dict[str, Any]:
        return gateway.call_tool("skyfall_stop", {"reason": reason})

    return server


__all__ = [
    "GATEWAY_TOOL_OPERATIONS",
    "MCPGatewayError",
    "SkyfallMCPGateway",
    "build_official_mcp_server",
]
