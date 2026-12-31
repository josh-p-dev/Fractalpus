"""Behavioral tests for WG2 World-Fabric compounding cache primitives."""

from __future__ import annotations

import pytest

from fractalpus.world_fabric.dirty_tile_index import (
    DirtyTileIndex,
    SemanticTileDedupPipeline,
)
from fractalpus.world_fabric.freshness_decay import (
    DECISION_EVICT_STALE,
    DECISION_HIT_FRESH,
    CachedGroundingEntry,
    FreshnessBoundedGroundingCache,
    FreshnessPolicy,
    FreshnessSignals,
    HostedJevPerceptionReceipt,
    build_hosted_jev_receipt,
)
from fractalpus.world_fabric.read_share_metrics import (
    ReadShareLedger,
    emit_scaling_tier_receipts,
    verify_witness_receipt,
)


def _make_frame(
    width: int,
    height: int,
    *,
    channels: int = 4,
    fill: int = 0,
) -> bytearray:
    """Create a synthetic raw RGBA frame buffer filled with a uniform byte value."""
    return bytearray([fill & 0xFF]) * (width * height * channels)


def _paint_rect(
    buf: bytearray,
    width: int,
    x: int,
    y: int,
    w: int,
    h: int,
    *,
    channels: int = 4,
    value: int = 255,
) -> None:
    """Mutate a rectangular region in-place inside a raw RGBA frame buffer."""
    row_stride = width * channels
    paint = bytes([value & 0xFF]) * (w * channels)
    for row in range(y, y + h):
        offset = row * row_stride + x * channels
        buf[offset : offset + w * channels] = paint


class TestDirtyTileIndex:
    """Behavioral contracts for DirtyTileIndex and SemanticTileDedupPipeline."""

    def test_frame_version_increments_monotonically(self) -> None:
        index = DirtyTileIndex(tile_size=8)
        assert index.frame_version == 0

        f1 = _make_frame(16, 8, fill=10)
        r1 = index.update_frame(bytes(f1), 16, 8, channels=4, frame_id="f1")
        assert index.frame_version == r1.frame_version
        assert index.frame_version >= 1
        v1 = index.frame_version

        f2 = bytearray(f1)
        _paint_rect(f2, 16, 0, 0, 8, 8, value=99)
        r2 = index.update_frame(bytes(f2), 16, 8, channels=4, frame_id="f2")
        assert index.frame_version == r2.frame_version
        assert index.frame_version > v1

    def test_update_frame_invalidates_only_dirty_tile_boxes(self) -> None:
        index = DirtyTileIndex(tile_size=8)
        f1 = _make_frame(16, 8, fill=1)
        index.update_frame(bytes(f1), 16, 8, channels=4, frame_id="f1")

        # Box in tile (0, 0) and box in tile (1, 0)
        index.register_box("left_btn", (1, 1, 4, 4), source="uia", label="left")
        index.register_box("right_btn", (9, 1, 4, 4), source="uia", label="right")

        # Mutate only tile (0, 0)
        f2 = bytearray(f1)
        _paint_rect(f2, 16, 0, 0, 4, 4, value=200)
        diff = index.update_frame(bytes(f2), 16, 8, channels=4, frame_id="f2")

        assert (0, 0) in diff.dirty_tiles
        assert (1, 0) not in diff.dirty_tiles
        assert "left_btn" in diff.invalidated_box_ids
        assert "right_btn" not in diff.invalidated_box_ids
        assert diff.preserved_box_count == 1
        assert index.query_box("left_btn") is None
        assert index.query_box("right_btn") is not None

    def test_semantic_tile_dedup_cross_seat_read_share(self) -> None:
        pipeline = SemanticTileDedupPipeline(tile_size=8)
        f1 = _make_frame(16, 8, fill=5)
        pipeline.ingest_frame(bytes(f1), 16, 8, channels=4, frame_id="f1")

        # Seat A populates tiles (0, 0) and (1, 0) on frame 1.
        a0 = pipeline.resolve_tile("seat-a", 0, 0, label="header", now_ts=1.0)
        a1 = pipeline.resolve_tile("seat-a", 1, 0, label="sidebar", now_ts=1.0)
        assert a0.cache_hit is False
        assert a0.hosted_jev_invoked is True
        assert a1.cache_hit is False
        assert a1.hosted_jev_invoked is True

        # Frame 2 mutates only tile (0, 0).
        f2 = bytearray(f1)
        _paint_rect(f2, 16, 0, 0, 4, 4, value=250)
        pipeline.ingest_frame(bytes(f2), 16, 8, channels=4, frame_id="f2")

        # Seat B reads clean tile (1, 0) -> cross-agent HIT, no hosted Jev call.
        b_clean = pipeline.resolve_tile("seat-b", 1, 0, label="sidebar", now_ts=1.1)
        assert b_clean.cache_hit is True
        assert b_clean.cross_agent_reuse is True
        assert b_clean.hosted_jev_invoked is False
        assert b_clean.decision == DECISION_HIT_FRESH

        # Seat B reads dirty tile (0, 0) -> MISS, hosted Jev invoked.
        b_dirty = pipeline.resolve_tile("seat-b", 0, 0, label="header", now_ts=1.1)
        assert b_dirty.cache_hit is False
        assert b_dirty.cross_agent_reuse is False
        assert b_dirty.hosted_jev_invoked is True

    def test_export_and_apply_delta_roundtrip_exact_bytes(self) -> None:
        index = DirtyTileIndex(tile_size=8)
        base = _make_frame(16, 16, fill=12)
        index.update_frame(bytes(base), 16, 16, channels=4, frame_id="f1")

        updated = bytearray(base)
        _paint_rect(updated, 16, 8, 8, 8, 8, value=180)
        delta = index.export_delta(bytes(updated), 16, 16, channels=4)
        reconstructed = index.apply_delta(bytes(base), delta)

        assert reconstructed == bytes(updated)
        assert len(delta.changed_tiles) == 1


