"""Optional secret storage backed only by Windows Credential Manager.

Skyfall never writes API keys or provider tokens into config files or logs.
This module refuses keyring fallback backends that may store secrets in plaintext.
"""
from __future__ import annotations

import re
import sys


class SecureStoreError(RuntimeError):
    """A secret could not be stored in an OS-backed credential vault."""


_SERVICE = "Skydive-Lite"


def _secure_keyring():
    if sys.platform != "win32":
        raise SecureStoreError("Secure credential storage is supported only on Windows.")
    try:
        import keyring
        from keyring.backends.Windows import WinVaultKeyring
    except Exception:
        raise SecureStoreError("Windows Credential Manager support is unavailable.") from None
    backend = keyring.get_keyring()
    if not isinstance(backend, WinVaultKeyring):
        raise SecureStoreError(
            "The active keyring backend is not Windows Credential Manager; refusing insecure fallback."
        )
    return keyring


def _validate_name(name: str) -> str:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name):
        raise ValueError("Credential name must use 1–64 letters, digits, dots, underscores or hyphens.")
    return name


def set_secret(name: str, value: str) -> None:
    """Store a secret in the current Windows user's Credential Manager vault."""
    key = _validate_name(name)
    if not isinstance(value, str) or not value or len(value) > 16384:
        raise ValueError("Secret must contain 1–16384 characters.")
    try:
        _secure_keyring().set_password(_SERVICE, key, value)
    except SecureStoreError:
        raise
    except Exception as exc:
        raise SecureStoreError(
            f"Windows Credential Manager write failed ({type(exc).__name__})."
        ) from None


def get_secret(name: str) -> str | None:
    """Read a secret from the current Windows user's Credential Manager vault."""
    key = _validate_name(name)
    try:
        return _secure_keyring().get_password(_SERVICE, key)
    except SecureStoreError:
        raise
    except Exception as exc:
        raise SecureStoreError(
            f"Windows Credential Manager read failed ({type(exc).__name__})."
        ) from None


def delete_secret(name: str) -> bool:
    """Delete a secret; return false only when no such credential exists."""
    key = _validate_name(name)
    keyring = _secure_keyring()
    if keyring.get_password(_SERVICE, key) is None:
        return False
    try:
        keyring.delete_password(_SERVICE, key)
        return True
    except Exception as exc:
        raise SecureStoreError(
            f"Windows Credential Manager delete failed ({type(exc).__name__})."
        ) from None


__all__ = ["SecureStoreError", "delete_secret", "get_secret", "set_secret"]
