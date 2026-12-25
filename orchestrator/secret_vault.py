"""Process-local storage for sensitive parameter values.

References may be carried through an in-memory proposal, but the values are
never serialized into proposal params, SQLite state, logs, or approval receipts.
The vault stores mutable UTF-8 buffers and overwrites those buffers on consume,
expiry, discard and clear. Python strings/copies returned to a trusted sink cannot
be reliably zeroized; this is best-effort process-memory hygiene, not encryption.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import hmac
import re
import threading
import time
from uuid import uuid4


_CREDENTIAL_PATTERNS = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    r"\b(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|xox[baprs]-[A-Za-z0-9-]{10,})\b",
    r"\b(?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token|client[_ -]?secret|password|passwd|secret)\s*[:=]\s*['\"]?[^\s,;}\"']{8,}",
    r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}",
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}\b",
    r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
))


def contains_credential_material(value, *, _depth: int = 0) -> bool:
    """Conservatively detect common credential formats in JSON-like values.

    This is a fail-closed tripwire for well-known key/token shapes, not a
    complete secret scanner. Deep or unsupported nested input is treated as
    sensitive rather than recursively traversed without bound.
    """
    if _depth > 16:
        return True
    if isinstance(value, str):
        return any(pattern.search(value) is not None for pattern in _CREDENTIAL_PATTERNS)
    if isinstance(value, Mapping):
        return any(
            contains_credential_material(key, _depth=_depth + 1)
            or contains_credential_material(item, _depth=_depth + 1)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(
            contains_credential_material(item, _depth=_depth + 1)
            for item in value
        )
    return False


class SecretVaultError(RuntimeError):
    """A secret reference is missing, expired, consumed, or invalid."""


@dataclass(frozen=True, repr=False)
class SecretParamRef:
    """Opaque, non-secret handle to one value held by a SessionVault."""

    token: str

    def __post_init__(self) -> None:
        if not isinstance(self.token, str) or not self.token.startswith("sv1:") or len(self.token) > 64:
            raise SecretVaultError("Secret parameter reference is invalid.")

    def __repr__(self) -> str:
        return "SecretParamRef(<redacted>)"


@dataclass(frozen=True, repr=False)
class SecretSinkCapability:
    """Unforgeable-in-process capability for one named local secret sink."""

    token: str
    caller_skill: str

    def __repr__(self) -> str:
        return f"SecretSinkCapability(caller_skill={self.caller_skill!r}, token=<redacted>)"


class SessionVault:
    """Thread-safe, memory-only, expiring vault with one-time value consumption."""

    def __init__(self, *, ttl_seconds: int = 300, now=None):
        if type(ttl_seconds) is not int or not 10 <= ttl_seconds <= 3600:
            raise SecretVaultError("Session vault TTL must be between 10 and 3600 seconds.")
        self.ttl_seconds = ttl_seconds
        self._now = now or time.monotonic
        self._lock = threading.RLock()
        self._values: dict[str, tuple[bytearray, float]] = {}
        self._sink_capabilities: dict[str, str] = {}

    @staticmethod
    def _wipe(buffer: bytearray) -> None:
        """Best-effort overwrite of the mutable buffer owned by this vault."""
        if isinstance(buffer, bytearray):
            buffer[:] = b"\x00" * len(buffer)

    def put(self, value: str) -> SecretParamRef:
        if not isinstance(value, str) or not value or len(value) > 2000:
            raise SecretVaultError("Secret parameter must contain 1–2000 characters.")
        if any(ord(char) < 32 and char not in "\n\t" for char in value):
            raise SecretVaultError("Secret parameter contains unsupported control characters.")
        token = "sv1:" + uuid4().hex
        expires_at = self._now() + self.ttl_seconds
        buffer = bytearray(value.encode("utf-8"))
        with self._lock:
            self._purge_expired_locked()
            self._values[token] = (buffer, expires_at)
        return SecretParamRef(token)

    def put_payload(self, value: str, *, max_bytes: int = 65536) -> SecretParamRef:
        """Store a JSON-encoded sensitive payload for one trusted V4 skill sink.

        The payload must already be JSON text. It is held only in a mutable
        UTF-8 buffer and is never serialized into task state or approval data.
        """
        if not isinstance(value, str) or not value:
            raise SecretVaultError("Sensitive payload must be non-empty JSON text.")
        if type(max_bytes) is not int or not 1 <= max_bytes <= 262144:
            raise SecretVaultError("Sensitive payload byte limit is invalid.")
        encoded = value.encode("utf-8")
        if not encoded or len(encoded) > max_bytes:
            raise SecretVaultError("Sensitive payload exceeds its configured byte limit.")
        token = "sv1:" + uuid4().hex
        expires_at = self._now() + self.ttl_seconds
        buffer = bytearray(encoded)
        with self._lock:
            self._purge_expired_locked()
            self._values[token] = (buffer, expires_at)
        return SecretParamRef(token)

    def issue_local_sink_capability(self, caller_skill: str) -> SecretSinkCapability:
        """Issue a capability only for the Windows text sink or one named V4 skill."""
        allowed = (
            caller_skill == "windows_host.text_entry"
            or (
                isinstance(caller_skill, str)
                and caller_skill.startswith("v4_skill:")
                and re.fullmatch(r"v4_skill:[a-z][a-z0-9_]{0,63}", caller_skill) is not None
            )
        )
        if not allowed:
            raise SecretVaultError("This caller is not an approved local secret sink.")
        with self._lock:
            token = self._sink_capabilities.get(caller_skill)
            if token is None:
                token = uuid4().hex
                self._sink_capabilities[caller_skill] = token
            return SecretSinkCapability(token=token, caller_skill=caller_skill)

    def _authorize_sink(self, caller_skill: str, capability: SecretSinkCapability) -> None:
        if not isinstance(capability, SecretSinkCapability) or capability.caller_skill != caller_skill:
            raise SecretVaultError("A matching local secret-sink capability is required.")
        expected = self._sink_capabilities.get(caller_skill)
        if not isinstance(expected, str) or not hmac.compare_digest(expected, capability.token):
            raise SecretVaultError("Local secret-sink capability is invalid or revoked.")

    def take_for_local_sink(
        self,
        reference: SecretParamRef | str,
        *,
        caller_skill: str,
        capability: SecretSinkCapability,
    ) -> str:
        """Consume a secret exactly once for the explicitly authorized local sink."""
        token = reference.token if isinstance(reference, SecretParamRef) else reference
        if not isinstance(token, str) or not token.startswith("sv1:") or len(token) > 64:
            raise SecretVaultError("Secret parameter reference is invalid.")
        with self._lock:
            self._authorize_sink(caller_skill, capability)
            item = self._values.pop(token, None)
            if item is None:
                raise SecretVaultError("Secret parameter is missing, expired, or already consumed.")
            buffer, expires_at = item
            if self._now() >= expires_at:
                self._wipe(buffer)
                raise SecretVaultError("Secret parameter has expired.")
            raw = bytes(buffer)
            self._wipe(buffer)
        return raw.decode("utf-8")

    def peek_for_local_sink(
        self,
        reference: SecretParamRef | str,
        *,
        caller_skill: str,
        capability: SecretSinkCapability,
    ) -> str:
        """Return a transient preview copy only to the explicitly authorized local sink."""
        token = reference.token if isinstance(reference, SecretParamRef) else reference
        if not isinstance(token, str) or not token.startswith("sv1:") or len(token) > 64:
            raise SecretVaultError("Secret parameter reference is invalid.")
        with self._lock:
            self._authorize_sink(caller_skill, capability)
            item = self._values.get(token)
            if item is None:
                raise SecretVaultError("Secret parameter is missing or expired.")
            buffer, expires_at = item
            if self._now() >= expires_at:
                self._values.pop(token, None)
                self._wipe(buffer)
                raise SecretVaultError("Secret parameter has expired.")
            return bytes(buffer).decode("utf-8")

    def take(self, reference: SecretParamRef | str) -> str:
        """Direct secret reads are disabled; use a capability-bound local sink."""
        raise SecretVaultError("Direct secret reads are forbidden; use take_for_local_sink().")

    def peek(self, reference: SecretParamRef | str) -> str:
        """Direct secret previews are disabled; use a capability-bound local sink."""
        raise SecretVaultError("Direct secret previews are forbidden; use peek_for_local_sink().")

    def contains(self, reference: SecretParamRef | str) -> bool:
        """Return whether an unexpired handle is still owned by this vault."""
        token = reference.token if isinstance(reference, SecretParamRef) else reference
        if not isinstance(token, str) or not token.startswith("sv1:") or len(token) > 64:
            return False
        with self._lock:
            self._purge_expired_locked()
            return token in self._values

    def discard(self, reference: SecretParamRef | str) -> bool:
        token = reference.token if isinstance(reference, SecretParamRef) else reference
        if not isinstance(token, str):
            return False
        with self._lock:
            item = self._values.pop(token, None)
            if item is None:
                return False
            self._wipe(item[0])
            return True

    def clear(self) -> None:
        """Overwrite all vault-owned buffers during task shutdown or cancellation."""
        with self._lock:
            for buffer, _expires_at in self._values.values():
                self._wipe(buffer)
            self._values.clear()
            self._sink_capabilities.clear()

    def _purge_expired_locked(self) -> None:
        now = self._now()
        expired = [token for token, (_buffer, expires_at) in self._values.items() if now >= expires_at]
        for token in expired:
            buffer, _expires_at = self._values.pop(token)
            self._wipe(buffer)

    def __len__(self) -> int:
        with self._lock:
            self._purge_expired_locked()
            return len(self._values)

    def __repr__(self) -> str:
        return f"SessionVault(entries={len(self)})"


__all__ = ["SecretParamRef", "SecretSinkCapability", "SecretVaultError", "SessionVault"]
