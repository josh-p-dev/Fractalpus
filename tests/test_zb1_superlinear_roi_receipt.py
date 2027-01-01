"""Behavioral tests for Superlinear Fanout ROI Receipt Generator (ZB-1 #7727)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.world_fabric.native_read_share_metrics_bridge import (
    build_roi_receipt_from_summaries,
)
from fractalpus.world_fabric.superlinear_roi_receipt import (
    SUPERLINEAR_ROI_RECEIPT_SCHEMA,
    build_superlinear_roi_receipt,
    evaluate_seat_scaling_curve,
    score_seat_scale_point,
    write_roi_receipt,
)


def _sample_scaling_curve() -> list[tuple[int, dict[str, object]]]:
    """Synthetic 10 -> 25 -> 50 -> 100 concurrent desktop seat curve."""
    return [
        (
            10,
            {
                "total_lookups": 100,
                "hits": 40,
                "stale_read_faults": 0,
                "cross_agent_reuse_hits": 15,
                "solo_hits": 25,
                "unique_keys": 20,
                "sub_ms_zero_cost_hits": 35,
                "total_latency_ms": 600.0,
                "total_cold_latency_ms": 1000.0,
                "total_cost_usd": 0.60,
                "total_cold_cost_usd": 1.00,
                "bytes_served": 6000,
                "cold_baseline_bytes": 10000,
            },
        ),
        (
            25,
            {
                "total_lookups": 250,
                "hits": 160,
                "stale_read_faults": 0,
                "cross_agent_reuse_hits": 100,
                "solo_hits": 60,
                "unique_keys": 30,
                "sub_ms_zero_cost_hits": 150,
                "total_latency_ms": 900.0,
                "total_cold_latency_ms": 2500.0,
                "total_cost_usd": 0.90,
                "total_cold_cost_usd": 2.50,
                "bytes_served": 9000,
                "cold_baseline_bytes": 25000,
            },
        ),
        (
            50,
            {
                "total_lookups": 500,
                "hits": 410,
                "stale_read_faults": 0,
                "cross_agent_reuse_hits": 320,
                "solo_hits": 90,
                "unique_keys": 40,
                "sub_ms_zero_cost_hits": 400,
                "total_latency_ms": 1000.0,
                "total_cold_latency_ms": 5000.0,
                "total_cost_usd": 1.00,
                "total_cold_cost_usd": 5.00,
                "bytes_served": 10000,
                "cold_baseline_bytes": 50000,
            },
        ),
        (
            100,
            {
                "total_lookups": 1000,
                "hits": 920,
                "stale_read_faults": 0,
                "cross_agent_reuse_hits": 800,
                "solo_hits": 120,
                "unique_keys": 50,
                "sub_ms_zero_cost_hits": 910,
                "total_latency_ms": 800.0,
                "total_cold_latency_ms": 10000.0,
                "total_cost_usd": 0.80,
                "total_cold_cost_usd": 10.00,
                "bytes_served": 8000,
                "cold_baseline_bytes": 100000,
            },
        ),
    ]


def test_scaling_curve_receipt_proves_superlinear_roi() -> None:
    curve = _sample_scaling_curve()
    receipt = build_superlinear_roi_receipt(curve, curve_name="desktop_10_to_100", prefer_native=False)

    assert receipt.schema_version == SUPERLINEAR_ROI_RECEIPT_SCHEMA
    assert receipt.curve_name == "desktop_10_to_100"
    assert receipt.seat_counts == (10, 25, 50, 100)
    assert receipt.min_seats == 10
    assert receipt.max_seats == 100
    assert receipt.start_sub_ms_zero_cost_hit_rate == pytest.approx(0.35)
    assert receipt.end_sub_ms_zero_cost_hit_rate == pytest.approx(0.91)
    assert receipt.hit_rate_climbing is True
    assert receipt.latency_dropping is True
    assert receipt.cost_dropping is True
    assert receipt.all_coherency_verified is True
    assert receipt.is_superlinear is True
    assert receipt.backends_used == ("python_stdlib_fallback",)
    assert receipt.native_backend_used is False
    assert receipt.total_bytes_saved == 4000 + 16000 + 40000 + 92000
    assert receipt.peak_fan_out_multiplier > 10.0
    assert receipt.peak_read_share_lift > 0.7
    assert len(receipt.receipt_digest) == 64


def test_coherency_fault_invalidates_superlinear() -> None:
    curve = _sample_scaling_curve()
    seats_100, summary_100 = curve[-1]
    faulty = dict(summary_100)
    faulty["stale_read_faults"] = 3
    curve[-1] = (seats_100, faulty)

    receipt = build_superlinear_roi_receipt(curve, prefer_native=False)
    assert receipt.all_coherency_verified is False
    assert receipt.is_superlinear is False


def test_deterministic_digest_stability() -> None:
    curve = _sample_scaling_curve()
    reversed_curve = list(reversed(curve))
    r1 = build_superlinear_roi_receipt(curve, prefer_native=False)
    r2 = build_superlinear_roi_receipt(reversed_curve, prefer_native=False)
    assert r1.receipt_digest == r2.receipt_digest
    assert r1.seat_counts == (10, 25, 50, 100)
    assert r2.seat_counts == (10, 25, 50, 100)


def test_invalid_inputs_rejected() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        evaluate_seat_scaling_curve([])
    with pytest.raises(TypeError, match="not bool"):
        score_seat_scale_point(True, {"total_lookups": 10}, prefer_native=False)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="positive"):
        score_seat_scale_point(0, {"total_lookups": 10}, prefer_native=False)
    with pytest.raises(ValueError, match="finite"):
        score_seat_scale_point(
            10, {"total_lookups": 10, "total_latency_ms": math.nan}, prefer_native=False
        )
    with pytest.raises(ValueError, match="non-negative"):
        score_seat_scale_point(
            10, {"total_lookups": 10, "total_cost_usd": -0.5}, prefer_native=False
        )
    with pytest.raises(TypeError, match="not bool"):
        score_seat_scale_point(
            10, {"total_lookups": 10, "hits": False}, prefer_native=False
        )


def test_write_roi_receipt_and_bridge_roundtrip(tmp_path: Path) -> None:
    curve = _sample_scaling_curve()
    receipt = build_roi_receipt_from_summaries(
        curve, curve_name="bridge_roundtrip", prefer_native=False
    )
    out_file = tmp_path / "nested" / "roi_receipt.json"
    written = write_roi_receipt(receipt, out_file)

    assert written == out_file
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["schema_version"] == SUPERLINEAR_ROI_RECEIPT_SCHEMA
    assert data["receipt_digest"] == receipt.receipt_digest
    assert data["is_superlinear"] is True
    assert data["seat_counts"] == [10, 25, 50, 100]
