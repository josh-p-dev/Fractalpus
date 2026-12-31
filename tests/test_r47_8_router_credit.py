"""Engine selection alone cannot earn browser completion credit."""

from types import SimpleNamespace

import pytest

from fractalpus.ghost_hands.blood_browser_adapter import BloodBrowserFetchResult, EscalationReason
from fractalpus.ghost_hands.element_store import ElementStore
from fractalpus.ghost_hands.errors import AuthGateError, PermissionDeniedError
from fractalpus.ghost_hands.modality_router import GhostHandsModalityRouter
from fractalpus.ghost_hands.native_bridge import NativeBridge
from fractalpus.ghost_hands.pool_scheduler import PoolScheduler
from fractalpus.ghost_hands.tier_policy import SsrfBlockedError, fence_web_content_with_telemetry

ORIGIN = "https://docs.example.org"
PAGE = {"ok": True, "url": ORIGIN, "status_code": 200, "markdown": "# Introduction"}


@pytest.fixture
def router(tmp_path):
    return GhostHandsModalityRouter(
        ElementStore(tmp_path / "elements.db"),
        NativeBridge(allowed_origins=(ORIGIN,)),
        PoolScheduler(tmp_path / "pool.db", tier0_2_slots=2, tier3_vision_slots=1),
    )


@pytest.mark.parametrize(
    "response",
    [
        None,
        {},
        {"ok": False},
        {"dry_run": True},
        {"skipped": True},
        {"mocked": True},
        {"ok": True},
        {**PAGE, "ok": False},
        {**PAGE, "dry_run": True},
        {**PAGE, "skipped": True},
        SimpleNamespace(**PAGE, mocked=True),
        {**PAGE, "url": "https://elsewhere.example.org"},
        {**PAGE, "status_code": 503},
        {**PAGE, "markdown": "  "},
        {**PAGE, "error": "read failed"},
    ],
)
def test_unverified_fetch_gets_no_credit(router, response):
    router.engine_tier_router = lambda url, **kwargs: response
    result = router.route("heading", app_origin=ORIGIN)
    assert not result.success
    assert result.selected_tier is None
    assert result.stats.tier01_engine_calls == result.stats.tier2_engine_calls == 0
    assert result.stats.engine_tier == ""
    assert router.affinity_cache.lookup(ORIGIN) is None


def test_completed_fetch_earns_exactly_one_call(router):
    fenced = fence_web_content_with_telemetry(PAGE["markdown"], source_url=ORIGIN)
    page = BloodBrowserFetchResult(
        **PAGE, final_url=ORIGIN, title="Introduction", html="",
        fenced_content=fenced, telemetry=fenced.telemetry, requires_tier2=False,
        escalation_reason=EscalationReason.NONE, backend_kind="native", elapsed_ms=12,
    )
    router.engine_tier_router = lambda url, **kwargs: page
    result = router.route("heading", app_origin=ORIGIN)
    assert result.success and result.value is page
    assert result.stats.tier01_engine_calls == 1
    assert result.stats.tier2_engine_calls == 0
    assert router.affinity_cache.lookup(ORIGIN).tier == "blood_tier0"


def test_tier2_credit_waits_for_completed_dom_work(router):
    router.engine_tier_router = lambda url, **kwargs: {
        "requires_tier2": True,
        "escalation_reason": EscalationReason.SPA_EMPTY_ROOT_HYDRATION,
    }
    router.dom_handler = lambda *args: {**PAGE, "skipped": True}
    result = router.route("heading", app_origin=ORIGIN)
    assert not result.success
    assert result.stats.tier01_engine_calls == result.stats.tier2_engine_calls == 0
    assert router.affinity_cache.lookup(ORIGIN) is None

    router.dom_handler = lambda *args: dict(PAGE)
    result = router.route("heading", app_origin=ORIGIN)
    assert result.success and result.stats.tier2_engine_calls == 1
    assert router.affinity_cache.lookup(ORIGIN).tier == "tier2"

    router.dom_handler = lambda *args: None
    result = router.route("heading", app_origin=ORIGIN)
    assert result.stats.tier_affinity_hit and not result.success
    assert result.stats.tier2_engine_calls == 0


def test_terminal_denial_cannot_grant_tier2_affinity(router):
    def denied(url, **kwargs):
        raise SsrfBlockedError("nonpublic destination")

    router.engine_tier_router = denied
    router.dom_handler = lambda *args: dict(PAGE)
    with pytest.raises(SsrfBlockedError):
        router.route("heading", app_origin=ORIGIN)
    assert router.last_stats.tier2_engine_calls == 0
    assert router.affinity_cache.lookup(ORIGIN) is None


def test_human_gate_cannot_become_dom_success(router):
    router.engine_tier_router = lambda url: {
        **PAGE, "escalation_reason": EscalationReason.TIER_B_SENSITIVE_ACTION,
    }
    router.dom_handler = lambda *args: dict(PAGE)
    with pytest.raises(AuthGateError):
        router.route("heading", app_origin=ORIGIN)
    assert router.last_stats.tier01_engine_calls == router.last_stats.tier2_engine_calls == 0
    assert router.affinity_cache.lookup(ORIGIN) is None


@pytest.mark.parametrize("reason", ["ssrf_blocked", EscalationReason.NETWORK_OR_TLS_MISMATCH])
def test_firewall_result_cannot_become_dom_success(router, reason):
    router.engine_tier_router = lambda url: {
        "ok": False, "requires_tier2": True, "escalation_reason": reason,
    }
    router.dom_handler = lambda *args: pytest.fail("Denied result reached DOM")
    with pytest.raises(PermissionDeniedError):
        router.route("heading", app_origin=ORIGIN)
    assert router.last_stats.tier2_engine_calls == 0
    assert router.affinity_cache.lookup(ORIGIN) is None


def test_failed_engine_is_not_executed_twice(router):
    attempts = []

    def failing_engine(url, **kwargs):
        attempts.append(url)
        raise TypeError("error processing the fetched page")

    router.engine_tier_router = failing_engine
    with pytest.raises(TypeError, match="processing the fetched page"):
        router.route("heading", app_origin=ORIGIN)
    assert attempts == [ORIGIN]
    assert router.last_stats.tier01_engine_calls == router.last_stats.tier2_engine_calls == 0
    assert router.affinity_cache.lookup(ORIGIN) is None
