"""Typed, bounded contracts for M30 realtime interaction.

These contracts carry in-memory media only. They intentionally provide no
serialization or persistence API for screen frames, microphone audio, or tool
arguments. Provider adapters must consume packet payloads during send_* and
must not retain references after the awaited call returns.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
import json
import math
import re
import time
from types import MappingProxyType
from typing import Any, Mapping, Protocol, runtime_checkable


class RealtimeContractError(ValueError):
    """A realtime session, packet, or provider event is invalid."""


class ProviderMode(str, Enum):
    LOCAL = "local"
    CLOUD = "cloud"


class RealtimeSessionState(str, Enum):
    CREATED = "created"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


class ProviderEventKind(str, Enum):
    TEXT_DELTA = "text_delta"
    TRANSCRIPT = "transcript"
    AUDIO_RESPONSE = "audio_response"
    TOOL_CALL = "tool_call"
    USAGE = "usage"
    ERROR = "error"
    CLOSED = "closed"


_WINDOW_ID_RE = re.compile(r"^[1-9][0-9]{0,9}:[1-9][0-9]{0,19}$")
_PROVIDER_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")


def _finite_seconds(value: Any, name: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RealtimeContractError(f"{name} must be a finite number.")
    result = float(value)
    if not math.isfinite(result) or not minimum <= result <= maximum:
        raise RealtimeContractError(f"{name} is outside its allowed range.")
    return result


def _bounded_positive_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise RealtimeContractError(f"{name} is outside its allowed range.")
    return value


def _clear_context(value: Any) -> None:
    """Drop all references held by a bounded in-memory context mapping."""
    if isinstance(value, dict):
        for child in tuple(value.values()):
            _clear_context(child)
        value.clear()
    elif isinstance(value, list):
        for child in tuple(value):
            _clear_context(child)
        value.clear()


@dataclass(frozen=True)
class RealtimeSessionConfig:
    """Hard limits and consent mode for one non-resumable realtime session."""

    target_window_id: str
    provider_id: str = "local"
    provider_mode: ProviderMode = ProviderMode.LOCAL
    audio_enabled: bool = False
    cloud_opt_in: bool = False
    max_duration_seconds: float = 60.0
    max_frames: int = 120
    frame_queue_items: int = 2
    frame_queue_bytes: int = 16 * 1024 * 1024
    max_frame_packet_bytes: int = 8 * 1024 * 1024
    audio_queue_items: int = 12
    audio_queue_bytes: int = 512 * 1024
    max_audio_packet_bytes: int = 128 * 1024
    monthly_budget_usd: Decimal = Decimal("1.00")
    max_session_cost_usd: Decimal = Decimal("0.10")

    def __post_init__(self) -> None:
        if not isinstance(self.target_window_id, str) or not _WINDOW_ID_RE.fullmatch(self.target_window_id):
            raise RealtimeContractError("A pinned PID:HWND target identity is required.")
        if not isinstance(self.provider_id, str) or not _PROVIDER_ID_RE.fullmatch(self.provider_id):
            raise RealtimeContractError("Provider ID is invalid.")
        if not isinstance(self.provider_mode, ProviderMode):
            raise RealtimeContractError("Provider mode must be typed.")
        if type(self.audio_enabled) is not bool or type(self.cloud_opt_in) is not bool:
            raise RealtimeContractError("Consent flags must be booleans.")
        _finite_seconds(self.max_duration_seconds, "max_duration_seconds", 1.0, 60.0)
        _bounded_positive_int(self.max_frames, "max_frames", 1, 120)
        _bounded_positive_int(self.frame_queue_items, "frame_queue_items", 1, 3)
        _bounded_positive_int(self.frame_queue_bytes, "frame_queue_bytes", 1, 32 * 1024 * 1024)
        _bounded_positive_int(self.max_frame_packet_bytes, "max_frame_packet_bytes", 1, 16 * 1024 * 1024)
        _bounded_positive_int(self.audio_queue_items, "audio_queue_items", 1, 32)
        _bounded_positive_int(self.audio_queue_bytes, "audio_queue_bytes", 1, 2 * 1024 * 1024)
        _bounded_positive_int(self.max_audio_packet_bytes, "max_audio_packet_bytes", 1, 256 * 1024)
        if not isinstance(self.monthly_budget_usd, Decimal) or not self.monthly_budget_usd.is_finite():
            raise RealtimeContractError("Monthly budget must be a finite Decimal.")
        if not Decimal("0") < self.monthly_budget_usd <= Decimal("1.00"):
            raise RealtimeContractError("The monthly cloud budget cannot exceed USD 1.00.")
        if not isinstance(self.max_session_cost_usd, Decimal) or not self.max_session_cost_usd.is_finite():
            raise RealtimeContractError("Per-session budget must be a finite Decimal.")
        if not Decimal("0") < self.max_session_cost_usd <= self.monthly_budget_usd:
            raise RealtimeContractError("Per-session budget must be positive and within the monthly cap.")
        if self.provider_mode == ProviderMode.LOCAL and self.cloud_opt_in:
            raise RealtimeContractError("Local sessions must not carry cloud opt-in.")
        if self.provider_mode == ProviderMode.CLOUD and not self.cloud_opt_in:
            raise RealtimeContractError("Cloud mode requires explicit cloud opt-in.")


@dataclass
class RealtimeFramePacket:
    """Owned BGR24 frame bytes plus exact observation provenance.

    The payload is mutable so it can be overwritten after transport. It must
    never be logged, serialized to disk, or retained by the provider adapter.
    """

    payload: bytearray = field(repr=False)
    width: int
    height: int
    observation_id: str
    window_id: str
    fingerprint: str
    captured_monotonic: float
    expires_monotonic: float
    format: str = "bgr24"
    context_payload: dict[str, Any] | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.payload, bytearray) or not self.payload:
            raise RealtimeContractError("Frame payload must be a non-empty owned bytearray.")
        _bounded_positive_int(self.width, "frame width", 1, 7680)
        _bounded_positive_int(self.height, "frame height", 1, 4320)
        if len(self.payload) != self.width * self.height * 3:
            raise RealtimeContractError("Frame payload length does not match BGR24 dimensions.")
        if not isinstance(self.observation_id, str) or not 1 <= len(self.observation_id) <= 128:
            raise RealtimeContractError("Frame observation ID is invalid.")
        if not isinstance(self.window_id, str) or not _WINDOW_ID_RE.fullmatch(self.window_id):
            raise RealtimeContractError("Frame is not bound to a PID:HWND identity.")
        if not isinstance(self.fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", self.fingerprint):
            raise RealtimeContractError("Frame fingerprint must be SHA-256.")
        self.captured_monotonic = _finite_seconds(
            self.captured_monotonic, "captured_monotonic", 0.000001, 1e12,
        )
        self.expires_monotonic = _finite_seconds(
            self.expires_monotonic, "expires_monotonic", 0.000001, 1e12,
        )
        if self.expires_monotonic <= self.captured_monotonic:
            raise RealtimeContractError("Frame expiry must follow capture time.")
        if self.format != "bgr24":
            raise RealtimeContractError("Only packed BGR24 frames are supported.")
        if self.context_payload is not None:
            if not isinstance(self.context_payload, Mapping):
                raise RealtimeContractError("Frame context must be a mapping produced by M31.")
            try:
                encoded_context = json.dumps(
                    dict(self.context_payload), ensure_ascii=False,
                    sort_keys=True, separators=(",", ":"), allow_nan=False,
                ).encode("utf-8")
                if not 1 <= len(encoded_context) <= 32 * 1024:
                    raise RealtimeContractError("M31 frame context exceeds the 32 KiB limit.")
                context = json.loads(encoded_context.decode("utf-8"))
            except RealtimeContractError:
                raise
            except Exception:
                raise RealtimeContractError("M31 frame context must be bounded finite JSON.") from None
            required_keys = {
                "kind", "context_rules", "window_id", "observation_id",
                "observation_fingerprint", "uia_tree_complete",
                "expires_monotonic", "controls", "visual_hints", "counts",
                "context_digest", "persistence", "coordinates_are_not_permissions",
            }
            if (
                set(context) != required_keys
                or context.get("kind") != "skyfall_realtime_context_v1"
                or context.get("window_id") != self.window_id
                or context.get("observation_id") != self.observation_id
                or context.get("observation_fingerprint") != self.fingerprint
                or type(context.get("uia_tree_complete")) is not bool
                or context.get("persistence") != "memory_only"
                or context.get("coordinates_are_not_permissions") is not True
                or not isinstance(context.get("context_rules"), list)
                or not 1 <= len(context["context_rules"]) <= 8
                or not isinstance(context.get("controls"), list)
                or len(context["controls"]) > 80
                or not isinstance(context.get("visual_hints"), list)
                or len(context["visual_hints"]) > 120
                or not isinstance(context.get("counts"), dict)
                or not isinstance(context.get("context_digest"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", context["context_digest"])
            ):
                raise RealtimeContractError("M31 frame context does not match the exact frame provenance.")
            expiry = context.get("expires_monotonic")
            if (
                type(expiry) not in {int, float}
                or not math.isfinite(expiry)
                or not self.captured_monotonic < expiry <= self.expires_monotonic
            ):
                raise RealtimeContractError("M31 frame context is stale or outlives its frame.")
            for control in context["controls"]:
                if (
                    not isinstance(control, dict)
                    or control.get("evidence_source") != "uia"
                    or control.get("label_trust") != "untrusted_ui_text"
                    or control.get("actionable") is not True
                    or not isinstance(control.get("label"), str)
                    or not 1 <= len(control["label"]) <= 160
                    or control.get("control_type") not in {"Button", "Hyperlink", "MenuItem", "Edit"}
                    or control.get("allowed_operation") not in {"skyfall_click_control", "skyfall_type_text"}
                ):
                    raise RealtimeContractError("M31 frame context contains an invalid UIA control descriptor.")
            for hint in context["visual_hints"]:
                if (
                    not isinstance(hint, dict)
                    or hint.get("label_trust") != "untrusted_ui_text"
                    or hint.get("actionable") is not False
                    or "frame_bounds" in hint or "desktop_bounds" in hint
                    or "coordinates" in hint
                ):
                    raise RealtimeContractError("M31 visual hints must remain non-actionable and coordinate-free.")
            # Own an isolated JSON copy. The provider may read it only during
            # this packet's bounded lifetime; wipe() clears this copy.
            object.__setattr__(self, "context_payload", context)

    @property
    def byte_size(self) -> int:
        context_size = 0
        if self.context_payload is not None:
            context_size = len(json.dumps(
                self.context_payload, ensure_ascii=False,
                sort_keys=True, separators=(",", ":"), allow_nan=False,
            ).encode("utf-8"))
        return len(self.payload) + context_size

    def is_expired(self, now_monotonic: float | None = None) -> bool:
        now = time.monotonic() if now_monotonic is None else now_monotonic
        return now >= self.expires_monotonic

    def readonly_payload(self) -> memoryview:
        return memoryview(self.payload).toreadonly()

    def wipe(self) -> None:
        self.payload[:] = b"\x00" * len(self.payload)
        if self.context_payload is not None:
            _clear_context(self.context_payload)
            self.context_payload = None


@dataclass
class RealtimeAudioPacket:
    """Owned signed PCM16 little-endian audio bytes; never persisted by core."""

    payload: bytearray = field(repr=False)
    sample_rate: int
    channels: int
    captured_monotonic: float
    expires_monotonic: float
    format: str = "pcm_s16le"

    def __post_init__(self) -> None:
        if not isinstance(self.payload, bytearray) or not self.payload:
            raise RealtimeContractError("Audio payload must be a non-empty owned bytearray.")
        _bounded_positive_int(self.sample_rate, "sample_rate", 8000, 48000)
        _bounded_positive_int(self.channels, "channels", 1, 2)
        if len(self.payload) % (2 * self.channels):
            raise RealtimeContractError("PCM16 audio payload is not frame-aligned.")
        self.captured_monotonic = _finite_seconds(
            self.captured_monotonic, "captured_monotonic", 0.000001, 1e12,
        )
        self.expires_monotonic = _finite_seconds(
            self.expires_monotonic, "expires_monotonic", 0.000001, 1e12,
        )
        if self.expires_monotonic <= self.captured_monotonic:
            raise RealtimeContractError("Audio expiry must follow capture time.")
        if self.format != "pcm_s16le":
            raise RealtimeContractError("Only PCM16 little-endian audio is supported.")

    @property
    def byte_size(self) -> int:
        return len(self.payload)

    def is_expired(self, now_monotonic: float | None = None) -> bool:
        now = time.monotonic() if now_monotonic is None else now_monotonic
        return now >= self.expires_monotonic

    def readonly_payload(self) -> memoryview:
        return memoryview(self.payload).toreadonly()

    def wipe(self) -> None:
        self.payload[:] = b"\x00" * len(self.payload)


@dataclass(frozen=True)
class RealtimeToolCall:
    """Untrusted provider tool-call request. Arguments are never authority."""

    call_id: str
    name: str
    arguments: Mapping[str, Any] = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.call_id, str) or not re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}", self.call_id):
            raise RealtimeContractError("Tool-call ID is invalid.")
        if not isinstance(self.name, str) or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,63}", self.name):
            raise RealtimeContractError("Tool-call name is invalid.")
        if not isinstance(self.arguments, Mapping):
            raise RealtimeContractError("Tool-call arguments must be an object.")
        try:
            encoded = json.dumps(
                dict(self.arguments), ensure_ascii=False, separators=(",", ":"),
                allow_nan=False,
            )
            if len(encoded.encode("utf-8")) > 8192:
                raise RealtimeContractError("Tool-call arguments exceed 8 KiB.")
            frozen = json.loads(encoded)
        except (TypeError, ValueError, RecursionError):
            raise RealtimeContractError("Tool-call arguments must be bounded finite JSON.") from None
        if not isinstance(frozen, dict):
            raise RealtimeContractError("Tool-call arguments must be a JSON object.")
        if any(type(value) not in {str, int, float, bool, type(None)} for value in frozen.values()):
            raise RealtimeContractError("Tool-call arguments must be flat scalar values.")
        if any(isinstance(value, float) and not math.isfinite(value) for value in frozen.values()):
            raise RealtimeContractError("Tool-call arguments must not contain non-finite numbers.")
        object.__setattr__(self, "arguments", MappingProxyType(frozen))


@dataclass
class ProviderEvent:
    """Typed event emitted by a provider adapter.

    ERROR and CLOSED are terminal. AUDIO_RESPONSE payload is wiped after the
    session's output callback returns. USAGE must carry provider-reported cost.
    """

    kind: ProviderEventKind
    text: str = field(default="", repr=False)
    tool_call: RealtimeToolCall | None = None
    audio_chunk: bytearray | None = field(default=None, repr=False)
    audio_sample_rate: int = 24000
    audio_channels: int = 1
    cost_usd: Decimal | None = None
    error_code: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ProviderEventKind):
            raise RealtimeContractError("Provider event kind must be typed.")
        if not isinstance(self.text, str) or len(self.text) > 12000:
            raise RealtimeContractError("Provider text event is invalid or oversized.")
        if self.kind not in {ProviderEventKind.TEXT_DELTA, ProviderEventKind.TRANSCRIPT} and self.text:
            raise RealtimeContractError("Only text/transcript events may contain provider text.")
        if self.kind == ProviderEventKind.TOOL_CALL:
            if not isinstance(self.tool_call, RealtimeToolCall):
                raise RealtimeContractError("TOOL_CALL event requires a typed tool call.")
        elif self.tool_call is not None:
            raise RealtimeContractError("Only TOOL_CALL events may contain a tool call.")
        if self.kind == ProviderEventKind.AUDIO_RESPONSE:
            if not isinstance(self.audio_chunk, bytearray) or not self.audio_chunk:
                raise RealtimeContractError("AUDIO_RESPONSE requires an owned audio chunk.")
            if len(self.audio_chunk) > 256 * 1024:
                raise RealtimeContractError("Audio response chunk exceeds 256 KiB.")
            _bounded_positive_int(self.audio_sample_rate, "audio_sample_rate", 8000, 48000)
            _bounded_positive_int(self.audio_channels, "audio_channels", 1, 2)
            if len(self.audio_chunk) % (2 * self.audio_channels):
                raise RealtimeContractError("Audio response PCM16 chunk is not frame-aligned.")
        elif self.audio_chunk is not None:
            raise RealtimeContractError("Only AUDIO_RESPONSE events may contain audio.")
        elif self.audio_sample_rate != 24000 or self.audio_channels != 1:
            raise RealtimeContractError("Audio output metadata is only valid for AUDIO_RESPONSE.")
        if self.kind == ProviderEventKind.USAGE:
            if not isinstance(self.cost_usd, Decimal) or not self.cost_usd.is_finite() or self.cost_usd < 0:
                raise RealtimeContractError("USAGE event requires a finite non-negative Decimal cost.")
        elif self.cost_usd is not None:
            raise RealtimeContractError("Only USAGE events may contain cost.")
        if not isinstance(self.error_code, str) or (self.error_code and not re.fullmatch(r"[A-Z0-9_]{1,80}", self.error_code)):
            raise RealtimeContractError("Provider error code must be a bounded uppercase code.")
        if self.kind != ProviderEventKind.ERROR and self.error_code:
            raise RealtimeContractError("Only ERROR events may contain a provider error code.")

    def wipe(self) -> None:
        if self.audio_chunk is not None:
            self.audio_chunk[:] = b"\x00" * len(self.audio_chunk)


@runtime_checkable
class RealtimeProvider(Protocol):
    """Async transport contract implemented by the separate provider layer."""

    is_local: bool

    async def connect(self, config: RealtimeSessionConfig) -> None: ...
    async def send_frame(self, packet: RealtimeFramePacket) -> None: ...
    async def send_audio(self, packet: RealtimeAudioPacket) -> None: ...
    def receive_events(self): ...
    async def close(self) -> None: ...


@runtime_checkable
class RealtimeBudgetGuard(Protocol):
    """Persistent monthly budget ledger required before any cloud session."""

    def reserve_session(
        self, *, session_id: str, provider_id: str,
        monthly_cap_usd: Decimal, session_cap_usd: Decimal,
    ) -> bool: ...

    def record_usage(
        self, *, session_id: str, provider_id: str, cost_usd: Decimal,
    ) -> bool: ...

    def close_session(self, *, session_id: str, provider_id: str) -> None: ...


__all__ = [
    "ProviderMode", "RealtimeSessionState", "ProviderEventKind",
    "RealtimeContractError", "RealtimeSessionConfig", "RealtimeFramePacket",
    "RealtimeAudioPacket", "RealtimeToolCall", "ProviderEvent",
    "RealtimeProvider", "RealtimeBudgetGuard",
]
