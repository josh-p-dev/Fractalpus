"""Tests for CR-1 #8373: Shared Provider 429/Retry-After + OS Headroom Backpressure Bus.

Covers:
1. Atomic cross-process SQLite WAL persistence in ``provider_cooldowns``.
2. ``ProviderBackoffManager`` shared sync and backwards compatibility.
3. ``evaluate_machine_backpressure`` combining live OS RAM/CPU headroom with shared
   provider cooldown state.
4. Adversarial replay: HTTP 429 (Retry-After: 3s) + 85% RAM pressure across 20
   concurrent workers asserting 0 wasted retries during active cooldown and full
   ramp-up once cooldown expires and RAM headroom recovers.
5. ``OpenRouterClient`` publishing HTTP 429 cooldowns and sibling instances
   short-circuiting before network dispatch.
"""

from __future__ import annotations

import email.message
import io
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib import error as urllib_error

from fractalpus.bus.machine_pressure_broker import (
    clear_provider_cooldown,
    evaluate_machine_backpressure,
    get_all_provider_cooldowns,
    get_provider_cooldown,
    record_provider_cooldown,
)
from fractalpus.intel.openrouter_client import OpenRouterClient
from fractalpus.scale_ops.provider_backoff import ProviderBackoffManager


def _make_429_error(retry_after_seconds: float = 3.0) -> urllib_error.HTTPError:
    headers = email.message.Message()
    headers["Retry-After"] = str(retry_after_seconds)
    return urllib_error.HTTPError(
        url="https://openrouter.ai/api/v1/chat/completions",
        code=429,
        msg="Too Many Requests",
        hdrs=headers,
        fp=io.BytesIO(b'{"error":{"message":"rate limited"}}'),
    )


def test_shared_provider_cooldown_lifecycle_and_monotonic_max(tmp_path: Path) -> None:
    lease_dir = tmp_path / "leases"
    t0 = 1_700_000_000.0

    rec1 = record_provider_cooldown(
        "OpenRouter",
        10.0,
        lease_dir=lease_dir,
        now_epoch=t0,
    )
    assert rec1["provider"] == "openrouter"
    assert rec1["recent_429_count"] == 1
    assert rec1["retry_after_until_epoch"] == t0 + 10.0
    assert rec1["retry_after_until_utc"]

    # Shorter retry_after must NOT shrink an active longer cooldown.
    rec2 = record_provider_cooldown(
        "openrouter",
        2.0,
        lease_dir=lease_dir,
        now_epoch=t0 + 1.0,
    )
    assert rec2["recent_429_count"] == 2
    assert rec2["retry_after_until_epoch"] == t0 + 10.0
    assert rec2["retry_after_seconds"] == 9.0

    active_all = get_all_provider_cooldowns(
        lease_dir=lease_dir,
        now_epoch=t0 + 5.0,
        active_only=True,
    )
    assert "openrouter" in active_all
    assert active_all["openrouter"]["active"] is True

    # After cooldown expires, active is False and remaining seconds is 0.0.
    expired = get_provider_cooldown(
        "openrouter",
        lease_dir=lease_dir,
        now_epoch=t0 + 15.0,
    )
    assert expired["active"] is False
    assert expired["retry_after_seconds"] == 0.0

    cleared = clear_provider_cooldown("openrouter", lease_dir=lease_dir)
    assert cleared["cleared"] is True
    after_clear = get_provider_cooldown(
        "openrouter",
        lease_dir=lease_dir,
        now_epoch=t0,
    )
    assert after_clear["active"] is False
    assert after_clear["recent_429_count"] == 0


def test_provider_backoff_manager_shared_visibility_across_instances(tmp_path: Path) -> None:
    lease_dir = tmp_path / "shared_leases"
    wall = [1_700_000_100.0]

    mgr_a = ProviderBackoffManager(
        lease_dir=lease_dir,
        wall_clock=lambda: wall[0],
        clock=lambda: wall[0],
    )
    mgr_b = ProviderBackoffManager(
        lease_dir=lease_dir,
        wall_clock=lambda: wall[0],
        clock=lambda: wall[0],
    )

    delay = mgr_a.record_rate_limit("openrouter", retry_after="4")
    assert delay == 4.0
    assert mgr_b.next_delay_seconds("openrouter") == 4.0
    assert mgr_b.get_retry_after_until_utc("openrouter") is not None

    # Advance clock past cooldown expiry.
    wall[0] += 5.0
    assert mgr_b.next_delay_seconds("openrouter") == 0.0


