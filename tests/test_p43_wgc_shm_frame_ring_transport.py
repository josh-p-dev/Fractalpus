"""Real-behavior tests for P43.2 WGC SHM frame-ring transport.

Covers:
1. Sequence-numbered lock-free slot handoff, torn-read detection, and overwrite detection.
2. Multi-producer / multi-consumer (MPMC) concurrent dirty-tile handoff.
3. Wrap-around integrity, backpressure-aware eviction, and stale-reader recovery.
4. Sub-millisecond lock-free read latency.
5. Canon Law 1 enforcement and zero-invented-caps dynamic RAM layout scaling.
6. Live runtime integration between TemporalAVRingBuffer and SharedMemoryTileRing.
"""

from __future__ import annotations

import struct
import threading
import time
import uuid
from pathlib import Path

import pytest

from fractalpus.ghost_hands.blood_ring_shm_bridge import (
    CANON_LAW_1_ERROR,
    HEADER_SIZE,
    SLOT_STRIDE_BYTES,
    DirtyTileRect,
    SharedMemoryRingCursor,
    SharedMemoryTileRing,
    compute_shm_layout,
)
from fractalpus.ghost_hands.visual_cells.capture_ring_buffer import (
    TemporalAVRingBuffer,
    get_shared_av_ring_buffer,
)

_SEQLOCK_OFFSET_IN_SLOT = struct.calcsize("<QQiiIIQQB3x")


def test_seqlock_handoff_torn_read_and_overwrite_detection(tmp_path: Path) -> None:
    """Verify monotonic seqlock handoff, odd-seqlock torn-read detection, and overwrite detection."""
    shm_path = tmp_path / "seqlock_ring.shm"
    with SharedMemoryTileRing(path=shm_path, capacity=16) as ring:
        prev_slot = -1
        prev_epoch = 0
        prev_seqlock = 0

        for idx in range(6):
            res = ring.push(
                seat_id=f"seat-{idx}",
                tile_x=idx * 32,
                tile_y=idx * 16,
                tile_w=64,
                tile_h=64,
                delta_digest=f"dig-{idx}",
                payload_bytes=1024 + idx,
                perception_only=True,
            )
            assert res["ok"] is True
            assert res["slot_index"] == prev_slot + 1
            assert res["epoch"] > prev_epoch
            assert res["seqlock"] > prev_seqlock
            assert res["seqlock"] % 2 == 0

            read_res = ring.read_consistent(res["slot_index"])
            assert read_res["ok"] is True
            assert read_res["torn_read"] is False
            assert read_res["overwritten"] is False
            assert read_res["slot_index"] == res["slot_index"]
            assert read_res["epoch"] == res["epoch"]
            assert read_res["seqlock"] == res["seqlock"]
            assert read_res["seat_id"] == f"seat-{idx}"
            assert read_res["tile_x"] == idx * 32
            assert read_res["tile_y"] == idx * 16

            prev_slot = res["slot_index"]
            prev_epoch = res["epoch"]
            prev_seqlock = res["seqlock"]

        # Simulate an in-progress writer by writing an odd seqlock directly into slot 2's mmap region.
        target_slot = 2
        slot_base = HEADER_SIZE + (target_slot % ring.capacity) * SLOT_STRIDE_BYTES
        seqlock_pos = slot_base + _SEQLOCK_OFFSET_IN_SLOT
        original_seqlock_bytes = bytes(ring._mm[seqlock_pos : seqlock_pos + 4])
        try:
            ring._mm[seqlock_pos : seqlock_pos + 4] = struct.pack("<I", 7)
            torn = ring.read_consistent(target_slot, max_retries=4)
            assert torn["ok"] is False
            assert torn["torn_read"] is True
            assert torn["overwritten"] is False
            assert torn["requested_slot_index"] == target_slot
        finally:
            ring._mm[seqlock_pos : seqlock_pos + 4] = original_seqlock_bytes

        # Push enough additional tiles to wrap around and overwrite slot 0.
        for idx in range(6, 24):
            ring.push(
                seat_id=f"seat-{idx % 4}",
                tile_x=idx * 8,
                tile_y=0,
                tile_w=32,
                tile_h=32,
                delta_digest=f"wrap-{idx}",
                payload_bytes=512,
                perception_only=True,
            )

        overwritten = ring.read_consistent(0)
        assert overwritten["ok"] is False
        assert overwritten["overwritten"] is True
        assert overwritten["torn_read"] is False
        assert overwritten["requested_slot_index"] == 0
        assert overwritten["stored_slot_index"] != 0


