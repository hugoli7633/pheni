"""Form posts from real browsers: referrer policy and the Origin check.

With ``Referrer-Policy: no-referrer`` browsers send ``Origin: null`` on every
form POST (Fetch spec, "serializing a request origin"), which same_origin()
rejected: no form worked in a real browser. The policy is now
``same-origin`` (real Origin on our own posts, still no referrer to other
sites), and ``Origin: null`` is accepted only with ``Sec-Fetch-Site:
same-origin``.
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.config import load_settings
from app.web.main import WEB_DIR, create_app
from app.web.security import same_origin
from tests.unit.test_web_flow import SHA

REPO = WEB_DIR.parent.parent
POLICY = "same-origin"


def _req(**headers: str) -> Request:
    all_headers = {"host": "pheni.example", **headers}
    raw = [(k.lower().encode(), v.encode()) for k, v in all_headers.items()]
    return Request({"type": "http", "method": "POST", "path": "/", "headers": raw})


@pytest.mark.parametrize(
    ("headers", "ok"),
    [
        ({}, True),  # non-browser client: CSRF token + SameSite still apply
        ({"Origin": "https://pheni.example"}, True),
        ({"Origin": "https://pheni.example", "Sec-Fetch-Site": "same-origin"}, True),
        ({"Origin": "https://evil.example"}, False),
        ({"Origin": "https://evil.example", "Sec-Fetch-Site": "same-origin"}, False),
        ({"Sec-Fetch-Site": "cross-site"}, False),
        ({"Sec-Fetch-Site": "same-site"}, False),
        # Origin: null only with the browser-set same-origin marker.
        ({"Origin": "null", "Sec-Fetch-Site": "same-origin"}, True),
        ({"Origin": "null"}, False),
        ({"Origin": "null", "Sec-Fetch-Site": "none"}, False),
        ({"Origin": "null", "Sec-Fetch-Site": "cross-site"}, False),
        ({"Origin": "null", "Sec-Fetch-Site": "same-site"}, False),
        ({"Origin": "null", "Sec-Fetch-Site": "Same-Origin"}, False),
    ],
)
def test_same_origin(headers, ok):
    assert same_origin(_req(**headers)) is ok


def _client(tmp_path) -> TestClient:
    settings = load_settings(
        {"PHENI_COMMIT_SHA": SHA, "PHENI_DATA_DIR": str(tmp_path), "PHENI_DEV_FAKE_STORAGE": "1"}
    )
    return TestClient(create_app(settings, llm=None), base_url="https://testserver")


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m
    return m.group(1)


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Origin": "https://testserver", "Sec-Fetch-Site": "same-origin"}, 303),
        ({"Origin": "null", "Sec-Fetch-Site": "same-origin"}, 303),
        ({"Origin": "null"}, 403),
        ({"Origin": "null", "Sec-Fetch-Site": "cross-site"}, 403),
    ],
)
def test_form_post_with_browser_headers(tmp_path, headers, status):
    with _client(tmp_path) as c:
        token = _csrf(c.get("/").text)
        r = c.post(
            "/lang", data={"lang": "zh", "csrf": token}, headers=headers, follow_redirects=False
        )
        assert r.status_code == status
        assert ("pheni_lang" in r.headers.get("set-cookie", "")) is (status == 303)


def test_referrer_policy_same_origin_everywhere(tmp_path):
    with _client(tmp_path) as c:
        r = c.get("/")
    assert r.headers["referrer-policy"] == POLICY
    assert f'<meta name="referrer" content="{POLICY}">' in r.text
    maintenance = (REPO / "deploy/caddy/maintenance.html").read_text(encoding="utf-8")
    assert f'<meta name="referrer" content="{POLICY}">' in maintenance
    caddy = (REPO / "deploy/caddy/Caddyfile").read_text(encoding="utf-8")
    policies = re.findall(r'header Referrer-Policy "([^"]+)"', caddy)
    assert policies and set(policies) == {POLICY}
    # no-referrer makes browsers post Origin: null; it must not come back.
    for path in [*(WEB_DIR / "templates").rglob("*.html"), REPO / "deploy/caddy/maintenance.html"]:
        assert 'content="no-referrer"' not in path.read_text(encoding="utf-8"), path
