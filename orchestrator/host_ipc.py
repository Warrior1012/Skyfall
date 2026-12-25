"""Versioned local IPC protocol for Skyfall Central Host.

Uses length-prefixed UTF-8 JSON only. Never uses pickle or accepts executable
objects. On Windows, pipe names are isolated per user SID and verified via
Named Pipe DACL and OS-level client identity checks.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
import os
import struct
import sys
import threading
import time
from typing import Any, Callable, Mapping

from .secret_vault import contains_credential_material
from uuid import uuid4

IPC_PROTOCOL_VERSION = "1.0"
MAX_IPC_MESSAGE_BYTES = 64 * 1024
MAX_REPLAY_WINDOW = 512
_HEADER_STRUCT = struct.Struct(">I")

ALLOWED_IPC_OPERATIONS = frozenset({
    "host_health",
    "skyfall_status",
    "skyfall_observe",
    "skyfall_propose",
    "skyfall_execute_authorized",
    "skyfall_stop",
    "host_shutdown",
})

# Stop is routed on a high-priority control path independent of ordinary work.
HIGH_PRIORITY_OPERATIONS = frozenset({"skyfall_stop", "host_shutdown"})


class HostIPCError(RuntimeError):
    """Local IPC framing, schema, identity, replay or transport failure."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_non_finite(value: str):
    raise ValueError(f"Non-finite JSON constant rejected: {value}")


def windows_pipe_name(user_sid: str | None = None, *, version: str = "v1") -> str:
    """Return a versioned, per-user Windows Named Pipe path."""
    if not isinstance(version, str) or not version.isalnum():
        raise HostIPCError("E_IPC_CONFIG", "Pipe version must be alphanumeric.")
    sid = (user_sid or "").strip()
    if not sid:
        if sys.platform == "win32":
            import win32api
            import win32security

            token = win32security.OpenProcessToken(
                win32api.GetCurrentProcess(), win32security.TOKEN_QUERY
            )
            try:
                user_sid_obj = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
                sid = win32security.ConvertSidToStringSid(user_sid_obj)
            finally:
                token.Close()
        else:
            sid = f"uid-{os.getuid()}"
    safe_sid = "".join(ch for ch in sid if ch.isalnum() or ch in "-_")
    if not safe_sid:
        raise HostIPCError("E_IPC_CONFIG", "User SID could not be normalized for pipe naming.")
    return rf"\\.\pipe\Skyfall.CentralHost.{version}.{safe_sid}"


@dataclass(frozen=True)
class IPCRequest:
    protocol_version: str
    message_type: str
    request_id: str
    operation: str
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_version": self.protocol_version,
            "message_type": self.message_type,
            "request_id": self.request_id,
            "operation": self.operation,
            "payload": self.payload,
        }


@dataclass(frozen=True)
class IPCResponse:
    protocol_version: str
    message_type: str
    request_id: str
    status: str
    payload: dict[str, Any]
    error_code: str | None = None
    error_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "protocol_version": self.protocol_version,
            "message_type": self.message_type,
            "request_id": self.request_id,
            "status": self.status,
            "payload": self.payload,
        }
        if self.error_code is not None:
            data["error_code"] = self.error_code
        if self.error_message is not None:
            data["error_message"] = self.error_message
        return data


def encode_frame(message: Mapping[str, Any]) -> bytes:
    """Serialize bounded JSON while preventing raw credential transit over IPC."""
    if contains_credential_material(message):
        raise HostIPCError(
            "E_IPC_SECRET",
            "IPC payload contains credential-like material; transfer only an authorized vault reference.",
        )
    try:
        body = json.dumps(
            message, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError):
        raise HostIPCError("E_IPC_ENCODE", "IPC message is not finite JSON.") from None
    if len(body) > MAX_IPC_MESSAGE_BYTES:
        raise HostIPCError("E_IPC_SIZE", "IPC message exceeds the 64 KiB limit.")
    return _HEADER_STRUCT.pack(len(body)) + body


