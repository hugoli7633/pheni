from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import load_settings
from app.version import app_version
from app.web.main import create_app


def test_load_settings_from_env():
    s = load_settings(
        {
            "PHENI_LLM_BASE_URL": "http://ollama:11434/v1",
            "PHENI_LLM_MODEL": "qwen2.5:7b",
            "PHENI_LLM_API_KEY": "sk-SECRETKEY",
            "PHENI_LLM_TIMEOUT_S": "12.5",
            "PHENI_LLM_MAX_RETRIES": "4",
            "PHENI_LLM_ALLOW_REMOTE": "true",
            "PHENI_COMMIT_SHA": "abcdef1",
        }
    )
    assert s.llm.base_url == "http://ollama:11434/v1"
    assert s.llm.model == "qwen2.5:7b"
    assert s.llm.timeout_s == 12.5 and s.llm.max_retries == 4
    assert s.llm.allow_remote is True
    assert s.commit_sha == "abcdef1"
    assert s.llm.api_key == "sk-SECRETKEY"
    assert "SECRETKEY" not in repr(s)


def test_defaults():
    s = load_settings({})
    assert s.llm.base_url.startswith("http://127.0.0.1")
    assert s.llm.allow_remote is False


def test_healthz_and_headers():
    app = create_app(
        load_settings({"PHENI_COMMIT_SHA": "abcdef1234", "PHENI_DEV_FAKE_STORAGE": "1"})
    )
    with TestClient(app) as c:
        r = c.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "commit": "abcdef1234", "version": app_version()}
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["referrer-policy"] == "same-origin"


def test_no_openapi_docs_exposed():
    with TestClient(
        create_app(load_settings({"PHENI_COMMIT_SHA": "abcdef1", "PHENI_DEV_FAKE_STORAGE": "1"}))
    ) as c:
        assert c.get("/docs").status_code == 404
        assert c.get("/openapi.json").status_code == 404
