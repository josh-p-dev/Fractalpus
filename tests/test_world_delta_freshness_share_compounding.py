"""Compounding parity tests for VT-2: freshness decay TTL gating,
monotonic epoch coherency, and read-share metrics across N=10/50/100/250 seats.

Strictly read-only perception & metrics accounting (Canon Law 1).
Zero invented concurrency caps.
"""

from __future__ import annotations

import pathlib

import pytest

from fractalpus.world_fabric.freshness_decay import (
    DECISION_EVICT_STALE,
    DECISION_HIT_FRESH,
    DECISION_VERIFY_GEAR1,
    CachedGroundingEntry,
    FreshnessPolicy,
    FreshnessSignals,
)
from fractalpus.world_fabric.read_share_metrics import (
    ReadShareLedger,
    verify_witness_receipt,
)
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_VT2_BLOOD_PACKAGES = (
    "world_delta_index_s0",
    "world_state_delta_s0",
    "freshness_decay_s0",
    "read_share_metrics_s0",
)


def _freshness_entry(base_confidence: float = 0.98) -> CachedGroundingEntry:
    return CachedGroundingEntry(
        entry_id="tile-0-0",
        label="primary_viewport",
        base_confidence=base_confidence,
        source="jev",
        cached_at=0.0,
    )


def test_freshness_decay_monotonic_ttl_gating() -> None:
    """Increasing elapsed time decays confidence monotonically through 3 gates."""
    policy = FreshnessPolicy(half_life_seconds=30.0)
    entry = _freshness_entry(base_confidence=0.98)

    d_fresh = policy.evaluate(entry, FreshnessSignals(elapsed_seconds=0.0))
    d_mid = policy.evaluate(entry, FreshnessSignals(elapsed_seconds=20.0))
    d_verify = policy.evaluate(entry, FreshnessSignals(elapsed_seconds=45.0))
    d_evict = policy.evaluate(entry, FreshnessSignals(elapsed_seconds=120.0))

    assert d_fresh.decision == DECISION_HIT_FRESH
    assert d_fresh.model_slug == MODEL_SLUG_JEV_1_16_0
    assert d_fresh.effective_confidence > d_mid.effective_confidence
    assert d_mid.effective_confidence > d_verify.effective_confidence
    assert d_verify.effective_confidence > d_evict.effective_confidence
    assert d_evict.decision == DECISION_EVICT_STALE


def test_freshness_decay_pixel_and_mutation_eviction() -> None:
    """Large pixel deltas, focus transitions, or input mutations force eviction."""
    policy = FreshnessPolicy(
        pixel_evict_threshold=0.45,
        pixel_verify_threshold=0.02,
        focus_evict_threshold=3,
        input_evict_threshold=2,
    )
    entry = _freshness_entry()

    d_pixel_verify = policy.evaluate(
        entry,
        FreshnessSignals(elapsed_seconds=0.0, pixel_delta_magnitude=0.05),
    )
    assert d_pixel_verify.decision in (DECISION_VERIFY_GEAR1, DECISION_EVICT_STALE)

    d_pixel_evict = policy.evaluate(
        entry,
        FreshnessSignals(elapsed_seconds=0.0, pixel_delta_magnitude=0.80),
    )
    assert d_pixel_evict.decision == DECISION_EVICT_STALE

    d_focus_evict = policy.evaluate(
        entry,
        FreshnessSignals(elapsed_seconds=0.0, focus_transitions=4),
    )
    assert d_focus_evict.decision == DECISION_EVICT_STALE

    d_input_evict = policy.evaluate(
        entry,
        FreshnessSignals(elapsed_seconds=0.0, input_mutations=3),
    )
    assert d_input_evict.decision == DECISION_EVICT_STALE


@pytest.mark.parametrize("seat_count", [10, 50, 100, 250])
def test_read_share_compounding_across_seats(seat_count: int) -> None:
    """Cross-agent reuse and hit rate compound cleanly across N=10/50/100/250 seats."""
    ledger = ReadShareLedger()
    shared_key = "desktop:display0:tile:0:0"

    # Seat 0 populates the shared tile on epoch 1 (cold miss + write-back)
    ledger.record_lookup(
        agent_id="seat-0",
        cache_key=shared_key,
        hit=False,
        write_back=True,
        latency_ms=40.0,
        cost_usd=0.004,
        cold_baseline_latency_ms=40.0,
        cold_baseline_cost_usd=0.004,
        entry_version=1,
        current_version=1,
        bytes_served=4096,
        cold_baseline_bytes=4096,
    )

    # Seats 1..N-1 reuse the populated tile on epoch 1
    for i in range(1, seat_count):
        ledger.record_lookup(
            agent_id=f"seat-{i}",
            cache_key=shared_key,
            hit=True,
            latency_ms=1.0,
            cost_usd=0.0,
            cold_baseline_latency_ms=40.0,
            cold_baseline_cost_usd=0.004,
            entry_version=1,
            current_version=1,
            bytes_served=4096,
            cold_baseline_bytes=4096,
        )

    summary = ledger.summarize_scaling()
    assert summary.active_agents == seat_count
    assert summary.total_lookups == seat_count
    assert summary.hits == seat_count - 1
    assert summary.stale_read_faults == 0
    assert summary.coherency_verified is True
    assert summary.cross_agent_reuse_hits == seat_count - 1

    expected_hit_rate = (seat_count - 1) / seat_count
    assert summary.hit_rate_n == pytest.approx(expected_hit_rate, rel=1e-6)
    assert summary.cross_agent_reuse_ratio == pytest.approx(1.0, rel=1e-6)

    witness = ledger.to_witness_receipt()
    assert verify_witness_receipt(witness) is True


def test_read_share_monotonic_epoch_drift_and_stale_fault() -> None:
    """Stale reads increment fault count; inverted epoch versions fail closed."""
    ledger = ReadShareLedger()
    key = "desktop:display0:tile:1:1"

    ledger.record_lookup(
        agent_id="seat-0",
        cache_key=key,
        hit=False,
        write_back=True,
        latency_ms=40.0,
        entry_version=2,
        current_version=2,
    )
    stale_receipt = ledger.record_lookup(
        agent_id="seat-1",
        cache_key=key,
        hit=True,
        latency_ms=1.0,
        entry_version=1,
        current_version=2,
    )
    assert stale_receipt.stale_read_fault is True

    summary = ledger.summarize_scaling()
    assert summary.stale_read_faults == 1
    assert summary.coherency_verified is False

    with pytest.raises(ValueError, match="epoch version drift"):
        ledger.record_lookup(
            agent_id="seat-2",
            cache_key=key,
            hit=True,
            latency_ms=1.0,
            entry_version=5,
            current_version=2,
        )


def test_vt2_blood_packages_hygiene_and_syntax() -> None:
    """Verify VT-2 Pure-Blood S0 packages exist with no Rust #[test] or invented caps."""
    for pkg in _VT2_BLOOD_PACKAGES:
        pkg_dir = _REPO_ROOT / "fractalpus-native" / pkg
        assert (pkg_dir / "package.blood").is_file(), f"Missing package.blood in {pkg}"
        assert (pkg_dir / "src" / "main.blood").is_file(), f"Missing src/main.blood in {pkg}"
        for blood_file in pkg_dir.rglob("*.blood"):
            text = blood_file.read_text(encoding="utf-8")
            assert "#[test]" not in text, f"Rust #[test] found in {blood_file}"
            for banned in ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS"):
                assert banned not in text, f"Invented cap {banned} found in {blood_file}"
