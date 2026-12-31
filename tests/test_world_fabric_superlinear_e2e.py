"""Behavioral E2E tests for World-Fabric superlinear read-share across N=10/50/100 seats."""

from __future__ import annotations

import concurrent.futures
import math

import pytest

from fractalpus.world_fabric.dirty_tile_index import DirtyTileIndex
from fractalpus.world_fabric.freshness_decay import (
    DECISION_EVICT_STALE,
    DECISION_HIT_FRESH,
    DECISION_VERIFY_GEAR1,
    CachedGroundingEntry,
    FreshnessBoundedGroundingCache,
    FreshnessPolicy,
    FreshnessSignals,
)
from fractalpus.world_fabric.read_share_metrics import (
    ReadShareLedger,
    emit_scaling_tier_receipts,
    verify_witness_receipt,
)


def _make_frame(width: int, height: int, *, channels: int = 4, fill: int = 0x20) -> bytearray:
    """Create a deterministic solid raw frame buffer."""
    return bytearray([fill]) * (width * height * channels)


def _paint_rect(
    buf: bytearray,
    width: int,
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    channels: int = 4,
    value: int = 0xEE,
) -> None:
    """Paint a rectangle in-place into a raw frame buffer."""
    row_stride = width * channels
    row_bytes = bytes([value]) * (w * channels)
    for row in range(y, y + h):
        offset = row * row_stride + x * channels
        buf[offset : offset + w * channels] = row_bytes


def _run_concurrent_tier(
    seat_count: int,
    *,
    width: int = 256,
    height: int = 256,
    tile_size: int = 64,
    channels: int = 4,
) -> tuple[ReadShareLedger, DirtyTileIndex, FreshnessBoundedGroundingCache]:
    """Run a real multi-threaded N-seat read-share pass over shared World-Fabric state."""
    index = DirtyTileIndex(tile_size=tile_size)
    policy = FreshnessPolicy(half_life_seconds=30.0)
    cache = FreshnessBoundedGroundingCache(policy=policy)
    ledger = ReadShareLedger()

    frame = _make_frame(width, height, channels=channels, fill=0x10)
    diff = index.update_frame(bytes(frame), width, height, channels=channels, frame_version=1)
    assert diff.frame_version == 1

    # Seed one box per tile across the 4x4 grid.
    keys: list[str] = []
    cols = width // tile_size
    rows = height // tile_size
    for row in range(rows):
        for col in range(cols):
            box_id = f"tile_{col}_{row}"
            x0, y0 = col * tile_size + 4, row * tile_size + 4
            index.register_box(
                box_id,
                (x0, y0, tile_size - 8, tile_size - 8),
                source="jev",
                label=f"Control {col},{row}",
                confidence=0.98,
            )
            cache.put(
                CachedGroundingEntry(
                    entry_id=box_id,
                    label=f"Control {col},{row}",
                    base_confidence=0.98,
                    source="jev",
                    cached_at=0.0,
                )
            )
            keys.append(box_id)

    # First writer populates the ledger baseline for each key (cold miss + write-back).
    for key in keys:
        ledger.record_lookup(
            "seat-0",
            key,
            hit=False,
            write_back=True,
            latency_ms=42.0,
            cost_usd=0.004,
            cold_baseline_latency_ms=42.0,
            cold_baseline_cost_usd=0.004,
            entry_version=1,
            current_version=1,
            bytes_served=4096,
            cold_baseline_bytes=4096,
        )

    def _reader_task(seat_idx: int) -> None:
        agent_id = f"seat-{seat_idx}"
        for key in keys:
            box = index.query_box(key)
            decision = cache.get_or_evaluate(key, now_ts=1.0)
            is_fresh_hit = (
                box is not None
                and decision is not None
                and decision.decision == DECISION_HIT_FRESH
            )
            ledger.record_lookup(
                agent_id,
                key,
                hit=is_fresh_hit,
                write_back=not is_fresh_hit,
                latency_ms=0.5 if is_fresh_hit else 42.0,
                cost_usd=0.0 if is_fresh_hit else 0.004,
                cold_baseline_latency_ms=42.0,
                cold_baseline_cost_usd=0.004,
                entry_version=box.frame_version if box is not None else 1,
                current_version=1,
                bytes_served=128 if is_fresh_hit else 4096,
                cold_baseline_bytes=4096,
            )

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(seat_count, 32)) as pool:
        futures = [pool.submit(_reader_task, idx) for idx in range(1, seat_count)]
        for fut in futures:
            fut.result()

    return ledger, index, cache


