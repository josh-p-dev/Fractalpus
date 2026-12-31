"""Behavioral tests for world_fabric dirty_tile_index and freshness_decay hardening."""

from __future__ import annotations

import itertools
import math

import pytest

from fractalpus.world_fabric.dirty_tile_index import (
    DirtyTileIndex,
)
from fractalpus.world_fabric.freshness_decay import (
    DECISION_EVICT_STALE,
    DECISION_HIT_FRESH,
    DECISION_VERIFY_GEAR1,
    CachedGroundingEntry,
    FreshnessPolicy,
    FreshnessSignals,
    compute_region_pixel_delta,
    decay_entries,
)


def _make_frame(width: int, height: int, fill: int = 0, channels: int = 4) -> bytes:
    return bytes([fill]) * (width * height * channels)


def _paint_rect(
    buf: bytearray,
    width: int,
    x: int,
    y: int,
    w: int,
    h: int,
    fill: int,
    channels: int = 4,
) -> None:
    stride = width * channels
    for row in range(y, y + h):
        start = row * stride + x * channels
        end = start + w * channels
        buf[start:end] = bytes([fill]) * (w * channels)


class TestDirtyTileIndexHardening:
    def test_valid_frame_diff_and_box_invalidation(self) -> None:
        idx = DirtyTileIndex(tile_size=16)
        frame1 = _make_frame(32, 32, fill=10)
        res1 = idx.update_frame(frame1, 32, 32, frame_id="f1")
        assert res1.total_tiles == 4
        assert len(res1.dirty_tiles) == 4
        assert res1.clean_tiles_count == 0

        idx.register_box("b_tl", (2, 2, 8, 8), source="jev", confidence=0.95)
        idx.register_box("b_br", (20, 20, 8, 8), source="uia", confidence=0.9)

        # Mutate only top-left tile (0, 0)
        frame2 = bytearray(frame1)
        _paint_rect(frame2, 32, 0, 0, 8, 8, fill=200)
        res2 = idx.update_frame(bytes(frame2), 32, 32, frame_id="f2")

        assert res2.dirty_tiles == ((0, 0),)
        assert res2.clean_tiles_count == 3
        assert res2.invalidated_box_ids == ("b_tl",)
        assert res2.preserved_box_count == 1
        assert idx.query_box("b_tl") is None
        assert idx.query_box("b_br") is not None

    @pytest.mark.parametrize("bad_conf", [-0.01, 1.01, float("nan"), float("inf"), float("-inf"), True])
    def test_register_box_rejects_invalid_confidence(self, bad_conf: float) -> None:
        idx = DirtyTileIndex(tile_size=16)
        with pytest.raises((ValueError, TypeError), match="confidence"):
            idx.register_box("b1", (0, 0, 10, 10), confidence=bad_conf)

    def test_delta_export_and_apply_roundtrip(self) -> None:
        idx = DirtyTileIndex(tile_size=16)
        base = _make_frame(32, 32, fill=5)
        idx.update_frame(base, 32, 32)

        updated = bytearray(base)
        _paint_rect(updated, 32, 16, 0, 8, 8, fill=255)
        delta = idx.export_delta(bytes(updated), 32, 32)
        assert len(delta.changed_tiles) == 1
        assert delta.changed_tiles[0].tile_col == 1
        assert delta.changed_tiles[0].tile_row == 0

        reconstructed = idx.apply_delta(base, delta)
        assert reconstructed == bytes(updated)

    def test_invalidate_region_strict_overlap(self) -> None:
        idx = DirtyTileIndex(tile_size=16)
        idx.register_box("a", (0, 0, 10, 10))
        idx.register_box("b", (10, 0, 10, 10))  # edge-touching only
        res = idx.invalidate_region(0, 0, 10, 10, reason="click")
        assert res.invalidated_box_ids == ("a",)
        assert res.remaining_box_count == 1
        assert idx.query_box("b") is not None


