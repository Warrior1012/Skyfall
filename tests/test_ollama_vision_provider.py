import base64
import io
import json
from types import SimpleNamespace

import pytest

from llm_provider import LLMProvider, ProviderError
from safety import SafetyGate


class _EmptyDB:
    def get_blocklist(self):
        return []

    def log_llm_call(self, **kwargs):
        pass


class _Response:
    def __init__(self, body):
        self._buffer = io.BytesIO(body)
        self.status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        return self._buffer.read(size)


def _provider(monkeypatch, body=b'{"response":"{\\"candidate_id\\":1}","prompt_eval_count":10,"eval_count":3}'):
    db = _EmptyDB()
    config = SimpleNamespace(
        ollama_base_url="http://127.0.0.1:11434",
        request_timeout_seconds=5,
    )
    gate = SafetyGate(db, "PRIVATE")
    provider = LLMProvider(config, gate, db=db)
    requests = []
    monkeypatch.setattr(
        provider, "_open_no_redirect",
        lambda request: (requests.append(request) or _Response(body)),
    )
    return provider, requests


def test_ollama_vision_sends_one_local_image_and_unloads_after_request(monkeypatch):
    provider, requests = _provider(monkeypatch)
    image = b"\xff\xd8\xff" + b"jpeg-payload"
    result = provider.ollama_generate_vision(
        "Choose candidate 1",
        image,
        model="qwen2.5vl:3b",
        task_id="vision-task",
        max_tokens=160,
    )

    assert result == '{"candidate_id":1}'
    assert len(requests) == 1
    request = requests[0]
    assert request.full_url == "http://127.0.0.1:11434/api/generate"
    body = json.loads(request.data.decode("utf-8"))
    assert body["model"] == "qwen2.5vl:3b"
    assert body["keep_alive"] == 0
    assert body["stream"] is False
    assert len(body["images"]) == 1
    assert base64.b64decode(body["images"][0]) == image


@pytest.mark.parametrize(
    "image",
    [
        b"",
        b"not-an-image",
        b"\x89PNG\r\n\x1a\n" + b"x" * (2 * 1024 * 1024 + 1),
    ],
)
def test_ollama_vision_rejects_empty_unknown_or_oversized_image(monkeypatch, image):
    provider, requests = _provider(monkeypatch)
    with pytest.raises(ProviderError):
        provider.ollama_generate_vision(
            "Select a candidate", image, model="vision-model",
        )
    assert requests == []


def test_ollama_vision_rejects_non_local_endpoint(monkeypatch):
    provider, requests = _provider(monkeypatch)
    provider.config = SimpleNamespace(
        ollama_base_url="https://example.com",
        request_timeout_seconds=5,
    )
    with pytest.raises(Exception, match="localhost"):
        provider.ollama_generate_vision(
            "Choose candidate 1", b"\xff\xd8\xffx", model="vision-model",
        )
    assert requests == []


def test_ollama_vision_rejects_unsafe_model_identifier(monkeypatch):
    provider, requests = _provider(monkeypatch)
    with pytest.raises(ProviderError, match="model name is invalid"):
        provider.ollama_generate_vision(
            "Choose candidate 1", b"\xff\xd8\xffx", model="../external",
        )
    assert requests == []


def test_ollama_unload_uses_keep_alive_zero_and_local_endpoint(monkeypatch):
    provider, requests = _provider(monkeypatch,b'{"response":"","done":true}')
    assert provider.ollama_unload_model("qwen2.5vl:3b") is True
    payload = json.loads(requests[0].data.decode("utf-8"))
    assert payload["keep_alive"] == 0
    assert payload["model"] == "qwen2.5vl:3b"
    assert requests[0].full_url.startswith("http://127.0.0.1:11434/")