def test_superlinear_read_share_scaling_n10_n50_n100() -> None:
    """Read-share hit ratio, cross-agent reuse, and lift scale superlinearly across N=10/50/100."""
    tier_ledgers: dict[int, ReadShareLedger] = {}
    for seats in (10, 50, 100):
        ledger, _index, _cache = _run_concurrent_tier(seats)
        tier_ledgers[seats] = ledger

    bundle = emit_scaling_tier_receipts(tier_ledgers, verification_level="unit_verified")
    assert verify_witness_receipt(bundle) is True
    assert bundle["seat_counts"] == [10, 50, 100]
    assert bundle["monotonic_reuse"] is True
    assert bundle["superlinear_lift"] is True
    assert bundle["all_tiers_coherent"] is True

    s10 = tier_ledgers[10].summarize_scaling()
    s50 = tier_ledgers[50].summarize_scaling()
    s100 = tier_ledgers[100].summarize_scaling()

    assert s10.coherency_verified is True
    assert s50.coherency_verified is True
    assert s100.coherency_verified is True

    # Each seat reads 16 keys; seat-0 misses 16, seats 1..N-1 hit all 16.
    assert math.isclose(s10.hit_rate_n, 9 / 10, rel_tol=1e-6)
    assert math.isclose(s50.hit_rate_n, 49 / 50, rel_tol=1e-6)
    assert math.isclose(s100.hit_rate_n, 99 / 100, rel_tol=1e-6)
    assert s10.hit_rate_n < s50.hit_rate_n < s100.hit_rate_n
    assert s10.cross_agent_reuse_hits < s50.cross_agent_reuse_hits < s100.cross_agent_reuse_hits
    assert s10.cross_agent_reuse_ratio == pytest.approx(1.0)
    assert s50.cross_agent_reuse_ratio == pytest.approx(1.0)
    assert s100.cross_agent_reuse_ratio == pytest.approx(1.0)
    assert s100.latency_reduction_pct > s50.latency_reduction_pct > s10.latency_reduction_pct


def test_dirty_tile_invalidation_propagation_and_delta_roundtrip() -> None:
    """Mutating a single tile invalidates only its box and roundtrips cleanly via delta."""
    width, height, tile_size, channels = 128, 128, 64, 4
    index = DirtyTileIndex(tile_size=tile_size)

    frame_v1 = _make_frame(width, height, channels=channels, fill=0x11)
    diff1 = index.update_frame(bytes(frame_v1), width, height, channels=channels, frame_version=1)
    assert diff1.total_tiles == 4
    assert len(diff1.dirty_tiles) == 4

    index.register_box("b00", (8, 8, 24, 24), source="uia", label="TopLeft")
    index.register_box("b10", (72, 8, 24, 24), source="jev", label="TopRight")
    index.register_box("b01", (8, 72, 24, 24), source="som", label="BottomLeft")
    index.register_box("b11", (72, 72, 24, 24), source="jev", label="BottomRight")

    frame_v2 = bytearray(frame_v1)
    _paint_rect(frame_v2, width, 10, 10, 16, 16, channels=channels, value=0xCC)

    delta = index.export_delta(bytes(frame_v2), width, height, channels=channels)
    assert len(delta.changed_tiles) == 1
    assert delta.changed_tiles[0].tile_col == 0
    assert delta.changed_tiles[0].tile_row == 0

    reconstructed = index.apply_delta(bytes(frame_v1), delta)
    assert reconstructed == bytes(frame_v2)

    diff2 = index.update_frame(bytes(frame_v2), width, height, channels=channels, frame_version=2)
    assert diff2.dirty_tiles == ((0, 0),)
    assert diff2.clean_tiles_count == 3
    assert diff2.invalidated_box_ids == ("b00",)
    assert diff2.preserved_box_count == 3
    assert index.query_box("b00") is None
    assert index.query_box("b10") is not None
    assert index.query_box("b01") is not None
    assert index.query_box("b11") is not None

    with pytest.raises(ValueError, match="stale frame_version regression"):
        index.update_frame(bytes(frame_v2), width, height, channels=channels, frame_version=1)


