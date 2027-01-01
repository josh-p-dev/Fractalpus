"""Behavioral and adversarial tests for control_room_latency_stream (BQ-1 #8204)."""

from __future__ import annotations

import json
import math
from pathlib import Path

from fractalpus.hud.control_room_latency_stream import (
    LatencyHistogramFrame,
    build_control_room_latency_frame,
    persist_control_room_latency_frame,
)
from fractalpus.hud.control_room_stream import build_mission_control_frame


def test_percentile_frame_100_samples_nearest_rank_and_strict_json() -> None:
    samples = [float(i) for i in range(1, 101)]
    frame = build_control_room_latency_frame(
        samples=samples,
        backpressure_state={
            "queue_depth": 12,
            "ram_used_pct": 64.5,
            "rate_limit_429_count": 0,
            "retry_after_s": 0.0,
        },
    )

    assert isinstance(frame, LatencyHistogramFrame)
    assert frame.sample_count == 100
    assert frame.rejected_samples == 0
    assert frame.p50_ms == 50.0
    assert frame.p95_ms == 95.0
    assert frame.p99_ms == 99.0
    assert frame.p50_ms <= frame.p95_ms <= frame.p99_ms
    assert frame.min_ms == 1.0
    assert frame.max_ms == 100.0
    assert frame.backpressure["queue_depth"] == 12
    assert frame.backpressure["ram_used_pct"] == 64.5
    assert frame.backpressure["throttled"] is False

    encoded = frame.to_json()
    parsed = json.loads(encoded)
    assert parsed["sample_count"] == 100
    assert parsed["p50_ms"] == 50.0
    json.dumps(parsed, allow_nan=False)


def test_non_finite_and_negative_samples_rejected_and_counted() -> None:
    samples: list[object] = [
        10.0,
        20.0,
        30.0,
        float("nan"),
        float("inf"),
        float("-inf"),
        -0.01,
        -100.0,
        True,
        "invalid",
    ]
    frame = build_control_room_latency_frame(
        samples=samples,
        backpressure_state={
            "queue_depth": float("nan"),
            "ram_used_pct": float("inf"),
            "rate_limit_429_count": 2,
            "retry_after_s": 1.5,
        },
    )

    assert frame.sample_count == 3
    assert frame.rejected_samples == 7
    assert frame.p50_ms == 20.0
    assert frame.p95_ms == 30.0
    assert frame.p99_ms == 30.0
    assert frame.backpressure["queue_depth"] == 0
    assert frame.backpressure["ram_used_pct"] == 0.0
    assert frame.backpressure["rate_limit_429_count"] == 2
    assert frame.backpressure["throttled"] is True

    encoded = frame.to_json()
    parsed = json.loads(encoded)
    for key in ("p50_ms", "p95_ms", "p99_ms", "min_ms", "max_ms", "mean_ms"):
        assert math.isfinite(parsed[key])


def test_empty_sample_stream_returns_zero_frame_without_error() -> None:
    frame = build_control_room_latency_frame(samples=[])

    assert frame.sample_count == 0
    assert frame.rejected_samples == 0
    assert frame.p50_ms == 0.0
    assert frame.p95_ms == 0.0
    assert frame.p99_ms == 0.0
    assert frame.min_ms == 0.0
    assert frame.max_ms == 0.0
    assert frame.mean_ms == 0.0
    assert json.loads(frame.to_json())["sample_count"] == 0


def test_persist_frame_atomic_roundtrip(tmp_path: Path) -> None:
    frame = build_control_room_latency_frame(samples=[5.0, 15.0, 25.0])
    out = tmp_path / "latency_snapshot.json"
    written = persist_control_room_latency_frame(frame, out)

    assert written == out
    assert out.is_file()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["sample_count"] == 3
    assert data["p50_ms"] == 15.0


def test_control_room_stream_wiring_emits_latency_histogram(tmp_path: Path) -> None:
    frame = build_mission_control_frame(
        tmp_path,
        latency_samples=[12.0, 24.0, 48.0, 96.0],
        backpressure_state={"queue_depth": 4, "ram_used_pct": 51.2},
    )

    assert "latency_histogram" in frame
    hist = frame["latency_histogram"]
    assert hist["sample_count"] == 4
    assert hist["rejected_samples"] == 0
    assert hist["p50_ms"] <= hist["p95_ms"] <= hist["p99_ms"]
    assert hist["backpressure"]["queue_depth"] == 4
    json.dumps(frame, allow_nan=False)