def test_20_concurrent_workers_429_and_85pct_ram_pressure_replay(tmp_path: Path) -> None:
    """Replay HTTP 429 (Retry-After: 3s) + 85% RAM pressure across 20 concurrent workers."""
    lease_dir = tmp_path / "replay_leases"
    worker_count = 20
    network_calls = 0
    calls_lock = threading.Lock()
    telemetry_events: list[tuple[str, dict[str, Any]]] = []
    events_lock = threading.Lock()

    def _on_telemetry(event: str, data: dict[str, Any]) -> None:
        with events_lock:
            telemetry_events.append((event, data))

    def _make_client() -> OpenRouterClient:
        client = OpenRouterClient(
            api_key="test-key-synthetic",
            shared_lease_dir=lease_dir,
            max_retries=0,
            fail_open=True,
            cache_enabled=False,
            telemetry_callback=_on_telemetry,
            sleep_fn=lambda _s: None,
        )

        def _fake_post(_payload: dict[str, Any], *, api_key: str) -> dict[str, Any]:
            nonlocal network_calls
            with calls_lock:
                network_calls += 1
            raise _make_429_error(3.0)

        client._post_chat_completions = _fake_post  # type: ignore[method-assign]
        return client

    # Worker 0 encounters HTTP 429 (Retry-After: 3s) and publishes shared cooldown.
    leader = _make_client()
    leader_res = leader.ask_text("hello")
    assert leader_res.ok is False
    assert leader_res.error_category == "transport_429"
    assert network_calls == 1

    # Verify shared cooldown is persisted in SQLite WAL DB.
    shared = get_provider_cooldown("openrouter", lease_dir=lease_dir)
    assert shared["active"] is True
    assert shared["retry_after_seconds"] > 0.0
    assert shared["retry_after_until_utc"]

    # Evaluate machine backpressure under 85% RAM pressure (15% free RAM) + active 429 cooldown.
    under_pressure = evaluate_machine_backpressure(
        requested_concurrency=worker_count,
        estimated_ram_per_worker_mb=256.0,
        provider="openrouter",
        lease_dir=lease_dir,
        pressure_sampler=lambda: {
            "total_ram_mb": 16_384.0,
            "avail_ram_mb": 16_384.0 * 0.15,  # 85% RAM used
            "cpu_busy_ratio": 0.40,
        },
    )
    dec_pressured = under_pressure["decision"]
    assert dec_pressured["admitted"] is False
    assert dec_pressured["recommended_concurrency"] == 0
    assert dec_pressured["dominant_signal"] == "rate_limit"
    assert dec_pressured["backoff_seconds"] > 0.0

    # All 20 sibling workers attempt requests during the active cooldown window:
    # 0 wasted network retries must occur!
    def _run_sibling(_idx: int) -> Any:
        sibling = _make_client()
        return sibling.ask_text("hello sibling")

    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        results = list(pool.map(_run_sibling, range(worker_count)))

    assert len(results) == worker_count
    assert all(r.ok is False and r.error_category == "transport_429" for r in results)
    assert network_calls == 1  # ZERO wasted retries across all 20 workers!
    cooldown_events = [e for e, _ in telemetry_events if e == "llm_shared_cooldown"]
    assert len(cooldown_events) == worker_count

    # Simulate cooldown expiry + RAM headroom recovery (80% free RAM).
    clear_provider_cooldown("openrouter", lease_dir=lease_dir)
    recovered = evaluate_machine_backpressure(
        requested_concurrency=worker_count,
        estimated_ram_per_worker_mb=256.0,
        provider="openrouter",
        lease_dir=lease_dir,
        pressure_sampler=lambda: {
            "total_ram_mb": 16_384.0,
            "avail_ram_mb": 16_384.0 * 0.80,  # 20% RAM used
            "cpu_busy_ratio": 0.25,
        },
    )
    dec_recovered = recovered["decision"]
    assert dec_recovered["admitted"] is True
    assert dec_recovered["recommended_concurrency"] == worker_count
    assert dec_recovered["backoff_seconds"] == 0.0