def test_freshness_decay_expiry_boundaries() -> None:
    """FreshnessPolicy transitions deterministically from hit_fresh -> verify_gear1 -> evict_stale."""
    policy = FreshnessPolicy(
        half_life_seconds=30.0,
        fresh_threshold=0.78,
        verify_threshold=0.42,
        pixel_verify_threshold=0.02,
        pixel_evict_threshold=0.45,
        focus_evict_threshold=3,
        input_evict_threshold=2,
    )
    entry = CachedGroundingEntry(
        entry_id="btn-save",
        label="Save",
        base_confidence=0.98,
        source="jev",
        cached_at=100.0,
    )

    # Fresh at t=100.0 with no perturbations.
    fresh = policy.evaluate(entry, FreshnessSignals(), now_ts=100.0)
    assert fresh.decision == DECISION_HIT_FRESH
    assert fresh.effective_confidence == pytest.approx(0.98, rel=1e-6)

    # Verify gear1 after 15 seconds (0.98 * 0.5**0.5 ~= 0.693, between 0.42 and 0.78).
    verify = policy.evaluate(entry, FreshnessSignals(), now_ts=115.0)
    assert verify.decision == DECISION_VERIFY_GEAR1
    assert 0.42 <= verify.effective_confidence < 0.78

    # Evicted after 45 seconds (0.98 * 0.5**1.5 ~= 0.346 < 0.42).
    evicted_age = policy.evaluate(entry, FreshnessSignals(), now_ts=145.0)
    assert evicted_age.decision == DECISION_EVICT_STALE
    assert "below_verify_threshold" in evicted_age.reason

    # Evicted immediately on pixel delta threshold, focus transitions, or input mutations.
    assert (
        policy.evaluate(entry, FreshnessSignals(pixel_delta_magnitude=0.45), now_ts=100.0).decision
        == DECISION_EVICT_STALE
    )
    assert (
        policy.evaluate(entry, FreshnessSignals(focus_transitions=3), now_ts=100.0).decision
        == DECISION_EVICT_STALE
    )
    assert (
        policy.evaluate(entry, FreshnessSignals(input_mutations=2), now_ts=100.0).decision
        == DECISION_EVICT_STALE
    )


def test_stale_epoch_read_fault_and_drift_rejection() -> None:
    """ReadShareLedger flags stale hits and rejects future entry_version drift."""
    ledger = ReadShareLedger()
    ledger.record_lookup(
        "seat-0",
        "k1",
        hit=False,
        write_back=True,
        latency_ms=10.0,
        entry_version=1,
        current_version=1,
    )
    stale_receipt = ledger.record_lookup(
        "seat-1",
        "k1",
        hit=True,
        latency_ms=0.5,
        entry_version=1,
        current_version=2,
    )
    assert stale_receipt.stale_read_fault is True
    assert stale_receipt.cross_agent_reuse is False

    summary = ledger.summarize_scaling()
    assert summary.stale_read_faults == 1
    assert summary.coherency_verified is False

    with pytest.raises(ValueError, match="epoch version drift"):
        ledger.record_lookup(
            "seat-2",
            "k1",
            hit=True,
            latency_ms=0.5,
            entry_version=5,
            current_version=2,
        )