def test_mpmc_concurrent_dirty_tile_handoff(tmp_path: Path) -> None:
    """Verify concurrent multi-producer / multi-consumer handoff without corruption or deadlock."""
    num_producers = 8
    tiles_per_producer = 40
    total_expected = num_producers * tiles_per_producer
    num_consumers = 4

    shm_path = tmp_path / "mpmc_ring.shm"
    with SharedMemoryTileRing(path=shm_path, capacity=512) as ring:
        cursors = [
            ring.create_cursor(reader_id=f"consumer-{i}", start_at="tail")
            for i in range(num_consumers)
        ]

        producers_done = threading.Event()
        errors: list[Exception] = []
        error_lock = threading.Lock()
        consumed_per_reader: list[list[dict[str, object]]] = [[] for _ in range(num_consumers)]

        def producer_worker(prod_id: int) -> None:
            try:
                for step in range(tiles_per_producer):
                    res = ring.push(
                        seat_id=f"seat-{prod_id}",
                        tile_x=prod_id * 100 + step,
                        tile_y=step * 8,
                        tile_w=64,
                        tile_h=64,
                        delta_digest=f"p{prod_id}-s{step}",
                        payload_bytes=2048,
                        perception_only=True,
                    )
                    assert res["ok"] is True
            except (AssertionError, RuntimeError, ValueError, OSError) as exc:
                with error_lock:
                    errors.append(exc)

        def consumer_worker(reader_idx: int) -> None:
            cursor = cursors[reader_idx]
            seen: list[dict[str, object]] = []
            try:
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    batch = cursor.read_batch(max_items=16)
                    if batch["slots"]:
                        seen.extend(batch["slots"])
                    elif producers_done.is_set() and len(seen) >= total_expected:
                        break
                    else:
                        time.sleep(0.0005)
                # Final drain after producers finish
                final_batch = cursor.read_batch()
                if final_batch["slots"]:
                    seen.extend(final_batch["slots"])
                consumed_per_reader[reader_idx] = seen
            except (AssertionError, RuntimeError, ValueError, OSError) as exc:
                with error_lock:
                    errors.append(exc)

        prod_threads = [
            threading.Thread(target=producer_worker, args=(p,), daemon=True)
            for p in range(num_producers)
        ]
        cons_threads = [
            threading.Thread(target=consumer_worker, args=(c,), daemon=True)
            for c in range(num_consumers)
        ]

        for t in cons_threads:
            t.start()
        for t in prod_threads:
            t.start()

        for t in prod_threads:
            t.join(timeout=15.0)
            assert not t.is_alive(), "Producer thread deadlocked"
        producers_done.set()

        for t in cons_threads:
            t.join(timeout=15.0)
            assert not t.is_alive(), "Consumer thread deadlocked"

        assert not errors, f"Concurrent MPMC errors: {errors!r}"

        hdr = ring.header()
        assert hdr["head_seq"] == total_expected
        assert hdr["evicted_count"] == 0

        for reader_idx, seen in enumerate(consumed_per_reader):
            assert len(seen) == total_expected, f"Reader {reader_idx} missed slots"
            slot_indices = [int(s["slot_index"]) for s in seen]
            epochs = [int(s["epoch"]) for s in seen]
            assert slot_indices == list(range(total_expected))
            assert all(epochs[i] >= epochs[i - 1] for i in range(1, len(epochs)))
            assert all(s["perception_only"] is True for s in seen)


