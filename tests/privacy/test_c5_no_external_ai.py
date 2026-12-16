"""Constraint 5: the chat service calls no external AI. Its only egress is the
configured OpenAI-compatible endpoint (a local model), plus, since the owner's
decision of 2026-12-16, one narrow non-AI exception: opening an issue in the
project's own GitHub repository for confirmed, anonymised system feedback
(app/storage/github_issues.py). The tests at the end pin that exception to
POST https://api.github.com/repos/<repo>/issues and nothing else.

cli/ is excluded on purpose: the representative's offline tools may use an
external AI on already-anonymised summaries (PROJECT_SPEC.md section 7).
"""

from __future__ import annotations

import asyncio
import re
import tomllib

import httpx
import pytest
from pydantic import BaseModel

from app.config import LLMSettings
from app.llm.client import LLMClient, LLMErrorCode
from app.llm.egress import EgressPolicyError, is_known_external_ai_host

from ._flows import PUBLIC_FEEDBACK, public_feedback_only
from ._util import REPO_ROOT, app_python_files, imported_modules, rel, string_literals

AI_SDKS = {
    "openai",
    "anthropic",
    "google.generativeai",
    "google.genai",
    "vertexai",
    "cohere",
    "mistralai",
    "groq",
    "together",
    "replicate",
    "litellm",
    "langchain",
    "langchain_openai",
    "langchain_anthropic",
    "llama_index",
    "huggingface_hub",
    "boto3",
    "ollama",  # use the OpenAI-compatible HTTP API through app.llm only
}
NETWORK_MODULES = {
    "httpx",
    "requests",
    "urllib.request",
    "urllib3",
    "aiohttp",
    "http.client",
    "socket",
    "websockets",
    "websocket",
    "grpc",
    "smtplib",
    "ftplib",
}
# The only files in app/ allowed to import a network client.
# Changed 2026-12-16 (owner decision: system feedback becomes a public GitHub
# issue): app/storage/github_issues.py was added. It can only open an issue in
# the configured repo (see test_github_* below); it talks to no AI.
EGRESS_FILES = {"app/llm/client.py", "app/llm/egress.py", "app/storage/github_issues.py"}
GITHUB_EGRESS = "app/storage/github_issues.py"
# The only module allowed to use the GitHub client.
GITHUB_EGRESS_USERS = {"app/storage/feedback_issues.py"}
# Hostname-shaped mentions only (prose like "OpenAI-compatible" is fine).
AI_HOST_RE = re.compile(
    r"(openai\.com|openai\.azure|anthropic\.com|claude\.ai|generativelanguage\.|"
    r"aiplatform\.googleapis|mistral\.ai|cohere\.(ai|com)|groq\.com|together\.(ai|xyz)|"
    r"deepseek\.com|openrouter\.ai|perplexity\.ai|huggingface\.co|bedrock-runtime|"
    r"(^|[/.@])x\.ai\b|dashscope\.|moonshot\.cn|bigmodel\.cn|fireworks\.ai|replicate\.com)",
    re.I,
)


def _top(mod: str) -> set[str]:
    parts = mod.split(".")
    return {".".join(parts[: i + 1]) for i in range(len(parts))}


def test_no_ai_sdk_imported_in_chat_service():
    for path in app_python_files():
        for mod in imported_modules(path):
            hit = _top(mod) & AI_SDKS
            assert not hit, f"{rel(path)} imports {mod}"


def test_network_clients_only_in_llm_egress_module():
    for path in app_python_files():
        if rel(path) in EGRESS_FILES:
            continue
        for mod in imported_modules(path):
            hit = _top(mod) & NETWORK_MODULES
            assert not hit, f"{rel(path)} imports network module {mod}; route egress via app.llm"


def test_no_hosted_ai_hostnames_in_chat_service_code():
    for path in app_python_files():
        if rel(path) == "app/llm/egress.py":  # the denylist itself
            continue
        for s in string_literals(path):
            assert not AI_HOST_RE.search(s), f"{rel(path)} mentions an AI host: {s!r}"


def test_no_ai_sdk_in_dependencies():
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = list(data["project"].get("dependencies", []))
    for group in data.get("dependency-groups", {}).values():
        deps += [d for d in group if isinstance(d, str)]
    for group in data["project"].get("optional-dependencies", {}).values():
        deps += group
    names = {re.split(r"[\s<>=!~\[;]", d, maxsplit=1)[0].lower().replace("_", "-") for d in deps}
    bad = {n for n in names if n.split("-")[0] in {s.split(".")[0] for s in AI_SDKS}}
    assert not bad, f"AI SDK dependency: {bad}"


@pytest.mark.parametrize(
    "url",
    [
        "https://api.openai.com/v1",
        "https://api.anthropic.com/v1",
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "https://openrouter.ai/api/v1",
        "https://api.groq.com/openai/v1",
        "https://myres.openai.azure.com/openai",
        "https://bedrock-runtime.us-east-1.amazonaws.com",
        "https://API.OPENAI.COM./v1",
    ],
)
def test_hosted_ai_endpoints_refused_even_with_allow_remote(url):
    assert is_known_external_ai_host(httpx.URL(url).host)
    for allow_remote in (False, True):
        with pytest.raises(EgressPolicyError):
            LLMClient(LLMSettings(base_url=url, allow_remote=allow_remote))


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:11434/v1",
        "http://localhost:8080/v1",
        "http://[::1]:8080/v1",
        "http://ollama:11434/v1",
        "http://192.168.1.20:1234/v1",
        "http://100.101.102.103:8000/v1",
        "http://mac-mini.tail1234.ts.net:11434/v1",
        "http://host.docker.internal:11434/v1",
    ],
)
def test_local_endpoints_accepted(url):
    LLMClient(LLMSettings(base_url=url))