class TestFreshnessPolicyAndCache:
    """Behavioral contracts for FreshnessPolicy, cache pruning, and Jev honesty."""

    def test_monotonicity_across_elapsed_pixel_focus_and_input(self) -> None:
        policy = FreshnessPolicy(half_life_seconds=30.0)
        entry = CachedGroundingEntry(
            entry_id="e1", label="submit", base_confidence=0.95, source="jev", cached_at=0.0
        )

        # Elapsed time monotonicity
        prev = policy.evaluate(entry, FreshnessSignals(elapsed_seconds=0.0)).effective_confidence
        for elapsed in (1.0, 5.0, 15.0, 60.0, 300.0):
            cur = policy.evaluate(
                entry, FreshnessSignals(elapsed_seconds=elapsed)
            ).effective_confidence
            assert cur <= prev
            prev = cur

        # Pixel delta monotonicity
        prev = policy.evaluate(
            entry, FreshnessSignals(pixel_delta_magnitude=0.0, elapsed_seconds=0.0)
        ).effective_confidence
        for delta in (0.01, 0.05, 0.2, 0.5, 1.0):
            cur = policy.evaluate(
                entry, FreshnessSignals(pixel_delta_magnitude=delta, elapsed_seconds=0.0)
            ).effective_confidence
            assert cur <= prev
            prev = cur

        # Focus transitions monotonicity
        prev = policy.evaluate(
            entry, FreshnessSignals(focus_transitions=0, elapsed_seconds=0.0)
        ).effective_confidence
        for transitions in (1, 2, 3, 5):
            cur = policy.evaluate(
                entry, FreshnessSignals(focus_transitions=transitions, elapsed_seconds=0.0)
            ).effective_confidence
            assert cur <= prev
            prev = cur

        # Input mutations monotonicity
        prev = policy.evaluate(
            entry, FreshnessSignals(input_mutations=0, elapsed_seconds=0.0)
        ).effective_confidence
        for mutations in (1, 2, 3, 5):
            cur = policy.evaluate(
                entry, FreshnessSignals(input_mutations=mutations, elapsed_seconds=0.0)
            ).effective_confidence
            assert cur <= prev
            prev = cur

    def test_boundary_expiry_evicts_stale_entries(self) -> None:
        policy = FreshnessPolicy(
            half_life_seconds=10.0,
            verify_threshold=0.42,
            pixel_evict_threshold=0.45,
            focus_evict_threshold=3,
            input_evict_threshold=2,
        )
        entry = CachedGroundingEntry(
            entry_id="stale-box", label="ok", base_confidence=0.9, source="jev", cached_at=0.0
        )

        # Past half-life enough to drop below verify_threshold
        age_decision = policy.evaluate(entry, FreshnessSignals(elapsed_seconds=100.0))
        assert age_decision.decision == DECISION_EVICT_STALE

        # Pixel eviction threshold
        pixel_decision = policy.evaluate(
            entry, FreshnessSignals(pixel_delta_magnitude=0.5, elapsed_seconds=0.0)
        )
        assert pixel_decision.decision == DECISION_EVICT_STALE

        # Focus eviction threshold
        focus_decision = policy.evaluate(
            entry, FreshnessSignals(focus_transitions=3, elapsed_seconds=0.0)
        )
        assert focus_decision.decision == DECISION_EVICT_STALE

        # Input eviction threshold
        input_decision = policy.evaluate(
            entry, FreshnessSignals(input_mutations=2, elapsed_seconds=0.0)
        )
        assert input_decision.decision == DECISION_EVICT_STALE

    def test_prune_stale_removes_expired_and_returns_sorted_ids(self) -> None:
        policy = FreshnessPolicy(half_life_seconds=10.0, verify_threshold=0.42)
        cache = FreshnessBoundedGroundingCache(policy=policy)

        cache.put(
            CachedGroundingEntry(entry_id="z_old", label="z", base_confidence=0.9, cached_at=0.0)
        )
        cache.put(
            CachedGroundingEntry(entry_id="a_old", label="a", base_confidence=0.9, cached_at=0.0)
        )
        cache.put(
            CachedGroundingEntry(entry_id="fresh_one", label="f", base_confidence=0.95, cached_at=99.0)
        )

        pruned = cache.prune_stale(now_ts=100.0)
        assert pruned == ["a_old", "z_old"]
        assert cache.get_or_evaluate("a_old", now_ts=100.0) is None
        assert cache.get_or_evaluate("z_old", now_ts=100.0) is None
        fresh_decision = cache.get_or_evaluate("fresh_one", now_ts=100.0)
        assert fresh_decision is not None
        assert fresh_decision.decision == DECISION_HIT_FRESH

    def test_hosted_jev_perception_receipt_rejects_local_and_invalid_modes(self) -> None:
        with pytest.raises(ValueError, match="is_local"):
            HostedJevPerceptionReceipt(tile_key="0,0", frame_version=1, is_local=True)

        with pytest.raises(ValueError, match="execution_mode"):
            HostedJevPerceptionReceipt(
                tile_key="0,0", frame_version=1, execution_mode="local_cpu"
            )

        valid = build_hosted_jev_receipt(
            "0,0", 1, latency_ms=42.0, cost_usd=0.001, request_id="req-1"
        )
        assert valid.is_local is False
        assert valid.execution_mode == "hosted_api"
        assert len(valid.receipt_sha256) == 64


