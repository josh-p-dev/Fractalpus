"""Tests for BR-3 RSI Wave Compounding ROI & Regression Breaker."""

from __future__ import annotations

import json
import math
from pathlib import Path

from fractalpus.rsi.compounding_scorecard import compute_compounding_scorecard
from fractalpus.rsi.wave_roi_regression_breaker import (
    WaveRoiRegressionReport,
    evaluate_wave_roi_regression,
    write_wave_roi_receipt,
)


def test_negative_roi_regression_trips_with_exact_metrics() -> None:
    history = [
        {"pass_rate": 0.95, "latency_ms": 100.0, "token_efficiency": 1.0},
        {"pass_rate": 0.94, "latency_ms": 102.0, "token_efficiency": 1.0},
        {"pass_rate": 0.72, "latency_ms": 180.0, "token_efficiency": 0.7},
        {"pass_rate": 0.70, "latency_ms": 190.0, "token_efficiency": 0.65},
    ]
    report = evaluate_wave_roi_regression(history, window_size=2)
    assert isinstance(report, WaveRoiRegressionReport)
    assert report.tripped is True
    assert report.net_roi_delta < 0.0
    assert set(report.regressed_metrics) == {
        "pass_rate",
        "latency_ms",
        "token_efficiency",
    }
    assert report.reason == "negative_roi_regression"
    assert report.recommended_action == "rollback_and_quarantine"


def test_compounding_pass_returns_untripped_positive_roi() -> None:
    history = [
        {"pass_rate": 0.80, "latency_ms": 200.0, "token_efficiency": 0.8},
        {"pass_rate": 0.82, "latency_ms": 190.0, "token_efficiency": 0.85},
        {"pass_rate": 0.92, "latency_ms": 120.0, "token_efficiency": 1.15},
        {"pass_rate": 0.94, "latency_ms": 110.0, "token_efficiency": 1.25},
    ]
    report = evaluate_wave_roi_regression(history, window_size=2)
    assert report.tripped is False
    assert report.net_roi_delta > 0.0
    assert report.regressed_metrics == ()
    assert report.reason == "healthy"
    assert report.recommended_action == "continue_compounding"


def test_single_noisy_outlier_does_not_trip_breaker() -> None:
    history = [
        {"pass_rate": 0.92, "latency_ms": 120.0, "token_efficiency": 1.0},
        {"pass_rate": 0.93, "latency_ms": 118.0, "token_efficiency": 1.02},
        {"pass_rate": 0.92, "latency_ms": 121.0, "token_efficiency": 1.01},
        # Recent window: 2 healthy waves + 1 severe outlier
        {"pass_rate": 0.93, "latency_ms": 115.0, "token_efficiency": 1.03},
        {"pass_rate": 0.94, "latency_ms": 112.0, "token_efficiency": 1.05},
        {"pass_rate": 0.25, "latency_ms": 950.0, "token_efficiency": 0.2},
    ]
    report = evaluate_wave_roi_regression(history, window_size=3)
    assert report.tripped is False
    assert report.regressed_metrics == ()
    assert report.net_roi_delta > 0.0
    assert report.reason == "outlier_absorbed"


def test_invalid_and_non_finite_telemetry_fails_closed() -> None:
    bad_histories = [
        [{"pass_rate": math.nan, "latency_ms": 100.0, "token_efficiency": 1.0}],
        [{"pass_rate": 0.9, "latency_ms": math.inf, "token_efficiency": 1.0}],
        [{"pass_rate": 0.9, "latency_ms": -5.0, "token_efficiency": 1.0}],
        [{"pass_rate": 0.9, "latency_ms": 100.0}],  # missing token metric
        [{"pass_rate": True, "latency_ms": 100.0, "token_efficiency": 1.0}],
        ["not-a-mapping"],  # type: ignore[list-item]
    ]
    for bad in bad_histories:
        report = evaluate_wave_roi_regression(bad)
        assert report.tripped is True
        assert report.reason == "invalid_telemetry"
        assert report.recommended_action == "halt_and_inspect_telemetry"


def test_scorecard_wiring_and_atomic_receipt_write(tmp_path: Path) -> None:
    receipt_path = tmp_path / ".ops" / "wave_roi_receipt.json"
    history = [
        {"pass_rate": 0.85, "latency_ms": 180.0, "tokens_per_pass": 1000.0},
        {"pass_rate": 0.92, "latency_ms": 120.0, "tokens_per_pass": 800.0},
    ]
    card = compute_compounding_scorecard(
        tmp_path,
        wave_history=history,
        roi_receipt_path=receipt_path,
    )
    breaker = card["wave_roi_regression_breaker"]
    assert breaker["tripped"] is False
    assert breaker["net_roi_delta"] > 0.0
    assert receipt_path.is_file()

    loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert loaded == breaker
    assert not list(receipt_path.parent.glob("*.tmp"))

    # Direct helper check
    extra_receipt = tmp_path / ".ops" / "direct_receipt.json"
    report = evaluate_wave_roi_regression(history)
    written = write_wave_roi_receipt(report, extra_receipt)
    assert written == extra_receipt
    assert json.loads(extra_receipt.read_text(encoding="utf-8"))["reason"] == "healthy"
