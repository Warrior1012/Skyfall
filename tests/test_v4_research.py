"""M13 tests for bounded, read-only public HTTPS research capture."""
from email.message import Message

import pytest

import orchestrator.skills.research as research
from orchestrator.contracts import RiskLevel, SideEffect
from orchestrator.registry import SkillRegistry
from orchestrator.skills.base import CancellationToken, ExecutionContext, SkillRuntimeRegistry
from orchestrator.workspace import Workspace
from tests.sensitive_helpers import bind_sensitive_values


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
    secret_params = bind_sensitive_values(
        context, "research_fetch_url", url="https://example.com/report",
    )
    output = research._execute(context, secret_params)
    assert output["artifact"].startswith("research/source/")
    saved = workspace.read_bytes(output["artifact"]).decode("utf-8")
    assert "Source URL: https://example.com/report" in saved
    assert "<pre>" in saved and "Evidence" in saved
    assert research._verify(context, secret_params, output)


def _write_capture(workspace, node_id, title, url, body):
    artifact = workspace.write_bytes(
        f"research/{node_id}/source-{node_id}.md",
        research._markdown_capture(url, title, body),
    )
    return artifact.relative_path


def test_local_synthesis_requires_exact_quotes_and_writes_reviewable_report(tmp_path):
    workspace = Workspace(tmp_path / "workspaces", "synthesis-task", min_free_disk_bytes=0)
    body_a = "The public report records that the bridge reopened on 14 June 2026 after inspections. " * 2
    body_b = "The city agency stated that the repair programme covered twelve neighbourhoods. " * 2
    source_a = _write_capture(workspace, "a", "Bridge report", "https://example.com/bridge", body_a)
    source_b = _write_capture(workspace, "b", "Repair programme", "https://example.org/repairs", body_b)
    quote_a = "the bridge reopened on 14 June 2026"
    quote_b = "the repair programme covered twelve neighbourhoods"
    response = __import__("json").dumps({"findings": [
        {"claim": "The report says the bridge reopened on 14 June 2026.", "source_id": "A", "quote": quote_a},
        {"claim": "The programme covered twelve neighbourhoods.", "source_id": "B", "quote": quote_b},
    ]})
    calls = []

    def local_generator(prompt, **kwargs):
        calls.append((prompt, kwargs))
        assert "UNTRUSTED SOURCE DATA" in prompt
        return response

    context = ExecutionContext(
        plan_id="synthesis-task", node_id="synthesis", workspace=workspace,
        cancellation=CancellationToken(), policy_receipt=object(),
    )
    secret_params = bind_sensitive_values(
        context, "research_synthesize_sources",
        source_a=source_a, source_b=source_b,
    )
    output = research._execute_synthesis(context, secret_params, local_generator)
    assert output["finding_count"] == 2
    assert calls[0][1]["max_tokens"] == 768
    assert calls[0][1]["task_id"] == "synthesis-task"
    saved = workspace.read_bytes(output["artifact"]).decode("utf-8")
    assert "# Research synthesis draft — human review required" in saved
    assert quote_a in saved and quote_b in saved
    assert _count_findings(saved) == 2
    assert research._verify_synthesis(context, secret_params, output)


def _count_findings(content):
    return content.count("### Finding ")


def test_synthesis_rejects_nonverbatim_or_wrong_source_quotes(tmp_path):
    workspace = Workspace(tmp_path / "workspaces", "synthesis-task", min_free_disk_bytes=0)
    source_a = _write_capture(
        workspace, "a", "A", "https://example.com/a",
        "The source says the project opened in March 2026 for public use. " * 2,
    )
    source_b = _write_capture(
        workspace, "b", "B", "https://example.org/b",
        "The source records a budget of five million rupees for the programme. " * 2,
    )
    context = ExecutionContext(
        plan_id="synthesis-task", node_id="synthesis", workspace=workspace,
        cancellation=CancellationToken(), policy_receipt=object(),
    )

    def hallucinated(_prompt, **_kwargs):
        return __import__("json").dumps({"findings": [
            {"claim": "The programme opened in April 2026.", "source_id": "A",
             "quote": "The programme opened in April 2026."}
        ]})

    with pytest.raises(research.ResearchSkillError, match="exact substring"):
        secret_params = bind_sensitive_values(
            context, "research_synthesize_sources",
            source_a=source_a, source_b=source_b,
        )
        research._execute_synthesis(context, secret_params, hallucinated)


