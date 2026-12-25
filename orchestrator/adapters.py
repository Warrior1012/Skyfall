"""Thin, dependency-injected adapters for local ASR, TTS, OCR, and planning."""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import inspect
import re
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

from safety import PrivacyMode, SafetyError, SafetyGate


class AdapterError(RuntimeError):
    """A model or media adapter could not safely complete its operation."""


@dataclass(frozen=True)
class ASRResult:
    text: str
    confidence: float
    language: str


@dataclass(frozen=True)
class HierarchyResult:
    tier: "InferenceTier"
    value: Any
    attempted_tiers: tuple["InferenceTier", ...]


class InferenceTier(IntEnum):
    LOCAL_CACHE = 0
    LOCAL_OLLAMA = 1
    LOCAL_ASR = 2
    LOCAL_OCR = 3
    AUTHORIZED_CLOUD = 10


@runtime_checkable
class ASRProvider(Protocol):
    def transcribe_once(self, *, stop_check: Callable[[], None] | None = None) -> ASRResult: ...


@runtime_checkable
class TTSProvider(Protocol):
    def speak(self, text: str, *, wait: bool = True) -> bool: ...
    def stop(self) -> None: ...


@runtime_checkable
class TextPlannerProvider(Protocol):
    def generate(self, prompt: str, *, stop_check: Callable[[], None] | None = None) -> str: ...


@runtime_checkable
class VisionProvider(Protocol):
    def extract_text(self, frame: Any, *, origin: tuple[int, int] = (0, 0)) -> Mapping[str, Any]: ...
    def detect_candidates(self, frame: Any, *, origin: tuple[int, int] = (0, 0)) -> Mapping[str, Any]: ...


class LocalWhisperASRAdapter:
    """Wrap an existing local Whisper listen function; no cloud fallback."""
    def __init__(self, listen_fn: Callable[..., Any], *, default_language: str | None = None):
        if not callable(listen_fn):
            raise AdapterError("A local listen function is required.")
        self.listen_fn = listen_fn
        self.default_language = default_language

    def transcribe_once(self, *, stop_check: Callable[[], None] | None = None) -> ASRResult:
        if stop_check:
            stop_check()
        try:
            result = self.listen_fn(stop_check=stop_check, language=self.default_language)
        except Exception as exc:
            raise AdapterError(f"Local ASR failed ({type(exc).__name__}).") from None
        text = getattr(result, "text", None)
        confidence = getattr(result, "confidence", None)
        language = getattr(result, "language", self.default_language)
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise AdapterError("ASR returned an empty or oversized transcript.")
        if type(confidence) not in (int, float) or not 0.0 <= float(confidence) <= 1.0:
            raise AdapterError("ASR returned invalid confidence metadata.")
        if not isinstance(language, str) or len(language) > 16:
            raise AdapterError("ASR returned invalid language metadata.")
        if stop_check:
            stop_check()
        return ASRResult(" ".join(text.split()), float(confidence), language)


class LocalSapiTTSAdapter:
    """Wrap the existing Windows SAPI speaker object."""
    def __init__(self, speaker):
        if not callable(getattr(speaker, "speak", None)) or not callable(getattr(speaker, "stop", None)):
            raise AdapterError("Speaker must expose speak() and stop().")
        self.speaker = speaker

    def speak(self, text: str, *, wait: bool = True) -> bool:
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise AdapterError("TTS text must contain 1–4000 characters.")
        return bool(self.speaker.speak(text, wait=wait, interrupt=False))

    def stop(self) -> None:
        self.speaker.stop()


class OllamaPlannerAdapter:
    """Wrap the app's localhost-only Ollama generator."""
    def __init__(self, generate_fn: Callable[..., str]):
        if not callable(generate_fn):
            raise AdapterError("A local Ollama generate function is required.")
        self.generate_fn = generate_fn

    def generate(self, prompt: str, *, stop_check: Callable[[], None] | None = None) -> str:
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 32000:
            raise AdapterError("Planner prompt must contain 1–32,000 characters.")
        if stop_check:
            stop_check()
        try:
            signature = inspect.signature(self.generate_fn)
            accepts_stop = "stop_check" in signature.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in signature.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_stop = False
        try:
            output = self.generate_fn(prompt, stop_check=stop_check) if accepts_stop else self.generate_fn(prompt)
        except Exception as exc:
            raise AdapterError(f"Local Ollama request failed ({type(exc).__name__}).") from None
        if not isinstance(output, str) or not output.strip() or len(output) > 64000:
            raise AdapterError("Local planner returned an empty or oversized response.")
        if stop_check:
            stop_check()
        return output