def decode_frame(raw: bytes) -> dict[str, Any]:
    """Decode one complete length-prefixed UTF-8 JSON frame strictly."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < _HEADER_STRUCT.size:
        raise HostIPCError("E_IPC_FRAME", "IPC frame is truncated or missing header.")
    (length,) = _HEADER_STRUCT.unpack_from(raw, 0)
    if length <= 0 or length > MAX_IPC_MESSAGE_BYTES:
        raise HostIPCError("E_IPC_SIZE", "IPC frame length is outside allowed bounds.")
    body = bytes(raw[_HEADER_STRUCT.size:])
    if len(body) != length:
        raise HostIPCError("E_IPC_FRAME", "IPC frame body length does not match header.")
    try:
        text = body.decode("utf-8", errors="strict")
        parsed = json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_non_finite,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise HostIPCError("E_IPC_JSON", "IPC frame contains invalid UTF-8 or JSON.") from None
    if not isinstance(parsed, dict):
        raise HostIPCError("E_IPC_SCHEMA", "IPC message must be a JSON object.")
    if contains_credential_material(parsed):
        raise HostIPCError(
            "E_IPC_SECRET",
            "IPC frame contains credential-like material; transfer only an authorized vault reference.",
        )
    return parsed


def validate_ipc_request(data: Mapping[str, Any]) -> IPCRequest:
    if not isinstance(data, Mapping):
        raise HostIPCError("E_IPC_SCHEMA", "IPC request must be a JSON object.")
    expected = {"protocol_version", "message_type", "request_id", "operation", "payload"}
    if set(data.keys()) != expected:
        raise HostIPCError("E_IPC_SCHEMA", "IPC request has missing or unexpected fields.")
    if data["protocol_version"] != IPC_PROTOCOL_VERSION:
        raise HostIPCError("E_IPC_VERSION", "Unsupported IPC protocol version.")
    if data["message_type"] != "request":
        raise HostIPCError("E_IPC_SCHEMA", "IPC message_type must be 'request'.")
    request_id = data["request_id"]
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 128:
        raise HostIPCError("E_IPC_SCHEMA", "IPC request_id is invalid.")
    operation = data["operation"]
    if not isinstance(operation, str) or operation not in ALLOWED_IPC_OPERATIONS:
        raise HostIPCError("E_IPC_OPERATION", "IPC operation is not in the allowlist.")
    payload = data["payload"]
    if not isinstance(payload, dict):
        raise HostIPCError("E_IPC_SCHEMA", "IPC payload must be a JSON object.")
    return IPCRequest(
        protocol_version=IPC_PROTOCOL_VERSION,
        message_type="request",
        request_id=request_id,
        operation=operation,
        payload=dict(payload),
    )


class ReplayGuard:
    """Bounded duplicate/replay tracker for IPC request IDs."""

    def __init__(self, *, max_entries: int = MAX_REPLAY_WINDOW):
        self._max_entries = max(16, int(max_entries))
        self._seen_set: set[str] = set()
        self._seen_order: deque[str] = deque()
        self._lock = threading.Lock()

    def accept(self, request_id: str) -> bool:
        with self._lock:
            if request_id in self._seen_set:
                return False
            self._seen_set.add(request_id)
            self._seen_order.append(request_id)
            while len(self._seen_order) > self._max_entries:
                evicted = self._seen_order.popleft()
                self._seen_set.discard(evicted)
            return True


class LocalIPCClient:
    """Thin client that sends framed, validated requests to a Central Host handler."""

    def __init__(
        self,
        dispatch_frame: Callable[[bytes], bytes],
        *,
        timeout_seconds: float = 30.0,
    ):
        if not callable(dispatch_frame):
            raise HostIPCError("E_IPC_CONFIG", "dispatch_frame must be callable.")
        self._dispatch_frame = dispatch_frame
        self.timeout_seconds = float(timeout_seconds)

    def call(
        self,
        operation: str,
        payload: dict[str, Any] | None = None,
        *,
        request_id: str | None = None,
    ) -> IPCResponse:
        if operation not in ALLOWED_IPC_OPERATIONS:
            raise HostIPCError("E_IPC_OPERATION", "IPC operation is not in the allowlist.")
        rid = request_id or uuid4().hex
        req = IPCRequest(
            protocol_version=IPC_PROTOCOL_VERSION,
            message_type="request",
            request_id=rid,
            operation=operation,
            payload=dict(payload or {}),
        )
        raw_req = encode_frame(req.to_dict())
        started = time.monotonic()
        try:
            raw_resp = self._dispatch_frame(raw_req)
        except Exception as exc:
            if time.monotonic() - started >= self.timeout_seconds:
                raise HostIPCError("E_IPC_TIMEOUT", "Local IPC handler exceeded its time limit.") from None
            raise HostIPCError("E_IPC_DISCONNECTED", f"Local IPC dispatch failed ({type(exc).__name__}).") from None
        if time.monotonic() - started > self.timeout_seconds:
            raise HostIPCError("E_IPC_TIMEOUT", "Local IPC handler exceeded its time limit.")
        data = decode_frame(raw_resp)
        if data.get("request_id") != rid:
            raise HostIPCError("E_IPC_CORRELATION", "IPC response request_id mismatch.")
        if data.get("protocol_version") != IPC_PROTOCOL_VERSION:
            raise HostIPCError("E_IPC_VERSION", "Unsupported IPC response version.")
        if data.get("message_type") != "response" or data.get("status") not in {"ok", "error"}:
            raise HostIPCError("E_IPC_SCHEMA", "IPC response has an invalid message type or status.")
        payload_result = data.get("payload")
        if not isinstance(payload_result, dict):
            raise HostIPCError("E_IPC_SCHEMA", "IPC response payload must be an object.")
        return IPCResponse(
            protocol_version=IPC_PROTOCOL_VERSION,
            message_type="response",
            request_id=rid,
            status=data["status"],
            payload=dict(payload_result),
            error_code=data.get("error_code"),
            error_message=data.get("error_message"),
        )


def verify_windows_pipe_client_pid(pipe_handle) -> int:
    """Return the trusted OS-level PID of a connected Windows Named Pipe client."""
    if sys.platform != "win32":
        raise HostIPCError("E_IPC_PLATFORM", "Named Pipe PID verification requires Windows.")
    import ctypes
    from ctypes import wintypes

    pid = wintypes.ULONG(0)
    ok = ctypes.windll.kernel32.GetNamedPipeClientProcessId(
        wintypes.HANDLE(int(pipe_handle)),
        ctypes.byref(pid),
    )
    if not ok or pid.value == 0:
        raise HostIPCError("E_IPC_IDENTITY", "Could not verify Named Pipe client PID.")
    return int(pid.value)


__all__ = [
    "ALLOWED_IPC_OPERATIONS",
    "HIGH_PRIORITY_OPERATIONS",
    "HostIPCError",
    "IPCRequest",
    "IPCResponse",
    "IPC_PROTOCOL_VERSION",
    "LocalIPCClient",
    "MAX_IPC_MESSAGE_BYTES",
    "ReplayGuard",
    "decode_frame",
    "encode_frame",
    "validate_ipc_request",
    "verify_windows_pipe_client_pid",
    "windows_pipe_name",
]