def test_synthesis_rejects_same_artifact_twice_and_missing_local_generator(tmp_path):
    workspace = Workspace(tmp_path / "workspaces", "synthesis-task", min_free_disk_bytes=0)
    source = _write_capture(
        workspace, "a", "A", "https://example.com/a",
        "The source says the project opened in March 2026 for public use. " * 2,
    )
    context = ExecutionContext(
        plan_id="synthesis-task", node_id="synthesis", workspace=workspace,
        cancellation=CancellationToken(), policy_receipt=object(),
    )
    duplicate_params = bind_sensitive_values(
        context, "research_synthesize_sources",
        source_a=source, source_b=source,
    )
    with pytest.raises(research.ResearchSkillError, match="two distinct"):
        research._execute_synthesis(context, duplicate_params, lambda *_a, **_k: "")
    different_params = bind_sensitive_values(
        context, "research_synthesize_sources",
        source_a=source, source_b=source + ".other",
    )
    with pytest.raises(research.ResearchSkillError, match="not configured"):
        research._execute_synthesis(context, different_params, None)


def test_synthesis_skill_is_local_only_workspace_write_and_marks_outputs_untrusted():
    specs = {item.name: item for item in research.research_skill_specs()}
    spec = specs["research_synthesize_sources"]
    assert spec.side_effect == SideEffect.WORKSPACE_WRITE
    assert spec.uses_network is False
    assert spec.reads_untrusted is True
    assert spec.params[0].value_type.value == "artifact"
    assert spec.outputs[0].taint_from_params == ("source_a", "source_b")
    assert spec.outputs[0].value_type.value == "artifact"



def test_search_query_rejects_high_confidence_secrets_without_network(monkeypatch):
    for query in (
        "ghp_1234567890123456789012345678901234567890",
        "Bearer abcdefghijklmnopqrstuvwxyz1234",
        "123456789012",
        "API_KEY=abcdefghijklmnopqrstuvwxyz123456",
    ):
        with pytest.raises(research.ResearchSkillError):
            research._normalise_search_query(query)
    assert research._normalise_search_query("local-first AI agent architecture") == "local-first AI agent architecture"


def test_search_parser_extracts_only_public_https_result_links():
    import html
    page = (
        '<a class="result__a" href="//duckduckgo.com/l/?uddg='
        + html.escape("https://example.com/article?ref=search", quote=True)
        + '">Example &amp; Research</a>'
        '<a class="result__snippet">A useful public snippet.</a>'
        '<a class="result__a" href="https://news.example.org/report#section">News report</a>'
        '<a class="result__snippet">Second source description.</a>'
        '<a class="result__a" href="http://insecure.example.org/">Insecure</a>'
        '<a class="result__a" href="https://localhost/private">Local</a>'
        '<a class="result__a" href="https://example.com/?access_token=secret">Credential URL</a>'
        '<a class="result__a" href="javascript:alert(1)">Script</a>'
    ).encode("utf-8")
    results = research._parse_search_results(page, "text/html; charset=utf-8")
    assert len(results) == 2
    assert results[0]["title"] == "Example & Research"
    assert results[0]["url"] == "https://example.com/article?ref=search"
    assert results[0]["snippet"] == "A useful public snippet."
    assert results[1]["url"] == "https://news.example.org/report"


