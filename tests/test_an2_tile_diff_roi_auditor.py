"""Behavioral tests for TileDiffRoiAuditor and DirtyRegionHashCache ROI wiring."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.world_fabric.dirty_region_hash_cache import (
    DirtyRegionHashCache,
    TileRegionRecord,
)
from fractalpus.world_fabric.tile_diff_roi_auditor import TileDiffRoiAuditor


def _tile(tile_id: str = "0:0", *, digest: str = "aaa", epoch: int = 1) -> TileRegionRecord:
    return TileRegionRecord(
        tile_id=tile_id,
        x=0,
        y=0,
        width=64,
        height=64,
        digest=digest,
        surface_id="desktop:0",
        frame_epoch=epoch,
    )


def test_zero_lookup_baseline_is_honest_with_warning() -> None:
    auditor = TileDiffRoiAuditor()
    report = auditor.audit(baseline_latency_ms=25.0)
    assert report["total_lookups"] == 0
    assert report["cache_hits"] == 0
    assert report["cache_misses"] == 0
    assert report["cross_seat_hits"] == 0
    assert report["hit_rate"] == 0.0
    assert report["cross_seat_reuse_ratio"] == 0.0
    assert report["redundant_captures_avoided"] == 0
    assert report["hosted_jev_calls_avoided"] == 0
    assert report["seats_observed"] == []
    assert report["baseline_latency_ms"] == 0.0
    assert report["observed_latency_ms"] == 0.0
    assert report["latency_saved_ms"] == 0.0
    assert report["speedup_factor"] == 0.0
    assert report["verification_level"] == "unit_verified"
    assert report["evidence_source"] == "dirty_region_hash_cache"
    assert report["observed_only"] is True
    assert report["warnings"]


def test_multi_seat_reuse_speedup_and_jev_avoidance() -> None:
    auditor = TileDiffRoiAuditor(evidence_source="multi_seat_probe")
    auditor.record_lookup(
        "seat-b",
        hit=True,
        cross_seat_hit=True,
        latency_ms=2.0,
        baseline_latency_ms=10.0,
        avoided_jev_call=True,
    )
    auditor.record_lookup(
        "seat-a",
        hit=True,
        cross_seat_hit=False,
        latency_ms=2.0,
        baseline_latency_ms=10.0,
        avoided_jev_call=True,
    )
    auditor.record_lookup(
        "seat-c",
        hit=False,
        cross_seat_hit=False,
        latency_ms=8.0,
        baseline_latency_ms=10.0,
        avoided_jev_call=False,
    )
    auditor.record_stale_epoch_rejection("seat-d")
    auditor.record_invalidation(3)

    report = auditor.audit(verification_level="live_verified")
    assert report["total_lookups"] == 3
    assert report["cache_hits"] == 2
    assert report["cache_misses"] == 1
    assert report["cross_seat_hits"] == 1
    assert report["stale_epoch_rejections"] == 1
    assert report["invalidations"] == 3
    assert report["hit_rate"] == pytest.approx(2.0 / 3.0)
    assert report["cross_seat_reuse_ratio"] == pytest.approx(1.0 / 3.0)
    assert report["redundant_captures_avoided"] == 2
    assert report["hosted_jev_calls_avoided"] == 2
    assert report["seats_observed"] == ["seat-a", "seat-b", "seat-c", "seat-d"]
    assert report["baseline_latency_ms"] == pytest.approx(10.0)
    assert report["observed_latency_ms"] == pytest.approx(4.0)
    assert report["latency_saved_ms"] == pytest.approx(6.0)
    assert report["speedup_factor"] == pytest.approx(2.5)
    assert report["verification_level"] == "live_verified"
    assert report["evidence_source"] == "multi_seat_probe"
    assert report["observed_only"] is True
    assert report["warnings"] == []


def test_missing_baseline_emits_warning_without_fabricated_speedup() -> None:
    auditor = TileDiffRoiAuditor()
    auditor.record_lookup("seat-a", hit=True, latency_ms=1.5, avoided_jev_call=True)
    report = auditor.audit()
    assert report["baseline_latency_ms"] == 0.0
    assert report["observed_latency_ms"] == pytest.approx(1.5)
    assert report["latency_saved_ms"] == 0.0
    assert report["speedup_factor"] == 0.0
    assert any("baseline_latency_missing" in w for w in report["warnings"])


def test_atomic_write_receipt_persists_json_without_tmp(tmp_path: Path) -> None:
    auditor = TileDiffRoiAuditor()
    auditor.record_lookup("seat-a", hit=True, cross_seat_hit=True, latency_ms=1.0, avoided_jev_call=True)
    out = tmp_path / "roi_receipt.json"
    receipt = auditor.write_receipt(out, baseline_latency_ms=5.0)
    assert out.exists()
    loaded = json.loads(out.read_text(encoding="utf-8"))
    assert loaded == receipt
    assert list(tmp_path.glob("*.tmp*")) == []


def test_dirty_region_hash_cache_wires_roi_auditor(tmp_path: Path) -> None:
    cache = DirtyRegionHashCache()
    r1 = _tile("0:0", digest="d1", epoch=2)
    assert cache.put(r1, {"ok": True}, seat_id="seat-1")["ok"] is True

    # Stale epoch put rejection
    assert cache.put(_tile("0:0", digest="old", epoch=1), {"old": True}, seat_id="seat-stale")["error"] == "STALE_EPOCH"
    # Stale epoch get rejection
    assert cache.get(_tile("0:0", digest="old", epoch=1), seat_id="seat-stale")["error"] == "STALE_EPOCH"
    # Owner hit + cross-seat hit + miss
    assert cache.get(r1, seat_id="seat-1")["hit"] is True
    assert cache.get(r1, seat_id="seat-2")["cross_seat_reuse"] is True
    assert cache.get(_tile("1:0", digest="missing", epoch=2), seat_id="seat-3")["hit"] is False
    # Prior key invalidation via put on same tile_id with new digest
    assert cache.put(_tile("0:0", digest="d2", epoch=3), {"ok": "v2"}, seat_id="seat-1")["ok"] is True
    # Explicit invalidate_tiles
    inv = cache.invalidate_tiles(["0:0"], surface_id="desktop:0")
    assert inv["invalidated_count"] == 1

    # Backward-compatible stats()
    stats = cache.stats()
    assert stats["hits"] == 2
    assert stats["misses"] == 1
    assert stats["cross_seat_reuse_count"] == 1
    assert stats["stale_epoch_rejections"] == 2
    assert stats["invalidations"] == 2

    roi = cache.audit_roi(baseline_latency_ms=12.0)
    assert roi["total_lookups"] == 3
    assert roi["cache_hits"] == 2
    assert roi["cache_misses"] == 1
    assert roi["cross_seat_hits"] == 1
    assert roi["redundant_captures_avoided"] == 2
    assert roi["hosted_jev_calls_avoided"] == 2
    assert roi["stale_epoch_rejections"] == 2
    assert roi["invalidations"] == 2
    assert roi["seats_observed"] == ["seat-1", "seat-2", "seat-3", "seat-stale"]
    assert roi["observed_only"] is True

    receipt_path = tmp_path / "cache_roi.json"
    written = cache.write_roi_receipt(receipt_path, baseline_latency_ms=12.0)
    assert written == roi
    assert json.loads(receipt_path.read_text(encoding="utf-8")) == roi


def test_validation_rejects_malformed_inputs() -> None:
    auditor = TileDiffRoiAuditor()
    with pytest.raises(ValueError):
        auditor.audit(verification_level="fabricated")
    with pytest.raises(ValueError):
        auditor.record_lookup("", hit=True)
    with pytest.raises(ValueError):
        auditor.record_lookup("seat-a", hit=True, latency_ms=-1.0)
    with pytest.raises(ValueError):
        auditor.record_lookup("seat-a", hit=True, latency_ms=math.nan)
    with pytest.raises(ValueError):
        auditor.record_lookup("seat-a", hit=True, baseline_latency_ms=math.inf)
    with pytest.raises(ValueError):
        auditor.record_invalidation(-1)
    auditor.reset()
    assert auditor.audit()["total_lookups"] == 0