class LocalOCRVisionAdapter:
    """Adapt existing in-memory OCR and visual-candidate detection functions."""
    def __init__(self, *, ocr_fn: Callable[..., Mapping[str, Any]], detect_fn: Callable[..., Mapping[str, Any]]):
        if not callable(ocr_fn) or not callable(detect_fn):
            raise AdapterError("OCR and visual detection functions are required.")
        self.ocr_fn, self.detect_fn = ocr_fn, detect_fn

    def extract_text(self, frame: Any, *, origin: tuple[int, int] = (0, 0)) -> Mapping[str, Any]:
        result = self.ocr_fn(frame, origin=origin)
        if not isinstance(result, Mapping):
            raise AdapterError("OCR adapter returned an invalid result.")
        return result

    def detect_candidates(self, frame: Any, *, origin: tuple[int, int] = (0, 0)) -> Mapping[str, Any]:
        result = self.detect_fn(frame, origin=origin)
        if not isinstance(result, Mapping):
            raise AdapterError("Visual detection adapter returned an invalid result.")
        return result


_SENSITIVE_PROMPT_RE = re.compile(
    r"(?i)(?:\b(?:password|passwd|passcode|otp|cvv|aadhaar|pan\s*card|api[_ -]?key|secret|token)\b"
    r"|\bBearer\s+[A-Za-z0-9._~+/-]{12,}"
    r"|\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,})"
    r"|\b\d{12,16}\b)"
)


class OptInCloudPlannerAdapter:
    """Cloud planning is impossible in PRIVATE mode and requires explicit consent."""
    def __init__(
        self, provider, *, safety_gate: SafetyGate, user_consented: bool,
        payload_cropped: bool, contains_sensitive: bool,
    ):
        if not callable(getattr(provider, "generate", None)):
            raise AdapterError("Cloud provider must expose generate().")
        if not isinstance(safety_gate, SafetyGate):
            raise AdapterError("A trusted SafetyGate is required for cloud inference.")
        self.provider = provider
        self.safety_gate = safety_gate
        self.user_consented = user_consented is True
        self.payload_cropped = payload_cropped is True
        self.contains_sensitive = contains_sensitive is True

    def generate(self, prompt: str, *, stop_check: Callable[[], None] | None = None) -> str:
        if not isinstance(prompt, str) or not prompt.strip():
            raise AdapterError("Cloud prompt cannot be empty.")
        if stop_check:
            stop_check()
        try:
            self.safety_gate.authorize_cloud(
                prompt,
                payload_cropped=self.payload_cropped,
                contains_sensitive=(self.contains_sensitive or bool(_SENSITIVE_PROMPT_RE.search(prompt))),
                user_consented=self.user_consented,
            )
        except SafetyError as exc:
            raise AdapterError(f"Cloud inference denied ({exc.code}).") from None
        # No retry and no automatic provider switching on error.
        try:
            output = self.provider.generate(prompt)
        except Exception as exc:
            raise AdapterError(f"Authorized cloud request failed ({type(exc).__name__}).") from None
        if not isinstance(output, str) or not output.strip():
            raise AdapterError("Cloud provider returned no usable text.")
        return output


@dataclass(frozen=True)
class LocalAdapterBundle:
    """The existing Skyfall local providers, assembled without starting inference."""
    asr: ASRProvider
    tts: TTSProvider
    planner: TextPlannerProvider
    vision: VisionProvider
    inference: "InferenceHierarchy"


