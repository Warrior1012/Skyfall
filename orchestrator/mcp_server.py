"""Minimal authenticated localhost MCP-style JSON-RPC surface for Skyfall.

Only status, observation, proposal, and already-human-authorized execution are
exposed. There is deliberately no shell, arbitrary input, or self-approval tool.
"""
from __future__ import annotations

from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import ipaddress
import json
import math
import threading
import time
from typing import Any, Callable, Mapping

from .secret_vault import contains_credential_material
from urllib.parse import urlsplit

PROTOCOL_VERSION = "2025-03-26"
MAX_REQUEST_BYTES = 64 * 1024
ALLOWED_MCP_ACTIONS = frozenset({
    "skyfall_status", "skyfall_observe", "skyfall_propose", "skyfall_execute_authorized",
})

MCP_TOOLS = [
    {"name": "skyfall_status", "description": "Return non-sensitive runtime status.", "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "skyfall_observe", "description": "Return a privacy-filtered observation summary; never a screenshot or raw field value.", "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "skyfall_propose", "description": "Create a bounded task proposal. This never executes an action or approves it.", "inputSchema": {"type": "object", "properties": {"objective": {"type": "string", "minLength": 1, "maxLength": 500}}, "required": ["objective"], "additionalProperties": False}},
    {"name": "skyfall_execute_authorized", "description": "Execute one proposal only when the host has already recorded a human approval; the trusted dispatcher consumes it once.", "inputSchema": {"type": "object", "properties": {"proposal_id": {"type": "string", "minLength": 1, "maxLength": 128}}, "required": ["proposal_id"], "additionalProperties": False}},
]


class MCPSecurityError(RuntimeError):
    """An MCP request violates authentication, transport, rate or tool policy."""


def validate_loopback_host(host: str) -> str:
    if not isinstance(host, str) or not host.strip():
        raise MCPSecurityError("MCP server host is required.")
    host = host.strip().strip("[]").casefold()
    if host == "localhost":
        return "127.0.0.1"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise MCPSecurityError("MCP HTTP server may bind only to a loopback IP address.") from None
    if not address.is_loopback:
        raise MCPSecurityError("MCP HTTP server may bind only to a loopback IP address.")
    return str(address)


def _is_loopback_authority(authority: str, expected_port: int) -> bool:
    if not isinstance(authority, str) or not authority or len(authority) > 512:
        return False
    try:
        parsed = urlsplit("//" + authority)
        host = parsed.hostname
        port = parsed.port
        if (
            not host or parsed.username or parsed.password
            or parsed.path or parsed.query or parsed.fragment
            or port != expected_port
        ):
            return False
        validate_loopback_host(host)
        return True
    except (ValueError, MCPSecurityError):
        return False


def validate_http_host_header(host_header: str, *, expected_port: int) -> bool:
    """Reject DNS-rebinding Host names; accept only explicit loopback authorities."""
    return _is_loopback_authority(host_header, expected_port)


def validate_http_origin_header(origin: str, *, expected_port: int) -> bool:
    """Allow absent Origin or same-port HTTP loopback origins only."""
    if not isinstance(origin, str) or not origin or len(origin) > 1024:
        return False
    try:
        parsed = urlsplit(origin)
        if (
            parsed.scheme.casefold() != "http"
            or not parsed.netloc
            or parsed.username or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query or parsed.fragment
            or parsed.port != expected_port
            or not parsed.hostname
        ):
            return False
        validate_loopback_host(parsed.hostname)
        return True
    except (ValueError, MCPSecurityError):
        return False


def validate_bearer_token(token: str) -> str:
    if not isinstance(token, str) or len(token) < 32 or len(token) > 512:
        raise MCPSecurityError("Bearer token must contain 32–512 characters.")
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in token):
        raise MCPSecurityError("Bearer token must use visible ASCII characters only.")
    return token


