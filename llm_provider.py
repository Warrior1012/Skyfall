"""Optional model adapters for Skyfall V2. PRIVATE mode never calls a cloud endpoint."""
import base64
import json
import math
import re
import sqlite3
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse
from orchestrator.secure_store import get_secret, set_secret
from safety import PrivacyMode, SafetyError

SERVICE_NAME = "Skydive-Lite"
ALLOWED_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
ALLOWED_CLOUD_ENDPOINTS = {
    "groq": {"api.groq.com": "/openai/v1"},
    "openrouter": {"openrouter.ai": "/api/v1"},
    "openai": {"api.openai.com": "/v1"},
    "gemini": {"generativelanguage.googleapis.com": "/v1beta/openai"},
}
MAX_CLOUD_REQUEST_BYTES = 512 * 1024
MAX_CLOUD_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_OLLAMA_PROMPT_BYTES = 64 * 1024
MAX_OLLAMA_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_OLLAMA_VISION_IMAGE_BYTES = 2 * 1024 * 1024
MAX_OLLAMA_VISION_PROMPT_BYTES = 48 * 1024
MAX_OUTPUT_TOKENS = 2048


class ProviderError(RuntimeError):
    def __init__(self, code: str, message: str, http_status=None, retry_after=None, rate_limit_type: str = "NONE"):
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.retry_after = retry_after
        self.rate_limit_type = rate_limit_type


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so credentials/prompts cannot leak to unexpected hosts or HTTP."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise SafetyError("E_PRIV_01", f"Refused HTTP redirect ({code}) to prevent leak/downgrade.")


def _validate_local_url(url: str) -> str:
    cleaned = (url or "").strip()
    try:
        parsed = urlparse(cleaned)
    except ValueError as exc:
        raise SafetyError("E_PRIV_01", "Invalid local Ollama URL.") from exc
    host = (parsed.hostname or "").strip().casefold()
    if parsed.scheme.casefold() not in {"http", "https"}:
        raise SafetyError("E_PRIV_01", "Ollama URL must use http:// or https://.")
    if parsed.username or parsed.password:
        raise SafetyError("E_PRIV_01", "Ollama URL must not include embedded credentials.")
    if host not in ALLOWED_LOCAL_HOSTS:
        raise SafetyError("E_PRIV_01", "PRIVATE mode only permits localhost/127.0.0.1/::1 for Ollama.")
    return cleaned.rstrip("/")


def _validate_cloud_url(url: str, provider: str) -> str:
    """Allow only a known provider hostname and its expected API base path."""
    cleaned = (url or "").strip()
    try:
        parsed = urlparse(cleaned)
        port = parsed.port
    except ValueError as exc:
        raise SafetyError("E_PRIV_01", "Invalid cloud base URL.") from exc
    provider_key = (provider or "").strip().casefold()
    expected = ALLOWED_CLOUD_ENDPOINTS.get(provider_key)
    host = (parsed.hostname or "").casefold().rstrip(".")
    expected_path = expected.get(host) if expected else None
    if parsed.scheme.casefold() != "https" or not host or not expected_path:
        raise SafetyError("E_PRIV_01", "Cloud host is not allow-listed for the selected provider.")
    if port not in (None, 443) or parsed.username or parsed.password:
        raise SafetyError("E_PRIV_01", "Cloud endpoint may not use custom ports or embedded credentials.")
    path = parsed.path.rstrip("/")
    if path != expected_path or parsed.query or parsed.fragment:
        raise SafetyError("E_PRIV_01", "Cloud endpoint path, query or fragment is not approved.")
    return f"https://{host}{expected_path}"


