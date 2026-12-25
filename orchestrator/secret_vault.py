"""Process-local storage for sensitive parameter values.

References may be carried through an in-memory proposal, but the values are
never serialized into proposal params, SQLite state, logs, or approval receipts.
This is an ephemeral safety boundary, not an encrypted durable secret store.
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
        self._values: dict[str, tuple[str, float]] = {}

    def put(self, value: str) -> SecretParamRef:
        if not isinstance(value, str) or not value or len(value) > 2000:
            raise SecretVaultError("Secret parameter must contain 1–2000 characters.")
        if any(ord(char) < 32 and char not in "\n\t" for char in value):
            raise SecretVaultError("Secret parameter contains unsupported control characters.")
        token = "sv1:" + uuid4().hex
        expires_at = self._now() + self.ttl_seconds
        with self._lock:
            self._purge_expired_locked()
            self._values[token] = (value, expires_at)
        return SecretParamRef(token)

    def peek(self, reference: SecretParamRef | str) -> str:
        """Read for a trusted, transient approval preview without consuming the value."""
        token = reference.token if isinstance(reference, SecretParamRef) else reference
        if not isinstance(token, str) or not token.startswith("sv1:") or len(token) > 64:
            raise SecretVaultError("Secret parameter reference is invalid.")
        with self._lock:
            item = self._values.get(token)
            if item is None:
                raise SecretVaultError("Secret parameter is missing or expired.")
            value, expires_at = item
            if self._now() >= expires_at:
                self._values.pop(token, None)
                raise SecretVaultError("Secret parameter has expired.")
            return value

    def take(self, reference: SecretParamRef | str) -> str:
        """Remove a value and return it exactly once; references cannot be replayed."""
        token = reference.token if isinstance(reference, SecretParamRef) else reference
        if not isinstance(token, str) or not token.startswith("sv1:") or len(token) > 64:
            raise SecretVaultError("Secret parameter reference is invalid.")
        with self._lock:
            item = self._values.pop(token, None)
            if item is None:
                raise SecretVaultError("Secret parameter is missing, expired, or already consumed.")
            value, expires_at = item
            if self._now() >= expires_at:
                raise SecretVaultError("Secret parameter has expired.")
            return value

    def discard(self, reference: SecretParamRef | str) -> bool:
        token = reference.token if isinstance(reference, SecretParamRef) else reference
        if not isinstance(token, str):
            return False
        with self._lock:
            return self._values.pop(token, None) is not None

    def clear(self) -> None:
        """Drop all held references during task shutdown or cancellation."""
        with self._lock:
            self._values.clear()

    def _purge_expired_locked(self) -> None:
        now = self._now()
        expired = [token for token, (_, expires_at) in self._values.items() if now >= expires_at]
        for token in expired:
            self._values.pop(token, None)

    def __len__(self) -> int:
        with self._lock:
            self._purge_expired_locked()
            return len(self._values)

    def __repr__(self) -> str:
        return f"SessionVault(entries={len(self)})"


__all__ = ["SecretParamRef", "SecretVaultError", "SessionVault"]
