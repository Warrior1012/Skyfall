"""Bounded, read-only HTTPS source capture for Skyfall V4 research tasks.

One proposed URL is fetched per node. DNS is resolved once, every resolved
address must be globally routable, and TLS connects to a pinned IP while
verifying the original hostname. Redirects and non-text responses are rejected.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from email.message import Message
from html import escape
from html.parser import HTMLParser
import hashlib
import http.client
import ipaddress
import re
import socket
import ssl
import time
from typing import Any
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from ..contracts import OutputSpec, ParamSpec, RiskLevel, SideEffect, SkillSpec, ValueType
from ..workspace import WorkspaceError
from .base import ExecutionContext, SkillRuntimeRegistry


MAX_URL_CHARS = 2048
MAX_RESPONSE_BYTES = 1_048_576
MAX_SOURCE_TEXT_CHARS = 30_000
_REQUEST_TIMEOUT_SECONDS = 8
_BLOCKED_QUERY_KEYS = re.compile(
    r"(?:token|secret|password|passwd|api[_-]?key|access[_-]?key|auth|session|signature|credential)",
    re.IGNORECASE,
)
_DROP_TAGS = frozenset({"script", "style", "noscript", "svg", "form", "iframe", "object", "embed", "template"})
_VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"})
_BLOCK_TAGS = frozenset({
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt",
    "figcaption", "figure", "footer", "h1", "h2", "h3", "h4", "h5", "h6",
    "header", "hr", "li", "main", "ol", "p", "pre", "section", "table", "tr", "ul",
})


class ResearchSkillError(RuntimeError):
    """A proposed URL could not be fetched or sanitized within the research policy."""


class _HTMLTextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title_parts: list[str] = []
        self._drop_stack: list[str] = []
        self._in_head = False
        self._in_title = False

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.casefold()
        if self._drop_stack:
            if tag not in _VOID_TAGS:
                self._drop_stack.append(tag)
            return
        attributes = {str(key).casefold(): str(value or "") for key, value in attrs}
        style = attributes.get("style", "")
        hidden = (
            "hidden" in attributes
            or attributes.get("aria-hidden", "").casefold() == "true"
            or bool(re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", style, re.IGNORECASE))
        )
        if tag in _DROP_TAGS or hidden:
            if tag not in _VOID_TAGS:
                self._drop_stack.append(tag)
            return
        if tag == "head":
            self._in_head = True
        elif tag == "title":
            self._in_title = True
        elif tag in _BLOCK_TAGS and not self._in_head:
            self.parts.append("\n")

    def handle_startendtag(self, tag: str, attrs) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.casefold()
        if self._drop_stack:
            for index in range(len(self._drop_stack) - 1, -1, -1):
                if self._drop_stack[index] == tag:
                    del self._drop_stack[index:]
                    break
            return
        if tag == "title":
            self._in_title = False
        elif tag == "head":
            self._in_head = False
        elif tag in _BLOCK_TAGS and not self._in_head:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._drop_stack:
            return
        if self._in_title:
            self.title_parts.append(data)
        elif not self._in_head:
            self.parts.append(data)

    def result(self) -> tuple[str, str]:
        title = re.sub(r"\s+", " ", " ".join(self.title_parts)).strip()[:200]
        text = "".join(self.parts).replace("\xa0", " ")
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
        cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(line for line in lines if line))
        cleaned = "".join(
            char for char in cleaned
            if char in "\n\t" or ord(char) >= 32
        )[:MAX_SOURCE_TEXT_CHARS].strip()
        return title, cleaned


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that dials a previously vetted IP, not a second DNS lookup."""

    def __init__(self, host: str, address: str, *, timeout: float):
        context = ssl.create_default_context()
        super().__init__(host, port=443, timeout=timeout, context=context)
        self._pinned_address = address

    def connect(self) -> None:
        raw = socket.create_connection((self._pinned_address, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except Exception:
            raw.close()
            raise


def _normalise_url(raw: Any) -> tuple[str, str, str]:
    if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_URL_CHARS:
        raise ResearchSkillError(f"URL must contain 1–{MAX_URL_CHARS} characters.")
    if any(ord(char) < 32 or char in "<>" for char in raw):
        raise ResearchSkillError("URL contains unsupported control or markup characters.")
    try:
        parsed = urlsplit(raw.strip())
        port = parsed.port
        query_items = parse_qsl(parsed.query, keep_blank_values=True, max_num_fields=80)
    except ValueError:
        raise ResearchSkillError("URL is malformed.") from None
    if (
        parsed.scheme.casefold() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or port not in (None, 443)
    ):
        raise ResearchSkillError("Only credential-free HTTPS URLs on the standard port are allowed.")
    host = parsed.hostname.rstrip(".").casefold()
    if not host or len(host) > 253 or "." not in host or any(ord(c) < 33 for c in host):
        raise ResearchSkillError("URL host is not a valid public DNS name.")
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        raise ResearchSkillError("URL host could not be normalized safely.") from None
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal", ".localhost", ".test")):
        raise ResearchSkillError("Local and reserved hostnames cannot be fetched.")
    if any(_BLOCKED_QUERY_KEYS.search(key) for key, _value in query_items):
        raise ResearchSkillError("URL contains a credential-like query parameter.")
    path = parsed.path or "/"
    canonical = urlunsplit(("https", host, path, parsed.query, ""))
    request_target = path + (("?" + parsed.query) if parsed.query else "")
    return canonical, host, request_target


def _resolve_public_addresses(host: str) -> tuple[str, ...]:
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        try:
            records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except OSError:
            raise ResearchSkillError("Public DNS resolution failed.") from None
        addresses = tuple(dict.fromkeys(record[4][0].split("%", 1)[0] for record in records))
    else:
        addresses = (str(literal),)
    if not addresses or len(addresses) > 32:
        raise ResearchSkillError("DNS returned no usable or too many addresses.")
    parsed = []
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            raise ResearchSkillError("DNS returned an invalid address.") from None
        if not ip.is_global:
            raise ResearchSkillError("Research fetch refused a non-public IP address.")
        parsed.append(str(ip))
    return tuple(parsed)


def _decode_body(raw: bytes, content_type: str) -> tuple[str, str]:
    header = Message()
    header["content-type"] = content_type
    media_type = (header.get_content_type() or "").casefold()
    if media_type not in {"text/html", "application/xhtml+xml", "text/plain"}:
        raise ResearchSkillError("Only HTML and plain-text pages can be captured.")
    charset = header.get_content_charset() or "utf-8"
    try:
        decoded = raw.decode(charset, errors="replace")
    except LookupError:
        decoded = raw.decode("utf-8", errors="replace")
    if media_type == "text/plain":
        cleaned = re.sub(r"\n{3,}", "\n\n", decoded)
        cleaned = "".join(c for c in cleaned if c in "\n\t" or ord(c) >= 32)
        return "", cleaned[:MAX_SOURCE_TEXT_CHARS].strip()
    parser = _HTMLTextExtractor()
    try:
        parser.feed(decoded)
        parser.close()
    except Exception:
        raise ResearchSkillError("HTML could not be parsed safely.") from None
    return parser.result()


def _fetch_source(url: str, *, stop_check) -> tuple[str, str, str]:
    canonical, host, target = _normalise_url(url)
    addresses = _resolve_public_addresses(host)
    last_error = None
    deadline = time.monotonic() + 20
    for address in addresses[:2]:
        stop_check()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        connection = _PinnedHTTPSConnection(host, address, timeout=min(_REQUEST_TIMEOUT_SECONDS, remaining))
        try:
            connection.request(
                "GET",
                target,
                headers={
                    "User-Agent": "SkyfallResearch/1.0",
                    "Accept": "text/html, application/xhtml+xml, text/plain",
                    "Accept-Encoding": "identity",
                    "Connection": "close",
                },
            )
            response = connection.getresponse()
            if response.status != 200:
                raise ResearchSkillError(
                    f"Research source returned HTTP {response.status}; redirects are not followed."
                )
            content_encoding = (response.getheader("Content-Encoding") or "identity").casefold()
            if content_encoding not in {"", "identity"}:
                raise ResearchSkillError("Compressed research responses are not accepted.")
            content_type = response.getheader("Content-Type") or ""
            header = Message()
            header["content-type"] = content_type
            if (header.get_content_type() or "").casefold() not in {
                "text/html", "application/xhtml+xml", "text/plain"
            }:
                raise ResearchSkillError("Only HTML and plain-text pages can be captured.")
            declared_length = response.getheader("Content-Length")
            if declared_length:
                try:
                    length = int(declared_length)
                except ValueError:
                    raise ResearchSkillError("Research response has an invalid Content-Length.") from None
                if length < 0 or length > MAX_RESPONSE_BYTES:
                    raise ResearchSkillError("Research response exceeds the 1 MiB download limit.")
            body = bytearray()
            while True:
                stop_check()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ResearchSkillError("Research source exceeded the 20-second response budget.")
                active_socket = getattr(connection, "sock", None)
                if active_socket is not None:
                    active_socket.settimeout(remaining)
                chunk = response.read(min(64 * 1024, MAX_RESPONSE_BYTES + 1 - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise ResearchSkillError("Research response exceeds the 1 MiB download limit.")
            title, text = _decode_body(bytes(body), content_type)
            if len(text) < 40:
                raise ResearchSkillError("Research source contained too little readable text.")
            return canonical, title or host, text
        except ResearchSkillError:
            raise
        except (OSError, ssl.SSLError, http.client.HTTPException, TimeoutError) as exc:
            last_error = type(exc).__name__
        finally:
            connection.close()
    raise ResearchSkillError(f"Could not connect to the public HTTPS source ({last_error or 'connection error'}).")


def _markdown_capture(url: str, title: str, body: str) -> bytes:
    fetched = datetime.now(timezone.utc).isoformat(timespec="seconds")
    safe_title = escape(re.sub(r"[\r\n\t]+", " ", title).strip()[:200])
    document = (
        "# Captured web source\n\n"
        f"Title: {safe_title}\n\n"
        f"Source URL: {url}\n\n"
        f"Fetched: {fetched}\n\n"
        "## Extracted source text\n\n"
        f"<pre>\n{escape(body)}\n</pre>\n"
    )
    return document.encode("utf-8")


def research_skill_specs() -> tuple[SkillSpec, ...]:
    return (
        SkillSpec(
            name="research_fetch_url",
            version=1,
            description=(
                "Capture one public HTTPS HTML or text source as a bounded, "
                "locally stored research artifact. No redirects or private hosts."
            ),
            params=(ParamSpec("url", ValueType.STRING, max_length=MAX_URL_CHARS, sensitive=True),),
            outputs=(
                OutputSpec("artifact", ValueType.ARTIFACT, taint_from_params=("url",)),
                OutputSpec("summary", ValueType.STRING),
            ),
            base_risk=RiskLevel.L2_CONFIRM,
            side_effect=SideEffect.NETWORK,
            idempotent=True,
            reads_untrusted=True,
            uses_network=True,
            network_read_only=True,
            timeout_s=30,
        ),
    )


def _execute(context: ExecutionContext, params: Mapping[str, Any]) -> Mapping[str, Any]:
    context.check_cancelled()
    url, title, text = _fetch_source(
        params["url"], stop_check=context.check_cancelled,
    )
    context.check_cancelled()
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]
    relative = f"research/{context.node_id}/source-{digest}.md"
    artifact = context.workspace.write_bytes(relative, _markdown_capture(url, title, text))
    return {
        "artifact": artifact.relative_path,
        "summary": f"Captured {len(text)} characters from {urlsplit(url).hostname}.",
    }


def _verify(
    context: ExecutionContext,
    _params: Mapping[str, Any],
    outputs: Mapping[str, Any],
) -> bool:
    path = outputs.get("artifact")
    summary = outputs.get("summary")
    if not isinstance(path, str) or not isinstance(summary, str) or not summary.startswith("Captured "):
        return False
    try:
        content = context.workspace.read_bytes(path, max_bytes=MAX_RESPONSE_BYTES + 16_384).decode("utf-8")
    except (OSError, UnicodeError, WorkspaceError):
        return False
    return (
        content.startswith("# Captured web source\n")
        and "Source URL: https://" in content
        and "## Extracted source text" in content
    )


def register_research_skill(runtime: SkillRuntimeRegistry) -> None:
    runtime.register("research_fetch_url", 1, execute=_execute, verify=_verify)


__all__ = ["ResearchSkillError", "research_skill_specs", "register_research_skill"]
