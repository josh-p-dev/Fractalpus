"""Behavioral tests for Cross-Seat Tile-Diff Streaming Broker (BD-1 #8153)."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from fractalpus.world_fabric.dxgi_dirty_delta_pipeline import DxgiDirtyDeltaPipeline
from fractalpus.world_fabric.tile_diff_stream_broker import TileDiffStreamBroker


def test_monotonic_sequence_rejects_duplicate_and_out_of_order() -> None:
    broker = TileDiffStreamBroker()
    broker.subscribe("seat-b")

    r1 = broker.publish_frame_delta(
        "seat-a",
        frame_id="f1",
        frame_version=1,
        width=128,
        height=64,
        tile_size=64,
        dirty_tiles=[(0, 0)],
    )
    assert r1.accepted is True
    assert r1.stream_seq == 1

    # Duplicate version rejected.
    r_dup = broker.publish_frame_delta(
        "seat-a",
        frame_id="f1-dup",
        frame_version=1,
        width=128,
        height=64,
        tile_size=64,
        dirty_tiles=[(0, 0)],
    )
    assert r_dup.accepted is False
    assert r_dup.reason == "stale_or_out_of_order"
    assert r_dup.stream_seq is None

    # Advance to version 5, then attempt stale version 3.
    r5 = broker.publish_frame_delta(
        "seat-a",
        frame_id="f5",
        frame_version=5,
        width=128,
        height=64,
        tile_size=64,
        dirty_tiles=[(1, 0)],
    )
    assert r5.accepted is True
    assert r5.stream_seq == 2

    r_stale = broker.publish_frame_delta(
        "seat-a",
        frame_id="f3",
        frame_version=3,
        width=128,
        height=64,
        tile_size=64,
        dirty_tiles=[(0, 0)],
    )
    assert r_stale.accepted is False
    assert r_stale.reason == "stale_or_out_of_order"

    metrics = broker.snapshot_metrics()
    assert metrics["stale_dropped"] == 2
    assert metrics["out_of_order_rejected"] == 2
    assert metrics["envelopes_published"] == 2


def test_cross_seat_fanout_and_self_filtering() -> None:
    broker = TileDiffStreamBroker()
    broker.subscribe("seat-a", filter_self=True)
    broker.subscribe("seat-b", filter_self=True)
    broker.subscribe("seat-c", filter_self=True)

    res = broker.publish_frame_delta(
        "seat-a",
        frame_id="frame-1",
        frame_version=1,
        width=128,
        height=64,
        tile_size=64,
        dirty_tiles=[(0, 0), (1, 0)],
        observations=[
            {"tile_col": 0, "tile_row": 0, "digest": "aaa", "raw_size": 1024, "deduplicated": False},
            {"tile_col": 1, "tile_row": 0, "digest": "bbb", "raw_size": 1024, "deduplicated": True},
        ],
    )
    assert res.accepted is True
    assert res.deduplicated_tiles == 1
    assert set(res.delivered_to) == {"seat-b", "seat-c"}
    assert broker.pending_count("seat-a") == 0

    b_msgs = broker.poll("seat-b")
    c_msgs = broker.poll("seat-c")
    assert len(b_msgs) == 1
    assert len(c_msgs) == 1
    assert b_msgs[0].deltas[0].digest == "aaa"
    assert b_msgs[0].deltas[1].deduplicated is True
    assert broker.pending_count("seat-b") == 0


def test_backpressure_coalescing_does_not_stall_fast_subscriber() -> None:
    broker = TileDiffStreamBroker()
    broker.subscribe("fast")
    broker.subscribe("slow-hwm", high_water_mark=1)
    broker.subscribe("slow-cb", backpressure_check=lambda: True)

    for v in (1, 2, 3):
        broker.publish_frame_delta(
            "producer",
            frame_id=f"f{v}",
            frame_version=v,
            width=128,
            height=64,
            tile_size=64,
            dirty_tiles=[(0, 0)],
            observations=[
                {"tile_col": 0, "tile_row": 0, "digest": f"d{v}", "raw_size": 64, "deduplicated": False},
            ],
        )

    fast_msgs = broker.poll("fast")
    slow_hwm_msgs = broker.poll("slow-hwm")
    slow_cb_msgs = broker.poll("slow-cb")

    assert [m.frame_version for m in fast_msgs] == [1, 2, 3]
    assert len(slow_hwm_msgs) == 1
    assert slow_hwm_msgs[0].deltas[0].digest == "d3"
    assert len(slow_cb_msgs) == 1
    assert slow_cb_msgs[0].deltas[0].digest == "d3"

    metrics = broker.snapshot_metrics()
    assert metrics["backpressured_events"] >= 3
    assert metrics["coalesced_events"] >= 3


def test_unbounded_subscribers_scale_without_caps() -> None:
    broker = TileDiffStreamBroker()
    count = 64
    for i in range(count):
        broker.subscribe(f"seat-{i}")

    res = broker.publish_frame_delta(
        "producer",
        frame_id="broadcast-1",
        frame_version=1,
        width=64,
        height=64,
        tile_size=64,
        dirty_tiles=[(0, 0)],
    )
    assert res.accepted is True
    assert len(res.delivered_to) == count
    assert broker.snapshot_metrics()["active_subscribers"] == count


def test_thread_safety_monotonic_stream_seq() -> None:
    broker = TileDiffStreamBroker()
    broker.subscribe("sink")
    num_threads = 8
    frames_per_thread = 15

    def _worker(tid: int) -> None:
        seat = f"seat-{tid}"
        for v in range(1, frames_per_thread + 1):
            broker.publish_frame_delta(
                seat,
                frame_id=f"{seat}-f{v}",
                frame_version=v,
                width=64,
                height=64,
                tile_size=64,
                dirty_tiles=[(0, 0)],
            )

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    msgs = broker.poll("sink")
    seqs = [m.stream_seq for m in msgs]
    assert len(seqs) == num_threads * frames_per_thread
    assert seqs == sorted(seqs)
    assert len(set(seqs)) == len(seqs)


def test_write_telemetry_receipt_atomic(tmp_path: Path) -> None:
    broker = TileDiffStreamBroker()
    broker.subscribe("seat-b")
    broker.publish_frame_delta(
        "seat-a",
        frame_id="f1",
        frame_version=1,
        width=64,
        height=64,
        tile_size=64,
        dirty_tiles=[(0, 0)],
    )

    receipt_path = tmp_path / "telemetry_receipt.json"
    written = broker.write_telemetry_receipt(receipt_path)
    assert written == receipt_path
    loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert loaded == broker.snapshot_metrics()


def test_dxgi_pipeline_wires_stream_broker_end_to_end() -> None:
    broker = TileDiffStreamBroker()
    broker.subscribe("observer-seat")
    pipeline = DxgiDirtyDeltaPipeline(tile_size=4, channels=4, stream_broker=broker)

    frame = bytes([10, 20, 30, 255] * 64)  # 8x8 RGBA = 4 tiles of 4x4
    res = pipeline.ingest_frame("source-seat", frame, 8, 8)

    assert res.frame_version == 1
    msgs = broker.poll("observer-seat")
    assert len(msgs) == 1
    assert msgs[0].source_seat_id == "source-seat"
    assert msgs[0].frame_id == res.frame_id
    assert len(msgs[0].deltas) == len(res.dirty_tiles)

    metrics = pipeline.snapshot_metrics()
    assert "stream_broker" in metrics
    assert metrics["stream_broker"]["envelopes_published"] == 1
    assert metrics["stream_broker"]["deliveries_total"] == 1
