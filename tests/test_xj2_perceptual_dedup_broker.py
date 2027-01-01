"""Behavioral tests for cross-seat perceptual frame/tile deduplication broker."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from fractalpus.world_fabric.perceptual_dedup_broker import (
    DEFAULT_HOSTED_JEV_MODEL,
    FrameTileDigest,
    PerceptualDedupBroker,
)
from fractalpus.world_fabric.read_share_metrics import (
    ReadShareLedger,
    summarize_dedup_savings,
)


class _FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self._now = initial

    def __call__(self) -> float:
        return self._now

    def advance(self, delta_s: float) -> None:
        self._now += delta_s


def test_cross_seat_cache_hit_collapsing() -> None:
    clock = _FakeClock()
    broker = PerceptualDedupBroker(
        default_ttl_s=5.0,
        estimated_call_latency_ms=120.0,
        estimated_call_cost_usd=0.004,
        clock=clock,
    )
    calls = 0

    def compute() -> dict[str, str]:
        nonlocal calls
        calls += 1
        return {"tile": "encoded-v1"}

    digest_a = FrameTileDigest(
        surface_id="window-1",
        tile_key="tile-0-0",
        content_hash="sha256:aaa",
        seat_id="seat-alpha",
        rect=(0, 0, 256, 256),
    )
    digest_b = FrameTileDigest(
        surface_id="window-1",
        tile_key="tile-0-0",
        content_hash="sha256:aaa",
        seat_id="seat-beta",
        rect=(0, 0, 256, 256),
    )

    first = broker.resolve(digest_a, compute)
    second = broker.resolve(digest_b, compute)

    assert calls == 1
    assert first.value == {"tile": "encoded-v1"}
    assert first.cached is False
    assert first.coalesced is False
    assert first.receipt.provenance == "fresh_miss"
    assert first.receipt.avoided_hosted_jev_calls == 0
    assert first.receipt.follower_id is None
    assert first.receipt.jev_model == DEFAULT_HOSTED_JEV_MODEL == "jev-1.16.0"

    assert second.value == {"tile": "encoded-v1"}
    assert second.cached is True
    assert second.coalesced is False
    assert second.receipt.provenance == "cached_hit"
    assert second.receipt.leader_id == first.receipt.leader_id
    assert second.receipt.follower_id == "seat-beta"
    assert second.receipt.avoided_hosted_jev_calls == 1
    assert second.receipt.estimated_latency_saved_ms == pytest.approx(120.0)
    assert second.receipt.estimated_cost_saved_usd == pytest.approx(0.004)
    assert second.receipt.to_dict()["jev_model"] == "jev-1.16.0"


def test_concurrent_single_flight_coalescing() -> None:
    broker = PerceptualDedupBroker(
        default_ttl_s=5.0,
        estimated_call_latency_ms=50.0,
        estimated_call_cost_usd=0.002,
    )
    num_threads = 6
    started = threading.Event()
    release = threading.Event()
    compute_count = 0
    count_lock = threading.Lock()

    def compute() -> str:
        nonlocal compute_count
        with count_lock:
            compute_count += 1
        started.set()
        assert release.wait(timeout=5.0)
        return "shared-result"

    def run_seat(idx: int) -> tuple[str, bool, bool, int]:
        if idx > 0:
            assert started.wait(timeout=5.0)
        digest = FrameTileDigest(
            surface_id="desktop-main",
            tile_key="tile-1-2",
            content_hash="sha256:concurrent",
            seat_id=f"seat-{idx}",
        )
        decision = broker.resolve(digest, compute)
        return (
            decision.receipt.provenance,
            decision.cached,
            decision.coalesced,
            decision.receipt.avoided_hosted_jev_calls,
        )

    with ThreadPoolExecutor(max_workers=num_threads) as pool:
        futures = [pool.submit(run_seat, i) for i in range(num_threads)]
        assert started.wait(timeout=5.0)
        release.set()
        results = [f.result(timeout=5.0) for f in futures]

    assert compute_count == 1
    provenances = [r[0] for r in results]
    assert provenances.count("fresh_miss") == 1
    assert provenances.count("coalesced_follower") == num_threads - 1

    snap = broker.snapshot()
    assert snap.total_requests == num_threads
    assert snap.fresh_misses == 1
    assert snap.coalesced_followers == num_threads - 1
    assert snap.avoided_hosted_jev_calls == num_threads - 1
    assert snap.active_in_flight == 0


def test_ttl_expiry_recompute() -> None:
    clock = _FakeClock(10.0)
    broker = PerceptualDedupBroker(default_ttl_s=2.0, clock=clock)
    digest = FrameTileDigest(
        surface_id="app-1",
        tile_key="header",
        content_hash="sha256:hdr",
        seat_id="seat-1",
    )
    version = 0

    def compute() -> int:
        nonlocal version
        version += 1
        return version

    first = broker.resolve(digest, compute)
    assert first.value == 1
    assert first.receipt.provenance == "fresh_miss"

    clock.advance(1.5)
    hit = broker.resolve(digest, compute)
    assert hit.value == 1
    assert hit.receipt.provenance == "cached_hit"

    clock.advance(1.0)
    recomputed = broker.resolve(digest, compute)
    assert recomputed.value == 2
    assert recomputed.cached is False
    assert recomputed.coalesced is False
    assert recomputed.receipt.provenance == "expired_recompute"
    assert recomputed.receipt.avoided_hosted_jev_calls == 0

    snap = broker.snapshot()
    assert snap.expired_recomputes == 1
    assert snap.cached_hits == 1


def test_generation_fencing_blocks_stale_leader_write() -> None:
    clock = _FakeClock(50.0)
    broker = PerceptualDedupBroker(default_ttl_s=10.0, clock=clock)
    started = threading.Event()
    release = threading.Event()

    digest = FrameTileDigest(
        surface_id="editor",
        tile_key="canvas",
        content_hash="sha256:v1",
        seat_id="seat-leader",
    )

    def stale_compute() -> str:
        started.set()
        assert release.wait(timeout=5.0)
        return "stale-value"

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(broker.resolve, digest, stale_compute)
        assert started.wait(timeout=5.0)
        broker.invalidate_tile("editor", "canvas")
        release.set()
        stale_decision = future.result(timeout=5.0)

    assert stale_decision.value == "stale-value"
    assert stale_decision.cached is False
    assert stale_decision.coalesced is False
    assert stale_decision.receipt.provenance == "invalidated"

    snap = broker.snapshot()
    assert snap.stale_leader_drops == 1
    assert snap.active_entries == 0

    fresh_decision = broker.resolve(digest, lambda: "fresh-value")
    assert fresh_decision.value == "fresh-value"
    assert fresh_decision.receipt.provenance == "fresh_miss"


def test_surface_and_tile_invalidation() -> None:
    broker = PerceptualDedupBroker(default_ttl_s=10.0)
    t1 = FrameTileDigest("surf-a", "tile-1", "h1", seat_id="s1")
    t2 = FrameTileDigest("surf-a", "tile-2", "h2", seat_id="s1")
    t3 = FrameTileDigest("surf-b", "tile-1", "h3", seat_id="s1")

    broker.resolve(t1, lambda: "v1")
    broker.resolve(t2, lambda: "v2")
    broker.resolve(t3, lambda: "v3")

    assert broker.invalidate_tile("surf-a", "tile-1") == 1
    assert broker.invalidate_tile("surf-a", "tile-1") == 0
    assert broker.snapshot().active_entries == 2

    assert broker.invalidate_surface("surf-a") == 1
    assert broker.snapshot().active_entries == 1
    assert broker.snapshot().invalidated_entries == 2

    hit_b = broker.resolve(t3, lambda: "should-not-run")
    assert hit_b.value == "v3"
    assert hit_b.receipt.provenance == "cached_hit"


def test_evict_expired_and_evict_to_budget() -> None:
    clock = _FakeClock(0.0)
    broker = PerceptualDedupBroker(default_ttl_s=10.0, clock=clock)

    short_digest = FrameTileDigest("s", "short", "h1", ttl_s=1.0)
    keep_a = FrameTileDigest("s", "keep-a", "h2", ttl_s=10.0)
    keep_b = FrameTileDigest("s", "keep-b", "h3", ttl_s=10.0)

    broker.resolve(short_digest, lambda: b"x" * 128)
    broker.resolve(keep_a, lambda: b"a" * 256)
    broker.resolve(keep_b, lambda: b"b" * 256)

    clock.advance(2.0)
    assert broker.evict_expired() == 1
    assert broker.snapshot().active_entries == 2

    evicted_budget = broker.evict_to_budget(256)
    assert evicted_budget == 1
    assert broker.snapshot().active_entries == 1
    assert broker.snapshot().evicted_entries == 2

    # keep-b is most recently used and should remain cached
    still_cached = broker.resolve(keep_b, lambda: b"recomputed")
    assert still_cached.value == b"b" * 256
    assert still_cached.receipt.provenance == "cached_hit"


def test_savings_receipt_math_for_avoided_hosted_jev_calls() -> None:
    latency_ms = 85.5
    cost_usd = 0.0025
    broker = PerceptualDedupBroker(
        default_ttl_s=10.0,
        estimated_call_latency_ms=latency_ms,
        estimated_call_cost_usd=cost_usd,
    )
    digest = FrameTileDigest("panel", "main", "sha256:math", seat_id="seat-0")

    broker.resolve(digest, lambda: "ok")
    for idx in range(1, 5):
        follow = FrameTileDigest("panel", "main", "sha256:math", seat_id=f"seat-{idx}")
        decision = broker.resolve(follow, lambda: "unused")
        assert decision.receipt.avoided_hosted_jev_calls == 1
        assert decision.receipt.jev_model == "jev-1.16.0"

    snap = broker.snapshot()
    assert snap.total_requests == 5
    assert snap.fresh_misses == 1
    assert snap.cached_hits == 4
    assert snap.avoided_hosted_jev_calls == 4
    assert snap.estimated_latency_saved_ms == pytest.approx(4 * latency_ms)
    assert snap.estimated_cost_saved_usd == pytest.approx(4 * cost_usd)
    assert snap.jev_model == "jev-1.16.0"


def test_summarize_dedup_savings_with_and_without_ledger() -> None:
    broker = PerceptualDedupBroker(
        default_ttl_s=10.0,
        estimated_call_latency_ms=40.0,
        estimated_call_cost_usd=0.001,
    )
    digest = FrameTileDigest("workspace", "tile-a", "sha256:sum", seat_id="seat-1")
    broker.resolve(digest, lambda: "val")
    broker.resolve(digest, lambda: "val")

    without_ledger = summarize_dedup_savings(broker)
    assert {
        "schema_version",
        "verification_level",
        "jev_model",
        "avoided_hosted_jev_calls",
        "dedup",
    } <= set(without_ledger.keys())
    assert "read_share" not in without_ledger
    assert without_ledger["verification_level"] == "unit_verified"
    assert without_ledger["jev_model"] == "jev-1.16.0"
    assert without_ledger["avoided_hosted_jev_calls"] == 1
    assert without_ledger["dedup"]["cached_hits"] == 1

    ledger = ReadShareLedger()
    ledger.record_lookup(
        "seat-1",
        "workspace:tile-a",
        hit=False,
        latency_ms=40.0,
        cost_usd=0.001,
        cold_baseline_latency_ms=40.0,
        cold_baseline_cost_usd=0.001,
    )
    ledger.record_lookup(
        "seat-2",
        "workspace:tile-a",
        hit=True,
        latency_ms=1.0,
        cost_usd=0.0,
        cold_baseline_latency_ms=40.0,
        cold_baseline_cost_usd=0.001,
    )

    with_ledger = summarize_dedup_savings(broker, ledger=ledger, verification_level="unit_verified")
    assert "read_share" in with_ledger
    assert with_ledger["avoided_hosted_jev_calls"] == 1
    assert with_ledger["read_share"]["total_lookups"] == 2
    assert with_ledger["read_share"]["cross_agent_reuse_hits"] == 1