def test_wrap_around_backpressure_and_stale_reader_recovery(tmp_path: Path) -> None:
    """Verify wrap-around eviction accounting and oldest_valid / latest stale-reader recovery."""
    shm_path = tmp_path / "wrap_ring.shm"
    with SharedMemoryTileRing(path=shm_path, capacity=16) as ring:
        oldest_cursor = ring.create_cursor(
            reader_id="stale-oldest",
            start_at="tail",
            recovery_policy="oldest_valid",
        )
        latest_cursor = ring.create_cursor(
            reader_id="stale-latest",
            start_at="tail",
            recovery_policy="latest",
        )

        for idx in range(64):
            ring.push(
                seat_id=f"seat-{idx % 4}",
                tile_x=idx * 4,
                tile_y=idx * 2,
                tile_w=32,
                tile_h=32,
                delta_digest=f"tile-{idx}",
                payload_bytes=128,
                perception_only=True,
            )

        bp = ring.backpressure_status()
        assert bp["capacity"] == 16
        assert bp["head_seq"] == 64
        assert bp["tail_seq"] == 48
        assert bp["wrapped"] is True
        assert bp["evicted_count"] == 48
        assert bp["retained_slots"] == 16
        assert bp["occupancy_ratio"] == 1.0
        assert bp["available_ram_bytes"] > 0

        # Stale reader with recovery_policy="oldest_valid" recovers to slot 48 and reads 48..63.
        first_read = oldest_cursor.read_next()
        assert first_read["ok"] is True
        assert first_read["has_data"] is True
        assert first_read["lapped"] is True
        assert first_read["dropped_count"] == 48
        assert first_read["recovered_to_seq"] == 48
        assert first_read["slot"]["slot_index"] == 48

        rest = oldest_cursor.read_batch()
        remaining_indices = [s["slot_index"] for s in rest["slots"]]
        assert remaining_indices == list(range(49, 64))

        # Stale reader with recovery_policy="latest" recovers to slot 63.
        latest_read = latest_cursor.read_next()
        assert latest_read["ok"] is True
        assert latest_read["has_data"] is True
        assert latest_read["lapped"] is True
        assert latest_read["recovered_to_seq"] == 63
        assert latest_read["dropped_count"] == 63
        assert latest_read["slot"]["slot_index"] == 63

        empty_read = latest_cursor.read_next()
        assert empty_read["ok"] is True
        assert empty_read["has_data"] is False
        assert empty_read["slot"] is None


def test_sub_millisecond_lock_free_read_latency(tmp_path: Path) -> None:
    """Verify read_consistent() and cursor.read_next() average well under 1.0 ms per read."""
    sample_count = 256
    shm_path = tmp_path / "latency_ring.shm"
    with SharedMemoryTileRing(path=shm_path, capacity=sample_count) as ring:
        for idx in range(sample_count):
            ring.push(
                seat_id="seat-bench",
                tile_x=idx % 1920,
                tile_y=idx % 1080,
                tile_w=64,
                tile_h=64,
                delta_digest=f"bench-{idx}",
                payload_bytes=4096,
                perception_only=True,
            )

        t0 = time.perf_counter_ns()
        for idx in range(sample_count):
            res = ring.read_consistent(idx)
            assert res["ok"] is True
        direct_avg_ms = ((time.perf_counter_ns() - t0) / 1_000_000.0) / sample_count
        assert direct_avg_ms < 1.0, f"read_consistent() avg latency {direct_avg_ms:.4f} ms >= 1.0 ms"

        cursor = ring.create_cursor(reader_id="bench-cursor", start_at="tail")
        t1 = time.perf_counter_ns()
        for _ in range(sample_count):
            step = cursor.read_next()
            assert step["ok"] is True
            assert step["has_data"] is True
        cursor_avg_ms = ((time.perf_counter_ns() - t1) / 1_000_000.0) / sample_count
        assert cursor_avg_ms < 1.0, f"cursor.read_next() avg latency {cursor_avg_ms:.4f} ms >= 1.0 ms"


