"""Privacy-conscious rotating logs for Skyfall.

Only operational metadata should be logged. This filter is defense in depth:
it redacts common credential formats and URL query secrets before records reach
any configured handler. It is not a substitute for avoiding raw task/screen text.
"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re

from .secret_vault import contains_credential_material

_SECRET_ASSIGNMENT = re.compile(
    r"""(?i)(["']?(?:password|passwd|passphrase|secret|client[_-]?secret|api[_-]?key|access[_-]?token|refresh[_-]?token|authorization|cookie|otp|one[_-]?time[_-]?code)["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;}\]]+)"""
)
_BEARER = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]+")
_URL_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:access_token|refresh_token|token|api_key|key|secret|code|session|auth)=)[^&#\s]+"
)
_SECRET_HEADER = re.compile(r"(?i)\b(x-api-key|x-auth-token)\s*:\s*[^\s,;]+")

_OPAQUE_CREDENTIALS = re.compile(
    r"(?i)\b(?:"
    r"sk-[A-Za-z0-9_-]{20,}|"
    r"gh[pousr]_[A-Za-z0-9_]{20,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|"
    r"AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{30,}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,}"
    r")\b|"
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,}\b|"
    r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"
)


def redact_sensitive_text(value: object) -> str:
    """Return a best-effort redacted string without mutating the caller value."""
    text = str(value)
    text = _BEARER.sub(r"\1[REDACTED]", text)
    text = _SECRET_ASSIGNMENT.sub(r"\1[REDACTED]", text)
    text = _URL_QUERY_SECRET.sub(r"\1[REDACTED]", text)
    text = _SECRET_HEADER.sub(r"\1: [REDACTED]", text)
    # Preserve field-level placeholders while still scanning for opaque
    # provider tokens under innocuous labels. A short sentinel prevents the
    # shared scanner from treating placeholders as fresh credentials or
    # joining a redacted assignment to the next log field.
    if contains_credential_material(text.replace("[REDACTED]", "x")):
        return "[REDACTED]"
    return text


class RedactingFilter(logging.Filter):
    """Redact the rendered message and exception text before a handler sees it."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = "[unrenderable log message]"
        record.msg = redact_sensitive_text(rendered)
        record.args = ()
        if record.exc_info:
            try:
                record.exc_text = redact_sensitive_text(
                    logging.Formatter().formatException(record.exc_info)
                )
            except Exception:
                record.exc_text = "[exception details redacted]"
            record.exc_info = None
        if record.stack_info:
            record.stack_info = redact_sensitive_text(record.stack_info)
        return True


def configure_logging(
    data_dir: str | Path,
    *,
    level: int = logging.INFO,
    max_bytes: int = 2 * 1024 * 1024,
    backup_count: int = 5,
) -> logging.Logger:
    """Configure a single rotating UTF-8 log under the per-user data directory."""
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1024:
        raise ValueError("max_bytes must be an integer of at least 1024.")
    if isinstance(backup_count, bool) or not isinstance(backup_count, int) or backup_count < 1:
        raise ValueError("backup_count must be a positive integer.")

    data_root = Path(data_dir).expanduser().absolute()
    if data_root.exists() and data_root.is_symlink():
        raise ValueError("data directory must not be a symbolic link.")
    log_dir = data_root / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    if log_dir.is_symlink():
        raise ValueError("log directory must not be a symbolic link.")
    log_path = log_dir / "skyfall.log"
    if log_path.exists() and log_path.is_symlink():
        raise ValueError("log file must not be a symbolic link.")

    logger = logging.getLogger("skyfall")
    logger.setLevel(level)
    logger.propagate = False
    for handler in tuple(logger.handlers):
        if getattr(handler, "_skyfall_owned", False):
            logger.removeHandler(handler)
            handler.close()

    handler = RotatingFileHandler(
        log_path,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
        delay=True,
    )
    handler._skyfall_owned = True
    handler.addFilter(RedactingFilter())
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s"
    ))
    logger.addHandler(handler)
    return logger


__all__ = ["RedactingFilter", "configure_logging", "redact_sensitive_text"]
