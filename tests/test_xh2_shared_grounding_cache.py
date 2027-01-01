"""Behavioral tests for XH-2 Cross-Agent Shared Grounding Cache (#7395)."""

from __future__ import annotations

import concurrent.futures
import threading

import pytest

from fractalpus.world_fabric import (
    SharedGroundingCache,
    SharedGroundingSnapshot,
)
from fractalpus.world_fabric.freshness_decay import (
    DECISION_EVICT_STALE,
    DECISION_HIT_FRESH,
    DECISION_VERIFY_GEAR1,
    FreshnessPolicy,
    FreshnessSignals,
)
from fractalpus.world_fabric.shared_grounding_cache import DECISION_MISS


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self._now = start

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


def _solid_frame(width: int, height: int, color: bytes, channels: int = 4) -> bytes:
    assert len(color) == channels
    return color * (width * height)


def _patch_frame(
    frame: bytes,
    width: int,
    x0: int,
    y0: int,
    pw: int,
    ph: int,
    color: bytes,
    channels: int = 4,
) -> bytes:
    buf = bytearray(frame)
    row_stride = width * channels
    for y in range(y0, y0 + ph):
        for x in range(x0, x0 + pw):
            off = y * row_stride + x * channels
            buf[off : off + channels] = color
    return bytes(buf)


def test_cross_agent_hit_and_roi_receipts() -> None:
    clock = _FakeClock(10.0)
    cache = SharedGroundingCache(tile_size=64, clock=clock, cold_baseline_latency_ms=200.0)

    # Agent A populates a verified grounding box.
    stored = cache.put(
        "win:editor",
        "btn:save",
        (10, 10, 40, 24),
        agent_id="agent-a",
        source="jev",
        label="Save",
        confidence=0.98,
    )
    assert stored.box_id == "btn:save"
    assert stored.source == "jev"

    # Agents B and C get fresh cross-agent hits on the same surface/frame.
    res_b = cache.get("win:editor", "btn:save", agent_id="agent-b")
    res_c = cache.get("win:editor", "btn:save", agent_id="agent-c")
    assert res_b.hit is True
    assert res_b.decision == DECISION_HIT_FRESH
    assert res_b.cross_agent_reuse is True
    assert res_b.populator_agent_id == "agent-a"
    assert res_b.latency_ms < 50.0  # fast in-process hit
    assert res_c.hit is True
    assert res_c.cross_agent_reuse is True

    # Unknown surface/box returns miss.
    miss = cache.get("win:editor", "btn:missing", agent_id="agent-b")
    assert miss.hit is False
    assert miss.decision == DECISION_MISS

    snap = cache.snapshot()
    assert isinstance(snap, SharedGroundingSnapshot)
    assert snap.surfaces == 1
    assert snap.total_cached_boxes == 1
    assert snap.hits == 2
    assert snap.cross_agent_reuse_hits == 2
    assert snap.estimated_calls_saved == 2
    assert snap.estimated_ms_saved > 0.0
    assert snap.share_ratio == pytest.approx(1.0)
    assert snap.scaling.coherency_verified is True


def test_dirty_tile_invalidation_preserves_clean_boxes() -> None:
    clock = _FakeClock(0.0)
    cache = SharedGroundingCache(tile_size=64, clock=clock)

    w, h = 128, 128
    base = _solid_frame(w, h, b"\x10\x20\x30\xff")
    cache.update_frame("win:daw", base, w, h)

    # Box in top-left tile (0, 0) and box in bottom-right tile (1, 1).
    cache.put("win:daw", "btn:play", (8, 8, 32, 24), agent_id="agent-a", source="uia")
    cache.put("win:daw", "btn:export", (80, 80, 32, 24), agent_id="agent-a", source="uia")

    # Mutate only a patch inside tile (0, 0).
    mutated = _patch_frame(base, w, 12, 12, 10, 10, b"\xff\x00\x00\xff")
    diff = cache.update_frame("win:daw", mutated, w, h)

    assert (0, 0) in diff.dirty_tiles
    assert (1, 1) not in diff.dirty_tiles
    assert diff.invalidated_box_ids == ("btn:play",)

    # Dirty box is invalidated (miss); clean box remains a fresh cross-agent hit.
    res_play = cache.get("win:daw", "btn:play", agent_id="agent-b")
    res_export = cache.get("win:daw", "btn:export", agent_id="agent-b")
    assert res_play.hit is False
    assert res_export.hit is True
    assert res_export.decision == DECISION_HIT_FRESH
    assert res_export.cross_agent_reuse is True

    snap = cache.snapshot()
    assert snap.invalidations == 1
    assert snap.invalidation_counts.get("dirty_tile") == 1


