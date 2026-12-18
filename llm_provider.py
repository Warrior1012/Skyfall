"""Optional model adapters for Skydive-Lite V1.1. PRIVATE mode never calls a cloud endpoint."""
import json
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse
import keyring
from safety import PrivacyMode, SafetyError

SERVICE_NAME = "Skydive-Lite"
ALLOWED_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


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


def _validate_cloud_url(url: str) -> str:
    cleaned = (url or "").strip()
    try:
        parsed = urlparse(cleaned)
    except ValueError as exc:
        raise SafetyError("E_PRIV_01", "Invalid cloud base URL.") from exc
    if parsed.scheme.casefold() != "https":
        raise SafetyError("E_PRIV_01", "Cloud endpoints must use https://.")
    if not parsed.hostname:
        raise SafetyError("E_PRIV_01", "Cloud endpoint hostname is missing.")
    if parsed.username or parsed.password:
        raise SafetyError("E_PRIV_01", "Cloud URL must not include embedded credentials.")
    return cleaned.rstrip("/")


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
        value = keyring.get_password(SERVICE_NAME, account)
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
        return self._opener.open(req, timeout=self.config.request_timeout_seconds)

    def ollama_generate(self, prompt: str, *, task_id=None) -> str:
        base_url = _validate_local_url(self.config.ollama_base_url)
        model = (self.config.ollama_model or "").strip()
        if not model:
            raise ProviderError("E_API_02", "Ollama model name is empty.")
        body = json.dumps({
            "model": model,
            "prompt": prompt,
            "stream": False,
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
                raw = response.read().decode("utf-8", errors="replace")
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
    ) -> str:
        self.safety.authorize_cloud(
            json.dumps(messages, ensure_ascii=False),
            payload_cropped=payload_cropped,
            contains_sensitive=contains_sensitive,
            user_consented=user_consented,
            task_id=task_id,
        )
        base_url = _validate_cloud_url(self.config.cloud_base_url)
        model_id = (model if model is not None else self.config.cloud_model or "").strip()
        if not model_id:
            raise ProviderError("E_API_02", "Cloud model ID is empty; refusing request.")

        if self.safety.privacy_mode == PrivacyMode.PAID_BYOK and self.db is not None:
            budget = float(getattr(self.config, "monthly_budget_usd", 1.00))
            spent = self.db.get_monthly_spend_usd()
            if spent >= budget:
                raise SafetyError(
                    "E_API_04",
                    f"Monthly budget cap reached (${spent:.4f} >= ${budget:.2f}).",
                )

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
        }).encode("utf-8")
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
                raw = response.read().decode("utf-8", errors="replace")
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
        self._safe_log_call(
            provider=self.config.cloud_provider,
            model=model_id,
            privacy_mode=self.safety.privacy_mode.value,
            task_id=task_id,
            input_tokens=in_tok,
            cached_tokens=cached_tok,
            output_tokens=out_tok,
            cost_usd=est_cost,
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
        keyring.set_password(SERVICE_NAME, account, api_key.strip())
