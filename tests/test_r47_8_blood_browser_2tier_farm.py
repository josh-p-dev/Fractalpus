"""Behavioral tests for R47.8 2-tier blood-browser farm & latent CUL bugfixes (#2366).

Covers all 5 required groups:
1. TieredBrowserFarmBackend (happy path, pre-flight auth/cookies/profile bypass,
   SPA empty-root escalation + TierAffinityCache TTL hit, CAPTCHA/Turnstile
   Tier-B pause preservation, zero-error fallback when Tier-0/1 unavailable,
   DynamicFarmGovernor.for_tier RAM sizing).
2. RealBrowserBridgeBackend.execute_tab() real HTTP status & headers capture
   (429 + Retry-After, 401/403, x-tier-b-gate, performance navigation fallback).
3. GhostHands._run_web_tab() valid TabTaskSpec construction (with tab_id, no
   invalid action= kwarg, no swallowed TypeError).
4. PoolScheduler dynamic headroom sizing (probe_live_host_headroom /
   compute_headroom_slots with no arbitrary upper cap) & dogfood_rate_limiter
   429 + Retry-After AIMD backoff/recovery + dynamic headroom scaling.
5. GhostHandsModalityRouter engine-tier routing/affinity stats, HybridDispatcher
   blood_browser_invoker + unconditional detect_human_handoff() Tier-B pause,
   Cerebellum ReplayReceipt & PlaybookStore engine_tier/escalation_reason
   feedback loop, issubclass(DaemonError, GhostHandsError), and BloodBrowserMcpDriver
   in ghost_hands_pool.py (protocol, execute, fencing, kill-switch, dynamic concurrency).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import types
from typing import Any

import pytest

from fractalpus.ghost_hands.blood_browser_adapter import (
    BloodBrowserFetchResult,
    EscalationReason,
    FencedWebContent,
    InjectionTelemetry,
)
from fractalpus.ghost_hands.browser_farm_v2 import (
    DynamicFarmGovernor,
    HyperParallelBrowserFarmV2,
    RealBrowserBridgeBackend,
    TAB_STATUS_COMPLETED,
    TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF,
    TIER01_PER_TAB_RAM_MB,
    TIER2_PER_TAB_RAM_MB,
    TabFetchOutcome,
    TabJob,
    TieredBrowserFarmBackend,
)
from fractalpus.ghost_hands.cerebellum_daemon import PlaybookStore, ReplayReceipt
from fractalpus.ghost_hands.daemon_client import DaemonError
from fractalpus.ghost_hands.dogfood_rate_limiter import DomainRateLimiter
from fractalpus.ghost_hands.element_store import ElementStore
from fractalpus.ghost_hands.errors import GhostHandsError
from fractalpus.ghost_hands.ghost_hands import GhostHands
from fractalpus.ghost_hands.hybrid_dispatch import HybridDispatcher
from fractalpus.ghost_hands.modality_router import GhostHandsModalityRouter
from fractalpus.ghost_hands.native_bridge import NativeBridge
from fractalpus.ghost_hands.pool_scheduler import PoolScheduler, compute_headroom_slots
from fractalpus.ghost_hands.web_swarm import TabTaskSpec, WebSwarmOrchestrator
from fractalpus.ghost_hands_pool import (
    BACKEND_BLOOD_BROWSER_MCP,
    BloodBrowserMcpDriver,
    CulSessionPool,
    FencingViolationError,
    KillSwitchTrippedError,
)


# ---------------------------------------------------------------------------
# Helpers constructing REAL CUL dataclasses & minimal transport stubs
# ---------------------------------------------------------------------------


def _make_fenced(text: str, source_url: str = "https://example.org") -> FencedWebContent:
    return FencedWebContent(
        fenced_text=text,
        source_url=source_url,
        telemetry=InjectionTelemetry(),
    )


def _make_blood_result(
    url: str,
    *,
    final_url: str = "",
    status_code: int = 200,
    title: str = "OK",
    fenced_text: str = "fenced payload",
    markdown: str = "",
    html: str = "",
    backend_kind: str = "blood_tier0",
    escalation_reason: EscalationReason = EscalationReason.NONE,
    requires_tier2: bool = False,
    elapsed_ms: float = 12.5,
    sidecar_id: str = "shard-1",
    redirect_hops: int = 0,
    capture_path: str | None = None,
    ok: bool = True,
    error: str | None = None,
) -> BloodBrowserFetchResult:
    target_final = final_url or url
    return BloodBrowserFetchResult(
        ok=ok,
        url=url,
        final_url=target_final,
        status_code=status_code,
        title=title,
        markdown=markdown,
        html=html,
        fenced_content=_make_fenced(fenced_text, source_url=target_final),
        telemetry=InjectionTelemetry(),
        requires_tier2=requires_tier2,
        escalation_reason=escalation_reason,
        backend_kind=backend_kind,
        elapsed_ms=elapsed_ms,
        redirect_hops=redirect_hops,
        capture_path=capture_path,
        error=error,
        sidecar_id=sidecar_id,
    )


class _StubBloodAdapter:
    def __init__(
        self,
        *,
        available: bool = True,
        handler: Any | None = None,
    ) -> None:
        self.available = available
        self.handler = handler
        self.calls: list[str] = []
        self.closed = False

    def is_available(self) -> bool:
        return self.available

    def fetch(self, url: str, **kwargs: Any) -> BloodBrowserFetchResult:
        self.calls.append(url)
        if self.handler is not None:
            return self.handler(url, **kwargs)
        return _make_blood_result(url)

    async def afetch(self, url: str, **kwargs: Any) -> BloodBrowserFetchResult:
        return self.fetch(url, **kwargs)

    def close(self) -> None:
        self.closed = True


class _FakeTier2Backend:
    def __init__(self, outcomes: dict[str, TabFetchOutcome] | None = None) -> None:
        self.outcomes = dict(outcomes or {})
        self.calls: list[TabJob] = []
        self.closed_tabs: list[str] = []
        self.reconnected = 0

    @property
    def protected_user_target_ids(self) -> frozenset[str]:
        return frozenset()

    async def execute_tab(self, job: TabJob) -> TabFetchOutcome:
        self.calls.append(job)
        if job.url in self.outcomes:
            return self.outcomes[job.url]
        return TabFetchOutcome(
            target_id=f"chrome-{job.job_id}",
            http_status=200,
            title="Chrome Tier-2",
            body=f"rendered {job.url}",
            headers={"content-type": "text/html"},
        )

    async def reconnect(self) -> None:
        self.reconnected += 1

    async def close_swarm_tab(self, target_id: str) -> None:
        self.closed_tabs.append(target_id)


class _FakeCDPChannel:
    def __init__(
        self,
        *,
        events: list[dict[str, Any]] | None = None,
        eval_payload: dict[str, Any] | None = None,
    ) -> None:
        self._events = list(events or [])
        self._eval_payload = eval_payload or {
            "ready": "complete",
            "title": "Loaded",
            "text": "page body text",
        }
        self.commands: list[tuple[str, str, dict[str, Any]]] = []
        self._listeners: list[Any] = []

    def on_event(self, cb: Any) -> Any:
        self._listeners.append(cb)

        def _unsub() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return _unsub

    def poll_events(self, session_id: str) -> list[dict[str, Any]]:
        out = list(self._events)
        self._events.clear()
        return out

    async def send_command(
        self,
        session_id: str,
        method: str,
        params: dict[str, Any],
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        self.commands.append((session_id, method, dict(params)))
        if method == "Network.enable":
            for cb in list(self._listeners):
                for ev in list(self._events):
                    cb(ev)
            self._events.clear()
            return {}
        if method == "Runtime.evaluate":
            import json

            return {
                "result": {
                    "result": {
                        "value": json.dumps(self._eval_payload),
                    }
                }
            }
        return {}


class _FakeBridgeSession:
    def __init__(self, channel: _FakeCDPChannel) -> None:
        self.channel = channel
        self.protected_user_target_ids: frozenset[str] = frozenset()

    async def open_swarm_tab(
        self,
        *,
        url: str,
        background: bool = True,
        timeout: float = 15.0,
    ) -> Any:
        return types.SimpleNamespace(target_id="target-1", session_id="sess-1", url=url)

    async def close_swarm_tab(self, target_id: str) -> None:
        return None


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        delay = max(0.0, float(seconds))
        self.sleeps.append(delay)
        self.now += delay


def _make_rbb(channel: _FakeCDPChannel) -> RealBrowserBridgeBackend:
    backend = RealBrowserBridgeBackend(allowed_origins=("http://127.0.0.1",))
    backend._session = _FakeBridgeSession(channel)
    return backend


def _make_router(tmp_path: Path, **kwargs: Any) -> GhostHandsModalityRouter:
    store = ElementStore(tmp_path / "elements.db")
    bridge = NativeBridge(
        allowed_origins=("https://static.example.org", "https://spa.example.org")
    )
    sched = PoolScheduler(
        tmp_path / "pool.db",
        tier0_2_slots=128,
        tier3_vision_slots=4,
    )
    return GhostHandsModalityRouter(store, bridge, sched, **kwargs)


# ---------------------------------------------------------------------------
# Group 1: TieredBrowserFarmBackend
# ---------------------------------------------------------------------------


def test_tiered_farm_tier01_happy_path_skips_tier2() -> None:
    adapter = _StubBloodAdapter(
        handler=lambda url, **kw: _make_blood_result(
            url,
            status_code=200,
            title="Docs",
            fenced_text="static html content",
            backend_kind="blood_tier0",
        )
    )
    tier2 = _FakeTier2Backend()
    farm_backend = TieredBrowserFarmBackend(tier01_adapter=adapter, tier2_backend=tier2)

    outcome = asyncio.run(
        farm_backend.execute_tab(TabJob(job_id="j1", url="https://93.184.216.34/docs"))
    )

    assert outcome.target_id.startswith("blood-")
    assert outcome.http_status == 200
    assert outcome.title == "Docs"
    assert outcome.body == "static html content"
    assert outcome.headers.get("x-cul-engine-tier") == "blood_tier0"
    assert adapter.calls == ["https://93.184.216.34/docs"]
    assert tier2.calls == []
    assert farm_backend.stats["tier01_hits"] == 1
    assert farm_backend.stats["tier2_preflight_routes"] == 0


def test_tiered_farm_preflight_auth_cookies_profile_bypasses_to_tier2() -> None:
    adapter = _StubBloodAdapter()
    tier2 = _FakeTier2Backend()
    farm_backend = TieredBrowserFarmBackend(tier01_adapter=adapter, tier2_backend=tier2)

    jobs = [
        TabJob(job_id="auth", url="https://93.184.216.34/1", context={"requires_auth": True}),
        TabJob(job_id="cookies", url="https://93.184.216.34/2", context={"cookies": "sid=abc"}),
        TabJob(job_id="profile", url="https://93.184.216.34/3", context={"profile_dir": "/tmp/prof"}),
        TabJob(
            job_id="parity",
            url="https://93.184.216.34/5",
            context={"pixel_parity": "chromium_blink"},
        ),
    ]

    async def _run() -> list[TabFetchOutcome]:
        return [await farm_backend.execute_tab(job) for job in jobs]

    outcomes = asyncio.run(_run())
    assert len(outcomes) == len(jobs)
    assert adapter.calls == []
    assert len(tier2.calls) == len(jobs)
    assert farm_backend.stats["tier2_preflight_routes"] == len(jobs)


def test_tiered_farm_spa_empty_root_escalates_and_caches_affinity_ttl() -> None:
    adapter = _StubBloodAdapter(
        handler=lambda url, **kw: _make_blood_result(
            url,
            status_code=200,
            title="",
            fenced_text='<div id="root"></div>',
            escalation_reason=EscalationReason.SPA_EMPTY_ROOT_HYDRATION,
            requires_tier2=True,
        )
    )
    tier2 = _FakeTier2Backend()
    farm_backend = TieredBrowserFarmBackend(tier01_adapter=adapter, tier2_backend=tier2)

    first = asyncio.run(
        farm_backend.execute_tab(TabJob(job_id="spa-1", url="https://93.184.216.34/app"))
    )
    second = asyncio.run(
        farm_backend.execute_tab(TabJob(job_id="spa-2", url="https://93.184.216.34/settings"))
    )

    assert first.target_id == "chrome-spa-1"
    assert second.target_id == "chrome-spa-2"
    # First hit tried Tier-0/1 and escalated; second hit went straight to Tier-2 via affinity cache.
    assert adapter.calls == ["https://93.184.216.34/app"]
    assert len(tier2.calls) == 2
    assert farm_backend.stats["tier2_escalations"] == 1
    assert farm_backend.stats["affinity_hits"] == 1
    assert farm_backend.stats["tier2_preflight_routes"] == 1


def test_tiered_farm_captcha_wall_escalates_preserving_tier_b_pause() -> None:
    adapter = _StubBloodAdapter(
        handler=lambda url, **kw: _make_blood_result(
            url,
            status_code=403,
            title="Just a moment...",
            fenced_text="Verify you are human - cf-turnstile",
            escalation_reason=EscalationReason.CAPTCHA_OR_ANTIBOT_WALL,
            requires_tier2=True,
            ok=False,
        )
    )
    tier2 = _FakeTier2Backend()
    farm_backend = TieredBrowserFarmBackend(tier01_adapter=adapter, tier2_backend=tier2)
    farm = HyperParallelBrowserFarmV2(farm_backend)

    result = asyncio.run(
        farm.run_batch([TabJob(job_id="gate-1", url="https://93.184.216.34/check")])
    )

    assert tier2.calls == []
    assert farm_backend.stats["tier_b_escalations"] == 1
    tab_res = result.results[0]
    assert tab_res.status == TAB_STATUS_PAUSED_FOR_HUMAN_HANDOFF
    assert tab_res.status != TAB_STATUS_COMPLETED


def test_tiered_farm_fallback_to_tier2_when_tier01_unavailable_or_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tier2 = _FakeTier2Backend()

    # Case A: adapter missing (None)
    with monkeypatch.context() as patch:
        patch.setattr("fractalpus.ghost_hands.browser_farm_v2.BloodBrowserSwarmAdapter", None)
        b_none = TieredBrowserFarmBackend(tier01_adapter=None, tier2_backend=tier2)
    out_none = asyncio.run(b_none.execute_tab(TabJob(job_id="m1", url="https://93.184.216.34")))
    assert out_none.target_id == "chrome-m1"

    # Case B: adapter reports is_available() == False
    unavail = _StubBloodAdapter(available=False)
    b_unavail = TieredBrowserFarmBackend(tier01_adapter=unavail, tier2_backend=tier2)
    out_unavail = asyncio.run(
        b_unavail.execute_tab(TabJob(job_id="m2", url="https://93.184.216.34"))
    )
    assert out_unavail.target_id == "chrome-m2"
    assert unavail.calls == []

    # Case C: disabled via env var
    monkeypatch.setenv("FRACTALPUS_BLOOD_BROWSER_DISABLED", "1")
    avail = _StubBloodAdapter(available=True)
    b_disabled = TieredBrowserFarmBackend(tier01_adapter=avail, tier2_backend=tier2)
    out_disabled = asyncio.run(
        b_disabled.execute_tab(TabJob(job_id="m3", url="https://93.184.216.34"))
    )
    assert out_disabled.target_id == "chrome-m3"
    assert avail.calls == []


def test_tiered_farm_dynamic_governor_for_tier_ram_sizing() -> None:
    gov01 = DynamicFarmGovernor.for_tier("blood_tier0")
    gov2 = DynamicFarmGovernor.for_tier("chrome_tier2")
    assert gov01.per_tab_ram_mb == pytest.approx(TIER01_PER_TAB_RAM_MB)
    assert gov2.per_tab_ram_mb == pytest.approx(TIER2_PER_TAB_RAM_MB)
    assert gov01.per_tab_ram_mb < gov2.per_tab_ram_mb


# ---------------------------------------------------------------------------
# Group 2: RealBrowserBridgeBackend.execute_tab() real HTTP status & headers
# ---------------------------------------------------------------------------


def test_real_browser_bridge_captures_429_and_retry_after_from_cdp_events() -> None:
    channel = _FakeCDPChannel(
        events=[
            {
                "method": "Network.responseReceived",
                "sessionId": "sess-1",
                "params": {
                    "type": "Document",
                    "response": {
                        "status": 429,
                        "headers": {"Retry-After": "17", "Content-Type": "text/html"},
                    },
                },
            }
        ]
    )
    backend = _make_rbb(channel)
    outcome = asyncio.run(
        backend.execute_tab(TabJob(job_id="rl-1", url="http://127.0.0.1/rate-limited"))
    )
    assert outcome.http_status == 429
    assert outcome.headers.get("retry-after") == "17"
    assert outcome.headers.get("content-type") == "text/html"


def test_real_browser_bridge_captures_401_403_and_tier_b_gate_headers() -> None:
    for status in (401, 403):
        channel = _FakeCDPChannel(
            events=[
                {
                    "method": "Network.responseReceived",
                    "sessionId": "sess-1",
                    "params": {
                        "type": "Document",
                        "response": {
                            "status": status,
                            "headers": {"X-Tier-B-Gate": "captcha"},
                        },
                    },
                }
            ]
        )
        backend = _make_rbb(channel)
        outcome = asyncio.run(
            backend.execute_tab(TabJob(job_id=f"s-{status}", url="http://127.0.0.1/protected"))
        )
        assert outcome.http_status == status
        assert outcome.headers.get("x-tier-b-gate") == "captcha"


def test_real_browser_bridge_perf_navigation_response_status_fallback() -> None:
    channel = _FakeCDPChannel(
        events=[],
        eval_payload={
            "ready": "complete",
            "title": "Forbidden",
            "text": "Access denied",
            "responseStatus": 403,
        },
    )
    backend = _make_rbb(channel)
    outcome = asyncio.run(
        backend.execute_tab(TabJob(job_id="fb-403", url="http://127.0.0.1/denied"))
    )
    assert outcome.http_status == 403
    assert outcome.title == "Forbidden"


# ---------------------------------------------------------------------------
# Group 3: GhostHands._run_web_tab() TabTaskSpec construction
# ---------------------------------------------------------------------------


def test_ghost_hands_run_web_tab_constructs_tab_task_spec_with_valid_tab_id(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured_specs: list[TabTaskSpec] = []

    def _capture_run_tasks(self: WebSwarmOrchestrator, specs: list[TabTaskSpec], **kwargs: Any) -> dict[str, Any]:
        captured_specs.extend(specs)
        return {"ok": True, "count": len(specs)}

    monkeypatch.setattr(WebSwarmOrchestrator, "run_tasks", _capture_run_tasks)

    gh = GhostHands()
    source, result = gh._run_web_tab(
        7,
        {
            "target": "https://example.org/search",
            "url": "https://example.org/search",
            "query": "blood browser",
            "action": "browse",
            "context": {},
        },
        mode="persistent_profile",
        transport=None,
    )

    assert source == "web_swarm"
    assert len(captured_specs) == 1
    assert isinstance(captured_specs[0], TabTaskSpec)
    assert captured_specs[0].tab_id == "tab-7"
    assert captured_specs[0].url == "https://example.org/search"
    assert captured_specs[0].query == "blood browser"
    assert result is not None


# ---------------------------------------------------------------------------
# Group 4: PoolScheduler & dogfood_rate_limiter
# ---------------------------------------------------------------------------


def test_compute_headroom_slots_scales_without_arbitrary_upper_cap() -> None:
    small = compute_headroom_slots(
        {"ram_available_bytes": 6 * 1024**3, "cpu_count": 4},
        per_slot_ram_mb=32.0,
        min_free_ram_gb=2.0,
    )
    large = compute_headroom_slots(
        {"ram_available_bytes": 66 * 1024**3, "cpu_count": 32},
        per_slot_ram_mb=32.0,
        min_free_ram_gb=2.0,
    )
    assert small == 128  # 4 GiB / 32 MiB
    assert large == 2048  # 64 GiB / 32 MiB — no artificial upper ceiling
    assert large > small


def test_pool_scheduler_dynamic_headroom_sizing_and_explicit_override(
    tmp_path: Path,
) -> None:
    dyn_sched = PoolScheduler(
        tmp_path / "dyn.db",
        headroom_probe=lambda: {"ram_available_bytes": 34 * 1024**3, "cpu_count": 16},
        per_slot_ram_mb=32.0,
        tier3_per_slot_ram_mb=512.0,
    )
    dyn_snap = dyn_sched.stats()
    assert dyn_snap["tier0_2_dynamic"] is True
    assert dyn_snap["tier3_dynamic"] is True
    assert dyn_snap["tier0_2_slots"] == 1024  # 32 GiB / 32 MiB
    assert dyn_snap["tier3_vision_slots"] == 64  # 32 GiB / 512 MiB

    exp_sched = PoolScheduler(
        tmp_path / "exp.db",
        tier0_2_slots=150,
        tier3_vision_slots=6,
    )
    exp_snap = exp_sched.stats()
    assert exp_snap["tier0_2_dynamic"] is False
    assert exp_snap["tier3_dynamic"] is False
    assert exp_snap["tier0_2_slots"] == 150
    assert exp_snap["tier3_vision_slots"] == 6


def test_dogfood_rate_limiter_429_retry_after_aimd_backoff_and_recovery() -> None:
    clock = _FakeClock()
    limiter = DomainRateLimiter(
        clock=clock,
        sleep_fn=clock.sleep,
        headroom_probe=lambda: {"ram_available_bytes": 10 * 1024**3, "cpu_count": 8},
        per_slot_ram_mb=1024.0,  # 8 GiB usable / 1 GiB = 8 base slots
        aimd_additive_step=1.0,
        aimd_multiplicative_decrease=0.5,
    )
    url = "https://github.com/org/repo"

    backoff = limiter.record_http_status(url, 429, retry_after="4")
    assert backoff >= 4.0
    after_429 = limiter.stats()["github.com"]
    assert after_429["status_429"] == 1
    assert after_429["aimd_window"] == pytest.approx(4.0)
    assert after_429["effective_max_concurrent"] == 4

    # Additive recovery on 200 OK
    assert limiter.record_http_status(url, 200) == 0.0
    after_ok = limiter.stats()["github.com"]
    assert after_ok["aimd_window"] == pytest.approx(5.0)
    assert after_ok["effective_max_concurrent"] == 5

    # Respects Retry-After cooldown wait
    wait_ms = asyncio.run(limiter.acquire(url))
    assert wait_ms >= 4000.0
    limiter.release(url)


def test_dogfood_rate_limiter_dynamic_headroom_scaling_for_default_domain() -> None:
    clock = _FakeClock()
    limiter = DomainRateLimiter(
        clock=clock,
        sleep_fn=clock.sleep,
        headroom_probe=lambda: {"ram_available_bytes": 18 * 1024**3, "cpu_count": 16},
        per_slot_ram_mb=32.0,
    )
    url = "https://docs.example.org/page"
    asyncio.run(limiter.acquire(url))
    limiter.release(url)
    eff = limiter.stats()["docs.example.org"]["effective_max_concurrent"]
    # 16 GiB usable / 32 MiB = 512 (not hardcoded 3!)
    assert eff == 512


# ---------------------------------------------------------------------------
# Group 5: GhostHandsModalityRouter, HybridDispatcher, Cerebellum, DaemonError,
#          BloodBrowserMcpDriver
# ---------------------------------------------------------------------------


def test_modality_router_engine_tier_routing_and_affinity_cache_stats(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def _engine_router(url: str, **kwargs: Any) -> Any:
        calls.append(url)
        if "spa" in url:
            return _make_blood_result(
                url,
                escalation_reason=EscalationReason.SPA_EMPTY_ROOT_HYDRATION,
                requires_tier2=True,
            )
        return {"ok": True, "url": url, "http_status": 200, "html": "<h1>Static</h1>"}

    router = _make_router(
        tmp_path,
        engine_tier_router=_engine_router,
        dom_handler=lambda query, origin, *args: {
            "ok": True, "url": origin, "http_status": 200, "text": "Rendered content",
        },
    )

    # Tier-0/1 happy path
    ok_res = router.route(
        "heading",
        app_origin="https://static.example.org",
        surface="browser",
    )
    assert ok_res.success
    assert ok_res.stats.engine_tier == "blood_tier0"
    assert ok_res.stats.tier01_engine_calls == 1
    assert ok_res.stats.tier_affinity_hit is False

    # Escalation path records chrome_tier2 affinity
    esc_res = router.route(
        "app-root",
        app_origin="https://spa.example.org",
        surface="browser",
    )
    assert esc_res.success
    assert esc_res.stats.engine_tier == "chrome_tier2"
    assert esc_res.stats.escalation_reason == EscalationReason.SPA_EMPTY_ROOT_HYDRATION.value
    assert esc_res.stats.tier2_engine_calls == 1

    # Subsequent call hits affinity cache without invoking Tier-0/1 again
    spa_calls_before = sum(1 for u in calls if "spa" in u)
    cached_res = router.route(
        "nav",
        app_origin="https://spa.example.org",
        surface="browser",
    )
    assert cached_res.success
    assert cached_res.stats.tier_affinity_hit is True
    assert cached_res.stats.engine_tier == "chrome_tier2"
    assert sum(1 for u in calls if "spa" in u) == spa_calls_before


def test_hybrid_dispatcher_blood_browser_tier01_before_cdp(tmp_path: Path) -> None:
    cdp_calls = 0

    def _cdp(**kwargs: Any) -> dict[str, Any]:
        nonlocal cdp_calls
        cdp_calls += 1
        return {"ok": True}

    dispatcher = HybridDispatcher(
        tier_b_state_dir=tmp_path,
        blood_browser_invoker=lambda **kwargs: {
            "ok": True,
            "url": kwargs["origin"],
            "title": "Fast Static Page",
            "text": "Welcome to documentation",
            "http_status": 200,
        },
        cdp_invoker=_cdp,
    )
    receipt = dispatcher.dispatch(
        tab="t1",
        target="button:Submit",
        origin="https://docs.example.org",
    )
    assert receipt.ok is True
    assert receipt.route_taken == "blood_browser_tier0"
    assert receipt.details.get("engine_tier") == "blood_tier0"
    assert cdp_calls == 0


def test_hybrid_dispatcher_human_wall_pauses_without_tier2_affinity(tmp_path: Path) -> None:
    cdp_calls = 0

    def _cdp(**kwargs: Any) -> dict[str, Any]:
        nonlocal cdp_calls
        cdp_calls += 1
        return {"ok": True}

    dispatcher = HybridDispatcher(
        tier_b_state_dir=tmp_path,
        blood_browser_invoker=lambda **kwargs: {
            "ok": True,
            "url": kwargs["origin"],
            "title": "Verify you are human",
            "html": "<div class='cf-turnstile'></div>",
            "text": "Checking your browser before accessing the site",
            "http_status": 403,
        },
        cdp_invoker=_cdp,
    )
    receipt = dispatcher.dispatch(
        tab="t2",
        target="link:Continue",
        origin="https://wall.example.org",
    )
    assert receipt.ok is False
    assert receipt.route_taken == "tier_b_human_handoff"
    assert receipt.details.get("requires_tier_b_pause") is True
    assert receipt.details.get("escalated_to") == "chrome_tier2"
    assert cdp_calls == 0
    should_t2, _ = dispatcher.affinity_cache.should_route_tier2("https://wall.example.org")
    assert should_t2 is False


def test_cerebellum_replay_receipt_and_playbook_store_engine_tier_roundtrip(
    tmp_path: Path,
) -> None:
    receipt = ReplayReceipt(
        playbook_id="pb-login-check",
        version=2,
        previous_version=1,
        playbook_sha256="abc123",
        verified=True,
        healed=False,
        drift_detected=False,
        drift_kind="",
        elapsed_ms=8.5,
        under_50ms_sla=True,
        tokens_used=0,
        estimated_cost_usd=0.0,
        execution_tier="tier0",
        resolver_kind="local",
        model_id="",
        jev_call_id="",
        fallback_used=False,
        fallback_reason="",
        updated_anchor_hash="def456",
        steps_executed=3,
        engine_tier="blood_tier0",
        escalation_reason="NONE",
    )
    data = receipt.to_dict()
    assert data["engine_tier"] == "blood_tier0"
    assert data["escalation_reason"] == "NONE"

    store = PlaybookStore(tmp_path / "playbooks")
    store.record_engine_tier("pb-spa", "chrome_tier2", "SPA_EMPTY_ROOT_HYDRATION")
    assert store.get_engine_tier("pb-spa") == ("chrome_tier2", "SPA_EMPTY_ROOT_HYDRATION")

    # Persists across reloads
    reloaded = PlaybookStore(tmp_path / "playbooks")
    assert reloaded.get_engine_tier("pb-spa") == (
        "chrome_tier2",
        "SPA_EMPTY_ROOT_HYDRATION",
    )


def test_culd_error_inherits_cul_error_and_runtime_error() -> None:
    assert issubclass(DaemonError, GhostHandsError)
    assert issubclass(DaemonError, RuntimeError)


def test_blood_browser_mcp_driver_protocol_execution_fencing_kill_switch(
    tmp_path: Path,
) -> None:
    adapter = _StubBloodAdapter(
        handler=lambda url, **kw: _make_blood_result(
            url,
            status_code=200,
            title="MCP Page",
            fenced_text="isolated mcp content",
        )
    )
    driver = BloodBrowserMcpDriver(
        adapter=adapter,
        headroom_probe=lambda: {"ram_available_bytes": 10 * 1024**3, "cpu_count": 8},
        per_session_ram_mb=32.0,
        min_free_ram_gb=2.0,
    )
    assert driver.name == BACKEND_BLOOD_BROWSER_MCP
    assert driver.physical_cursor_shared is False
    assert driver.max_concurrency == 256  # 8 GiB / 32 MiB

    # Verify direct driver.execute payload shape
    handle = driver.allocate("sess-direct", "worker-direct")
    direct_res = driver.execute(handle, "fetch", {"url": "https://example.org/mcp"})
    assert direct_res["ok"] is True
    assert direct_res["simulated"] is False
    assert direct_res["engine_tier"] == "blood_tier0"
    assert direct_res["fenced_text"] == "isolated mcp content"
    driver.close_handle(handle)

    pool = CulSessionPool(
        drivers=[driver],
        kill_switch_path=tmp_path / "kill.sentinel",
        telemetry_path=tmp_path / "receipts.jsonl",
    )
    try:
        lease = pool.acquire(agent_id="worker-1", preferred_backend=BACKEND_BLOOD_BROWSER_MCP)
        res = pool.execute_action(
            lease.session_id,
            lease.fencing_token,
            "fetch",
            {"url": "https://example.org/mcp"},
        )
        assert res.backend == BACKEND_BLOOD_BROWSER_MCP
        assert res.simulated is False
        assert res.abstained is False
        assert res.isolation_verified is True
        assert res.error is None

        # Fencing violation on stale/wrong token
        with pytest.raises(FencingViolationError):
            pool.execute_action(
                lease.session_id,
                lease.fencing_token + 999,
                "fetch",
                {"url": "https://example.org/mcp"},
            )

        # Kill-switch revokes active leases fail-closed
        revoked = pool.trigger_kill_switch("test_stop")
        assert revoked >= 1
        with pytest.raises(KillSwitchTrippedError):
            pool.execute_action(
                lease.session_id,
                lease.fencing_token,
                "fetch",
                {"url": "https://example.org/mcp"},
            )
    finally:
        pool.close()
        driver.close()