def build_local_adapters(
    session,
    *,
    language: str | None = None,
    speaker=None,
    listen_fn: Callable[..., Any] | None = None,
    ollama_generate: Callable[..., str] | None = None,
    ocr_fn: Callable[..., Mapping[str, Any]] | None = None,
    detect_fn: Callable[..., Mapping[str, Any]] | None = None,
) -> LocalAdapterBundle:
    """Bind adapters to Skyfall's actual local ASR/TTS/Ollama/OCR implementations.

    Imports are delayed until this explicit factory is called. Constructing the
    bundle does not open a microphone, capture a screen, or send a model request.
    The default planner is Skyfall's localhost-only Ollama provider; no cloud
    provider is installed into the inference hierarchy.
    """
    if session is None or not hasattr(session, "config") or not hasattr(session, "database"):
        raise AdapterError("A configured Skyfall V4 session is required.")
    if language is not None and (not isinstance(language, str) or len(language) > 16):
        raise AdapterError("ASR language must be a short language tag or None for auto-detection.")
    try:
        from safety import SafetyGate
        if listen_fn is None:
            from voice_input import listen_detailed
            listen_fn = listen_detailed
        if speaker is None:
            from voice_output import Speaker
            speaker = Speaker()
        if ocr_fn is None:
            from visual_perception import recognize_text
            ocr_fn = recognize_text
        if detect_fn is None:
            from visual_control_detection import detect_visual_controls
            detect_fn = detect_visual_controls
        gate = SafetyGate(session.database, session.config.privacy_mode)
        if ollama_generate is None:
            from llm_provider import LLMProvider
            generator = LLMProvider(session.config, gate, db=session.database).ollama_generate
        else:
            generator = ollama_generate
        return LocalAdapterBundle(
            asr=LocalWhisperASRAdapter(listen_fn, default_language=language),
            tts=LocalSapiTTSAdapter(speaker),
            planner=OllamaPlannerAdapter(generator),
            vision=LocalOCRVisionAdapter(ocr_fn=ocr_fn, detect_fn=detect_fn),
            inference=InferenceHierarchy(privacy_mode=session.config.privacy_mode),
        )
    except AdapterError:
        raise
    except Exception as exc:
        raise AdapterError(
            f"Local Skyfall adapter initialization failed ({type(exc).__name__})."
        ) from None


class InferenceHierarchy:
    """Resolve configured providers from local-first to explicitly authorized cloud."""
    def __init__(self, *, privacy_mode: str | PrivacyMode = PrivacyMode.PRIVATE, cloud_authorized: bool = False):
        try:
            self.privacy_mode = privacy_mode if isinstance(privacy_mode, PrivacyMode) else PrivacyMode(str(privacy_mode).upper())
        except ValueError:
            raise AdapterError("Unknown privacy mode.") from None
        self.cloud_authorized = cloud_authorized is True

    def resolve(
        self,
        handlers: Mapping[InferenceTier, Callable[[], Any]],
        *, stop_check: Callable[[], None] | None = None,
    ) -> HierarchyResult | None:
        if not isinstance(handlers, Mapping):
            raise AdapterError("Inference handlers must be a mapping.")
        if any(not isinstance(tier, InferenceTier) or not callable(handler)
               for tier, handler in handlers.items()):
            raise AdapterError("Inference hierarchy contains an invalid tier or handler.")
        attempted = []
        for tier in sorted(handlers):
            if tier == InferenceTier.AUTHORIZED_CLOUD:
                if self.privacy_mode == PrivacyMode.PRIVATE or not self.cloud_authorized:
                    continue
            if stop_check:
                stop_check()
            attempted.append(tier)
            result = handlers[tier]()
            if result is not None:
                return HierarchyResult(tier, result, tuple(attempted))
        return None


__all__ = [
    "ASRProvider", "ASRResult", "AdapterError", "HierarchyResult",
    "InferenceHierarchy", "InferenceTier", "LocalAdapterBundle", "LocalOCRVisionAdapter",
    "LocalSapiTTSAdapter", "LocalWhisperASRAdapter", "OllamaPlannerAdapter",
    "OptInCloudPlannerAdapter", "TTSProvider", "TextPlannerProvider", "VisionProvider",
    "build_local_adapters",
]
