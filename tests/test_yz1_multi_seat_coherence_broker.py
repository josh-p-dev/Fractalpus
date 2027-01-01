"""Tests for MultiSeatCoherenceBroker and PerceptualDedupBroker wire-in."""

from __future__ import annotations

import json
import threading
import time

import pytest

from fractalpus.world_fabric.multi_seat_coherence_broker import (
    MultiSeatCoherenceBroker,
)
from fractalpus.world_fabric.perceptual_dedup_broker import (
    DEFAULT_HOSTED_JEV_MODEL,
    FrameTileDigest,
    PerceptualDedupBroker,
)


def _digest(
    surface_id: str = "desktop-main",
    tile_key: str = "tile-0-0",
    content_hash: str = "abc123",
    seat_id: str | None = "seat-0",
    timestamp: float | None = 100.0,
) -> FrameTileDigest:
    return FrameTileDigest(
        surface_id=surface_id,
        tile_key=tile_key,
        content_hash=content_hash,
        seat_id=seat_id,
        timestamp=timestamp,
    )


def test_multi_seat_fanout_120_seats_single_leader() -> None:
    broker = MultiSeatCoherenceBroker(
        estimated_call_latency_ms=12.5,
        estimated_call_cost_usd=0.002,
    )
    seat_count = 120
    for idx in range(seat_count):
        broker.subscribe(f"seat-{idx}", "desktop-main", group_id="pool-a")

    assert len(broker.subscribers_for("desktop-main")) == seat_count
    assert len(broker.seats_in_group("pool-a")) == seat_count

    calls = 0

    def compute() -> dict[str, str]:
        nonlocal calls
        calls += 1
        return {"label": "ok"}

    result = broker.resolve_and_fanout(_digest(seat_id="seat-0"), compute)
    assert calls == 1
    assert result.value == {"label": "ok"}
    assert not result.stale_dropped
    assert result.fanout_receipt.fanout_misses == 1
    assert result.fanout_receipt.fanout_hits == seat_count - 1
    assert result.fanout_receipt.avoided_hosted_jev_calls == seat_count - 1
    assert result.fanout_receipt.jev_model == DEFAULT_HOSTED_JEV_MODEL
    assert result.fanout_receipt.fanout_elapsed_ms < 50.0

    # A follow-up request from another seat hits cache and fans out to all 120 seats
    cached_result = broker.resolve_and_fanout(_digest(seat_id="seat-42"), compute)
    assert calls == 1
    assert cached_result.decision.cached is True
    assert cached_result.fanout_receipt.fanout_hits == seat_count
    assert cached_result.fanout_receipt.fanout_misses == 0
    assert cached_result.fanout_receipt.avoided_hosted_jev_calls == seat_count

    snap = broker.snapshot()
    assert snap.fanout_requests == 2
    assert snap.fanout_misses == 1
    assert snap.fanout_hits == (seat_count - 1) + seat_count
    assert snap.avoided_hosted_jev_calls == (seat_count - 1) + seat_count
    assert snap.jev_model == DEFAULT_HOSTED_JEV_MODEL
    assert json.loads(json.dumps(snap.to_dict()))["jev_model"] == DEFAULT_HOSTED_JEV_MODEL


def test_dirty_tile_and_surface_invalidation_propagate_epochs() -> None:
    broker = MultiSeatCoherenceBroker()
    broker.subscribe("seat-a", "surf-1")
    broker.subscribe("seat-b", "surf-1")
    broker.subscribe("seat-c", "surf-2")

    assert broker.current_epoch("surf-1", "t1") == 0
    event_tile = broker.invalidate_tile("surf-1", "t1", reason="window_resized")
    assert event_tile.epoch == 1
    assert event_tile.tile_key == "t1"
    assert event_tile.notified_seats == ("seat-a", "seat-b")
    assert broker.current_epoch("surf-1", "t1") == 1
    assert broker.current_epoch("surf-1", "t2") == 0

    assert len(broker.peek_dirty_events("seat-a")) == 1
    assert len(broker.drain_dirty_events("seat-a")) == 1
    assert broker.drain_dirty_events("seat-a") == ()
    assert broker.peek_dirty_events("seat-c") == ()

    event_surface = broker.invalidate_surface("surf-1", reason="focus_changed")
    assert event_surface.epoch == 2
    assert event_surface.tile_key is None
    assert broker.current_epoch("surf-1", "t1") == 2
    assert broker.current_epoch("surf-1", "t2") == 2
    assert len(broker.drain_dirty_events("seat-b")) == 2
    assert json.loads(json.dumps(event_surface.to_dict()))["epoch"] == 2