def _reject_constant(value: str):
    raise ValueError(f"Non-finite JSON number is forbidden: {value}")


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


_FORBIDDEN_RESULT_KEY_PARTS = (
    "screenshot", "raw_frame", "raw_image", "pixels", "clipboard",
    "password", "credential", "secret", "api_key", "access_token",
    "bearer", "authorization", "ocr", "window_title", "field_value",
    "element_label", "raw_text", "sensitive_text", "image", "frame",
)
_FORBIDDEN_RESULT_KEYS = frozenset({
    "text", "value", "content", "elements", "controls", "url", "path",
    "screenshot_data", "raw_observation",
})


def _assert_privacy_filtered(value: Any, *, depth: int = 0) -> None:
    """Reject unfiltered visual/text/user-data fields before MCP serialization."""
    if depth > 12:
        raise MCPSecurityError("Service response nesting exceeds the supported limit.")
    if contains_credential_material(value):
        raise MCPSecurityError("Service response contains credential-like material that must remain local/private.")
    if isinstance(value, Mapping):
        for key, child in value.items():
            if not isinstance(key, str):
                raise MCPSecurityError("Service response object keys must be strings.")
            normalized = key.casefold().replace("-", "_")
            if normalized in _FORBIDDEN_RESULT_KEYS or any(
                token in normalized for token in _FORBIDDEN_RESULT_KEY_PARTS
            ):
                raise MCPSecurityError("Service response contains a field that must remain local/private.")
            _assert_privacy_filtered(child, depth=depth + 1)
    elif isinstance(value, (list, tuple)):
        if len(value) > 500:
            raise MCPSecurityError("Service response collection exceeds the supported limit.")
        for child in value:
            _assert_privacy_filtered(child, depth=depth + 1)


def _safe_result(value: Any) -> Any:
    """Constrain service results to privacy-filtered finite JSON and modest size."""
    _assert_privacy_filtered(value)
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        raise MCPSecurityError("Service returned a non-JSON or non-finite value.") from None
    if len(encoded.encode("utf-8")) > MAX_REQUEST_BYTES:
        raise MCPSecurityError("Service response exceeds the MCP size limit.")
    return value


class _RateLimiter:
    def __init__(self, *, limit: int = 30, window_seconds: float = 60.0):
        self.limit, self.window_seconds = limit, window_seconds
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            queue = self._events.setdefault(key, deque())
            while queue and now - queue[0] > self.window_seconds:
                queue.popleft()
            if len(queue) >= self.limit:
                return False
            queue.append(now)
            if len(self._events) > 256:
                for old_key in list(self._events)[:64]:
                    if old_key != key and not self._events[old_key]:
                        self._events.pop(old_key, None)
            return True


