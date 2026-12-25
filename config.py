"""Runtime configuration for Skyfall V2/V4."""
from dataclasses import dataclass
from pathlib import Path
import os
from urllib.parse import urlsplit

APP_NAME = "Skydive-Lite"
_VALID_PRIVACY_MODES = frozenset({"PRIVATE", "FREE_CLOUD_OPT_IN", "PAID_BYOK"})
_LOCAL_OLLAMA_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _default_data_dir() -> Path:
    local_app_data = (os.environ.get("LOCALAPPDATA") or "").strip()
    base = Path(local_app_data) if local_app_data else Path.home()
    return base / APP_NAME


DATA_DIR = _default_data_dir()
DB_PATH = DATA_DIR / "skydive.db"


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
        return value if value >= 0 else default
    except ValueError:
        return default


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
        return value if value >= minimum else default
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().casefold()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


@dataclass(frozen=True)
class AppConfig:
    privacy_mode: str = "PRIVATE"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:3b"
    ollama_vision_model: str = ""
    ollama_vision_reserved_vram_mb: int = 4096
    cloud_provider: str = "groq"
    cloud_base_url: str = "https://api.groq.com/openai/v1"
    cloud_model: str = ""
    request_timeout_seconds: int = 45
    monthly_budget_usd: float = 1.00
    retention_days: int = 14
    max_steps_per_task: int = 15
    save_history: bool = True


def validate_app_config(config: AppConfig) -> AppConfig:
    """Reject unsafe runtime overrides instead of silently relaxing boundaries."""
    if config.privacy_mode not in _VALID_PRIVACY_MODES:
        raise ValueError("SKYDIVE_PRIVACY_MODE must be PRIVATE, FREE_CLOUD_OPT_IN or PAID_BYOK.")

    try:
        ollama = urlsplit(config.ollama_base_url)
        ollama_port = ollama.port
    except (AttributeError, TypeError, ValueError):
        raise ValueError("OLLAMA_BASE_URL must be a valid localhost URL.") from None
    if (
        ollama.scheme != "http"
        or (ollama.hostname or "").casefold() not in _LOCAL_OLLAMA_HOSTS
        or ollama.username is not None
        or ollama.password is not None
        or ollama.query
        or ollama.fragment
        or ollama.path not in {"", "/"}
        or (ollama_port is not None and not 1 <= ollama_port <= 65535)
    ):
        raise ValueError(
            "OLLAMA_BASE_URL must use plain HTTP on localhost, 127.0.0.1 or ::1; remote Ollama is blocked."
        )

    try:
        cloud = urlsplit(config.cloud_base_url)
        cloud_port = cloud.port
    except (AttributeError, TypeError, ValueError):
        raise ValueError("SKYDIVE_CLOUD_BASE_URL must be a valid HTTPS URL.") from None
    if (
        cloud.scheme != "https"
        or not cloud.hostname
        or cloud.username is not None
        or cloud.password is not None
        or cloud.query
        or cloud.fragment
        or (cloud_port is not None and not 1 <= cloud_port <= 65535)
    ):
        raise ValueError("SKYDIVE_CLOUD_BASE_URL must use HTTPS and cannot contain embedded credentials.")

    if not isinstance(config.monthly_budget_usd, (int, float)) or isinstance(config.monthly_budget_usd, bool):
        raise ValueError("Monthly API budget must be a number between $0 and $1.")
    if not 0 <= config.monthly_budget_usd <= 1.00:
        raise ValueError("Monthly API budget cannot exceed the $1.00 project limit.")
    if not 1 <= config.request_timeout_seconds <= 180:
        raise ValueError("SKYDIVE_TIMEOUT_SECONDS must be between 1 and 180.")
    if not 1 <= config.retention_days <= 3650:
        raise ValueError("SKYDIVE_RETENTION_DAYS must be between 1 and 3650.")
    if not 1 <= config.max_steps_per_task <= 100:
        raise ValueError("SKYDIVE_MAX_STEPS must be between 1 and 100.")
    if not 256 <= config.ollama_vision_reserved_vram_mb <= 8192:
        raise ValueError("OLLAMA_VISION_RESERVED_VRAM_MB must be between 256 and 8192.")
    return config


def load_config() -> AppConfig:
    """Load runtime config. Fresh installs always default to PRIVATE mode."""
    config = AppConfig(
        privacy_mode=(os.environ.get("SKYDIVE_PRIVACY_MODE") or "PRIVATE").strip().upper(),
        ollama_base_url=(os.environ.get("OLLAMA_BASE_URL") or "http://localhost:11434").strip(),
        ollama_model=(os.environ.get("OLLAMA_MODEL") or "qwen2.5:3b").strip(),
        ollama_vision_model=(os.environ.get("OLLAMA_VISION_MODEL") or "").strip(),
        ollama_vision_reserved_vram_mb=_env_int("OLLAMA_VISION_RESERVED_VRAM_MB", 4096, minimum=256),
        cloud_provider=(os.environ.get("SKYDIVE_CLOUD_PROVIDER") or "groq").strip().lower(),
        cloud_base_url=(os.environ.get("SKYDIVE_CLOUD_BASE_URL") or "https://api.groq.com/openai/v1").strip(),
        cloud_model=(os.environ.get("SKYDIVE_CLOUD_MODEL") or "").strip(),
        request_timeout_seconds=_env_int("SKYDIVE_TIMEOUT_SECONDS", 45, minimum=1),
        monthly_budget_usd=_env_float("SKYDIVE_MONTHLY_BUDGET_USD", 1.00),
        retention_days=_env_int("SKYDIVE_RETENTION_DAYS", 14, minimum=1),
        max_steps_per_task=_env_int("SKYDIVE_MAX_STEPS", 15, minimum=1),
        save_history=_env_bool("SKYDIVE_SAVE_HISTORY", True),
    )
    return validate_app_config(config)