def test_public_host_requires_explicit_opt_in():
    with pytest.raises(EgressPolicyError):
        LLMClient(LLMSettings(base_url="https://gpu.example.org/v1"))
    LLMClient(LLMSettings(base_url="https://gpu.example.org/v1", allow_remote=True))


def test_base_url_with_credentials_or_bad_scheme_refused():
    for url in ("http://user:pw@127.0.0.1:11434/v1", "ftp://127.0.0.1/v1", "file:///etc/passwd"):
        with pytest.raises(EgressPolicyError):
            LLMClient(LLMSettings(base_url=url))


class Out(BaseModel):
    ok: bool


def _completion(content: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


def test_client_only_reaches_configured_origin():
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, json=_completion('{"ok": true}'))

    settings = LLMSettings(base_url="http://127.0.0.1:11434/v1", max_retries=0)

    async def run() -> None:
        async with LLMClient(settings, transport=httpx.MockTransport(handler)) as c:
            assert (await c.complete_json([{"role": "user", "content": "x"}], Out)).ok
            assert await c.health()
            # Even a direct absolute-URL request through the client is blocked.
            for other in ("https://api.openai.com/v1/chat/completions", "http://127.0.0.1:9/x"):
                with pytest.raises(EgressPolicyError):
                    await c.http.post(other, json={})

    asyncio.run(run())
    assert seen and all((u.host, u.port) == ("127.0.0.1", 11434) for u in seen)


def test_redirect_to_other_host_not_followed():
    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(request.url.host)
        return httpx.Response(
            307, headers={"Location": "https://api.openai.com/v1/chat/completions"}
        )

    settings = LLMSettings(base_url="http://127.0.0.1:11434/v1", max_retries=0)

    async def run():
        async with LLMClient(settings, transport=httpx.MockTransport(handler)) as c:
            return await c.complete_json([{"role": "user", "content": "x"}], Out)

    result = asyncio.run(run())
    assert result.degraded and result.error_code == LLMErrorCode.HTTP_4XX
    assert hits == ["127.0.0.1"]


def test_client_ignores_proxy_environment(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.com:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.example.com:3128")
    c = LLMClient(LLMSettings())
    assert c.http.trust_env is False
    asyncio.run(c.aclose())


# ---------------------------------------------------------------- GitHub (feedback issues)
# Added 2026-12-16 with the owner's decision that system feedback becomes a
# public GitHub issue. The GitHub client is the only egress besides the LLM;
# these pin it to one endpoint so it cannot become a general network path.

GH_TOKEN = "github_pat_11PRIVACYTEST0000000000_abcdefghijklmnopqrstuvwxyzABCDEFGH"
GH_REPO = "hugoli7633/pheni"
GH_ISSUES = f"https://api.github.com/repos/{GH_REPO}/issues"


def test_github_client_used_only_by_the_feedback_publisher():
    users = {
        rel(path)
        for path in app_python_files()
        if "app.storage.github_issues" in imported_modules(path)
    }
    assert users <= GITHUB_EGRESS_USERS, f"GitHub client imported by {users - GITHUB_EGRESS_USERS}"
    # Until PR #45 the module does not exist yet; afterwards it must.
    assert (REPO_ROOT / GITHUB_EGRESS).is_file() == PUBLIC_FEEDBACK


@public_feedback_only
def test_github_client_reaches_only_the_issues_endpoint(monkeypatch):
    from app.storage.github_issues import GitHubIssueClient, IssuePublishError

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:3128")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"number": 1})

    async def run() -> None:
        c = GitHubIssueClient(GH_TOKEN, GH_REPO, transport=httpx.MockTransport(handler))
        assert c.http.trust_env is False and c.http.follow_redirects is False
        await c.create_issue("member feedback: 2026-12-16", "body", ("member-feedback",))
        for method, url in (
            ("POST", "https://api.openai.com/v1/chat/completions"),
            ("POST", "https://api.anthropic.com/v1/messages"),
            ("POST", "https://api.github.com/repos/someone/else/issues"),
            ("POST", f"{GH_ISSUES}/1/comments"),
            ("PATCH", f"{GH_ISSUES}/1"),
            ("GET", "https://api.github.com/user"),
            ("POST", GH_ISSUES.replace("https://", "http://")),
        ):
            with pytest.raises(IssuePublishError):
                await c.http.request(method, url, json={})
        await c.aclose()

    asyncio.run(run())
    assert [(r.method, str(r.url)) for r in seen] == [("POST", GH_ISSUES)]
    assert not is_known_external_ai_host(seen[0].url.host)


@public_feedback_only
def test_github_redirect_not_followed():
    from app.storage.github_issues import GitHubIssueClient, IssuePublishError

    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hits.append(request.url.host)
        return httpx.Response(307, headers={"Location": "https://api.openai.com/v1/x"})

    async def run() -> None:
        c = GitHubIssueClient(GH_TOKEN, GH_REPO, transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(IssuePublishError):
                await c.create_issue("t", "b", ())
        finally:
            await c.aclose()

    asyncio.run(run())
    assert hits == ["api.github.com"]