def test_canon_law_1_and_zero_invented_caps_layout() -> None:
    """Verify Canon Law 1 rejects non-perception writes and layout scales dynamically with RAM."""
    with SharedMemoryTileRing(capacity=16) as ring:
        with pytest.raises(ValueError, match=CANON_LAW_1_ERROR):
            ring.push(
                seat_id="seat-0",
                tile_x=0,
                tile_y=0,
                tile_w=16,
                tile_h=16,
                perception_only=False,
            )

        with pytest.raises(ValueError, match=CANON_LAW_1_ERROR):
            ring.push(
                seat_id="seat-0",
                tile_x=0,
                tile_y=0,
                tile_w=16,
                tile_h=16,
                perception_only=True,
                event_kind="click_action",
            )

    layout_4g = compute_shm_layout(available_ram_bytes=4 * 1024**3)
    layout_16g = compute_shm_layout(available_ram_bytes=16 * 1024**3)
    assert layout_4g["perception_only"] is True
    assert layout_16g["perception_only"] is True
    assert layout_16g["capacity"] > layout_4g["capacity"]
    assert layout_16g["total_bytes"] > layout_4g["total_bytes"]


def test_temporal_av_ring_buffer_live_shm_integration(tmp_path: Path) -> None:
    """Verify TemporalAVRingBuffer + SharedMemoryTileRing live multi-seat dirty-tile transport."""
    channel = f"p43-live-{uuid.uuid4().hex[:8]}"
    buf = get_shared_av_ring_buffer(channel)
    assert isinstance(buf, TemporalAVRingBuffer)

    shm_path = tmp_path / "live_temporal.shm"
    ring = buf.attach_shm_ring(capacity=32, path=shm_path)
    try:
        cursor = buf.create_shm_cursor("world-reader", start_at="tail")
        assert isinstance(cursor, SharedMemoryRingCursor)

        buf.push_frame(
            b"frame-bytes-seat-a",
            seat_id="seat-a",
            dirty_tiles=[
                DirtyTileRect(x=10, y=20, w=64, h=64, seat_id="seat-a", delta_digest="rect-a"),
                {"x": 80, "y": 90, "w": 32, "h": 48, "delta_digest": "dict-a"},
            ],
        )
        buf.push_frame(
            b"frame-bytes-seat-b",
            seat_id="seat-b",
            dirty_tiles=[
                (128, 256, 64, 32),
            ],
        )
        buf.push_frame(
            b"frame-bytes-seat-c",
            seat_id="seat-c",
            dirty_tiles=(),
        )

        polled = buf.poll_shm_dirty_tiles("world-reader")
        assert polled["reader_id"] == "world-reader"
        assert polled["count"] == 4
        slots = polled["slots"]
        assert [(s["tile_x"], s["tile_y"], s["tile_w"], s["tile_h"]) for s in slots] == [
            (10, 20, 64, 64),
            (80, 90, 32, 48),
            (128, 256, 64, 32),
            (0, 0, 0, 0),
        ]
        assert [s["seat_id"] for s in slots] == ["seat-a", "seat-a", "seat-b", "seat-c"]
        assert polled["backpressure"]["head_seq"] == 4
        assert polled["backpressure"]["retained_slots"] == 4

        snap = buf.shared_world_state_snapshot()
        assert snap["shm_attached"] is True
        assert "world-reader" in snap["active_readers"]
        assert snap["frame_count"] == 3
        assert snap["total_bytes"] > 0
        assert snap["backpressure"]["head_seq"] == 4

        st = buf.stats()
        assert st["shm_attached"] is True
        assert st["shm_backpressure"]["head_seq"] == 4
    finally:
        ring.close()