class SkyfallMCPService:
    """JSON-RPC service around host callbacks; it never owns a desktop input API."""
    def __init__(
        self,
        *,
        status_fn: Callable[[], Mapping[str, Any]],
        observe_fn: Callable[[], Mapping[str, Any]],
        propose_fn: Callable[[str], Any],
        execute_authorized_fn: Callable[[str], Any],
        rate_limit: int = 30,
    ):
        for callback in (status_fn, observe_fn, propose_fn, execute_authorized_fn):
            if not callable(callback):
                raise MCPSecurityError("All host callbacks must be callable.")
        if type(rate_limit) is not int or not 1 <= rate_limit <= 120:
            raise MCPSecurityError("Rate limit must be between 1 and 120 requests per minute.")
        self._status_fn, self._observe_fn = status_fn, observe_fn
        self._propose_fn, self._execute_fn = propose_fn, execute_authorized_fn
        self._limiter = _RateLimiter(limit=rate_limit)

    def call_tool(self, name: str, arguments: Mapping[str, Any] | None = None) -> Any:
        args = {} if arguments is None else arguments
        if not isinstance(name, str) or not name:
            raise MCPSecurityError("Tool name must be a non-empty string.")
        if not isinstance(args, Mapping):
            raise MCPSecurityError("Tool arguments must be an object.")
        if name not in ALLOWED_MCP_ACTIONS:
            raise MCPSecurityError("Tool is not in the Skyfall MCP allowlist.")
        if name in {"skyfall_status", "skyfall_observe"} and args:
            raise MCPSecurityError("This tool accepts no arguments.")
        if name == "skyfall_status":
            return _safe_result(dict(self._status_fn()))
        if name == "skyfall_observe":
            return _safe_result(dict(self._observe_fn()))
        if name == "skyfall_propose":
            if set(args) != {"objective"}:
                raise MCPSecurityError("skyfall_propose requires only objective.")
            objective = args.get("objective")
            if not isinstance(objective, str) or not objective.strip() or len(objective) > 500:
                raise MCPSecurityError("Objective must contain 1–500 characters.")
            proposal = self._propose_fn(objective.strip())
            # Proposals are opaque; no arbitrary data or permission fields are passed through.
            proposal_id = getattr(proposal, "proposal_id", None)
            risk_level = getattr(getattr(proposal, "risk_level", None), "name", None)
            if not isinstance(proposal_id, str) or not isinstance(risk_level, str):
                raise MCPSecurityError("Host proposer returned an invalid proposal.")
            state = "ready_for_execution" if risk_level == "L1_AUTO" else "awaiting_host_review"
            return {"proposal_id": proposal_id, "risk_level": risk_level, "status": state}
        if set(args) != {"proposal_id"}:
            raise MCPSecurityError("skyfall_execute_authorized requires only proposal_id.")
        proposal_id = args.get("proposal_id")
        if not isinstance(proposal_id, str) or not proposal_id or len(proposal_id) > 128:
            raise MCPSecurityError("Proposal ID is invalid.")
        # Host callback must require a pre-existing, unconsumed human approval; the dispatcher consumes it exactly once.
        return _safe_result(self._execute_fn(proposal_id))

    def handle_jsonrpc(self, payload: bytes | str, *, client_key: str = "local") -> dict:
        if not self._limiter.allow(client_key):
            return self._error(None, -32005, "Rate limit exceeded.")
        if isinstance(payload, bytes):
            if len(payload) > MAX_REQUEST_BYTES:
                return self._error(None, -32001, "Request body too large.")
            try:
                raw = payload.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                return self._error(None, -32700, "Parse error.")
        elif isinstance(payload, str):
            raw = payload
            if len(raw.encode("utf-8")) > MAX_REQUEST_BYTES:
                return self._error(None, -32001, "Request body too large.")
        else:
            return self._error(None, -32700, "Parse error.")
        try:
            request = json.loads(raw, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_constant)
        except (json.JSONDecodeError, ValueError, TypeError):
            return self._error(None, -32700, "Parse error.")
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
            return self._error(None, -32600, "Invalid Request.")
        if set(request) - {"jsonrpc", "id", "method", "params"}:
            return self._error(None, -32600, "Invalid Request fields.")
        request_id = request.get("id")
        if request_id is not None and (
            type(request_id) not in {str, int, float}
            or (isinstance(request_id, float) and not math.isfinite(request_id))
        ):
            return self._error(None, -32600, "Invalid Request ID.")
        method = request["method"]
        params = request.get("params", {})
        if not isinstance(params, dict):
            return self._error(request_id, -32602, "Invalid params.")
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "skyfall-local-mcp", "version": "1.0.0"},
                }
            elif method == "notifications/initialized":
                return {"jsonrpc": "2.0", "result": {}}
            elif method == "tools/list":
                result = {"tools": MCP_TOOLS}
            elif method == "tools/call":
                if set(params) - {"name", "arguments"} or not isinstance(params.get("name"), str):
                    raise MCPSecurityError("tools/call accepts only name and arguments.")
                name = params["name"]
                arguments = params.get("arguments", {})
                if not isinstance(arguments, dict):
                    raise MCPSecurityError("Tool arguments must be an object.")
                value = self.call_tool(name, arguments)
                result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False, allow_nan=False)}], "isError": False}
            else:
                return self._error(request_id, -32601, "Method not found.")
            response = {"jsonrpc": "2.0", "result": result}
            if request_id is not None:
                response["id"] = request_id
            return response
        except MCPSecurityError as exc:
            return self._error(request_id, -32001, str(exc))
        except Exception as exc:
            # Avoid exposing stack traces or arbitrary exception strings to MCP clients.
            return self._error(request_id, -32000, f"Host operation failed ({type(exc).__name__}).")

    @staticmethod
    def _error(request_id, code: int, message: str) -> dict:
        response = {"jsonrpc": "2.0", "error": {"code": code, "message": message}}
        if request_id is not None:
            response["id"] = request_id
        return response