def test_stale_epoch_fencing_drops_old_requests_and_writes() -> None:
    broker = MultiSeatCoherenceBroker()
    broker.subscribe("seat-1", "surf-fence")
    broker.invalidate_tile("surf-fence", "t0")
    assert broker.current_epoch("surf-fence", "t0") == 1

    calls = 0

    def compute() -> str:
        nonlocal calls
        calls += 1
        return "fresh"

    fenced = broker.resolve_and_fanout(
        _digest(surface_id="surf-fence", tile_key="t0", seat_id="seat-1"),
        compute,
        expected_epoch=0,
    )
    assert calls == 0
    assert fenced.stale_dropped is True
    assert fenced.value is None
    assert fenced.epoch == 1
    assert fenced.fanout_receipt.avoided_hosted_jev_calls == 0

    assert broker.record_fanout_write("surf-fence", "t0", 0, "h0", "stale") is False
    assert broker.record_fanout_write("surf-fence", "t0", 1, "h1", "ok") is True

    snap = broker.snapshot()
    assert snap.stale_epoch_drops == 2


def test_mid_flight_invalidation_fences_leader_result() -> None:
    broker = MultiSeatCoherenceBroker()
    broker.subscribe("seat-leader", "surf-race")
    entered = threading.Event()
    release = threading.Event()

    def slow_compute() -> str:
        entered.set()
        release.wait(timeout=5.0)
        return "stale-value"

    holder: list[object] = []

    def worker() -> None:
        res = broker.resolve_and_fanout(
            _digest(surface_id="surf-race", tile_key="t9", seat_id="seat-leader"),
            slow_compute,
        )
        holder.append(res)

    thread = threading.Thread(target=worker)
    thread.start()
    assert entered.wait(timeout=2.0)
    broker.invalidate_tile("surf-race", "t9", reason="mid_flight_dirty")
    release.set()
    thread.join(timeout=5.0)

    assert len(holder) == 1
    result = holder[0]
    assert result.stale_dropped is True
    assert result.value is None
    assert broker.snapshot().stale_epoch_drops >= 1


def test_concurrent_resolve_invalidate_and_subscribe_thread_safe() -> None:
    broker = MultiSeatCoherenceBroker()
    errors: list[BaseException] = []
    barrier = threading.Barrier(12)

    def seat_worker(idx: int) -> None:
        try:
            seat_id = f"seat-{idx}"
            barrier.wait(timeout=5.0)
            for step in range(25):
                broker.subscribe(seat_id, "shared", group_id="g1")
                if step % 7 == 0:
                    broker.invalidate_tile("shared", f"tile-{step % 3}")
                broker.resolve_and_fanout(
                    _digest(
                        surface_id="shared",
                        tile_key=f"tile-{step % 3}",
                        content_hash=f"h-{step % 2}",
                        seat_id=seat_id,
                        timestamp=float(time.monotonic()),
                    ),
                    lambda s=step: f"val-{s}",
                )
                if step % 9 == 0:
                    broker.unsubscribe(seat_id, "shared")
        except Exception as exc:  # noqa: BLE001  # pragma: no cover - surfaced by assert below
            errors.append(exc)

    threads = [threading.Thread(target=seat_worker, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors
    snap = broker.snapshot()
    assert snap.fanout_requests == 12 * 25
    assert snap.coherence_invalidations > 0


def test_unsubscribe_seat_cleans_groups_and_queues() -> None:
    broker = MultiSeatCoherenceBroker()
    broker.subscribe("seat-x", "s1", group_id="alpha")
    broker.subscribe("seat-x", "s2", group_id="alpha")
    broker.invalidate_tile("s1", "t1")
    removed = broker.unsubscribe_seat("seat-x")
    assert removed == 2
    assert broker.subscribers_for("s1") == ()
    assert broker.subscribers_for("s2") == ()
    assert broker.seats_in_group("alpha") == ()
    assert broker.peek_dirty_events("seat-x") == ()


def test_perceptual_dedup_broker_wire_in() -> None:
    dedup = PerceptualDedupBroker(
        estimated_call_latency_ms=5.0,
        estimated_call_cost_usd=0.001,
    )
    with pytest.raises(RuntimeError, match="No coherence broker attached"):
        dedup.resolve_with_coherence(_digest(), lambda: "v")

    coherence = dedup.create_coherence_broker()
    assert dedup.coherence_broker is coherence
    coherence.subscribe("seat-1", "desktop-main")
    coherence.subscribe("seat-2", "desktop-main")

    res = dedup.resolve_with_coherence(
        _digest(seat_id="seat-1"),
        lambda: {"ok": True},
    )
    assert res.value == {"ok": True}
    assert res.fanout_receipt.fanout_hits == 1
    assert json.loads(json.dumps(res.to_dict()))["fanout_receipt"]["jev_model"] == (
        DEFAULT_HOSTED_JEV_MODEL
    )

    other = MultiSeatCoherenceBroker(dedup)
    assert dedup.attach_coherence_broker(other) is other
    assert dedup.coherence_broker is other
