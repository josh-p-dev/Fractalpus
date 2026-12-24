"""Unit tests for scripts/cul_http_fetcher.py (no live network)."""

from __future__ import annotations

import hashlib
import io
import sys
import urllib.error
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import cul_http_fetcher, cul_url_guard


class _FakeResponse:
    def __init__(
        self,
        body: bytes = b"",
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = headers or {"Content-Type": "text/html; charset=utf-8"}
        self.closed = False

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def close(self) -> None:
        self.closed = True


def _public_resolver(host: str) -> list[str]:
    if host in {"127.0.0.1", "localhost"}:
        return ["127.0.0.1"]
    if host == "169.254.169.254":
        return ["169.254.169.254"]
    return ["93.184.216.34"]


def _allow_all_robots(_url: str) -> tuple[int, str]:
    return (200, "User-agent: *\nAllow: /\n")


def test_sanitize_html_strips_scripts_styles_noscript_template_and_zero_width() -> None:
    raw = """
    <!doctype html>
    <html>
      <head>
        <title>He\u200bllo \ufeffWorld</title>
        <style>.hidden { color: red; } /* SECRET_STYLE */</style>
        <script>console.log("SECRET_SCRIPT");</script>
      </head>
      <body>
        <noscript>ENABLE_JS_SECRET</noscript>
        <template><div>TEMPLATE_SECRET</div></template>
        <h1>Main\u202e Heading</h1>
        <p>First\u2060 paragraph with <a href="https://example.com/docs">Docs\u200b Link</a>.</p>
        <pre><code>def greet():\n    return "hi"\n</code></pre>
      </body>
    </html>
    """
    out = cul_http_fetcher.sanitize_html(raw)
    assert out["title"] == "Hello World"
    assert out["headings"] == ["Main Heading"]
    assert out["links"] == [{"href": "https://example.com/docs", "text": "Docs Link"}]
    assert any('def greet():' in c for c in out["code_blocks"])
    for secret in ("SECRET_STYLE", "SECRET_SCRIPT", "ENABLE_JS_SECRET", "TEMPLATE_SECRET"):
        assert secret not in out["text"]
    for zw in ("\u200b", "\ufeff", "\u202e", "\u2060"):
        assert zw not in out["text"]
        assert zw not in out["title"]


def test_looks_like_spa_shell_positive_and_negative() -> None:
    for root_id in ("root", "app", "__next"):
        html = f'<html><head><script src="/bundle.js"></script></head><body><div id="{root_id}"></div></body></html>'
        sanitized = cul_http_fetcher.sanitize_html(html)
        assert cul_http_fetcher.looks_like_spa_shell(html, sanitized) is True

    heavy_scripts = (
        "<html><head>"
        "<script src='/a.js'></script><script src='/b.js'></script>"
        "</head><body><p>Loading...</p></body></html>"
    )
    assert (
        cul_http_fetcher.looks_like_spa_shell(
            heavy_scripts, cul_http_fetcher.sanitize_html(heavy_scripts)
        )
        is True
    )

    article = (
        "<html><head><title>Article</title><script src='/analytics.js'></script></head>"
        "<body><h1>Understanding Static Fetching</h1>"
        "<p>" + ("This is a complete server-rendered technical article with rich prose. " * 6) + "</p>"
        "</body></html>"
    )
    assert (
        cul_http_fetcher.looks_like_spa_shell(
            article, cul_http_fetcher.sanitize_html(article)
        )
        is False
    )


def test_fetch_static_url_happy_path() -> None:
    body = b"<html><head><title>Example</title></head><body><h1>Hi</h1><p>Hello world content.</p></body></html>"
    expected_sha = hashlib.sha256(body).hexdigest()

    def opener(req: Any, timeout: float = 15.0) -> _FakeResponse:
        assert req.full_url == "https://example.com/page"
        return _FakeResponse(body, status=200)

    res = cul_http_fetcher.fetch_static_url(
        "https://example.com/page",
        opener=opener,
        resolver=_public_resolver,
        robots_fetcher=_allow_all_robots,
    )
    assert set(res.keys()) == {
        "url",
        "final_url",
        "http_status",
        "byte_count",
        "content_sha256",
        "title",
        "headings",
        "text_blocks",
        "code_blocks",
        "links",
        "text",
        "error",
        "block_reason",
        "is_spa_shell",
        "elapsed_ms",
    }
    assert res["http_status"] == 200
    assert res["final_url"] == "https://example.com/page"
    assert res["byte_count"] == len(body)
    assert res["content_sha256"] == expected_sha
    assert res["title"] == "Example"
    assert res["headings"] == ["Hi"]
    assert res["error"] is None
    assert res["block_reason"] is None
    assert res["elapsed_ms"] >= 0


def test_fetch_static_url_max_bytes_cap() -> None:
    large = b"A" * 10000

    def opener(_req: Any, timeout: float = 15.0) -> _FakeResponse:
        return _FakeResponse(large, status=200, headers={"Content-Type": "text/plain"})

    res = cul_http_fetcher.fetch_static_url(
        "https://example.com/big",
        max_bytes=512,
        opener=opener,
        resolver=_public_resolver,
        robots_fetcher=_allow_all_robots,
    )
    assert res["byte_count"] == 512
    assert res["content_sha256"] == hashlib.sha256(large[:512]).hexdigest()


def test_fetch_static_url_blocks_redirect_to_metadata_ip() -> None:
    calls = 0

    def opener(_req: Any, timeout: float = 15.0) -> _FakeResponse:
        nonlocal calls
        calls += 1
        return _FakeResponse(
            b"",
            status=302,
            headers={"Location": "http://169.254.169.254/latest/meta-data/"},
        )

    res = cul_http_fetcher.fetch_static_url(
        "https://example.com/start",
        opener=opener,
        resolver=_public_resolver,
        robots_fetcher=_allow_all_robots,
    )
    assert calls == 1
    assert res["block_reason"] == cul_url_guard.BLOCKED_SSRF
    assert res["error"] is not None


def test_fetch_static_url_blocks_redirect_to_file_scheme() -> None:
    def opener(_req: Any, timeout: float = 15.0) -> _FakeResponse:
        raise urllib.error.HTTPError(
            url=_req.full_url,
            code=301,
            msg="Moved",
            hdrs={"Location": "file:///etc/passwd"},  # type: ignore[arg-type]
            fp=io.BytesIO(b""),
        )

    res = cul_http_fetcher.fetch_static_url(
        "https://example.com/start",
        opener=opener,
        resolver=_public_resolver,
        robots_fetcher=_allow_all_robots,
    )
    assert res["block_reason"] == cul_url_guard.BLOCKED_SSRF


def test_fetch_static_url_follows_valid_redirect() -> None:
    body = b"<html><head><title>Final</title></head><body><p>Arrived safely.</p></body></html>"

    def opener(req: Any, timeout: float = 15.0) -> _FakeResponse:
        if req.full_url == "https://example.com/old":
            return _FakeResponse(b"", status=302, headers={"Location": "/new"})
        return _FakeResponse(body, status=200)

    res = cul_http_fetcher.fetch_static_url(
        "https://example.com/old",
        opener=opener,
        resolver=_public_resolver,
        robots_fetcher=_allow_all_robots,
    )
    assert res["http_status"] == 200
    assert res["final_url"] == "https://example.com/new"
    assert res["title"] == "Final"
    assert res["block_reason"] is None


def test_fetch_static_url_too_many_redirects() -> None:
    def opener(req: Any, timeout: float = 15.0) -> _FakeResponse:
        return _FakeResponse(b"", status=302, headers={"Location": "https://example.com/loop"})

    res = cul_http_fetcher.fetch_static_url(
        "https://example.com/loop",
        max_redirects=2,
        opener=opener,
        resolver=_public_resolver,
        robots_fetcher=_allow_all_robots,
    )
    assert res["http_status"] == 302
    assert res["error"] is not None
    assert "too_many_redirects" in res["error"]


def test_fetch_static_url_initial_ssrf_never_invokes_opener() -> None:
    invoked = False

    def opener(_req: Any, timeout: float = 15.0) -> _FakeResponse:
        nonlocal invoked
        invoked = True
        return _FakeResponse(b"should not run", status=200)

    res = cul_http_fetcher.fetch_static_url(
        "http://127.0.0.1/secret",
        opener=opener,
        resolver=_public_resolver,
        robots_fetcher=_allow_all_robots,
    )
    assert invoked is False
    assert res["http_status"] is None
    assert res["block_reason"] == cul_url_guard.BLOCKED_SSRF


def test_fetch_static_url_detects_captcha_and_auth_required() -> None:
    captcha_html = (
        b"<html><head><title>Just a moment...</title></head>"
        b"<body><div>Checking your browser before accessing cf-turnstile.</div></body></html>"
    )

    def captcha_opener(_req: Any, timeout: float = 15.0) -> _FakeResponse:
        return _FakeResponse(captcha_html, status=403)

    cap_res = cul_http_fetcher.fetch_static_url(
        "https://example.com/protected",
        opener=captcha_opener,
        resolver=_public_resolver,
        robots_fetcher=_allow_all_robots,
    )
    assert cap_res["block_reason"] == cul_url_guard.BLOCKED_BY_CAPTCHA

    def auth_opener(_req: Any, timeout: float = 15.0) -> _FakeResponse:
        return _FakeResponse(b"Unauthorized", status=401)

    auth_res = cul_http_fetcher.fetch_static_url(
        "https://example.com/private",
        opener=auth_opener,
        resolver=_public_resolver,
        robots_fetcher=_allow_all_robots,
    )
    assert auth_res["block_reason"] == cul_url_guard.AUTH_REQUIRED