class TestFreshnessDecayHardening:
    @pytest.mark.parametrize(
        "bad_val",
        [0.0, -1.0, float("nan"), float("inf"), float("-inf"), True],
    )
    def test_policy_rejects_invalid_half_life(self, bad_val: float) -> None:
        with pytest.raises((ValueError, TypeError), match="half_life_seconds"):
            FreshnessPolicy(half_life_seconds=bad_val)

    @pytest.mark.parametrize(
        "bad_val",
        [-0.1, float("nan"), float("inf"), float("-inf"), True],
    )
    def test_policy_rejects_invalid_decay_rates(self, bad_val: float) -> None:
        with pytest.raises((ValueError, TypeError), match="pixel_decay_rate"):
            FreshnessPolicy(pixel_decay_rate=bad_val)
        with pytest.raises((ValueError, TypeError), match="focus_decay_rate"):
            FreshnessPolicy(focus_decay_rate=bad_val)
        with pytest.raises((ValueError, TypeError), match="input_decay_rate"):
            FreshnessPolicy(input_decay_rate=bad_val)

    @pytest.mark.parametrize(
        "bad_ts",
        [-1.0, float("nan"), float("inf"), float("-inf"), True],
    )
    def test_entry_rejects_invalid_cached_at(self, bad_ts: float) -> None:
        with pytest.raises((ValueError, TypeError), match="cached_at"):
            CachedGroundingEntry(
                entry_id="e1",
                label="ok",
                base_confidence=0.9,
                cached_at=bad_ts,
            )

    @pytest.mark.parametrize(
        "bad_elapsed",
        [-0.001, float("nan"), float("inf"), float("-inf"), True],
    )
    def test_signals_reject_invalid_elapsed_seconds(self, bad_elapsed: float) -> None:
        with pytest.raises((ValueError, TypeError), match="elapsed_seconds"):
            FreshnessSignals(elapsed_seconds=bad_elapsed)

    @pytest.mark.parametrize(
        "bad_now",
        [-5.0, float("nan"), float("inf"), float("-inf"), True],
    )
    def test_evaluate_rejects_invalid_now_ts(self, bad_now: float) -> None:
        policy = FreshnessPolicy()
        entry = CachedGroundingEntry("e1", "btn", 0.95, cached_at=10.0)
        with pytest.raises((ValueError, TypeError), match="now_ts"):
            policy.evaluate(entry, now_ts=bad_now)

    def test_evaluate_rejects_now_ts_before_cached_at(self) -> None:
        policy = FreshnessPolicy()
        entry = CachedGroundingEntry("e1", "btn", 0.95, cached_at=100.0)
        with pytest.raises((ValueError, TypeError), match="now_ts"):
            policy.evaluate(entry, now_ts=99.5)

    def test_monotonic_decay_across_time_deltas(self) -> None:
        policy = FreshnessPolicy(half_life_seconds=20.0)
        entry = CachedGroundingEntry("e1", "submit", 1.0, source="jev", cached_at=0.0)
        deltas = [0.0, 1.0, 5.0, 10.0, 20.0, 40.0, 100.0]
        confs = [
            policy.evaluate(entry, FreshnessSignals(elapsed_seconds=dt)).effective_confidence
            for dt in deltas
        ]
        assert all(math.isfinite(c) for c in confs)
        for prev, curr in itertools.pairwise(confs):
            assert curr <= prev

        # Exactly one half-life should halve confidence
        d_hl = policy.evaluate(entry, FreshnessSignals(elapsed_seconds=20.0))
        assert math.isclose(d_hl.age_factor, 0.5, rel_tol=1e-9)
        assert math.isclose(d_hl.effective_confidence, 0.5, rel_tol=1e-9)

    def test_three_outcome_decisions_and_batch_decay(self) -> None:
        policy = FreshnessPolicy()
        e_fresh = CachedGroundingEntry("fresh", "a", 0.95, source="jev", cached_at=0.0)
        e_verify = CachedGroundingEntry("verify", "b", 0.95, source="jev", cached_at=0.0)
        e_evict = CachedGroundingEntry("evict", "c", 0.95, source="jev", cached_at=0.0)

        signals = {
            "fresh": FreshnessSignals(elapsed_seconds=0.0, pixel_delta_magnitude=0.0),
            "verify": FreshnessSignals(elapsed_seconds=1.0, pixel_delta_magnitude=0.05),
            "evict": FreshnessSignals(elapsed_seconds=1.0, pixel_delta_magnitude=0.8),
        }
        batch = decay_entries([e_fresh, e_verify, e_evict], signals, policy=policy)
        assert batch.total == 3
        by_id = {d.entry_id: d.decision for d in batch.decisions}
        assert by_id["fresh"] == DECISION_HIT_FRESH
        assert by_id["verify"] == DECISION_VERIFY_GEAR1
        assert by_id["evict"] == DECISION_EVICT_STALE

    def test_compute_region_pixel_delta_edges(self) -> None:
        assert compute_region_pixel_delta(b"", b"") == 0.0
        assert compute_region_pixel_delta(b"", b"x") == 1.0
        assert compute_region_pixel_delta(b"abcd", b"abcd") == 0.0
        assert math.isclose(compute_region_pixel_delta(b"abcd", b"abxy"), 0.5)