def test_search_fetch_uses_fixed_pinned_public_host_without_redirects(monkeypatch):
    query = "Skyfall local agent"
    body = (
        '<a class="result__a" href="https://example.com/one">One</a>'
        '<a class="result__snippet">First result snippet.</a>'
        '<a class="result__a" href="https://example.org/two">Two</a>'
        '<a class="result__snippet">Second result snippet.</a>'
    ).encode("utf-8")
    class SearchConnection(_FakeConnection):
        def request(self, method, target, headers):
            super().request(method, target, headers)
            assert self.host == research._SEARCH_HOST
            assert target == research._SEARCH_PATH + "?q=Skyfall+local+agent"
            assert "Cookie" not in headers
            assert headers["Accept-Encoding"] == "identity"
        def getresponse(self):
            self.response = _FakeResponse(body=body)
            return self.response

    SearchConnection.instances.clear()
    monkeypatch.setattr(research, "_resolve_public_addresses", lambda host: (
        ("93.184.216.34",) if host == research._SEARCH_HOST else ()
    ))
    monkeypatch.setattr(research, "_PinnedHTTPSConnection", SearchConnection)
    results = research._fetch_search_results(query, stop_check=lambda: None)
    assert [item["url"] for item in results] == [
        "https://example.com/one", "https://example.org/two",
    ]
    assert SearchConnection.instances[-1].address == "93.184.216.34"
    assert SearchConnection.instances[-1].closed is True


def test_search_fetch_rejects_redirect_and_non_html_response(monkeypatch):
    monkeypatch.setattr(research, "_resolve_public_addresses", lambda _host: ("93.184.216.34",))
    class Redirect(_FakeConnection):
        def getresponse(self):
            self.response = _FakeResponse(
                status=302, headers={"Location": "https://attacker.example/"},
            )
            return self.response
    monkeypatch.setattr(research, "_PinnedHTTPSConnection", Redirect)
    with pytest.raises(research.ResearchSkillError, match="redirects are not followed"):
        research._fetch_search_results("safe public query", stop_check=lambda: None)

    class JsonResponse(_FakeConnection):
        def getresponse(self):
            self.response = _FakeResponse(headers={"Content-Type": "application/json"})
            return self.response
    monkeypatch.setattr(research, "_PinnedHTTPSConnection", JsonResponse)
    with pytest.raises(research.ResearchSkillError, match="non-HTML"):
        research._fetch_search_results("safe public query", stop_check=lambda: None)


def test_search_execution_saves_untrusted_discovery_artifact_without_query_text(monkeypatch, tmp_path):
    monkeypatch.setattr(
        research, "_fetch_search_results",
        lambda query, **kwargs: [
            {"title": "First", "url": "https://example.com/one", "snippet": "A public snippet"},
        ],
    )
    workspace = Workspace(tmp_path / "workspaces", "search-task", min_free_disk_bytes=0)
    context = ExecutionContext(
        plan_id="search-task", node_id="search", workspace=workspace,
        cancellation=CancellationToken(), policy_receipt=object(),
    )
    query = "private search string should not be persisted"
    secret_params = bind_sensitive_values(
        context, "research_search_web", query=query,
    )
    output = research._execute_search(context, secret_params)
    saved = workspace.read_bytes(output["artifact"]).decode("utf-8")
    assert output["result_count"] == 1
    assert "DuckDuckGo HTML Search" in saved
    assert "https://example.com/one" in saved
    assert query not in saved
    assert research._verify_search(context, secret_params, output)


def test_search_skill_contract_is_sensitive_read_only_network_and_untrusted():
    spec = next(item for item in research.research_skill_specs() if item.name == "research_search_web")
    assert spec.base_risk == RiskLevel.L2_CONFIRM
    assert spec.side_effect == SideEffect.NETWORK
    assert spec.uses_network and spec.network_read_only and spec.reads_untrusted
    assert spec.params[0].sensitive is True
    assert spec.outputs[0].taint_from_params == ("query",)
