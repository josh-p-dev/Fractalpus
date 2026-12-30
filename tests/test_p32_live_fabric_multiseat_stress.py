"""Tests for P32 live SharedWorldStateFabric grounding cache and multi-seat 4-axis stress proof."""

from __future__ import annotations

import concurrent.futures
from pathlib import Path

import pytest

from fractalpus.ghost_hands.fabric_four_axis_proof import (
    DEFAULT_GROUNDING_MODEL_SLUG,
    DEFAULT_GROUNDING_STRESS_TIERS,
    load_and_verify_proof_receipt,
    run_four_axis_proof,
    run_live_grounding_four_axis_proof,
    run_live_grounding_stress_tier,
    run_tier_benchmark,
    verify_proof_receipt,
    write_proof_receipt,
)
from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric


@pytest.mark.parametrize("use_sqlite_wal", [False, True])
def test_shared_grounding_cache_lifecycle(tmp_path: Path, use_sqlite_wal: bool) -> None:
    db_path = (tmp_path / "fabric_grounding.sqlite") if use_sqlite_wal else None
    fabric = SharedWorldStateFabric(db_path=db_path, prefer_native=False)
    try:
        base_now_ms = 1_700_000_000_000

        # Cold miss
        miss = fabric.get_grounding(
            content_key="ui:checkout_btn",
            expected_dirty_hash="hash_v1",
            now_ms=base_now_ms,
        )
        assert not miss.ok
        assert miss.status == "MISS"
        assert miss.entry is None

        # Populate grounding entry
        entry1 = fabric.put_grounding(
            content_key="ui:checkout_btn",
            dirty_hash="hash_v1",
            payload_json='{"x":420,"y":680}',
            author_agent_id="seat-0",
            ttl_ms=5_000,
            model_slug=DEFAULT_GROUNDING_MODEL_SLUG,
            confidence=0.99,
            grounding_cost_usd=0.0025,
            grounding_latency_ms=18.0,
            now_ms=base_now_ms,
        )
        gen1 = entry1.generation

        # Warm hits across concurrent seats should be $0 and sub-millisecond
        def _hit(seat_idx: int) -> tuple[bool, str, float, float, int]:
            res = fabric.get_grounding(
                content_key="ui:checkout_btn",
                expected_dirty_hash="hash_v1",
                now_ms=base_now_ms + 25 + seat_idx,
            )
            return res.ok, res.status, res.cost_usd, res.lookup_latency_ms, res.age_ms

        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(_hit, range(16)))

        for ok, status, cost_usd, latency_ms, age_ms in results:
            assert ok is True
            assert status == "HIT"
            assert cost_usd == 0.0
            assert age_ms >= 25
            assert latency_ms >= 0.0

        # Stale dirty hash invalidation
        stale = fabric.get_grounding(
            content_key="ui:checkout_btn",
            expected_dirty_hash="hash_v2",
            now_ms=base_now_ms + 100,
        )
        assert not stale.ok
        assert stale.status == "STALE_DIRTY_HASH"

        # TTL expiration
        expired = fabric.get_grounding(
            content_key="ui:checkout_btn",
            expected_dirty_hash="hash_v1",
            now_ms=base_now_ms + 5_001,
        )
        assert not expired.ok
        assert expired.status == "EXPIRED"

        # Overwrite advances generation monotonically
        entry2 = fabric.put_grounding(
            content_key="ui:checkout_btn",
            dirty_hash="hash_v2",
            payload_json='{"x":425,"y":680}',
            author_agent_id="seat-1",
            ttl_ms=5_000,
            model_slug=DEFAULT_GROUNDING_MODEL_SLUG,
            now_ms=base_now_ms + 6_000,
        )
        assert entry2.generation > gen1

        metrics = fabric.grounding_metrics()
        assert metrics.entries == 1
        assert metrics.hits == 16
        assert metrics.misses >= 1
        assert metrics.stale_invalidations >= 1
        assert 0.0 < metrics.hit_rate < 1.0
        assert metrics.saved_cost_usd > 0.0
        assert metrics.mean_hit_latency_ms >= 0.0
        assert metrics.mean_age_ms >= 25.0
        assert metrics.generation >= entry2.generation
    finally:
        fabric.close()


def test_run_live_grounding_four_axis_proof_tiers_1_16_64_256(tmp_path: Path) -> None:
    assert DEFAULT_GROUNDING_STRESS_TIERS == (1, 16, 64, 256)
    result = run_live_grounding_four_axis_proof(
        tiers=(1, 16, 64, 256),
        ops_per_seat=4,
        tile_count=8,
        live_telemetry_backed=False,
    )
    assert result.passed is True
    assert result.failing_axes == []
    assert result.verification_level == "unit_verified"
    assert [t.seats for t in result.tiers] == [1, 16, 64, 256]

    axis_map = {a.axis: a for a in result.axes}
    assert set(axis_map) == {"FRESHER", "BETTER", "CHEAPER", "FASTER"}
    for axis in axis_map.values():
        assert axis.passed is True

    ok, reason = verify_proof_receipt(result.to_dict())
    assert ok is True, reason

    receipt_path = write_proof_receipt(result, tmp_path / "p32_grounding_receipt.json")
    loaded_ok, loaded_reason, payload = load_and_verify_proof_receipt(receipt_path)
    assert loaded_ok is True, loaded_reason
    assert payload["receipt_sha256"] == result.receipt_sha256
    assert payload["verification_level"] == "unit_verified"

    live_result = run_live_grounding_four_axis_proof(
        tiers=(1, 16),
        ops_per_seat=4,
        tile_count=8,
        live_telemetry_backed=True,
    )
    assert live_result.verification_level == "live_verified"


def test_run_live_grounding_stress_tier_sqlite_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "stress_wal.sqlite"
    tier = run_live_grounding_stress_tier(
        16,
        ops_per_seat=4,
        tile_count=4,
        db_path=db_path,
        prefer_native=False,
    )
    assert tier.seats == 16
    assert tier.total_ops == 64
    assert tier.atlas_hits > tier.atlas_misses
    assert tier.hit_rate > 0.5
    assert db_path.is_file()


def test_legacy_four_axis_proof_backward_compatible() -> None:
    single = run_tier_benchmark(8, ops_per_seat=4, tile_count=4, prefer_native=False)
    assert single.seats == 8
    assert single.total_ops == 32

    proof = run_four_axis_proof(tiers=(1, 16), ops_per_seat=4, tile_count=4, prefer_native=False)
    assert proof.passed is True
    assert proof.failing_axes == []
    ok, reason = verify_proof_receipt(proof.to_dict())
    assert ok is True, reason
