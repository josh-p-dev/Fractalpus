"""Behavioral tests for World-Fabric dirty-tile delta compression, freshness decay, and read-share metrics."""

from __future__ import annotations

import importlib
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from fractalpus.world_fabric.dirty_tile_index import (
    DirtyTileIndex,
    FrameDelta,
    TileDeltaPayload,
)
from fractalpus.world_fabric.freshness_decay import (
    CachedGroundingEntry,
    FreshnessPolicy,
    FreshnessSignals,
)
from fractalpus.world_fabric.read_share_metrics import (
    ReadShareLedger,
    verify_witness_receipt,
)


def _make_frame(width: int, height: int, channels: int = 4, fill: int = 0) -> bytearray:
    return bytearray([fill]) * (width * height * channels)


def test_delta_export_and_roundtrip_only_changed_tiles() -> None:
    width, height, channels, tile_size = 128, 128, 4, 32
    idx = DirtyTileIndex(tile_size=tile_size)

    frame0 = _make_frame(width, height, channels, fill=17)
    diff0 = idx.update_frame(frame0, width, height, channels=channels, frame_id="f0")
    assert diff0.total_tiles == 16
    assert len(diff0.dirty_tiles) == 16

    # Modify a single 8x8 patch inside tile (2, 1) only.
    frame1 = bytearray(frame0)
    row_stride = width * channels
    for y in range(40, 48):
        for x in range(72, 80):
            offset = y * row_stride + x * channels
            frame1[offset : offset + channels] = b"\xfa\x10\x20\xff"

    diff1 = idx.update_frame(frame1, width, height, channels=channels, frame_id="f1")
    assert diff1.dirty_tiles == ((2, 1),)
    assert diff1.clean_tiles_count == 15

    delta = idx.export_delta(frame1, width, height, channels=channels, dirty_tiles=diff1.dirty_tiles)
    assert isinstance(delta, FrameDelta)
    assert delta.total_tiles == 16
    assert len(delta.changed_tiles) == 1
    tile = delta.changed_tiles[0]
    assert isinstance(tile, TileDeltaPayload)
    assert (tile.tile_col, tile.tile_row) == (2, 1)
    assert delta.compressed_size < delta.raw_changed_size
    assert delta.compressed_size < len(frame1) // 16

    reconstructed = idx.apply_delta(frame0, delta)
    assert reconstructed == bytes(frame1)


def test_apply_delta_fails_closed_on_tampered_digest_or_size() -> None:
    width, height, channels, tile_size = 64, 64, 4, 32
    idx = DirtyTileIndex(tile_size=tile_size)
    base = _make_frame(width, height, channels, fill=1)
    idx.update_frame(base, width, height, channels=channels)

    updated = bytearray(base)
    updated[0:4] = b"\xff\x00\x00\xff"
    delta = idx.export_delta(updated, width, height, channels=channels)
    assert len(delta.changed_tiles) == 1

    bad_tile = TileDeltaPayload(
        tile_col=delta.changed_tiles[0].tile_col,
        tile_row=delta.changed_tiles[0].tile_row,
        digest="0" * 32,
        compressed_bytes=delta.changed_tiles[0].compressed_bytes,
        raw_size=delta.changed_tiles[0].raw_size,
    )
    bad_delta = FrameDelta(
        frame_version=delta.frame_version,
        width=delta.width,
        height=delta.height,
        channels=delta.channels,
        tile_size=delta.tile_size,
        total_tiles=delta.total_tiles,
        changed_tiles=(bad_tile,),
    )
    with pytest.raises(ValueError, match="digest mismatch"):
        idx.apply_delta(base, bad_delta)


def test_freshness_decay_monotonic_and_clean_import(monkeypatch: pytest.MonkeyPatch) -> None:
    # Simulate scripts package unavailable on sys.path.
    monkeypatch.setitem(sys.modules, "scripts.config_loader", None)
    mod = importlib.reload(sys.modules["fractalpus.world_fabric.freshness_decay"])
    assert mod.MODEL_SLUG_JEV_1_16_0

    policy = FreshnessPolicy(half_life_seconds=30.0)
    entry = CachedGroundingEntry(
        entry_id="btn-save",
        label="Save",
        base_confidence=0.98,
        source="jev",
        cached_at=0.0,
    )

    ages = [0.0, 5.0, 15.0, 30.0, 60.0, 120.0]
    age_confs = [
        policy.evaluate(entry, FreshnessSignals(elapsed_seconds=a)).effective_confidence
        for a in ages
    ]
    assert all(age_confs[i] >= age_confs[i + 1] for i in range(len(age_confs) - 1))
    assert age_confs[0] > age_confs[-1]

    deltas = [0.0, 0.05, 0.15, 0.30, 0.50, 0.90]
    delta_confs = [
        policy.evaluate(
            entry,
            FreshnessSignals(elapsed_seconds=1.0, pixel_delta_magnitude=d),
        ).effective_confidence
        for d in deltas
    ]
    assert all(delta_confs[i] >= delta_confs[i + 1] for i in range(len(delta_confs) - 1))
    assert delta_confs[0] > delta_confs[-1]


def test_read_share_ledger_100_plus_agents_and_witness_tamper_detection() -> None:
    ledger = ReadShareLedger()
    key = "frame:tile:2,1"
    cold_bytes = 4096
    hit_bytes = 256

    # Populator miss + write-back.
    ledger.record_lookup(
        "agent-000",
        key,
        hit=False,
        latency_ms=42.0,
        cost_usd=0.01,
        cold_baseline_latency_ms=42.0,
        cold_baseline_cost_usd=0.01,
        entry_version=1,
        current_version=1,
        write_back=True,
        bytes_served=cold_bytes,
        cold_baseline_bytes=cold_bytes,
    )

    num_readers = 120

    def _read_worker(idx: int) -> None:
        ledger.record_lookup(
            f"agent-{idx:03d}",
            key,
            hit=True,
            latency_ms=1.5,
            cost_usd=0.0,
            cold_baseline_latency_ms=42.0,
            cold_baseline_cost_usd=0.01,
            entry_version=1,
            current_version=1,
            bytes_served=hit_bytes,
            cold_baseline_bytes=cold_bytes,
        )

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(_read_worker, range(1, num_readers + 1)))

    summary = ledger.summarize_scaling()
    assert summary.active_agents == 121
    assert summary.total_lookups == 121
    assert summary.hits == 120
    assert summary.misses == 1
    assert summary.cross_agent_reuse_hits == 120
    assert summary.coherency_verified is True
    assert summary.bytes_served_from_cache == 120 * hit_bytes
    assert summary.cold_baseline_bytes == 121 * cold_bytes
    assert summary.bytes_saved == 120 * (cold_bytes - hit_bytes)
    assert summary.hit_rate_n == pytest.approx(120 / 121)

    receipt = summary.to_witness_receipt()
    assert verify_witness_receipt(receipt) is True

    # Fail-closed checks on tampering.
    tampered_counter = {
        **receipt,
        "raw_counters": {**receipt["raw_counters"], "hits": 999},
    }
    assert verify_witness_receipt(tampered_counter) is False

    tampered_bytes = {
        **receipt,
        "raw_counters": {**receipt["raw_counters"], "bytes_saved": 0},
    }
    assert verify_witness_receipt(tampered_bytes) is False

    missing_sha = {k: v for k, v in receipt.items() if k != "witness_sha256"}
    assert verify_witness_receipt(missing_sha) is False
    assert verify_witness_receipt({**receipt, "witness_sha256": "deadbeef"}) is False
    assert verify_witness_receipt("not-a-dict") is False  # type: ignore[arg-type]
