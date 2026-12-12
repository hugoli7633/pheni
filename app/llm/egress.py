"""Network egress policy for the chat service (privacy constraint 5).

The chat service talks to exactly one host: the configured OpenAI-compatible
LLM endpoint, which is expected to be a local model. This module

* refuses base URLs that point at a known hosted-AI provider, always;
* refuses public hosts unless PHENI_LLM_ALLOW_REMOTE is set (e.g. a self-run
  GPU box), so a typo or a copied example config cannot leak conversations;
* wraps the HTTP transport so that every request must go to the configured
  origin, which also blocks redirects and absolute URLs to anywhere else.

This file is the denylist itself, so it is the one place in app/ allowed to
name hosted-AI domains (see tests/privacy/test_no_external_ai.py).
"""

from __future__ import annotations

import ipaddress

import httpx

# Suffix match: "api.openai.com" also blocks "eu.api.openai.com".
KNOWN_EXTERNAL_AI_HOST_SUFFIXES: tuple[str, ...] = (
    "openai.com",
    "openai.azure.com",
    "anthropic.com",
    "claude.ai",
    "generativelanguage.googleapis.com",
    "aiplatform.googleapis.com",
    "mistral.ai",
    "cohere.ai",
    "cohere.com",
    "groq.com",
    "together.xyz",
    "together.ai",
    "deepseek.com",
    "openrouter.ai",
    "perplexity.ai",
    "x.ai",
    "huggingface.co",
    "fireworks.ai",
    "replicate.com",
    "dashscope.aliyuncs.com",
    "moonshot.cn",
    "bigmodel.cn",
)
# Substring match for provider hosts with per-region/per-account names.
KNOWN_EXTERNAL_AI_HOST_MARKERS: tuple[str, ...] = ("bedrock-runtime", "openai.azure")

_PRIVATE_SUFFIXES = (".local", ".internal", ".lan", ".home.arpa", ".ts.net", ".localhost")


class EgressPolicyError(ValueError):
    """A request or configured endpoint violates the egress policy."""


def is_known_external_ai_host(host: str) -> bool:
    host = host.lower().rstrip(".")
    if any(host == s or host.endswith("." + s) for s in KNOWN_EXTERNAL_AI_HOST_SUFFIXES):
        return True
    return any(m in host for m in KNOWN_EXTERNAL_AI_HOST_MARKERS)


def is_private_host(host: str) -> bool:
    host = host.lower().rstrip(".").strip("[]")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Single-label names (docker service "ollama", "localhost") and
        # LAN / tailnet suffixes are resolved inside our own network.
        return "." not in host or host.endswith(_PRIVATE_SUFFIXES)
    if ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10"):  # tailnet / CGNAT
        return True
    return ip.is_private or ip.is_loopback or ip.is_link_local


def validate_llm_base_url(base_url: str, *, allow_remote: bool) -> httpx.URL:
    url = httpx.URL(base_url)
    if url.scheme not in ("http", "https"):
        raise EgressPolicyError("LLM base URL must be http(s)")
    if not url.host:
        raise EgressPolicyError("LLM base URL has no host")
    if url.userinfo:
        raise EgressPolicyError("LLM base URL must not embed credentials")
    if is_known_external_ai_host(url.host):
        raise EgressPolicyError("LLM base URL points at a hosted AI provider; not allowed")
    if not allow_remote and not is_private_host(url.host):
        raise EgressPolicyError(
            "LLM base URL is not a local/private host; set PHENI_LLM_ALLOW_REMOTE=1 "
            "only for a self-operated model server"
        )
    return url


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    default = {"http": 80, "https": 443}.get(url.scheme)
    return (url.scheme, url.host.lower(), url.port or default)


class AllowlistTransport(httpx.AsyncBaseTransport):
    """Refuse any request whose origin is not the configured LLM origin."""

    def __init__(self, inner: httpx.AsyncBaseTransport, allowed: httpx.URL) -> None:
        self._inner = inner
        self._allowed = _origin(allowed)

    @property
    def allowed_origin(self) -> tuple[str, str, int | None]:
        return self._allowed

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if _origin(request.url) != self._allowed:
            raise EgressPolicyError("request to a non-allowlisted origin blocked")
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()
