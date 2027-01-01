"""Unit tests for YZ-2: adaptive multi-seat freshness reaper (#7714)."""

from __future__ import annotations

import math
import threading

import pytest

from fractalpus.world_fabric.freshness_decay import (
    MODEL_SLUG_JEV_1_16_0,
    CachedGroundingEntry,
    FreshnessBoundedGroundingCache,
    FreshnessSignals,
)
from fractalpus.world_fabric.seat_freshness_reaper import (
    APP_FRESHNESS_PROFILES,
    EXECUTION_MODE_HOSTED_API,
    SeatFreshnessReaper,
    SeatReapReceipt,
    build_adaptive_policy,
    resolve_app_profile,
)


def _entry(
    entry_id: str,
    *,
    confidence: float = 0.95,
    cached_at: float = 0.0,
    source: str = "jev",
) -> CachedGroundingEntry:
    return CachedGroundingEntry(
        entry_id=entry_id,
        label=f"label-{entry_id}",
        base_confidence=confidence,
        source=source,
        cached_at=cached_at,
    )


def test_app_profiles_tuned_for_blender_reaper_chrome_and_default() -> None:
    assert {"blender", "reaper", "chrome", "default"} <= set(APP_FRESHNESS_PROFILES.keys())
    blender = resolve_app_profile("blender")
    reaper = resolve_app_profile("REAPER")
    chrome = resolve_app_profile("Chrome")
    default = resolve_app_profile("unknown-app")

    assert blender.half_life_seconds < reaper.half_life_seconds
    assert reaper.half_life_seconds < chrome.half_life_seconds
    assert chrome.half_life_seconds < default.half_life_seconds
    assert blender.pixel_decay_rate > default.pixel_decay_rate
    assert default.app_kind == "default"


def test_adaptive_policy_scales_with_fps_and_churn() -> None:
    base = build_adaptive_policy("blender", fps=60.0, churn_rate=0.0)
    high_fps = build_adaptive_policy("blender", fps=120.0, churn_rate=0.0)
    high_churn = build_adaptive_policy("blender", fps=60.0, churn_rate=2.0)

    assert high_fps.half_life_seconds < base.half_life_seconds
    assert high_fps.pixel_decay_rate > base.pixel_decay_rate
    assert high_churn.half_life_seconds < base.half_life_seconds
    assert high_churn.pixel_decay_rate > base.pixel_decay_rate
    assert high_churn.focus_decay_rate > base.focus_decay_rate
    assert high_churn.input_decay_rate > base.input_decay_rate


def test_reap_stale_multi_seat_and_hosted_jev_provenance() -> None:
    reaper = SeatFreshnessReaper()
    reaper.register("seat-blender", _entry("b1", cached_at=0.0), app_kind="blender", fps=60.0)
    reaper.register("seat-blender", _entry("b2", cached_at=20.0), app_kind="blender", fps=60.0)
    reaper.register("seat-reaper", _entry("r1", cached_at=0.0), app_kind="reaper", fps=30.0)
    reaper.register("seat-chrome", _entry("c1", cached_at=20.0), app_kind="chrome", fps=60.0)

    receipt = reaper.reap_stale(
        now_ts=20.5,
        signals_by_seat={"seat-reaper": FreshnessSignals(pixel_delta_magnitude=0.9)},
    )
    assert receipt.total_evaluated == 4
    assert receipt.evicted_count == 2
    assert receipt.fresh_count >= 1
    assert receipt.evicted_count + receipt.verified_count + receipt.fresh_count == 4
    assert receipt.per_seat["seat-blender"].evicted_entry_ids == ("b1",)
    assert receipt.per_seat["seat-reaper"].evicted_entry_ids == ("r1",)
    assert receipt.per_seat["seat-chrome"].evicted_entry_ids == ()

    # Remaining entries in reaper
    assert reaper.entry_count("seat-blender") == 1
    assert reaper.entry_count("seat-reaper") == 0
    assert reaper.entry_count("seat-chrome") == 1

    # Honest hosted Jev provenance
    assert receipt.model_slug == MODEL_SLUG_JEV_1_16_0
    assert receipt.execution_mode == EXECUTION_MODE_HOSTED_API
    assert receipt.is_local is False
    payload = receipt.to_dict()
    assert payload["model_slug"] == MODEL_SLUG_JEV_1_16_0
    assert payload["execution_mode"] == "hosted_api"
    assert payload["is_local"] is False


def test_thread_safety_concurrent_register_and_reap() -> None:
    reaper = SeatFreshnessReaper()
    errors: list[Exception] = []

    def writer(idx: int) -> None:
        try:
            for j in range(40):
                reaper.register(
                    f"seat-{idx}",
                    _entry(f"e-{idx}-{j}", cached_at=float(j)),
                    app_kind="blender" if idx % 2 == 0 else "chrome",
                    fps=60.0,
                )
        except (RuntimeError, ValueError, TypeError, KeyError) as exc:
            errors.append(exc)

    def runner() -> None:
        try:
            for t in range(25):
                reaper.reap_stale(now_ts=float(t + 50))
        except (RuntimeError, ValueError, TypeError, KeyError) as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
    threads.extend(threading.Thread(target=runner) for _ in range(2))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []


def test_fail_closed_validation() -> None:
    reaper = SeatFreshnessReaper()
    entry = _entry("x1")

    with pytest.raises(ValueError):
        reaper.register("   ", entry)

    for bad_fps in (0.0, -30.0, math.nan, math.inf):
        with pytest.raises(ValueError):
            build_adaptive_policy("blender", fps=bad_fps)
    with pytest.raises(TypeError):
        build_adaptive_policy("blender", fps=True)  # type: ignore[arg-type]

    for bad_churn in (-0.1, math.nan, math.inf):
        with pytest.raises(ValueError):
            build_adaptive_policy("chrome", churn_rate=bad_churn)
    with pytest.raises(TypeError):
        build_adaptive_policy("chrome", churn_rate=False)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        SeatReapReceipt(
            evicted_count=0,
            verified_count=0,
            fresh_count=0,
            total_evaluated=0,
            is_local=True,
        )
    with pytest.raises(ValueError):
        SeatReapReceipt(
            evicted_count=0,
            verified_count=0,
            fresh_count=0,
            total_evaluated=0,
            execution_mode="local",
        )


def test_wire_in_freshness_bounded_grounding_cache() -> None:
    cache = FreshnessBoundedGroundingCache()
    cache.put(_entry("stale", cached_at=0.0))
    cache.put(_entry("fresh", cached_at=20.0))

    result = cache.reap_stale_with_profile(
        seat_id="seat-a",
        app_kind="blender",
        fps=60.0,
        now_ts=20.0,
    )
    assert result["total_evaluated"] == 2
    assert result["evicted_count"] == 1
    assert result["per_seat"]["seat-a"]["evicted_entry_ids"] == ["stale"]
    assert result["model_slug"] == MODEL_SLUG_JEV_1_16_0
    assert result["execution_mode"] == "hosted_api"
    assert result["is_local"] is False
    assert cache.get_or_evaluate("stale", now_ts=20.0) is None
    assert cache.get_or_evaluate("fresh", now_ts=20.0) is not None
