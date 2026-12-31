"""End-to-end behavioral tests for cross-seat semantic tile dedup pipeline (VT-3 #7066)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from fractalpus.world_fabric.dirty_tile_index import SemanticTileDedupPipeline
from fractalpus.world_fabric.freshness_decay import (
    DECISION_HIT_FRESH,
    build_hosted_jev_receipt,
)
from fractalpus.world_fabric.read_share_metrics import verify_witness_receipt
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0


def _make_frame(width: int, height: int, fill_byte: int, channels: int = 4) -> bytes:
    return bytes([fill_byte]) * (width * height * channels)


def _patch_tile(
    frame: bytes,
    width: int,
    tile_size: int,
    tile_col: int,
    tile_row: int,
    fill_byte: int,
    channels: int = 4,
) -> bytes:
    buf = bytearray(frame)
    stride = width * channels
    x0 = tile_col * tile_size * channels
    x1 = (tile_col + 1) * tile_size * channels
    for y in range(tile_row * tile_size, (tile_row + 1) * tile_size):
        offset = y * stride
        buf[offset + x0 : offset + x1] = bytes([fill_byte]) * (x1 - x0)
    return bytes(buf)


def test_hosted_jev_receipt_honesty_contract() -> None:
    receipt = build_hosted_jev_receipt(
        "0,0",
        1,
        latency_ms=85.0,
        cost_usd=0.002,
        request_id="req-honest-1",
    )
    assert receipt.model_slug == MODEL_SLUG_JEV_1_16_0
    assert receipt.execution_mode == "hosted_api"
    assert receipt.is_local is False
    assert len(receipt.receipt_sha256) == 64

    with pytest.raises(ValueError, match="is_local=True is forbidden"):
        build_hosted_jev_receipt("0,0", 1, is_local=True)

    with pytest.raises(ValueError, match="hosted_api"):
        build_hosted_jev_receipt("0,0", 1, execution_mode="local_mock")


def test_concurrent_128_seats_semantic_tile_dedup_scales_and_verifies() -> None:
    pipeline = SemanticTileDedupPipeline(
        tile_size=64,
        cold_latency_ms=120.0,
        cold_cost_usd=0.002,
        hit_latency_ms=0.5,
        hit_cost_usd=0.0,
    )
    frame_v1 = _make_frame(128, 128, 10)
    diff = pipeline.ingest_frame(frame_v1, 128, 128, frame_version=1)
    assert diff.total_tiles == 4

    def seat_lookup(seat_idx: int):
        return pipeline.resolve_tile(f"seat-{seat_idx}", 0, 0, now_ts=1.0)

    num_seats = 128
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(seat_lookup, range(num_seats)))

    misses = [r for r in results if not r.cache_hit]
    hits = [r for r in results if r.cache_hit]
    assert len(misses) == 1
    assert len(hits) == num_seats - 1
    assert misses[0].hosted_jev_invoked is True
    assert misses[0].jev_receipt is not None
    assert misses[0].jev_receipt["model_slug"] == MODEL_SLUG_JEV_1_16_0
    assert misses[0].jev_receipt["execution_mode"] == "hosted_api"
    assert misses[0].jev_receipt["is_local"] is False
    assert all(r.decision == DECISION_HIT_FRESH for r in hits)
    assert all(r.cross_agent_reuse is True for r in hits)
    assert all(r.hosted_jev_invoked is False for r in hits)

    summary = pipeline.snapshot_summary()
    scaling = summary["scaling"]
    assert summary["hosted_jev_calls"] == 1
    assert summary["deduped_calls"] == num_seats - 1
    assert scaling["active_agents"] == num_seats
    assert scaling["coherency_verified"] is True
    assert scaling["stale_read_faults"] == 0
    assert scaling["hit_rate_n"] > scaling["hit_rate_1"]
    assert scaling["read_share_lift"] > 0.9
    assert scaling["cross_agent_reuse_ratio"] == pytest.approx(1.0)
    assert scaling["latency_reduction_pct"] > 98.0
    assert scaling["cost_reduction_pct"] > 98.0

    witness = summary["witness_receipt"]
    assert verify_witness_receipt(witness) is True
    tampered = dict(witness)
    tampered["coherency_verified"] = False
    assert verify_witness_receipt(tampered) is False


def test_dirty_tile_invalidation_preserves_clean_tiles() -> None:
    pipeline = SemanticTileDedupPipeline(tile_size=64)
    frame_v1 = _make_frame(128, 128, 20)
    pipeline.ingest_frame(frame_v1, 128, 128, frame_version=1)

    # Populate tile (0,0) and tile (1,1).
    r00_v1 = pipeline.resolve_tile("seat-a", 0, 0, now_ts=0.0)
    r11_v1 = pipeline.resolve_tile("seat-a", 1, 1, now_ts=0.0)
    assert r00_v1.hosted_jev_invoked is True
    assert r11_v1.hosted_jev_invoked is True

    # Mutate only tile (0,0); tile (1,1) remains clean.
    frame_v2 = _patch_tile(frame_v1, 128, 64, 0, 0, 99)
    diff_v2 = pipeline.ingest_frame(frame_v2, 128, 128, frame_version=2)
    assert diff_v2.dirty_tiles == ((0, 0),)

    # Mutated tile (0,0) misses and re-invokes hosted Jev.
    r00_v2 = pipeline.resolve_tile("seat-b", 0, 0, now_ts=1.0)
    assert r00_v2.cache_hit is False
    assert r00_v2.hosted_jev_invoked is True
    assert r00_v2.frame_version == 2
