"""Exercise preflight and lease isolation through the public fetch boundary."""

from io import BytesIO
from urllib.error import URLError
from urllib.response import addinfourl

import pytest

from fractalpus.ghost_hands.blood_browser_adapter import (
    BloodBrowserSidecarPool,
    BloodBrowserSwarmAdapter,
    BrowserPreflightError,
    CookieIsolationError,
    EscalationReason,
    TierAffinityCache,
)
from fractalpus.ghost_hands.blood_browser_installer import BloodBrowserRuntimeProbe
from fractalpus.ghost_hands.errors import PermissionDeniedError


URL = "https://example.org/article"


class PageOpener:
    def __init__(self, *, status=200, headers=None, body=b"Article", failure=None):
        self.status = status
        self.headers = headers or {}
        self.body = body
        self.failure = failure
        self.urls = []

    def open(self, request, *, timeout):
        self.urls.append(request.full_url)
        if self.failure is not None:
            raise self.failure
        return addinfourl(
            BytesIO(self.body), self.headers, request.full_url, self.status
        )


class RecordingSidecar:
    def __init__(self, sidecar_id, cleanup, navigation_denied):
        self.sidecar_id = sidecar_id
        self.navigation_denied = navigation_denied
        self.cleanup = cleanup
        self.calls = []
        self.closed = False

    def call_tool(self, name, arguments, *, timeout_s):
        self.calls.append((name, arguments))
        if name == "goto" and self.navigation_denied:
            return {"ok": False, "is_error": True, "text": "Denied"}
        if name == "cookies":
            if isinstance(self.cleanup, Exception):
                raise self.cleanup
            return self.cleanup
        return {"ok": True, "is_error": False, "text": "Article"}

    def close(self):
        self.closed = True


@pytest.fixture
def browser():
    clients = []
    cache = TierAffinityCache()

    def build(opener, cleanup=None, *, navigation_denied=False):
        def spawn(sidecar_id):
            client = RecordingSidecar(sidecar_id, cleanup, navigation_denied)
            clients.append(client)
            return client

        pool = BloodBrowserSidecarPool(client_factory=spawn)
        adapter = BloodBrowserSwarmAdapter(
            pool=pool,
            affinity_cache=cache,
            dns_resolver=lambda host: ["93.184.216.34"],
            preflight_opener_factory=lambda: opener,
            probe_fn=lambda config, force: BloodBrowserRuntimeProbe(
                True, "native", (), None, None, "recording sidecar", 0.0
            ),
        )
        return adapter, pool, clients, cache

    return build


@pytest.mark.parametrize(
    "opener",
    [
        PageOpener(failure=TimeoutError()),
        PageOpener(failure=URLError("connection refused")),
        PageOpener(status=503),
        PageOpener(status=302),
        PageOpener(headers={"Content-Length": "1234"}),
        PageOpener(headers={"Content-Encoding": "gzip"}),
    ],
)
def test_uncertain_preflight_fails_before_navigation(browser, opener):
    adapter, pool, clients, cache = browser(opener)
    with pytest.raises(BrowserPreflightError) as denied:
        adapter.fetch(URL)
    assert denied.value.terminal
    assert opener.urls == [URL]
    assert clients == []
    assert pool.shard_count == 0
    assert cache.lookup("https://example.org", "/article") is None


@pytest.mark.parametrize(
    ("opener", "expected"),
    [
        (
            PageOpener(headers={"X-Fractalpus-Tier": "Tier_B"}),
            EscalationReason.TIER_B_SENSITIVE_ACTION,
        ),
        (
            PageOpener(body=b"<p>Complete payment</p>"),
            EscalationReason.TIER_B_SENSITIVE_ACTION,
        ),
        (
            PageOpener(body=b"x" * 65533 + b"cf-turnstile"),
            EscalationReason.CAPTCHA_OR_ANTIBOT_WALL,
        ),
        (
            PageOpener(body=b"<input type='password'>"),
            EscalationReason.AUTH_LOGIN_OR_MFA_WALL,
        ),
        (PageOpener(status=401), EscalationReason.AUTH_LOGIN_OR_MFA_WALL),
        (
            PageOpener(
                status=302,
                headers={"Location": "/other", "X-Fractalpus-Tier": "tier_b"},
            ),
            EscalationReason.TIER_B_SENSITIVE_ACTION,
        ),
    ],
)
def test_preflight_human_gate_precedes_navigation_and_redirects(
    browser, opener, expected
):
    adapter, pool, clients, cache = browser(opener)
    result = adapter.fetch(URL, include_html=False)
    assert result.ok is False
    assert result.escalation_reason is expected
    assert result.requires_tier2 and result.escalation_reason.requires_human
    assert opener.urls == [URL]
    assert clients == []
    assert pool.shard_count == 0
    assert cache.lookup("https://example.org", "/article") is None


@pytest.mark.parametrize(
    "cleanup", [TimeoutError(), {"is_error": True}, {"ok": False}, {}]
)
def test_cookie_cleanup_failure_retires_every_lease(browser, cleanup):
    adapter, pool, clients, cache = browser(PageOpener(), cleanup)
    for attempt in range(3):
        with pytest.raises(CookieIsolationError):
            adapter.fetch(URL)
        assert len(clients) == attempt + 1
        assert clients[-1].calls[0] == ("goto", {"url": URL})
        assert clients[-1].calls[-1] == ("cookies", {"action": "clear"})
        assert clients[-1].closed
        assert pool.shard_count == 0
    assert len({client.sidecar_id for client in clients}) == 3
    assert cache.lookup("https://example.org", "/article") is None


def test_mcp_refusal_cannot_read_previous_document(browser):
    adapter, pool, clients, cache = browser(PageOpener(), {"ok": True}, navigation_denied=True)
    with pytest.raises(PermissionDeniedError, match="navigation"):
        adapter.fetch(URL)
    assert [name for name, _ in clients[0].calls] == ["goto", "cookies"]
    assert clients[0].closed and pool.shard_count == 0
    assert cache.lookup("https://example.org", "/article") is None


def test_confirmed_cookie_cleanup_allows_reuse(browser):
    adapter, pool, clients, _ = browser(PageOpener(), {"ok": True, "is_error": False})
    try:
        first = adapter.fetch(URL)
        second = adapter.fetch(URL)
        assert first.ok and second.ok
        assert len(clients) == 1
        assert first.sidecar_id == second.sidecar_id == clients[0].sidecar_id
        assert clients[0].calls.count(("cookies", {"action": "clear"})) == 2
    finally:
        pool.close()