def create_local_http_server(
    service: SkyfallMCPService, *, host: str = "127.0.0.1", port: int = 0,
    bearer_token: str,
) -> ThreadingHTTPServer:
    if not isinstance(service, SkyfallMCPService):
        raise MCPSecurityError("A SkyfallMCPService is required.")
    safe_host = validate_loopback_host(host)
    if type(port) is not int or not 0 <= port <= 65535:
        raise MCPSecurityError("MCP port must be an integer between 0 and 65535.")
    token = validate_bearer_token(bearer_token)

    class Handler(BaseHTTPRequestHandler):
        server_version = "SkyfallMCP/1.0"
        sys_version = ""

        def log_message(self, _format, *args):
            # Do not log request bodies, tool args, bearer tokens, or user data.
            return

        def do_POST(self):
            if self.path != "/mcp":
                self.send_response(404)
                self.end_headers()
                return
            peer = self.client_address[0]
            try:
                peer_is_loopback = ipaddress.ip_address(peer).is_loopback
            except ValueError:
                peer_is_loopback = False
            expected_port = int(self.server.server_address[1])
            if (
                not peer_is_loopback
                or not validate_http_host_header(
                    self.headers.get("Host", ""), expected_port=expected_port,
                )
            ):
                self.send_response(421)
                self.end_headers()
                return
            origin = self.headers.get("Origin")
            if origin is not None and not validate_http_origin_header(
                origin, expected_port=expected_port,
            ):
                self.send_response(403)
                self.end_headers()
                return
            header = self.headers.get("Authorization", "")
            supplied = header[7:] if header.startswith("Bearer ") else ""
            if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8")):
                self.send_response(401)
                self.send_header("WWW-Authenticate", "Bearer")
                self.end_headers()
                return
            if self.headers.get_content_type() != "application/json":
                self.send_response(415)
                self.end_headers()
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self.send_response(400)
                self.end_headers()
                return
            if length <= 0 or length > MAX_REQUEST_BYTES:
                self.send_response(413 if length > MAX_REQUEST_BYTES else 400)
                self.end_headers()
                return
            body = self.rfile.read(length)
            reply = json.dumps(service.handle_jsonrpc(body, client_key=self.client_address[0]), ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(reply)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(reply)

    class LocalThreadingHTTPServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = False

    if ":" in safe_host:
        import socket
        LocalThreadingHTTPServer.address_family = socket.AF_INET6
    try:
        return LocalThreadingHTTPServer((safe_host, port), Handler)
    except OSError as exc:
        raise MCPSecurityError(f"Could not bind the local MCP listener ({type(exc).__name__}).") from None


__all__ = [
    "ALLOWED_MCP_ACTIONS", "MAX_REQUEST_BYTES", "MCP_TOOLS", "MCPSecurityError",
    "PROTOCOL_VERSION", "SkyfallMCPService", "create_local_http_server",
    "validate_bearer_token", "validate_loopback_host",
    "validate_http_host_header", "validate_http_origin_header",
]
