"""Process-local storage for sensitive parameter values.

References may be carried through an in-memory proposal, but the values are
never serialized into proposal params, SQLite state, logs, or approval receipts.
The vault stores mutable UTF-8 buffers and overwrites those buffers on consume,
expiry, discard and clear. Python strings/copies returned to a trusted sink cannot
be reliably zeroized; this is best-effort process-memory hygiene, not encryption.
"""
from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from uuid import uuid4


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


class SessionVault:
    """Thread-safe, memory-only, expiring vault with one-time value consumption."""

    def __init__(self, *, ttl_seconds: int = 300, now=None):
        if type(ttl_seconds) is not int or not 10 <= ttl_seconds <= 3600:
            raise SecretVaultError("Session vault TTL must be between 10 and 3600 seconds.")
        self.ttl_seconds = ttl_seconds
        self._now = now or time.monotonic
        self._lock = threading.RLock()
        self._values: dict[str, tuple[bytearray, float]] = {}

    @staticmethod
    def _wipe(buffer: bytearray) -> None:
        """Best-effort overwrite of the mutable buffer owned by this vault."""
        if isinstance(buffer, bytearray):
            buffer[:] = b"\\x00" * len(buffer)

    def put(self, value: str) -> SecretParamRef:
        if not isinstance(value, str) or not value or len(value) > 2000:
            raise SecretVaultError("Secret parameter must contain 1–2000 characters.")
        if any(ord(char) < 32 and char not in "\\n\\t" for char in value):
            raise SecretVaultError("Secret parameter contains unsupported control characters.")
        token = "sv1:" + uuid4().hex
        expires_at = self._now() + self.ttl_seconds
        buffer = bytearray(value.encode("utf-8"))
        with self._lock:
            self._purge_expired_locked()
            self._values[token] = (buffer, expires_at)
        return SecretParamRef(token)

    def peek(self, reference: SecretParamRef | str) -> str:
        """Return a transient copy for a trusted approval preview; do not persist it."""
        token = reference.token if isinstance(reference, SecretParamRef) else reference
        if not isinstance(token, str) or not token.startswith("sv1:") or len(token) > 64:
            raise SecretVaultError("Secret parameter reference is invalid.")
        with self._lock:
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
        """Consume once, wiping the vault-owned byte buffer before returning a sink copy."""
        token = reference.token if isinstance(reference, SecretParamRef) else reference
        if not isinstance(token, str) or not token.startswith("sv1:") or len(token) > 64:
            raise SecretVaultError("Secret parameter reference is invalid.")
        with self._lock:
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


__all__ = ["SecretParamRef", "SecretVaultError", "SessionVault"]
