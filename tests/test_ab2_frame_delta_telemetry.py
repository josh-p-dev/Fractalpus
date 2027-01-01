"""Behavioral tests for AB-2 frame-delta telemetry and DirtyTileIndex wiring."""

from __future__ import annotations

import json
import threading

import pytest

from fractalpus.world_fabric.dirty_tile_index import DirtyTileIndex
from fractalpus.world_fabric.frame_delta_telemetry import (
    FrameDeltaTelemetryCollector,
    FrameDeltaTelemetrySample,
    FrameDeltaTelemetrySummary,
    InvalidationBurstReceipt,
)


def _make_frame(width: int, height: int, channels: int = 4, fill: int = 0) -> bytearray:
    return bytearray([fill]) * (width * height * channels)


def _paint_rect(
    buf: bytearray,
    width: int,
    channels: int,
    x: int,
    y: int,
    w: int,
    h: int,
    value: int,
) -> None:
    stride = width * channels
    for row in range(y, y + h):
        start = row * stride + x * channels
        end = start + w * channels
        buf[start:end] = bytes([value]) * (w * channels)


class _StepClock:
    def __init__(self, step_sec: float = 0.005) -> None:
        self._now = 100.0
        self._step_sec = step_sec

    def __call__(self) -> float:
        current = self._now
        self._now += self._step_sec
        return current


def test_compression_metrics_zero_and_real_frame_buffers() -> None:
    collector = FrameDeltaTelemetryCollector(clock=_StepClock())

    # Zero-byte / identical-frame edge case must not raise ZeroDivisionError
    zero_sample = collector.record_delta_encode(
        seat_id="seat-a",
        stream_id="main",
        frame_version=1,
        raw_frame_bytes=0,
        raw_changed_tile_bytes=0,
        compressed_delta_bytes=0,
        dirty_tiles=0,
        total_tiles=0,
    )
    assert isinstance(zero_sample, FrameDeltaTelemetrySample)
    assert zero_sample.compression_ratio == 0.0
    assert zero_sample.byte_savings_bytes == 0
    assert zero_sample.byte_savings_ratio == 0.0
    assert zero_sample.dirty_tile_churn_ratio == 0.0

    # Real frame buffers through DirtyTileIndex: identical, small dirty-rect, full-frame
    idx = DirtyTileIndex(tile_size=32, telemetry=collector, seat_id="seat-b", stream_id="win-1")
    frame = _make_frame(64, 64, channels=4, fill=12)
    raw_len = len(frame)
    idx.update_frame(bytes(frame), 64, 64, channels=4)

    # Identical frame delta
    empty_delta = idx.export_delta(bytes(frame), 64, 64, channels=4)
    assert empty_delta.changed_tiles == ()
    assert empty_delta.compressed_size == 0

    # Small dirty-rect edit (1 of 4 tiles)
    edited = bytearray(frame)
    _paint_rect(edited, 64, 4, 36, 36, 12, 12, 240)
    small_delta = idx.compute_delta(bytes(edited), 64, 64, channels=4)
    assert len(small_delta.changed_tiles) == 1
    assert 0 < small_delta.compressed_size < small_delta.raw_changed_size

    # Full-frame change (4 of 4 tiles)
    full_frame = _make_frame(64, 64, channels=4, fill=77)
    full_delta = idx.export_delta(bytes(full_frame), 64, 64, channels=4)
    assert len(full_delta.changed_tiles) == 4
    assert full_delta.compressed_size < raw_len

    summary = idx.telemetry_summary()
    assert isinstance(summary, FrameDeltaTelemetrySummary)
    assert summary.delta_encode_count == 3
    assert summary.compression_ratio > 1.0
    assert summary.byte_savings_bytes_total > 0
    assert 0.0 < summary.byte_savings_ratio < 1.0
    assert json.loads(json.dumps(summary.to_dict())) == summary.to_dict()