class TestReadShareLedger:
    """Behavioral contracts for ReadShareLedger, witness integrity, and scaling tiers."""

    def test_cross_seat_reuse_stale_fault_and_witness_integrity(self) -> None:
        ledger = ReadShareLedger()

        # Agent A misses and writes back version 2.
        r1 = ledger.record_lookup(
            "seat-a",
            "tile:1,0",
            hit=False,
            write_back=True,
            latency_ms=100.0,
            cost_usd=0.002,
            cold_baseline_latency_ms=100.0,
            cold_baseline_cost_usd=0.002,
            entry_version=2,
            current_version=2,
        )
        assert r1.cross_agent_reuse is False
        assert r1.stale_read_fault is False

        # Agent B hits fresh version 2 -> cross-agent reuse.
        r2 = ledger.record_lookup(
            "seat-b",
            "tile:1,0",
            hit=True,
            latency_ms=1.0,
            cost_usd=0.0,
            cold_baseline_latency_ms=100.0,
            cold_baseline_cost_usd=0.002,
            entry_version=2,
            current_version=2,
        )
        assert r2.cross_agent_reuse is True
        assert r2.stale_read_fault is False

        # Agent C reads stale entry_version=1 < current_version=2 -> stale read fault.
        r3 = ledger.record_lookup(
            "seat-c",
            "tile:1,0",
            hit=True,
            latency_ms=1.0,
            cost_usd=0.0,
            cold_baseline_latency_ms=100.0,
            cold_baseline_cost_usd=0.002,
            entry_version=1,
            current_version=2,
        )
        assert r3.stale_read_fault is True

        summary = ledger.summarize_scaling()
        assert summary.cross_agent_reuse_hits >= 1
        assert summary.stale_read_faults == 1
        assert summary.coherency_verified is False

        receipt = summary.to_witness_receipt()
        assert verify_witness_receipt(receipt) is True

        tampered = dict(receipt)
        tampered["plain_english_summary"] = "tampered"
        assert verify_witness_receipt(tampered) is False

    def test_record_invalidation_clears_populator_and_increments_counts(self) -> None:
        ledger = ReadShareLedger()
        ledger.record_lookup(
            "seat-a",
            "tile:0,0",
            hit=False,
            write_back=True,
            latency_ms=50.0,
            entry_version=1,
            current_version=1,
        )
        ledger.record_invalidation("tile:0,0", reason="dirty_tile")
        ledger.record_invalidation("tile:0,0", reason="dirty_tile")
        ledger.record_invalidation("tile:1,0", reason="ttl_expired")

        counts = ledger.snapshot_invalidation_counts()
        assert counts == {"dirty_tile": 2, "ttl_expired": 1}

        # After invalidation clears populator attribution, a subsequent hit by seat-b
        # must not credit seat-a as populator.
        after = ledger.record_lookup(
            "seat-b",
            "tile:0,0",
            hit=True,
            latency_ms=1.0,
            entry_version=2,
            current_version=2,
        )
        assert after.populator_agent_id is None
        assert after.cross_agent_reuse is False

    def test_emit_scaling_tier_receipts_monotonic_and_coherent(self) -> None:
        tier1 = ReadShareLedger()
        tier1.record_lookup("a1", "k1", hit=False, write_back=True, latency_ms=100.0)

        tier2 = ReadShareLedger()
        tier2.record_lookup("a1", "k1", hit=False, write_back=True, latency_ms=100.0)
        tier2.record_lookup("a2", "k1", hit=True, latency_ms=1.0, entry_version=1, current_version=1)

        tier4 = ReadShareLedger()
        tier4.record_lookup("a1", "k1", hit=False, write_back=True, latency_ms=100.0)
        for seat in ("a2", "a3", "a4"):
            tier4.record_lookup(
                seat, "k1", hit=True, latency_ms=1.0, entry_version=1, current_version=1
            )

        bundle = emit_scaling_tier_receipts({1: tier1, 2: tier2, 4: tier4})
        assert bundle["seat_counts"] == [1, 2, 4]
        assert bundle["monotonic_reuse"] is True
        assert bundle["all_tiers_coherent"] is True
        assert verify_witness_receipt(bundle) is True
