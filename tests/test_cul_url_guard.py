"""Unit tests for scripts.cul_url_guard."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.cul_url_guard import (
    AUTH_REQUIRED,
    BLOCKED_BY_CAPTCHA,
    BLOCKED_ROBOTS,
    BLOCKED_SSRF,
    AccessBlockResult,
    UrlCheckResult,
    check_robots,
    clear_robots_cache,
    detect_access_block,
    guard_url,
    validate_url,
)


def _v4(a: int, b: int, c: int, d: int) -> str:
    return f"{a}.{b}.{c}.{d}"


@pytest.fixture(autouse=True)
def _reset_robots_cache() -> None:
    clear_robots_cache()


class TestValidateUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "",
            "   ",
            "not-a-url",
            "http://",
            "https:///path",
            "http://example.com:99999/path",
            "http://example.com\r\nInjected: 1",
            "file:///etc/passwd",
            "ftp://example.com/file.txt",
            "javascript:alert(1)",
            "data:text/html,<h1>hi</h1>",
            "gopher://example.com/1",
            "http://user:pass@93.184.216.34/",
            "https://admin@93.184.216.34/secret",
        ],
    )
    def test_rejects_bad_schemes_malformed_and_userinfo(self, url: str) -> None:
        res = validate_url(url)
        assert isinstance(res, UrlCheckResult)
        assert res.allowed is False
        assert res.reason == BLOCKED_SSRF

    @pytest.mark.parametrize(
        "url",
        [
            "http://localhost/",
            "https://LOCALHOST:8080/api",
            "http://foo.localhost/test",
            "http://box.local/status",
            "http://127.0.0.1/",
            "http://127.1.2.3:8000/",
            "http://[::1]/",
            f"http://{_v4(10, 0, 0, 1)}/",
            f"http://{_v4(172, 16, 0, 1)}/",
            f"http://{_v4(192, 168, 1, 1)}/",
            "http://169.254.169.254/latest/meta-data/",
            "http://[fe80::1]/",
            "http://[fc00::1]/",
            "http://0.0.0.0/",
            "http://[::ffff:127.0.0.1]/",
            "http://[::ffff:169.254.169.254]/",
        ],
    )
    def test_rejects_ssrf_hosts_and_ip_literals(self, url: str) -> None:
        called = False

        def fail_resolver(_host: str) -> list[str]:
            nonlocal called
            called = True
            return ["93.184.216.34"]

        res = validate_url(url, resolver=fail_resolver)
        assert res.allowed is False
        assert res.reason == BLOCKED_SSRF
        assert called is False

    def test_public_ip_literal_allowed_without_dns(self) -> None:
        def fail_resolver(_host: str) -> list[str]:
            raise AssertionError("resolver must not be called for IP literal")

        res = validate_url("  HTTPS://93.184.216.34/docs#section  ", resolver=fail_resolver)
        assert res.allowed is True
        assert res.reason is None
        assert res.normalized_url == "https://93.184.216.34/docs"
        assert res.resolved_ips == ("93.184.216.34",)

    def test_public_hostname_normalized_and_allowed(self) -> None:
        res = validate_url(
            "  HTTP://Example.COM/Path?a=1#frag  ",
            resolver=lambda _h: ["93.184.216.34"],
        )
        assert res.allowed is True
        assert res.reason is None
        assert res.normalized_url == "http://example.com/Path?a=1"
        assert res.resolved_ips == ("93.184.216.34",)

    def test_dns_resolving_to_private_or_mixed_rejected(self) -> None:
        res_private = validate_url(
            "https://evil.example/",
            resolver=lambda _h: [_v4(10, 0, 0, 5)],
        )
        assert res_private.allowed is False
        assert res_private.reason == BLOCKED_SSRF

        res_mixed = validate_url(
            "https://rebind.example/",
            resolver=lambda _h: ["93.184.216.34", "169.254.169.254"],
        )
        assert res_mixed.allowed is False
        assert res_mixed.reason == BLOCKED_SSRF
        assert "169.254.169.254" in res_mixed.resolved_ips

    def test_dns_failure_and_empty_fail_closed(self) -> None:
        def raise_dns(_h: str) -> list[str]:
            raise OSError("temporary failure")

        res_err = validate_url("https://nope.example/", resolver=raise_dns)
        assert res_err.allowed is False
        assert res_err.reason == BLOCKED_SSRF
        assert res_err.detail == "dns_resolution_failed"

        res_empty = validate_url("https://empty.example/", resolver=lambda _h: [])
        assert res_empty.allowed is False
        assert res_empty.reason == BLOCKED_SSRF
        assert res_empty.detail == "dns_resolution_failed"

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:8080/health",
            "http://localhost/dev",
            f"http://{_v4(10, 0, 0, 5)}/internal",
            f"http://{_v4(192, 168, 1, 10)}/router",
            "http://[::1]:9000/",
        ],
    )
    def test_allow_private_permits_private_http(self, url: str) -> None:
        res = validate_url(url, allow_private=True)
        assert res.allowed is True
        assert res.reason is None

    def test_allow_private_still_requires_http_scheme_and_hostname(self) -> None:
        assert validate_url("file:///etc/passwd", allow_private=True).allowed is False
        assert validate_url("http:///no-host", allow_private=True).allowed is False


class TestCheckRobots:
    def test_ssrf_url_blocked_before_fetch(self) -> None:
        fetched = False

        def fetcher(_url: str) -> tuple[int, str]:
            nonlocal fetched
            fetched = True
            return 200, ""

        res = check_robots("http://127.0.0.1/private", fetcher=fetcher)
        assert res.allowed is False
        assert res.reason == BLOCKED_SSRF
        assert fetched is False

    def test_disallow_and_cache_hit_and_ttl_expiry(self) -> None:
        calls = 0

        def fetcher(robots_url: str) -> tuple[int, str]:
            nonlocal calls
            calls += 1
            assert robots_url == "http://93.184.216.34/robots.txt"
            return 200, "User-agent: *\nDisallow: /private\n"

        res1 = check_robots(
            "http://93.184.216.34/private/page",
            fetcher=fetcher,
            cache_ttl_s=60.0,
            now=100.0,
        )
        assert res1.allowed is False
        assert res1.reason == BLOCKED_ROBOTS
        assert calls == 1

        # Cache hit within TTL
        res2 = check_robots(
            "http://93.184.216.34/public/page",
            fetcher=fetcher,
            cache_ttl_s=60.0,
            now=150.0,
        )
        assert res2.allowed is True
        assert calls == 1

        # Expired TTL triggers refetch
        res3 = check_robots(
            "http://93.184.216.34/public/page",
            fetcher=fetcher,
            cache_ttl_s=60.0,
            now=161.0,
        )
        assert res3.allowed is True
        assert calls == 2

        # Clearing cache triggers refetch even within TTL
        clear_robots_cache()
        res4 = check_robots(
            "http://93.184.216.34/public/page",
            fetcher=fetcher,
            cache_ttl_s=60.0,
            now=162.0,
        )
        assert res4.allowed is True
        assert calls == 3

    @pytest.mark.parametrize("status", [404, 410])
    def test_404_and_410_allow_and_cache(self, status: int) -> None:
        calls = 0

        def fetcher(_url: str) -> tuple[int, str]:
            nonlocal calls
            calls += 1
            return status, "Not found"

        res1 = check_robots("http://93.184.216.34/a", fetcher=fetcher, now=10.0)
        res2 = check_robots("http://93.184.216.34/b", fetcher=fetcher, now=20.0)
        assert res1.allowed is True
        assert res2.allowed is True
        assert calls == 1

    def test_fetch_error_and_500_strict_vs_non_strict(self) -> None:
        def error_fetcher(_url: str) -> tuple[int, str]:
            raise ConnectionError("network down")

        def server_err_fetcher(_url: str) -> tuple[int, str]:
            return 500, "Server error"

        res_strict_err = check_robots(
            "http://93.184.216.34/doc",
            strict_robots=True,
            fetcher=error_fetcher,
        )
        assert res_strict_err.allowed is False
        assert res_strict_err.reason == BLOCKED_ROBOTS
        assert res_strict_err.detail == "robots_fetch_failed"

        res_strict_500 = check_robots(
            "http://93.184.216.34/doc",
            strict_robots=True,
            fetcher=server_err_fetcher,
        )
        assert res_strict_500.allowed is False
        assert res_strict_500.reason == BLOCKED_ROBOTS
        assert res_strict_500.detail == "robots_fetch_failed"

        res_lenient_err = check_robots(
            "http://93.184.216.34/doc",
            strict_robots=False,
            fetcher=error_fetcher,
        )
        assert res_lenient_err.allowed is True

        res_lenient_500 = check_robots(
            "http://93.184.216.34/doc",
            strict_robots=False,
            fetcher=server_err_fetcher,
        )
        assert res_lenient_500.allowed is True


class TestDetectAccessBlock:
    def test_http_401_and_403(self) -> None:
        res_401 = detect_access_block(http_status=401)
        assert isinstance(res_401, AccessBlockResult)
        assert res_401.blocked is True
        assert res_401.reason == AUTH_REQUIRED

        res_403 = detect_access_block(http_status=403, text="Forbidden")
        assert res_403.blocked is True
        assert res_403.reason == BLOCKED_BY_CAPTCHA

        res_403_auth = detect_access_block(http_status=403, text="Please sign in to access.")
        assert res_403_auth.blocked is True
        assert res_403_auth.reason == AUTH_REQUIRED

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"html": '<div class="cf-turnstile" data-sitekey="abc"></div>'},
            {"html": '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>'},
            {"html": '<div class="g-recaptcha" data-sitekey="xyz"></div>'},
            {"html": '<script src="https://www.google.com/recaptcha/api.js"></script>'},
            {"html": '<div class="h-captcha" data-sitekey="123"></div>'},
            {"html": '<script src="https://js.hcaptcha.com/1/api.js"></script>'},
            {"text": "Verify you are human by completing the action below."},
            {"text": "Checking your browser before accessing example.com."},
            {"title": "Just a moment..."},
            {"text": "DDoS protection by Cloudflare"},
        ],
    )
    def test_detects_captcha_and_antibot_markers(self, kwargs: dict[str, str]) -> None:
        res = detect_access_block(**kwargs)
        assert res.blocked is True
        assert res.reason == BLOCKED_BY_CAPTCHA

    def test_detects_login_wall_with_password_form(self) -> None:
        res = detect_access_block(
            url="https://example.com/login",
            title="Sign in",
            text="Please enter your credentials.",
            html='<form><input type="email"><input type="password"></form>',
        )
        assert res.blocked is True
        assert res.reason == AUTH_REQUIRED

    def test_benign_technical_doc_not_flagged(self) -> None:
        long_doc = (
            "In this architecture guide we explain how web applications defend against "
            "automated abuse using rate limiting, oauth 2.0 bearer tokens, and optional "
            "captcha challenges on signup forms. When integrating recaptcha on a client, "
            "always verify tokens server-side and handle graceful degradation. "
        ) * 12
        res = detect_access_block(
            http_status=200,
            url="https://example.com/docs/security",
            title="Security Architecture Guide",
            text=long_doc,
            html=f"<article><h1>Security Architecture</h1><p>{long_doc}</p></article>",
        )
        assert res.blocked is False
        assert res.reason is None


class TestGuardUrl:
    def test_guard_url_combines_ssrf_and_robots(self) -> None:
        # SSRF fails before robots fetcher runs
        robots_called = False

        def robots_fetcher(_url: str) -> tuple[int, str]:
            nonlocal robots_called
            robots_called = True
            return 200, "User-agent: *\nDisallow: /secret\n"

        res_ssrf = guard_url("http://169.254.169.254/latest/", robots_fetcher=robots_fetcher)
        assert res_ssrf.allowed is False
        assert res_ssrf.reason == BLOCKED_SSRF
        assert robots_called is False

        # Public URL disallowed by robots
        res_robots = guard_url("http://93.184.216.34/secret", robots_fetcher=robots_fetcher)
        assert res_robots.allowed is False
        assert res_robots.reason == BLOCKED_ROBOTS
        assert robots_called is True

        # Public URL allowed by robots
        res_ok = guard_url("http://93.184.216.34/public", robots_fetcher=robots_fetcher)
        assert res_ok.allowed is True
        assert res_ok.reason is None
        assert res_ok.resolved_ips == ("93.184.216.34",)

        # strict_robots=False with no robots_fetcher skips robots check
        res_skip = guard_url(
            "https://example.com/open",
            strict_robots=False,
            resolver=lambda _h: ["93.184.216.34"],
        )
        assert res_skip.allowed is True
        assert res_skip.normalized_url == "https://example.com/open"