def test_freshness_decay_and_eviction() -> None:
    clock = _FakeClock(100.0)
    policy = FreshnessPolicy(half_life_seconds=10.0, fresh_threshold=0.75, verify_threshold=0.40)
    cache = SharedGroundingCache(tile_size=64, policy=policy, clock=clock)

    cache.put("win:browser", "tab:1", (0, 0, 50, 20), agent_id="agent-a", source="jev")

    # Immediate lookup is fresh.
    r0 = cache.get("win:browser", "tab:1", agent_id="agent-b")
    assert r0.hit is True
    assert r0.decision == DECISION_HIT_FRESH

    # Mild age / focus transition recommends Gear-1 verification but still hits.
    clock.advance(8.0)
    r1 = cache.get(
        "win:browser",
        "tab:1",
        agent_id="agent-b",
        signals=FreshnessSignals(focus_transitions=1),
    )
    assert r1.hit is True
    assert r1.decision == DECISION_VERIFY_GEAR1

    # Exceeding staleness evicts the entry automatically.
    clock.advance(60.0)
    r2 = cache.get("win:browser", "tab:1", agent_id="agent-b")
    assert r2.hit is False
    assert r2.decision == DECISION_EVICT_STALE

    snap = cache.snapshot()
    assert snap.stale_evictions == 1
    assert snap.total_cached_boxes == 0


def test_region_invalidation_and_query_region() -> None:
    clock = _FakeClock(0.0)
    cache = SharedGroundingCache(tile_size=64, clock=clock)
    cache.put("win:ide", "menu:file", (0, 0, 30, 20), agent_id="agent-a", source="uia")
    cache.put("win:ide", "menu:edit", (40, 0, 30, 20), agent_id="agent-a", source="uia")
    cache.put("win:ide", "status:line", (10, 100, 80, 20), agent_id="agent-a", source="uia")

    hits = cache.query_region("win:ide", (0, 0, 80, 30), agent_id="agent-b")
    assert [h.box_id for h in hits] == ["menu:edit", "menu:file"]

    inv = cache.invalidate_region("win:ide", 0, 0, 32, 32, reason="menu_open")
    assert inv.invalidated_box_ids == ("menu:file",)

    hits_after = cache.query_region("win:ide", (0, 0, 80, 30), agent_id="agent-b")
    assert [h.box_id for h in hits_after] == ["menu:edit"]

    assert cache.invalidate_surface("win:ide") == 2
    assert cache.snapshot().total_cached_boxes == 0


def test_concurrent_multi_agent_access() -> None:
    clock = _FakeClock(0.0)
    cache = SharedGroundingCache(tile_size=64, clock=clock)
    cache.put("win:app", "btn:ok", (10, 10, 40, 20), agent_id="agent-producer", source="jev")

    barrier = threading.Barrier(8)

    def _worker(idx: int) -> bool:
        barrier.wait()
        res = cache.get("win:app", "btn:ok", agent_id=f"agent-reader-{idx}")
        return res.hit and res.cross_agent_reuse

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(_worker, range(8)))

    assert all(outcomes)
    snap = cache.snapshot()
    assert snap.hits == 8
    assert snap.cross_agent_reuse_hits == 8
