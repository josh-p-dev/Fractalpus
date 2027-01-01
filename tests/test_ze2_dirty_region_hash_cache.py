"""Behavioral tests for DirtyRegionHashCache and dirty-hash bridge invalidation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.world_fabric.dirty_region_hash_cache import (
    DirtyRegionHashCache,
    TileRegionRecord,
    compute_tile_key,
)
from fractalpus.world_fabric.native_dirty_hash_bridge import (
    BACKEND_PYTHON,
    ENGINE_NAME,
    apply_dirty_hash_delta_to_cache,
    compute_dirty_hash_delta,
    find_dirty_hash_binary,
)

MISSING_BIN = Path("/nonexistent/dirty_hash_s0")


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_record(
    tile_id: str = "0:0",
    *,
    x: int = 0,
    y: int = 0,
    width: int = 64,
    height: int = 64,
    digest: str = "aaa",
    surface_id: str = "desktop:0",
    frame_epoch: int = 1,
    perceptual_hash: str | None = None,
    byte_hash: str | None = None,
) -> TileRegionRecord:
    return TileRegionRecord(
        tile_id=tile_id,
        x=x,
        y=y,
        width=width,
        height=height,
        digest=digest,
        surface_id=surface_id,
        frame_epoch=frame_epoch,
        perceptual_hash=perceptual_hash,
        byte_hash=byte_hash,
    )


def test_cross_seat_reuse_hits_and_stats() -> None:
    cache = DirtyRegionHashCache()
    rec = _make_record("0:0", digest="hash-v1", frame_epoch=1)

    put_res = cache.put(rec, {"label": "ok", "confidence": 0.99}, seat_id="seat-a")
    assert put_res["ok"] is True
    assert put_res["read_only"] is True
    assert put_res["bytes_used"] > 0

    hit_owner = cache.get(rec, seat_id="seat-a")
    assert hit_owner["ok"] is True
    assert hit_owner["hit"] is True
    assert hit_owner["read_only"] is True
    assert hit_owner["cross_seat_reuse"] is False
    assert hit_owner["owner_seat_id"] == "seat-a"
    assert hit_owner["payload"] == {"label": "ok", "confidence": 0.99}

    hit_b = cache.get(_make_record("0:0", digest="hash-v1", frame_epoch=2), seat_id="seat-b")
    hit_c = cache.get(_make_record("0:0", digest="hash-v1", frame_epoch=3), seat_id="seat-c")
    assert hit_b["hit"] is True and hit_b["cross_seat_reuse"] is True
    assert hit_c["hit"] is True and hit_c["cross_seat_reuse"] is True

    stats = cache.stats()
    assert stats["read_only"] is True
    assert stats["entry_count"] == 1
    assert stats["bytes_used"] == put_res["bytes_used"]
    assert stats["hits"] == 3
    assert stats["misses"] == 0
    assert stats["cross_seat_reuse_count"] == 2
    assert stats["hit_ratio"] == pytest.approx(1.0)
    assert cache.receipt() == stats


def test_apply_dirty_hash_delta_to_cache_selective_invalidation() -> None:
    cache = DirtyRegionHashCache()
    r0 = _make_record("0:0", x=0, y=0, digest="aaa", surface_id="surf-1", frame_epoch=1)
    r1 = _make_record("1:0", x=1, y=0, digest="bbb", surface_id="surf-1", frame_epoch=1)
    r2 = _make_record("2:0", x=2, y=0, digest="ccc", surface_id="surf-1", frame_epoch=1)

    for rec in (r0, r1, r2):
        assert cache.put(rec, {"tile": rec.tile_id}, seat_id="seat-1")["ok"] is True

    previous = [r0.to_bridge_tile(), r1.to_bridge_tile(), r2.to_bridge_tile()]
    current = [
        _make_record("0:0", x=0, y=0, digest="aaa", surface_id="surf-1", frame_epoch=2).to_bridge_tile(),
        _make_record("1:0", x=1, y=0, digest="ddd", surface_id="surf-1", frame_epoch=2).to_bridge_tile(),
        _make_record("3:0", x=3, y=0, digest="eee", surface_id="surf-1", frame_epoch=2).to_bridge_tile(),
    ]

    receipt = apply_dirty_hash_delta_to_cache(
        cache,
        previous,
        current,
        surface_id="surf-1",
        prev_epoch=1,
        curr_epoch=2,
        binary_path=MISSING_BIN,
    )
    assert receipt["ok"] is True
    assert receipt["read_only"] is True
    assert receipt["engine"] == ENGINE_NAME
    assert receipt["backend"] == BACKEND_PYTHON
    assert receipt["surface_id"] == "surf-1"
    assert receipt["invalidated_tile_ids"] == ["1:0", "2:0"]
    assert receipt["invalidated_count"] == 2
    assert receipt["added_tile_ids"] == ["3:0"]
    assert receipt["preserved_count"] == 1
    assert receipt["dirty_ratio"] == pytest.approx(0.75)
    assert receipt["cache_stats"]["invalidations"] == 2

    assert cache.has_tile("0:0", surface_id="surf-1") is True
    assert cache.has_tile("1:0", surface_id="surf-1") is False
    assert cache.has_tile("2:0", surface_id="surf-1") is False

    reuse = cache.get(
        _make_record("0:0", x=0, y=0, digest="aaa", surface_id="surf-1", frame_epoch=2),
        seat_id="seat-2",
    )
    assert reuse["hit"] is True
    assert reuse["cross_seat_reuse"] is True


def test_surface_scoped_invalidation_isolates_surfaces() -> None:
    cache = DirtyRegionHashCache()
    s1 = _make_record("0:0", digest="same", surface_id="win-a", frame_epoch=1)
    s2 = _make_record("0:0", digest="same", surface_id="win-b", frame_epoch=1)

    assert cache.put(s1, "payload-a")["ok"] is True
    assert cache.put(s2, "payload-b")["ok"] is True

    inv = cache.invalidate_tiles(["0:0"], surface_id="win-a", reason="dirty")
    assert inv["ok"] is True
    assert inv["invalidated_count"] == 1
    assert cache.has_tile("0:0", surface_id="win-a") is False
    assert cache.has_tile("0:0", surface_id="win-b") is True


def test_ttl_expiry_and_eviction_counter() -> None:
    clock = _FakeClock(10.0)
    cache = DirtyRegionHashCache(ttl_s=5.0, clock=clock)
    rec = _make_record("0:0", digest="ttl-digest", frame_epoch=1)

    assert cache.put(rec, {"v": 1})["ok"] is True
    clock.advance(4.9)
    assert cache.get(rec)["hit"] is True

    clock.advance(0.1)
    expired = cache.get(rec)
    assert expired["ok"] is True
    assert expired["hit"] is False
    assert expired["reason"] == "expired"

    stats = cache.stats()
    assert stats["evictions"] == 1
    assert stats["misses"] == 1
    assert stats["entry_count"] == 0


def test_max_bytes_lru_eviction_and_oversized_rejection() -> None:
    probe = _make_record("0:0", digest="d0", frame_epoch=1)
    single_size = DirtyRegionHashCache._estimate_entry_bytes(probe, "x" * 20)
    cache = DirtyRegionHashCache(max_bytes=single_size * 2)

    r0 = _make_record("0:0", digest="d0", frame_epoch=1)
    r1 = _make_record("1:0", digest="d1", frame_epoch=1)
    r2 = _make_record("2:0", digest="d2", frame_epoch=1)

    assert cache.put(r0, "x" * 20)["ok"] is True
    assert cache.put(r1, "x" * 20)["ok"] is True
    # Touch r0 so r1 becomes least-recently-used.
    assert cache.get(r0)["hit"] is True

    put_r2 = cache.put(r2, "x" * 20)
    assert put_r2["ok"] is True
    assert len(put_r2["evicted_keys"]) == 1
    assert cache.has_tile("0:0") is True
    assert cache.has_tile("1:0") is False
    assert cache.has_tile("2:0") is True

    oversized = cache.put(_make_record("9:9", digest="big", frame_epoch=1), "z" * (single_size * 4))
    assert oversized["ok"] is False
    assert oversized["read_only"] is True
    assert oversized["error"] == "ENTRY_EXCEEDS_BYTE_BUDGET"
    assert cache.stats()["evictions"] == 1


def test_stale_and_negative_epoch_rejection() -> None:
    cache = DirtyRegionHashCache()
    r2 = _make_record("0:0", digest="e2", frame_epoch=2)
    assert cache.put(r2, {"epoch": 2})["ok"] is True

    r1 = _make_record("0:0", digest="e1", frame_epoch=1)
    stale_put = cache.put(r1, {"epoch": 1})
    assert stale_put["ok"] is False
    assert stale_put["error"] == "STALE_EPOCH"
    assert stale_put["current_epoch"] == 2
    assert stale_put["incoming_epoch"] == 1

    stale_get = cache.get(r1)
    assert stale_get["ok"] is False
    assert stale_get["hit"] is False
    assert stale_get["error"] == "STALE_EPOCH"

    # Invalidation keeps recorded epoch monotonic.
    cache.invalidate_tiles(["0:0"], surface_id="desktop:0")
    assert cache.put(r1, {"epoch": 1})["error"] == "STALE_EPOCH"
    assert cache.stats()["stale_epoch_rejections"] == 3

    delta_stale = apply_dirty_hash_delta_to_cache(
        cache,
        [r2.to_bridge_tile()],
        [r2.to_bridge_tile()],
        prev_epoch=5,
        curr_epoch=3,
        binary_path=MISSING_BIN,
    )
    assert delta_stale["ok"] is False
    assert delta_stale["error"] == "STALE_EPOCH"

    delta_neg = apply_dirty_hash_delta_to_cache(
        cache,
        [],
        [],
        prev_epoch=-1,
        curr_epoch=0,
        binary_path=MISSING_BIN,
    )
    assert delta_neg["ok"] is False
    assert delta_neg["error"] == "INVALID_EPOCH"


@pytest.mark.parametrize(
    "bad_record",
    [
        "not-a-mapping",
        {"tile_id": "0:0"},  # missing keys
        {
            "tile_id": "0:0",
            "x": -1,
            "y": 0,
            "width": 16,
            "height": 16,
            "digest": "abc",
            "surface_id": "s",
            "frame_epoch": 0,
        },
        {
            "tile_id": "0:0",
            "x": 0,
            "y": 0,
            "width": 0,
            "height": 16,
            "digest": "abc",
            "surface_id": "s",
            "frame_epoch": 0,
        },
        {
            "tile_id": "0:0",
            "x": 0,
            "y": 0,
            "width": 16,
            "height": 0,
            "digest": "abc",
            "surface_id": "s",
            "frame_epoch": 0,
        },
        {
            "tile_id": "0:0",
            "x": True,
            "y": 0,
            "width": 16,
            "height": 16,
            "digest": "abc",
            "surface_id": "s",
            "frame_epoch": 0,
        },
        {
            "tile_id": "0:0",
            "x": 0,
            "y": 0,
            "width": 16,
            "height": 16,
            "digest": "abc",
            "surface_id": "s",
            "frame_epoch": False,
        },
    ],
)
def test_malformed_tile_record_fails_closed(bad_record: Any) -> None:
    cache = DirtyRegionHashCache()
    put_res = cache.put(bad_record, "payload")
    assert put_res["ok"] is False
    assert put_res["read_only"] is True
    assert put_res["error"] == "MALFORMED_TILE_RECORD"

    get_res = cache.get(bad_record)
    assert get_res["ok"] is False
    assert get_res["hit"] is False
    assert get_res["read_only"] is True
    assert get_res["error"] == "MALFORMED_TILE_RECORD"

    assert cache.stats()["malformed_rejections"] == 2


def test_compute_tile_key_determinism_and_sensitivity() -> None:
    a = {
        "tile_id": "1:2",
        "x": 64,
        "y": 128,
        "width": 64,
        "height": 64,
        "digest": "abc123",
        "surface_id": "surf-main",
        "frame_epoch": 1,
    }
    b = {
        "frame_epoch": 99,
        "surface_id": "surf-main",
        "digest": "abc123",
        "height": 64,
        "width": 64,
        "y": 128,
        "x": 64,
        "tile_id": "1:2",
    }
    assert compute_tile_key(a) == compute_tile_key(b)

    diff_digest = dict(a, digest="xyz789")
    diff_surface = dict(a, surface_id="surf-other")
    diff_geom = dict(a, width=128)
    assert compute_tile_key(a) != compute_tile_key(diff_digest)
    assert compute_tile_key(a) != compute_tile_key(diff_surface)
    assert compute_tile_key(a) != compute_tile_key(diff_geom)


def test_native_bridge_backward_compatibility() -> None:
    assert callable(find_dirty_hash_binary)
    assert callable(compute_dirty_hash_delta)
    resp = compute_dirty_hash_delta([], [], binary_path=MISSING_BIN)
    assert resp["ok"] is True
    assert resp["engine"] == ENGINE_NAME
