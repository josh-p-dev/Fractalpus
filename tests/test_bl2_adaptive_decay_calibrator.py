"""Behavioral tests for AdaptiveDecayCalibrator and freshness_decay wiring."""

from __future__ import annotations

import itertools
import math
import threading

import pytest

from fractalpus.world_fabric.adaptive_decay_calibrator import (
    AdaptiveDecayCalibrator,
    ChurnObservation,
    compute_calibrated_half_life,
    compute_calibrated_pixel_decay_rate,
)
from fractalpus.world_fabric.freshness_decay import (
    CachedGroundingEntry,
    FreshnessBoundedGroundingCache,
    FreshnessPolicy,
    FreshnessSignals,
)


def test_compute_calibrated_half_life_monotonic_and_baseline() -> None:
    baseline = 30.0
    assert compute_calibrated_half_life(baseline, 0.0) == baseline
    rates = [0.0, 0.1, 0.5, 1.0, 5.0, 25.0, 100.0]
    values = [compute_calibrated_half_life(baseline, r) for r in rates]
    for prev, curr in itertools.pairwise(values):
        assert curr < prev
        assert curr > 0.0
        assert math.isfinite(curr)


def test_compute_calibrated_pixel_decay_rate_monotonic() -> None:
    baseline = 2.0
    assert compute_calibrated_pixel_decay_rate(baseline, 0.0) == baseline
    low = compute_calibrated_pixel_decay_rate(baseline, 0.5)
    high = compute_calibrated_pixel_decay_rate(baseline, 5.0)
    assert baseline < low < high


def test_extreme_valid_churn_stays_positive_and_finite() -> None:
    tiny = compute_calibrated_half_life(30.0, 1e-12)
    assert math.isfinite(tiny) and 0.0 < tiny <= 30.0
    huge = compute_calibrated_half_life(30.0, 1e18)
    assert math.isfinite(huge) and huge > 0.0
    overflow = compute_calibrated_half_life(30.0, 1e308, sensitivity=1e10)
    assert math.isfinite(overflow) and overflow > 0.0


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), -0.01])
def test_invalid_float_inputs_fail_closed(bad: float) -> None:
    with pytest.raises(ValueError):
        compute_calibrated_half_life(30.0, bad)
    with pytest.raises(ValueError):
        compute_calibrated_half_life(bad, 1.0)
    with pytest.raises(ValueError):
        compute_calibrated_pixel_decay_rate(2.0, bad)


@pytest.mark.parametrize("bad", [True, False])
def test_bool_inputs_fail_closed(bad: bool) -> None:
    with pytest.raises(TypeError):
        compute_calibrated_half_life(30.0, bad)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        compute_calibrated_half_life(bad, 1.0)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        AdaptiveDecayCalibrator(baseline_half_life_seconds=bad)  # type: ignore[arg-type]


def test_calibrator_relaxes_toward_baseline_on_calm() -> None:
    cal = AdaptiveDecayCalibrator(baseline_half_life_seconds=40.0, ema_alpha=0.5)
    initial = cal.current_receipt()
    assert initial.calibrated_half_life_seconds == 40.0
    assert initial.sample_count == 0

    burst = cal.observe(8.0, observed_at=1.0)
    assert burst.calibrated_half_life_seconds < 40.0
    assert burst.sample_count == 1
    assert burst.scale_factor < 1.0

    relaxed = burst
    for step in range(2, 12):
        relaxed = cal.observe(0.0, observed_at=float(step))
    assert relaxed.calibrated_half_life_seconds > burst.calibrated_half_life_seconds
    assert relaxed.calibrated_half_life_seconds > 39.0
    assert relaxed.to_dict()["sample_count"] == 11


def test_calibrator_window_pruning_and_observation_validation() -> None:
    cal = AdaptiveDecayCalibrator(baseline_half_life_seconds=20.0, window_seconds=5.0)
    cal.observe(1.0, observed_at=1.0, dirty_tiles=2, total_tiles=10, label="t1")
    cal.observe(2.0, observed_at=10.0, dirty_tiles=4, total_tiles=10, label="t2")
    obs = cal.observations()
    assert len(obs) == 1
    assert obs[0].label == "t2"

    with pytest.raises(ValueError):
        ChurnObservation(dirty_tile_churn_rate=1.0, observed_at=1.0, dirty_tiles=11, total_tiles=10)


def test_calibrator_thread_safety() -> None:
    cal = AdaptiveDecayCalibrator(baseline_half_life_seconds=30.0, ema_alpha=0.25)
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            for step in range(50):
                cal.observe(float((idx + step) % 5) * 0.5, observed_at=float(step))
                hl = cal.current_half_life()
                assert math.isfinite(hl) and hl > 0.0
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert cal.current_receipt().sample_count == 300


def test_freshness_policy_and_cache_wiring() -> None:
    base_policy = FreshnessPolicy(half_life_seconds=30.0, pixel_decay_rate=2.0)
    calm_policy = base_policy.calibrated_for_churn(0.0)
    hot_policy = base_policy.calibrated_for_churn(4.0)
    assert calm_policy.half_life_seconds == base_policy.half_life_seconds
    assert hot_policy.half_life_seconds < base_policy.half_life_seconds
    assert hot_policy.pixel_decay_rate > base_policy.pixel_decay_rate

    entry = CachedGroundingEntry(
        entry_id="btn-save",
        label="Save",
        base_confidence=0.95,
        source="jev",
        cached_at=0.0,
    )
    sig = FreshnessSignals(elapsed_seconds=10.0)
    cache = FreshnessBoundedGroundingCache(policy=base_policy)
    cache.put(entry, sig)

    calm_decision = cache.get_or_evaluate("btn-save")
    assert calm_decision is not None

    receipt = cache.record_churn(6.0, observed_at=10.0)
    assert receipt.calibrated_half_life_seconds < base_policy.half_life_seconds

    hot_decision = cache.get_or_evaluate("btn-save")
    assert hot_decision is not None
    assert hot_decision.effective_confidence < calm_decision.effective_confidence
