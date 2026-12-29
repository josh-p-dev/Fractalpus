"""The farm must never recover a firewall denial through a different browser."""

import asyncio
from types import SimpleNamespace

import pytest

from fractalpus.ghost_hands.blood_browser_adapter import (
    BloodBrowserSwarmAdapter,
    EscalationReason,
    TierAffinityCache,
)
from fractalpus.ghost_hands.blood_browser_installer import BloodBrowserConfig, BloodBrowserRuntimeProbe
from fractalpus.ghost_hands.browser_farm_v2 import TabJob, TieredBrowserFarmBackend
from fractalpus.ghost_hands.errors import KillSwitchError, PermissionDeniedError
from fractalpus.ghost_hands.tier_policy import AuthCredentialRejectedError, SsrfBlockedError

ORIGIN = "https://research.example.org"
PRIVATE_IP = ".".join(map(str, (10, 0, 0, 9)))


class ForbiddenTier2:
    def __init__(self):
        self.calls = []

    async def execute_tab(self, job):
        self.calls.append(job)
        pytest.fail("A denied destination reached Tier-2")


@pytest.mark.parametrize("cached", [False, True], ids=["cold", "prior-spa-affinity"])
def test_private_dns_denial_is_terminal_on_both_attempts(cached):
    cache = TierAffinityCache()
    if cached:
        cache.record(ORIGIN, tier="tier2", reason=EscalationReason.SPA_EMPTY_ROOT_HYDRATION)
    prior_entry = cache.lookup(ORIGIN)
    resolutions = []

    def private_dns(host):
        resolutions.append(host)
        return [PRIVATE_IP]

    adapter = BloodBrowserSwarmAdapter(
        config=BloodBrowserConfig(),
        affinity_cache=cache,
        dns_resolver=private_dns,
        probe_fn=lambda *args, **kwargs: pytest.fail("Runtime probe before DNS validation"),
    )
    tier2 = ForbiddenTier2()
    farm = TieredBrowserFarmBackend(tier01_adapter=adapter, tier2_backend=tier2, affinity_cache=cache)
    job = TabJob("research", ORIGIN + "/docs")
    for attempt in (1, 2):
        with pytest.raises(SsrfBlockedError, match=r"10\.0\.0\.9"):
            asyncio.run(farm.execute_tab(job))
        assert resolutions == ["research.example.org"] * attempt
        assert cache.lookup(ORIGIN) is prior_entry
        assert farm.stats["affinity_hits"] == farm.stats["tier2_escalations"] == 0
        assert tier2.calls == []


def test_dns_rebind_during_real_fetch_is_terminal():
    # First lookup passes the farm firewall. The adapter must recheck at fetch
    # time and the farm must propagate that second denial unchanged.
    answers = iter(["93.184.216.34", PRIVATE_IP] * 2)
    cache = TierAffinityCache()
    adapter = BloodBrowserSwarmAdapter(
        config=BloodBrowserConfig(),
        affinity_cache=cache,
        dns_resolver=lambda host: [next(answers)],
        probe_fn=lambda *args, **kwargs: BloodBrowserRuntimeProbe(
            available=True, backend_kind="native", command=(), binary_path=None,
            version=None, reason="available", probed_at_monotonic=0,
        ),
        preflight_opener_factory=lambda: pytest.fail("Rebound address reached HTTP"),
    )
    tier2 = ForbiddenTier2()
    farm = TieredBrowserFarmBackend(tier01_adapter=adapter, tier2_backend=tier2, affinity_cache=cache)
    for _ in range(2):
        with pytest.raises(SsrfBlockedError, match=r"10\.0\.0\.9"):
            asyncio.run(farm.execute_tab(TabJob("rebind", ORIGIN + "/docs")))
        assert cache.lookup(ORIGIN) is None
        assert tier2.calls == []
    assert list(answers) == []


@pytest.mark.parametrize("denial", [AuthCredentialRejectedError, PermissionDeniedError, KillSwitchError])
def test_terminal_adapter_exception_never_sets_tier2_affinity(denial):
    class DeniedAdapter:
        async def afetch(self, url):
            raise denial("denied by browser policy")

    cache = TierAffinityCache()
    tier2 = ForbiddenTier2()
    farm = TieredBrowserFarmBackend(tier01_adapter=DeniedAdapter(), tier2_backend=tier2, affinity_cache=cache)
    with pytest.raises(denial, match="denied by browser policy"):
        asyncio.run(farm.execute_tab(TabJob("denied", "https://93.184.216.34/docs")))
    assert tier2.calls == []
    assert cache.lookup("https://93.184.216.34") is None


@pytest.mark.parametrize("header", ["Authorization", "Cookie", "X-Access-Token", "Private-Token"])
def test_raw_credentials_rejected_even_on_forced_tier2(header):
    tier2 = ForbiddenTier2()
    farm = TieredBrowserFarmBackend(config=BloodBrowserConfig(enabled=False), tier2_backend=tier2)
    job = TabJob("auth", ORIGIN, context={"force_tier2": True, "headers": {header: "dummy"}})
    with pytest.raises(AuthCredentialRejectedError):
        asyncio.run(farm.execute_tab(job))
    assert tier2.calls == []


@pytest.mark.parametrize("reason", ["ssrf_blocked", "network_or_tls_mismatch", "unknown_denial"])
def test_terminal_result_cannot_request_tier2(reason):
    class DeniedAdapter:
        async def afetch(self, url):
            return SimpleNamespace(ok=False, status_code=0, requires_tier2=True, escalation_reason=reason)

    cache = TierAffinityCache()
    tier2 = ForbiddenTier2()
    farm = TieredBrowserFarmBackend(tier01_adapter=DeniedAdapter(), tier2_backend=tier2, affinity_cache=cache)
    with pytest.raises(PermissionDeniedError):
        asyncio.run(farm.execute_tab(TabJob("denied", "https://93.184.216.34/docs")))
    assert cache.lookup("https://93.184.216.34") is None
    assert tier2.calls == []


def test_disabled_blood_still_checks_destination():
    tier2 = ForbiddenTier2()
    farm = TieredBrowserFarmBackend(config=BloodBrowserConfig(enabled=False), tier2_backend=tier2)
    with pytest.raises(SsrfBlockedError, match=r"10\.0\.0\.9"):
        asyncio.run(farm.execute_tab(TabJob("disabled", f"http://{PRIVATE_IP}/")))
    assert tier2.calls == []
