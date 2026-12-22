"""M13 tests for bounded, read-only public HTTPS research capture."""
from email.message import Message

import pytest

import orchestrator.skills.research as research
from orchestrator.contracts import RiskLevel, SideEffect
from orchestrator.registry import SkillRegistry
from orchestrator.skills.base import CancellationToken, ExecutionContext, SkillRuntimeRegistry
from orchestrator.workspace import Workspace


def test_url_validation_accepts_https_and_rejects_credentials_redirect_tokens_and_private_hosts():
    canonical, host, target = research._normalise_url("https://Example.com/articles?id=12")
    assert canonical == "https://example.com/articles?id=12"
    assert host == "example.com"
    assert target == "/articles?id=12"
    for bad in (
        "http://example.com",
        "https://user:pass@example.com/",
        "https://example.com:8443/",
        "https://localhost/",
        "https://internal.local/",
        "https://example.com/?access_token=abc",
        "https://example.com/#fragment",
    ):
        with pytest.raises(research.ResearchSkillError):
            research._normalise_url(bad)


def test_dns_resolution_rejects_any_non_public_address(monkeypatch):
    monkeypatch.setattr(
        research.socket, "getaddrinfo",
        lambda *_a, **_k: [
            (research.socket.AF_INET, research.socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (research.socket.AF_INET, research.socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ],
    )
    with pytest.raises(research.ResearchSkillError, match="non-public"):
        research._resolve_public_addresses("example.com")


def test_dns_resolution_returns_only_globally_routable_pinned_addresses(monkeypatch):
    monkeypatch.setattr(
        research.socket, "getaddrinfo",
        lambda *_a, **_k: [
            (research.socket.AF_INET, research.socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ],
    )
    assert research._resolve_public_addresses("example.com") == ("93.184.216.34",)


def test_html_extraction_drops_scripts_forms_styles_and_svg():
    title, text = research._decode_body(
        b"<html><head><title>Example report</title><script>steal()</script></head>"
        b"<body><h1>Evidence</h1><p>Useful public facts.</p>"
        b"<form>Private form value</form><style>.x{}</style><svg>hidden</svg></body></html>",
        "text/html; charset=utf-8",
    )
    assert title == "Example report"
    assert "Useful public facts." in text
    assert "steal()" not in text
    assert "Private form value" not in text
    assert "hidden" not in text
    _, hidden_text = research._decode_body(
        b"<html><body><div hidden>Hidden value</div><div aria-hidden='true'>Hidden aria</div>"
        b"<div style='display:none'>Hidden style</div><p>Visible paragraph.</p></body></html>",
        "text/html",
    )
    assert "Hidden value" not in hidden_text
    assert "Hidden aria" not in hidden_text
    assert "Hidden style" not in hidden_text
    assert "Visible paragraph." in hidden_text


class _FakeResponse:
    def __init__(self, status=200, body=b"<html><title>Source</title><body>This is enough readable text for a public research source.</body></html>", headers=None):
        self.status = status
        self._body = body
        self.headers = Message()
        for name, value in (headers or {"Content-Type": "text/html; charset=utf-8"}).items():
            self.headers[name] = value
        self._read = 0

    def getheader(self, name):
        return self.headers.get(name)

    def read(self, size):
        part = self._body[self._read:self._read + size]
        self._read += len(part)
        return part


class _FakeConnection:
    instances = []

    def __init__(self, host, address, *, timeout):
        self.host, self.address, self.timeout = host, address, timeout
        self.request_args = None
        self.response = None
        self.closed = False
        type(self).instances.append(self)

    def request(self, method, target, headers):
        self.request_args = (method, target, headers)

    def getresponse(self):
        self.response = _FakeResponse()
        return self.response

    def close(self):
        self.closed = True


def test_fetch_uses_pinned_public_address_and_never_follows_redirects(monkeypatch):
    _FakeConnection.instances.clear()
    monkeypatch.setattr(research, "_resolve_public_addresses", lambda _host: ("93.184.216.34",))
    monkeypatch.setattr(research, "_PinnedHTTPSConnection", _FakeConnection)
    canonical, title, body = research._fetch_source(
        "https://example.com/research", stop_check=lambda: None,
    )
    assert canonical == "https://example.com/research"
    assert title == "Source"
    assert "public research source" in body
    connection = _FakeConnection.instances[-1]
    assert connection.address == "93.184.216.34"
    assert connection.request_args[0] == "GET"
    assert connection.request_args[2]["Accept-Encoding"] == "identity"
    assert connection.closed is True


def test_fetch_rejects_redirects_and_non_text_response(monkeypatch):
    monkeypatch.setattr(research, "_resolve_public_addresses", lambda _host: ("93.184.216.34",))

    class Redirect(_FakeConnection):
        def getresponse(self):
            response = _FakeResponse(status=302, headers={"Location": "http://127.0.0.1/"})
            self.response = response
            return response

    monkeypatch.setattr(research, "_PinnedHTTPSConnection", Redirect)
    with pytest.raises(research.ResearchSkillError, match="redirects are not followed"):
        research._fetch_source("https://example.com/", stop_check=lambda: None)

    class Pdf(_FakeConnection):
        def getresponse(self):
            response = _FakeResponse(headers={"Content-Type": "application/pdf"})
            self.response = response
            return response

    monkeypatch.setattr(research, "_PinnedHTTPSConnection", Pdf)
    with pytest.raises(research.ResearchSkillError, match="Only HTML"):
        research._fetch_source("https://example.com/", stop_check=lambda: None)


def test_fetch_rejects_oversized_response_before_reading_body(monkeypatch):
    monkeypatch.setattr(research, "_resolve_public_addresses", lambda _host: ("93.184.216.34",))

    class Huge(_FakeConnection):
        def getresponse(self):
            response = _FakeResponse(headers={
                "Content-Type": "text/plain; charset=utf-8",
                "Content-Length": str(research.MAX_RESPONSE_BYTES + 1),
            })
            self.response = response
            return response

    monkeypatch.setattr(research, "_PinnedHTTPSConnection", Huge)
    with pytest.raises(research.ResearchSkillError, match="1 MiB"):
        research._fetch_source("https://example.com/", stop_check=lambda: None)


def test_skill_contract_is_read_only_network_and_produces_untrusted_artifact():
    spec = research.research_skill_specs()[0]
    registry = SkillRegistry((spec,))
    registry.freeze()
    assert spec.base_risk == RiskLevel.L2_CONFIRM
    assert spec.side_effect == SideEffect.NETWORK
    assert spec.uses_network is True and spec.network_read_only is True
    assert spec.reads_untrusted is True
    assert spec.params[0].sensitive is True
    assert spec.outputs[0].taint_from_params == ("url",)


def test_execute_stores_only_sanitized_text_as_task_artifact(monkeypatch, tmp_path):
    monkeypatch.setattr(
        research, "_fetch_source",
        lambda _url, **_kwargs: (
            "https://example.com/report", "Example report", "Evidence " * 15,
        ),
    )
    workspace = Workspace(tmp_path / "workspaces", "research-task", min_free_disk_bytes=0)
    context = ExecutionContext(
        plan_id="research-task", node_id="source", workspace=workspace,
        cancellation=CancellationToken(), policy_receipt=object(),
    )
    output = research._execute(context, {"url": "https://example.com/report"})
    assert output["artifact"].startswith("research/source/")
    saved = workspace.read_bytes(output["artifact"]).decode("utf-8")
    assert "Source URL: https://example.com/report" in saved
    assert "<pre>" in saved and "Evidence" in saved
    assert research._verify(context, {}, output)
