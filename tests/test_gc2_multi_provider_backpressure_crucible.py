"""Tests for GC-2 (#9083): Multi-Provider 429/Retry-After & OS-Headroom Backpressure Crucible."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fractalpus.scale_ops.adaptive_concurrency_governor import (
    AdaptiveConcurrencyGovernor,
    ResourceTelemetry,
    run_multi_provider_backpressure_crucible,
)
from fractalpus.scale_ops.multi_provider_backpressure_crucible import (
    DEFAULT_PROVIDERS,
    PressureWindow,
    ProviderBurstWindow,
    ProviderSpec,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_INVENTED_CAP_RE = re.compile(
    r"\b(?:HARD_CAP_[A-Z0-9_]+|MAX_WORKERS|MAX_TABS|clamp_[a-z0-9_]*concurrency)\b"
)
_ETA_RE = re.compile(r"\b(?:eta|eta_s|eta_ms|eta_min|estimated_time_remaining)\b", re.IGNORECASE)


def test_default_crucible_passes_end_to_end() -> None:
    receipt = run_multi_provider_backpressure_crucible()
    assert receipt.passed is True, f"crucible failed: {receipt.failures}"
    assert receipt.providers == DEFAULT_PROVIDERS
    assert len(receipt.providers) == 4
    assert receipt.total_wasted_retries == 0
    assert receipt.isolation_verified is True
    assert receipt.os_headroom_throttling_verified is True
    assert receipt.recovery_ramp_up_verified is True
    assert receipt.pressure_min_parallelism < receipt.baseline_parallelism
    assert receipt.post_recovery_parallelism == receipt.baseline_parallelism
    assert receipt.failures == ()


def test_provider_a_429_does_not_bleed_into_healthy_provider_b() -> None:
    receipt = run_multi_provider_backpressure_crucible(
        providers=(
            ProviderSpec(
                name="github",
                burst_windows=(ProviderBurstWindow(trigger_tick=2, retry_after_s=4.0),),
            ),
            ProviderSpec(name="local", burst_windows=()),
        ),
        pressure_windows=(),
        total_ticks=12,
        tick_duration_s=1.0,
    )
    assert receipt.passed is True
    assert receipt.total_wasted_retries == 0

    # Ticks 3, 4, 5 are inside github's 4.0s Retry-After window triggered at tick 2 (until t=6.0).
    cooldown_ticks = [t for t in receipt.ticks if 3 <= t.tick <= 5]
    assert len(cooldown_ticks) == 3
    for snap in cooldown_ticks:
        gh = snap.providers["github"]
        local = snap.providers["local"]
        assert gh.cooldown_remaining_s > 0.0
        assert gh.dispatched == 0
        assert gh.recommended == 0
        assert local.cooldown_remaining_s == 0.0
        assert local.dispatched == snap.os_headroom_parallelism
        assert local.dispatched > 0

    # After cooldown expires at tick 6, github resumes full headroom.
    resumed = receipt.ticks[6].providers["github"]
    assert resumed.cooldown_remaining_s == 0.0
    assert resumed.dispatched == receipt.ticks[6].os_headroom_parallelism
    assert resumed.dispatched > 0


def test_os_headroom_throttles_under_pressure_and_recovers() -> None:
    receipt = run_multi_provider_backpressure_crucible(
        providers=(ProviderSpec(name="local"),),
        pressure_windows=(
            PressureWindow(
                start_tick=4,
                end_tick=7,
                free_ram_mb=4096.0,
                cpu_util_pct=90.0,
            ),
        ),
        total_ticks=12,
        tick_duration_s=1.0,
    )
    assert receipt.passed is True
    assert receipt.os_headroom_throttling_verified is True
    assert receipt.recovery_ramp_up_verified is True

    pre_pressure = receipt.ticks[2].os_headroom_parallelism
    during_pressure = [receipt.ticks[i].os_headroom_parallelism for i in range(4, 8)]
    post_pressure = receipt.ticks[10].os_headroom_parallelism

    assert all(p < pre_pressure for p in during_pressure)
    assert post_pressure == pre_pressure


def test_governor_per_provider_cooldown_isolation_and_crucible_method() -> None:
    gov = AdaptiveConcurrencyGovernor(
        per_worker_ram_mb=1024.0,
        per_worker_disk_mb=256.0,
    )
    telemetry = ResourceTelemetry(
        free_ram_mb=16384.0,
        total_ram_mb=32768.0,
        cpu_util_pct=20.0,
        cpu_count=8,
        free_disk_mb=50000.0,
    )

    gov.record_provider_429("github", retry_after_s=5.0, now_s=100.0)

    assert gov.provider_cooldown_remaining("github", now_s=102.0) == 3.0
    assert gov.provider_cooldown_remaining("openrouter", now_s=102.0) == 0.0

    gh_rec = gov.recommend_for_provider("github", telemetry, now_s=102.0)
    or_rec = gov.recommend_for_provider("openrouter", telemetry, now_s=102.0)
    assert gh_rec == 0
    assert or_rec > 0

    # Once cooldown expires, github recovers immediately.
    assert gov.provider_cooldown_remaining("github", now_s=106.0) == 0.0
    assert gov.recommend_for_provider("github", telemetry, now_s=106.0) == or_rec

    # Integrated crucible runner preserves external governor state.
    receipt = gov.run_backpressure_crucible(total_ticks=20)
    assert receipt.passed is True
    assert receipt.total_wasted_retries == 0


def test_zero_invented_cap_and_zero_eta_in_receipt_and_sources() -> None:
    receipt = run_multi_provider_backpressure_crucible()
    serialized = json.dumps(receipt.to_dict(), sort_keys=True)
    assert _INVENTED_CAP_RE.search(serialized) is None
    assert _ETA_RE.search(serialized) is None

    for rel in (
        "fractalpus/scale_ops/multi_provider_backpressure_crucible.py",
        "fractalpus/scale_ops/adaptive_concurrency_governor.py",
    ):
        text = (_REPO_ROOT / rel).read_text(encoding="utf-8")
        assert _INVENTED_CAP_RE.search(text) is None, f"INVENTED_CAP found in {rel}"
        assert "from datetime import UTC" not in text, f"from datetime import UTC found in {rel}"
