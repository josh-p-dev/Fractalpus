"""Behavioral and parity tests for tile_coherence_s0 and its stdlib bridge."""

from __future__ import annotations

from fractalpus.world_fabric.native_tile_coherence_bridge import (
    evaluate_tile_coherence,
    evaluate_tile_coherence_stdlib,
)


def _base_payload() -> dict[str, object]:
    return {
        "tile_id": "t_0_0",
        "cache_gen": 42,
        "frame_gen": 42,
        "cache_epoch": 3,
        "frame_epoch": 3,
        "cache_hash": "abc123",
        "frame_hash": "abc123",
        "ttl_ms": 500,
        "age_ms": 120,
        "force_invalidate": False,
    }


def test_coherent_tile_hit() -> None:
    res = evaluate_tile_coherence_stdlib(_base_payload())
    assert res["ok"] is True
    assert res["coherent"] is True
    assert res["action"] == "hit"
    assert res["reason_codes"] == ["COHERENT"]
    assert res["tile_id"] == "t_0_0"


def test_stale_generation_invalidates() -> None:
    payload = _base_payload()
    payload["cache_gen"] = 41
    res = evaluate_tile_coherence_stdlib(payload)
    assert res["coherent"] is False
    assert res["action"] == "invalidate"
    assert "STALE_GENERATION" in res["reason_codes"]


def test_out_of_order_generation_invalidates() -> None:
    payload = _base_payload()
    payload["cache_gen"] = 45
    res = evaluate_tile_coherence_stdlib(payload)
    assert res["coherent"] is False
    assert res["action"] == "invalidate"
    assert "OUT_OF_ORDER_GEN" in res["reason_codes"]


def test_epoch_mismatch_and_out_of_order_epoch() -> None:
    older = _base_payload()
    older["cache_epoch"] = 2
    res_older = evaluate_tile_coherence_stdlib(older)
    assert res_older["coherent"] is False
    assert "EPOCH_MISMATCH" in res_older["reason_codes"]

    newer = _base_payload()
    newer["cache_epoch"] = 9
    res_newer = evaluate_tile_coherence_stdlib(newer)
    assert res_newer["coherent"] is False
    assert "OUT_OF_ORDER_EPOCH" in res_newer["reason_codes"]


def test_hash_mismatch_and_ttl_expired() -> None:
    payload = _base_payload()
    payload["frame_hash"] = "def456"
    payload["age_ms"] = 501
    res = evaluate_tile_coherence_stdlib(payload)
    assert res["coherent"] is False
    assert "HASH_MISMATCH" in res["reason_codes"]
    assert "TTL_EXPIRED" in res["reason_codes"]


def test_negative_stamps_age_and_force_invalidate() -> None:
    payload = _base_payload()
    payload["cache_gen"] = -1
    payload["age_ms"] = -5
    payload["force_invalidate"] = True
    res = evaluate_tile_coherence_stdlib(payload)
    assert res["coherent"] is False
    assert "FORCE_INVALIDATE" in res["reason_codes"]
    assert "INVALID_STAMP" in res["reason_codes"]
    assert "INVALID_AGE" in res["reason_codes"]


def test_bridge_fallback_when_binary_missing() -> None:
    payload = _base_payload()
    res = evaluate_tile_coherence(payload, binary_path="__nonexistent_tile_coherence_s0__")
    assert res["backend"] == "python_stdlib_fallback"
    assert res["coherent"] is True
    assert res["action"] == "hit"


def test_dirty_tile_index_validate_tile_coherence() -> None:
    from fractalpus.world_fabric.dirty_tile_index import DirtyTileIndex

    index = DirtyTileIndex(tile_size=16)
    hit = index.validate_tile_coherence(
        "t_0_0",
        cache_gen=10,
        frame_gen=10,
        cache_epoch=1,
        frame_epoch=1,
        cache_hash="h1",
        frame_hash="h1",
        ttl_ms=500,
        age_ms=50,
    )
    assert hit["coherent"] is True
    assert hit["action"] == "hit"

    stale = index.validate_tile_coherence(
        "t_0_0",
        cache_gen=9,
        frame_gen=10,
        cache_epoch=1,
        frame_epoch=1,
        cache_hash="h1",
        frame_hash="h1",
    )
    assert stale["coherent"] is False
    assert "STALE_GENERATION" in stale["reason_codes"]
