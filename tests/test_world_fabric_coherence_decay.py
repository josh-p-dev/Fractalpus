"""Behavioral coherence and fail-closed validation tests for World-Fabric."""

from __future__ import annotations

import math

import pytest

from fractalpus.world_fabric.dirty_tile_index import (
    DirtyTileIndex,
    FrameDelta,
    GroundingBox,
    TileDeltaPayload,
)
from fractalpus.world_fabric.freshness_decay import (
    DECISION_EVICT_STALE,
    DECISION_HIT_FRESH,
    CachedGroundingEntry,
    FreshnessPolicy,
    FreshnessSignals,
    decay_entries,
)


def _blank_frame(width: int = 32, height: int = 32, channels: int = 4, fill: int = 0) -> bytes:
    return bytes([fill]) * (width * height * channels)


def test_freshness_policy_rejects_non_finite_and_negative_parameters() -> None:
    for bad in (-1.0, 0.0, math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            FreshnessPolicy(half_life_seconds=bad)

    for bad in (-0.1, math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            FreshnessPolicy(pixel_decay_rate=bad)
        with pytest.raises(ValueError):
            FreshnessPolicy(focus_decay_rate=bad)
        with pytest.raises(ValueError):
            FreshnessPolicy(input_decay_rate=bad)

    for bad in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            FreshnessPolicy(fresh_threshold=bad)
        with pytest.raises(ValueError):
            FreshnessPolicy(verify_threshold=bad)
        with pytest.raises(ValueError):
            FreshnessPolicy(default_source_weight=bad)
        with pytest.raises(ValueError):
            FreshnessPolicy(source_weights={"jev": bad})

    with pytest.raises(ValueError):
        FreshnessPolicy(focus_evict_threshold=-1)
    with pytest.raises(ValueError):
        FreshnessPolicy(input_evict_threshold=-1)
    with pytest.raises(TypeError):
        FreshnessPolicy(half_life_seconds=True)  # type: ignore[arg-type]


def test_freshness_policy_rejects_inverted_thresholds() -> None:
    with pytest.raises(ValueError):
        FreshnessPolicy(fresh_threshold=0.4, verify_threshold=0.8)
    with pytest.raises(ValueError):
        FreshnessPolicy(pixel_evict_threshold=0.1, pixel_verify_threshold=0.5)


def test_entry_and_signals_reject_bad_timestamps_and_non_finite_values() -> None:
    for bad in (-5.0, math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            CachedGroundingEntry("e1", "btn", 0.9, cached_at=bad)
        with pytest.raises(ValueError):
            FreshnessSignals(elapsed_seconds=bad)

    for bad in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            CachedGroundingEntry("e1", "btn", bad)
        with pytest.raises(ValueError):
            FreshnessSignals(pixel_delta_magnitude=bad)

    with pytest.raises(ValueError):
        FreshnessSignals(focus_transitions=-1)
    with pytest.raises(ValueError):
        FreshnessSignals(input_mutations=-2)
    with pytest.raises(TypeError):
        FreshnessSignals(focus_transitions=True)  # type: ignore[arg-type]


def test_evaluate_rejects_now_ts_regression_before_cached_at() -> None:
    policy = FreshnessPolicy()
    entry = CachedGroundingEntry("e1", "submit", 0.95, cached_at=100.0)
    with pytest.raises(ValueError):
        policy.evaluate(entry, now_ts=99.9)


def test_monotonic_freshness_decay_and_batch_coherence() -> None:
    policy = FreshnessPolicy(half_life_seconds=20.0)
    entry = CachedGroundingEntry("e1", "save_btn", 0.98, source="jev", cached_at=10.0)

    confs = [
        policy.evaluate(entry, now_ts=10.0 + dt).effective_confidence
        for dt in (0.0, 5.0, 15.0, 20.0, 60.0)
    ]
    assert confs == sorted(confs, reverse=True)
    assert confs[0] > confs[-1]

    fresh_res = policy.evaluate(entry, now_ts=10.0)
    assert fresh_res.decision == DECISION_HIT_FRESH

    stale_res = policy.evaluate(entry, now_ts=200.0)
    assert stale_res.decision == DECISION_EVICT_STALE

    batch = decay_entries(
        [entry, CachedGroundingEntry("e2", "cancel_btn", 0.98, source="jev", cached_at=100.0)],
        signals_by_id={
            "e1": FreshnessSignals(elapsed_seconds=200.0),
            "e2": FreshnessSignals(elapsed_seconds=0.0),
        },
        policy=policy,
    )
    assert batch.total == 2
    assert len(batch.fresh) == 1
    assert len(batch.evicted) == 1


def test_dirty_tile_index_rejects_stale_epoch_regression() -> None:
    idx = DirtyTileIndex(tile_size=16)
    f0 = _blank_frame(32, 32)
    r1 = idx.update_frame(f0, 32, 32, frame_version=5)
    assert r1.frame_version == 5

    # Equal and smaller explicit versions must fail closed
    with pytest.raises(ValueError):
        idx.update_frame(f0, 32, 32, frame_version=5)
    with pytest.raises(ValueError):
        idx.update_frame(f0, 32, 32, frame_version=3)
    with pytest.raises(ValueError):
        idx.update_frame(f0, 32, 32, frame_version=0)
    with pytest.raises(ValueError):
        idx.update_frame(f0, 32, 32, frame_version=-1)
    with pytest.raises(ValueError):
        idx.update_frame(f0, 32, 32, frame_version=True)  # type: ignore[arg-type]

    # Strictly greater explicit version advances cleanly
    r2 = idx.update_frame(f0, 32, 32, frame_version=8)
    assert r2.frame_version == 8


def test_dirty_tile_index_rejects_invalid_bounds_and_grounding_box() -> None:
    idx = DirtyTileIndex(tile_size=16)

    with pytest.raises(ValueError):
        idx.register_box("neg_x", (-1, 0, 10, 10))
    with pytest.raises(ValueError):
        idx.register_box("neg_y", (0, -2, 10, 10))
    with pytest.raises(ValueError):
        idx.register_box("zero_w", (0, 0, 0, 10))
    with pytest.raises(ValueError):
        idx.query_box(point=(-1, 5))
    with pytest.raises(ValueError):
        idx.query_box(point=(5, -1))
    with pytest.raises(ValueError):
        idx.invalidate_region(-1, 0, 10, 10)

    with pytest.raises(ValueError):
        GroundingBox("", (0, 0, 10, 10))
    with pytest.raises(ValueError):
        GroundingBox("b1", (-5, 0, 10, 10))
    with pytest.raises(ValueError):
        GroundingBox("b1", (0, 0, 10, 10), confidence=math.nan)
    with pytest.raises(ValueError):
        GroundingBox("b1", (0, 0, 10, 10), frame_version=-1)


def test_dirty_tile_export_and_apply_delta_reject_oob_tiles() -> None:
    idx = DirtyTileIndex(tile_size=16)
    frame = _blank_frame(32, 32)
    idx.update_frame(frame, 32, 32)

    for bad_tile in ((-1, 0), (0, -1), (2, 0), (0, 2)):
        with pytest.raises(ValueError):
            idx.export_delta(frame, 32, 32, dirty_tiles=(bad_tile,))

    bad_delta = FrameDelta(
        frame_version=1,
        width=32,
        height=32,
        channels=4,
        tile_size=16,
        total_tiles=4,
        changed_tiles=(
            TileDeltaPayload(
                tile_col=5,
                tile_row=0,
                digest="deadbeef",
                compressed_bytes=b"",
                raw_size=0,
            ),
        ),
    )
    with pytest.raises(ValueError):
        idx.apply_delta(frame, bad_delta)

    neg_ver_delta = FrameDelta(
        frame_version=-1,
        width=32,
        height=32,
        channels=4,
        tile_size=16,
        total_tiles=4,
        changed_tiles=(),
    )
    with pytest.raises(ValueError):
        idx.apply_delta(frame, neg_ver_delta)