def _read_limited(response, limit: int, stop_check=None) -> str:
    """Read a response in bounded chunks and honour cooperative cancellation."""
    chunks = []
    total = 0
    while True:
        if stop_check is not None:
            stop_check()
        chunk = response.read(min(64 * 1024, limit - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ProviderError("E_API_03", "Provider response exceeded the configured size limit.")
        chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace")


def _valid_max_tokens(value: int) -> int:
    if type(value) is not int or not 1 <= value <= MAX_OUTPUT_TOKENS:
        raise ProviderError("E_API_02", f"max_tokens must be an integer from 1 to {MAX_OUTPUT_TOKENS}.")
    return value


def _validate_messages(messages) -> str:
    if not isinstance(messages, list) or not 1 <= len(messages) <= 16:
        raise SafetyError("E_PRIV_03", "Cloud requests must contain 1–16 minimized text messages.")
    total_chars = 0
    clean = []
    for message in messages:
        if not isinstance(message, dict) or set(message) != {"role", "content"}:
            raise SafetyError("E_PRIV_03", "Cloud messages may contain only role and plain-text content.")
        if message["role"] not in {"system", "user", "assistant"} or not isinstance(message["content"], str):
            raise SafetyError("E_PRIV_03", "Cloud message role/content is invalid.")
        total_chars += len(message["content"])
        clean.append({"role": message["role"], "content": message["content"]})
    if total_chars > 100_000:
        raise SafetyError("E_PRIV_03", "Cloud text payload exceeds the minimized-context limit.")
    return json.dumps(clean, ensure_ascii=False)


_SENSITIVE_TEXT = re.compile(
    r"(?i)(?:\b(?:password|passwd|passcode|otp|cvv|aadhaar|pan card|api[_ -]?key|secret key)\b"
    r"|\bBearer\s+[A-Za-z0-9._~+/-]{12,}"
    r"|\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,})"
    r"|\b\d{12,16}\b)"
)


def _contains_sensitive_text(messages) -> bool:
    return bool(_SENSITIVE_TEXT.search(_validate_messages(messages)))


def _classify_rate_limit(http_status: int, headers) -> str:
    if http_status == 402:
        return "CREDIT"
    if http_status != 429:
        return "NONE"
    hdr = {k.casefold(): str(v) for k, v in (headers.items() if headers else [])}
    rem_req = hdr.get("x-ratelimit-remaining-requests", "")
    rem_tok = hdr.get("x-ratelimit-remaining-tokens", "")
    if rem_req == "0":
        return "RPM"
    if rem_tok == "0":
        return "TPM"
    return "RPM"


class LLMProvider:
    def __init__(self, config, safety_gate, db=None):
        self.config = config
        self.safety = safety_gate
        self.db = db if db is not None else getattr(safety_gate, "db", None)
        self._opener = urllib.request.build_opener(_NoRedirectHandler())

    def _credential(self, account: str) -> str:
        try:
            value = get_secret(account)
        except Exception as exc:
            raise ProviderError("E_API_00", f"Secure credential storage unavailable ({type(exc).__name__}).") from None
        if not value:
            raise ProviderError("E_API_00", f"No credential stored for {account}.")
        return value

    def _safe_log_call(self, **kwargs):
        if self.db is None:
            return
        try:
            self.db.log_llm_call(**kwargs)
        except Exception:
            pass

    def _open_no_redirect(self, req):
        timeout = max(1, min(int(self.config.request_timeout_seconds), 120))
        return self._opener.open(req, timeout=timeout)

    def ollama_generate(self, prompt: str, *, task_id=None, stop_check=None,
                        max_tokens: int = 512) -> str:
        base_url = _validate_local_url(self.config.ollama_base_url)
        model = (self.config.ollama_model or "").strip()
        max_tokens = _valid_max_tokens(max_tokens)
        if not isinstance(prompt, str) or len(prompt.encode("utf-8")) > MAX_OLLAMA_PROMPT_BYTES:
            raise ProviderError("E_API_02", "Ollama prompt exceeds the 64 KiB input limit.")
        if not model:
            raise ProviderError("E_API_02", "Ollama model name is empty.")
        if stop_check is not None:
            stop_check()
        body = json.dumps({
            "model": model,
            "prompt": prompt,
            "stream": False,
            "keep_alive": 0,
            "options": {"num_ctx": 4096, "num_predict": max_tokens},
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/api/generate",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        start = time.monotonic()
        try:
            with self._open_no_redirect(req) as response:
                raw = _read_limited(response, MAX_OLLAMA_RESPONSE_BYTES, stop_check=stop_check)
                status = getattr(response, "status", 200)
        except SafetyError:
            raise
        except urllib.error.HTTPError as exc:
            ms = int((time.monotonic() - start) * 1000)
            self._safe_log_call(
                provider="ollama", model=model, privacy_mode=self.safety.privacy_mode.value,
                task_id=task_id, latency_ms=ms, http_status=exc.code,
            )
            raise ProviderError("E_API_02" if exc.code == 404 else "E_API_05",
                                f"Ollama returned HTTP {exc.code}.", http_status=exc.code) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            ms = int((time.monotonic() - start) * 1000)
            self._safe_log_call(
                provider="ollama", model=model, privacy_mode=self.safety.privacy_mode.value,
                task_id=task_id, latency_ms=ms,
            )
            raise ProviderError("E_API_05", f"Ollama unreachable: {type(exc).__name__}.") from None

        ms = int((time.monotonic() - start) * 1000)
        try:
            data = json.loads(raw)
            content = data["response"]
        except (json.JSONDecodeError, KeyError, TypeError):
            self._safe_log_call(
                provider="ollama", model=model, privacy_mode=self.safety.privacy_mode.value,
                task_id=task_id, latency_ms=ms, http_status=status,
            )
            raise ProviderError("E_API_03", "Malformed JSON response from Ollama.") from None

        self._safe_log_call(
            provider="ollama",
            model=model,
            privacy_mode=self.safety.privacy_mode.value,
            task_id=task_id,
            input_tokens=int(data.get("prompt_eval_count") or 0),
            output_tokens=int(data.get("eval_count") or 0),
            cost_usd=0.0,
            latency_ms=ms,
            http_status=status,
            payload_cropped=False,
        )
        return content

    def ollama_generate_vision(
        self,
        prompt: str,
        image_bytes: bytes,
        *,
        model: str,
        task_id=None,
        stop_check=None,
        max_tokens: int = 192,
    ) -> str:
        """Generate from one in-memory cropped image using localhost Ollama only.

        The model is explicit and may differ from the text planner. The image
        must be JPEG/PNG bytes produced in memory by a privacy-approved caller.
        keep_alive=0 asks Ollama to unload the model after this request so a
        separate text model is not left resident beside it.
        """
        base_url = _validate_local_url(self.config.ollama_base_url)
        model_id = str(model or "").strip()
        if (
            not model_id or len(model_id) > 200
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", model_id)
        ):
            raise ProviderError("E_API_02", "Ollama vision model name is invalid.")
        max_tokens = _valid_max_tokens(max_tokens)
        if max_tokens > 512:
            raise ProviderError("E_API_02", "Ollama vision output is limited to 512 tokens.")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ProviderError("E_API_02", "Ollama vision prompt must be non-empty text.")
        if len(prompt.encode("utf-8")) > MAX_OLLAMA_VISION_PROMPT_BYTES:
            raise ProviderError("E_API_02", "Ollama vision prompt exceeds the 48 KiB limit.")
        if not isinstance(image_bytes, (bytes, bytearray)) or not image_bytes:
            raise ProviderError("E_API_02", "Ollama vision requires one non-empty encoded image.")
        image = bytes(image_bytes)
        if len(image) > MAX_OLLAMA_VISION_IMAGE_BYTES:
            raise ProviderError("E_API_02", "Ollama vision image exceeds the 2 MiB limit.")
        is_jpeg = image.startswith(b"\xff\xd8\xff")
        is_png = image.startswith(b"\x89PNG\r\n\x1a\n")
        if not (is_jpeg or is_png):
            raise ProviderError("E_API_02", "Ollama vision accepts JPEG or PNG image bytes only.")
        if stop_check is not None:
            stop_check()

        body = json.dumps({
            "model": model_id,
            "prompt": prompt,
            "images": [base64.b64encode(image).decode("ascii")],
            "stream": False,
            "keep_alive": 0,
            "options": {"num_ctx": 4096, "num_predict": max_tokens},
        }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/api/generate",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        start = time.monotonic()
        try:
            with self._open_no_redirect(req) as response:
                raw = _read_limited(response, MAX_OLLAMA_RESPONSE_BYTES, stop_check=stop_check)
                status = getattr(response, "status", 200)
        except SafetyError:
            raise
        except urllib.error.HTTPError as exc:
            elapsed = int((time.monotonic() - start) * 1000)
            self._safe_log_call(
                provider="ollama", model=model_id, privacy_mode=self.safety.privacy_mode.value,
                task_id=task_id, latency_ms=elapsed, http_status=exc.code,
                payload_cropped=True,
            )
            raise ProviderError(
                "E_API_02" if exc.code == 404 else "E_API_05",
                f"Ollama vision returned HTTP {exc.code}.",
                http_status=exc.code,
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            elapsed = int((time.monotonic() - start) * 1000)
            self._safe_log_call(
                provider="ollama", model=model_id, privacy_mode=self.safety.privacy_mode.value,
                task_id=task_id, latency_ms=elapsed, payload_cropped=True,
            )
            raise ProviderError("E_API_05", f"Ollama vision unreachable: {type(exc).__name__}.") from None

        elapsed = int((time.monotonic() - start) * 1000)
        try:
            data = json.loads(raw)
            content = data["response"]
        except (json.JSONDecodeError, KeyError, TypeError):
            self._safe_log_call(
                provider="ollama", model=model_id, privacy_mode=self.safety.privacy_mode.value,
                task_id=task_id, latency_ms=elapsed, http_status=status,
                payload_cropped=True,
            )
            raise ProviderError("E_API_03", "Malformed JSON response from Ollama vision.") from None
        if not isinstance(content, str) or not content.strip() or len(content.encode("utf-8")) > 4096:
            raise ProviderError("E_API_03", "Ollama vision returned an empty or oversized response.")

        self._safe_log_call(
            provider="ollama",
            model=model_id,
            privacy_mode=self.safety.privacy_mode.value,
            task_id=task_id,
            input_tokens=int(data.get("prompt_eval_count") or 0),
            output_tokens=int(data.get("eval_count") or 0),
            cost_usd=0.0,
            latency_ms=elapsed,
            http_status=status,
            payload_cropped=True,
        )
        return content

    def ollama_unload_model(self, model: str, *, stop_check=None) -> bool:
        """Ask localhost Ollama to unload one named model; never touches a cloud API."""
        base_url = _validate_local_url(self.config.ollama_base_url)
        model_id = str(model or "").strip()
        if (
            not model_id or len(model_id) > 200
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", model_id)
        ):
            raise ProviderError("E_API_02", "Ollama model name is invalid for unload.")
        if stop_check is not None:
            stop_check()
        body = json.dumps({
            "model": model_id,
            "prompt": "",
            "stream": False,
            "keep_alive": 0,
            "options": {"num_predict": 1},
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/api/generate",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._open_no_redirect(req) as response:
                _read_limited(response, 64 * 1024, stop_check=stop_check)
            return True
        except Exception:
            return False

    def ollama_check_installed(self, model: str, *, stop_check=None) -> bool:
        """Check whether a model appears in localhost Ollama /api/tags.

        IMPORTANT: /api/tags only proves the model is installed on disk; it does
        NOT prove the model is resident in VRAM or ready to generate.
        """
        base_url = _validate_local_url(self.config.ollama_base_url)
        model_id = str(model or "").strip()
        if (
            not model_id or len(model_id) > 200
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", model_id)
        ):
            raise ProviderError("E_API_02", "Ollama model name is invalid.")
        if stop_check is not None:
            stop_check()
        req = urllib.request.Request(f"{base_url}/api/tags", method="GET")
        try:
            with self._open_no_redirect(req) as response:
                raw = _read_limited(response, 512 * 1024, stop_check=stop_check)
        except SafetyError:
            raise
        except urllib.error.HTTPError as exc:
            raise ProviderError("E_API_05", f"Ollama /api/tags returned HTTP {exc.code}.", http_status=exc.code) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ProviderError("E_API_05", f"Ollama /api/tags unreachable: {type(exc).__name__}.") from None
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            raise ProviderError("E_API_03", "Malformed JSON payload from Ollama /api/tags.") from None
        if not isinstance(data, dict) or not isinstance(data.get("models"), list):
            raise ProviderError("E_API_03", "Ollama /api/tags payload is missing a valid 'models' list.")
        for entry in data["models"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                raise ProviderError("E_API_03", "Ollama /api/tags payload contains a malformed model entry.")
            if entry["name"].strip() == model_id:
                return True
        return False

    def ollama_probe_ready(self, model: str, *, stop_check=None, keep_alive: str = "2m") -> bool:
        """Verify local Ollama generation readiness using a bounded 1-token probe.

        Unlike /api/tags, this sends a minimal generation request to localhost
        Ollama and only returns True when a valid JSON response string arrives.
        """
        base_url = _validate_local_url(self.config.ollama_base_url)
        model_id = str(model or "").strip()
        if (
            not model_id or len(model_id) > 200
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", model_id)
        ):
            raise ProviderError("E_API_02", "Ollama model name is invalid for readiness probe.")
        if stop_check is not None:
            stop_check()
        body = json.dumps({
            "model": model_id,
            "prompt": "ping",
            "stream": False,
            "keep_alive": keep_alive,
            "options": {"num_predict": 1},
        }).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/api/generate",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._open_no_redirect(req) as response:
                raw = _read_limited(response, 64 * 1024, stop_check=stop_check)
        except SafetyError:
            raise
        except urllib.error.HTTPError as exc:
            raise ProviderError(
                "E_API_02" if exc.code == 404 else "E_API_05",
                f"Ollama readiness probe returned HTTP {exc.code}.",
                http_status=exc.code,
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ProviderError("E_API_05", f"Ollama readiness probe unreachable: {type(exc).__name__}.") from None
        try:
            data = json.loads(raw)
            content = data["response"]
        except (json.JSONDecodeError, KeyError, TypeError):
            raise ProviderError("E_API_03", "Malformed JSON response from Ollama readiness probe.") from None
        if not isinstance(content, str):
            raise ProviderError("E_API_03", "Ollama readiness probe returned a non-text response.")
        return True


    def cloud_chat(
        self,
        messages,
        *,
        payload_cropped: bool,
        contains_sensitive: bool,
        user_consented: bool,
        model: str = None,
        task_id=None,
        input_price_per_m: float = 0.0,
        output_price_per_m: float = 0.0,
        cached_price_per_m: float = 0.0,
        max_tokens: int = 512,
        stop_check=None,
    ) -> str:
        serialized_messages = _validate_messages(messages)
        detected_sensitive = _contains_sensitive_text(messages) or bool(contains_sensitive)
        self.safety.authorize_cloud(
            serialized_messages,
            payload_cropped=bool(payload_cropped),
            contains_sensitive=detected_sensitive,
            user_consented=bool(user_consented),
            task_id=task_id,
        )
        if len(serialized_messages.encode("utf-8")) > MAX_CLOUD_REQUEST_BYTES:
            raise SafetyError("E_PRIV_03", "Cloud payload exceeds the 512 KiB request limit.")
        max_tokens = _valid_max_tokens(max_tokens)
        if stop_check is not None:
            stop_check()
        base_url = _validate_cloud_url(self.config.cloud_base_url, self.config.cloud_provider)
        model_id = (model if model is not None else self.config.cloud_model or "").strip()
        if not model_id:
            raise ProviderError("E_API_02", "Cloud model ID is empty; refusing request.")

        if self.safety.privacy_mode == PrivacyMode.PAID_BYOK:
            if self.db is None:
                raise SafetyError("E_API_04", "Paid API use requires durable spend tracking.")
            budget = min(float(getattr(self.config, "monthly_budget_usd", 1.00)), 1.00)
            spent = self.db.get_monthly_spend_usd()
            if spent >= budget:
                raise SafetyError(
                    "E_API_04",
                    f"Monthly budget cap reached ({spent:.4f} >= {budget:.2f} USD).",
                )
            prices = (input_price_per_m, output_price_per_m, cached_price_per_m)
            if any(type(price) not in (int, float) or not math.isfinite(price) or price < 0 for price in prices):
                raise SafetyError("E_API_04", "Paid API pricing must be finite and non-negative.")
            if input_price_per_m <= 0 or output_price_per_m <= 0:
                raise SafetyError("E_API_04", "Paid API use requires explicit non-zero input and output prices.")

        account = (
            "free_cloud_api_key"
            if self.safety.privacy_mode == PrivacyMode.FREE_CLOUD_OPT_IN
            else "paid_byok_api_key"
        )
        api_key = self._credential(account)
        body = json.dumps({
            "model": model_id,
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": max_tokens,
        }, ensure_ascii=False).encode("utf-8")
        reservation_id = None
        if self.safety.privacy_mode == PrivacyMode.PAID_BYOK:
            # UTF-8 bytes upper-bound input token count; reserve the full requested output.
            reserve_cost = (
                len(body) * max(float(input_price_per_m), float(cached_price_per_m)) / 1_000_000.0
                + max_tokens * float(output_price_per_m) / 1_000_000.0
            )
            try:
                reservation_id = self.db.reserve_llm_call(
                    provider=self.config.cloud_provider,
                    model=model_id,
                    budget_usd=budget,
                    reserve_cost_usd=reserve_cost,
                    estimated_input_tokens=len(body),
                    reserve_output_tokens=max_tokens,
                    payload_cropped=True,
                )
            except (ValueError, OSError, sqlite3.Error) as exc:
                raise SafetyError("E_API_04", "Paid API budget reservation failed; request was not sent.") from exc
        req = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        start = time.monotonic()
        try:
            with self._open_no_redirect(req) as response:
                raw = _read_limited(response, MAX_CLOUD_RESPONSE_BYTES, stop_check=stop_check)
                status = getattr(response, "status", 200)
        except SafetyError:
            raise
        except urllib.error.HTTPError as exc:
            ms = int((time.monotonic() - start) * 1000)
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            rl_type = _classify_rate_limit(exc.code, exc.headers)
            self._safe_log_call(
                provider=self.config.cloud_provider,
                model=model_id,
                privacy_mode=self.safety.privacy_mode.value,
                task_id=task_id,
                latency_ms=ms,
                http_status=exc.code,
                rate_limit_type=rl_type,
                payload_cropped=payload_cropped,
            )
            if exc.code == 429:
                code = "E_API_01"
            elif exc.code == 404:
                code = "E_API_02"
            elif exc.code == 402:
                code = "E_API_04"
            else:
                code = "E_API_05"
            msg = f"Cloud provider returned HTTP {exc.code}; response body not retained."
            if retry_after:
                msg += f" Retry-After={retry_after}"
            raise ProviderError(code, msg, http_status=exc.code, retry_after=retry_after, rate_limit_type=rl_type) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            ms = int((time.monotonic() - start) * 1000)
            self._safe_log_call(
                provider=self.config.cloud_provider,
                model=model_id,
                privacy_mode=self.safety.privacy_mode.value,
                task_id=task_id,
                latency_ms=ms,
                payload_cropped=payload_cropped,
            )
            raise ProviderError("E_API_05", f"Cloud provider unreachable: {type(exc).__name__}.") from None

        ms = int((time.monotonic() - start) * 1000)
        try:
            data = json.loads(raw)
            content = data["choices"][0]["message"]["content"]
            if not isinstance(content, str):
                raise TypeError("Assistant content is not text")
        except (json.JSONDecodeError, KeyError, IndexError, TypeError):
            self._safe_log_call(
                provider=self.config.cloud_provider,
                model=model_id,
                privacy_mode=self.safety.privacy_mode.value,
                task_id=task_id,
                latency_ms=ms,
                http_status=status,
                payload_cropped=payload_cropped,
            )
            raise ProviderError("E_API_03", "Malformed JSON response from cloud provider.") from None

        usage = data.get("usage") or {}
        in_tok = int(usage.get("prompt_tokens") or 0)
        out_tok = int(usage.get("completion_tokens") or 0)
        prompt_details = usage.get("prompt_tokens_details") or {}
        cached_tok = int(prompt_details.get("cached_tokens") or 0)
        billable_in = max(0, in_tok - cached_tok)
        est_cost = 0.0
        if self.safety.privacy_mode == PrivacyMode.PAID_BYOK:
            est_cost = (
                (billable_in / 1_000_000.0) * float(input_price_per_m)
                + (cached_tok / 1_000_000.0) * float(cached_price_per_m)
                + (out_tok / 1_000_000.0) * float(output_price_per_m)
            )
            if out_tok > max_tokens:
                raise ProviderError("E_API_03", "Provider exceeded the requested output-token limit.")
            try:
                self.db.finalize_reserved_llm_call(
                    reservation_id, input_tokens=in_tok, cached_tokens=cached_tok,
                    output_tokens=out_tok, cost_usd=est_cost, latency_ms=ms, http_status=status,
                )
            except Exception:
                # Keep the conservative reservation if usage finalization cannot be persisted.
                pass
        else:
            self._safe_log_call(
                provider=self.config.cloud_provider,
                model=model_id,
                privacy_mode=self.safety.privacy_mode.value,
                task_id=task_id,
                input_tokens=in_tok,
                cached_tokens=cached_tok,
                output_tokens=out_tok,
                cost_usd=0.0,
                latency_ms=ms,
                http_status=status,
                payload_cropped=payload_cropped,
            )
        return content

    @staticmethod
    def store_api_key(account: str, api_key: str):
        if account not in ("free_cloud_api_key", "paid_byok_api_key"):
            raise ValueError("Invalid credential slot.")
        if not api_key.strip():
            raise ValueError("API key cannot be empty.")
        try:
            set_secret(account, api_key.strip())
        except Exception as exc:
            raise ValueError(f"Secure credential storage unavailable ({type(exc).__name__}).") from None