def test_burst_detection_and_deterministic_latency_with_injected_clock() -> None:
    clock = _StepClock(step_sec=0.0125)  # 12.5 ms per call
    collector = FrameDeltaTelemetryCollector(
        clock=clock,
        burst_churn_threshold=0.75,
        burst_invalidated_box_threshold=5,
        burst_window_size=4,
        burst_min_events=1,
    )

    # Below thresholds -> no burst
    collector.record_frame_diff(
        seat_id="s1",
        stream_id="st1",
        frame_version=1,
        raw_frame_bytes=4096,
        dirty_tiles=1,
        total_tiles=4,
        invalidated_box_count=1,
        preserved_box_count=10,
        invalidation_latency_ms=2.5,
    )
    assert collector.burst_receipts(seat_id="s1", stream_id="st1") == ()

    # High dirty-tile churn -> burst receipt emitted
    collector.record_frame_diff(
        seat_id="s1",
        stream_id="st1",
        frame_version=2,
        raw_frame_bytes=4096,
        dirty_tiles=3,
        total_tiles=4,
        invalidated_box_count=2,
        preserved_box_count=8,
        invalidation_latency_ms=7.5,
    )
    # High invalidated box count -> burst receipt emitted
    collector.record_invalidation(
        seat_id="s1",
        stream_id="st1",
        frame_version=2,
        dirty_tiles=1,
        total_tiles=4,
        invalidated_box_count=6,
        preserved_box_count=2,
        invalidation_latency_ms=10.0,
        reason="layout_reflow",
    )

    bursts = collector.burst_receipts(seat_id="s1", stream_id="st1")
    assert len(bursts) == 2
    assert isinstance(bursts[0], InvalidationBurstReceipt)
    assert bursts[0].trigger == "dirty_tile_churn"
    assert bursts[1].trigger == "invalidated_boxes"
    assert bursts[1].reason == "layout_reflow"
    assert json.loads(json.dumps(bursts[1].to_dict())) == bursts[1].to_dict()

    # Deterministic latency from DirtyTileIndex using injected clock
    idx = DirtyTileIndex(tile_size=32, telemetry=collector, seat_id="s2", stream_id="st2")
    frame = _make_frame(64, 64, channels=4, fill=1)
    idx.update_frame(bytes(frame), 64, 64, channels=4)
    s2_summary = idx.telemetry_summary()
    assert s2_summary.frame_diff_count == 1
    assert s2_summary.invalidation_latency_ms_total == pytest.approx(12.5)


def test_multi_seat_concurrent_isolation_without_static_cap() -> None:
    collector = FrameDeltaTelemetryCollector()
    seat_count = 40
    samples_per_seat = 10
    errors: list[Exception] = []

    def worker(seat_idx: int) -> None:
        try:
            seat_id = f"seat-{seat_idx}"
            stream_id = f"stream-{seat_idx % 3}"
            for i in range(samples_per_seat):
                collector.record_frame_diff(
                    seat_id=seat_id,
                    stream_id=stream_id,
                    frame_version=i + 1,
                    raw_frame_bytes=1024,
                    dirty_tiles=1,
                    total_tiles=4,
                    invalidated_box_count=1,
                    preserved_box_count=3,
                    invalidation_latency_ms=1.0,
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(seat_count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    fleet = collector.fleet_summary()
    assert fleet.sample_count == seat_count * samples_per_seat
    assert fleet.raw_frame_bytes_total == seat_count * samples_per_seat * 1024
    assert fleet.dirty_tiles_total == seat_count * samples_per_seat

    # Verify per-seat isolation
    seat_0 = collector.summary(seat_id="seat-0", stream_id="stream-0")
    assert seat_0.sample_count == samples_per_seat
    assert seat_0.raw_frame_bytes_total == samples_per_seat * 1024

    # Verify scoped reset
    collector.reset(seat_id="seat-0", stream_id="stream-0")
    assert collector.summary(seat_id="seat-0", stream_id="stream-0").sample_count == 0
    assert collector.summary(seat_id="seat-1", stream_id="stream-1").sample_count == samples_per_seat


def test_dirty_tile_index_end_to_end_telemetry_receipt() -> None:
    idx = DirtyTileIndex(tile_size=32, seat_id="e2e-seat", stream_id="e2e-stream")
    assert isinstance(idx.telemetry_collector, FrameDeltaTelemetryCollector)

    frame = _make_frame(64, 64, channels=4, fill=5)
    idx.update_frame(bytes(frame), 64, 64, channels=4)
    idx.register_box("b1", (4, 4, 16, 16), source="uia", label="ok")
    idx.register_box("b2", (36, 36, 16, 16), source="som", label="cancel")

    idx.invalidate_region(0, 0, 24, 24, reason="click")
    _paint_rect(frame, 64, 4, 40, 40, 8, 8, 200)
    idx.export_delta(bytes(frame), 64, 64, channels=4)

    receipt = idx.telemetry_receipt()
    assert receipt["seat_id"] == "e2e-seat"
    assert receipt["stream_id"] == "e2e-stream"
    summary_dict = receipt["summary"]
    assert summary_dict["frame_diff_count"] == 1
    assert summary_dict["invalidation_count"] == 1
    assert summary_dict["delta_encode_count"] == 1
    assert summary_dict["invalidated_box_count_total"] == 1
    assert json.loads(json.dumps(receipt)) == receipt
