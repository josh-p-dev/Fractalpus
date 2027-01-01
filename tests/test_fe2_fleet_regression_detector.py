"""Behavioral and adversarial tests for FE-2 #8919 Fleet Regression Detector."""

from __future__ import annotations

import ast
import json
import math
import re
from pathlib import Path

from fractalpus.telemetry_cells.fleet_regression_detector import (
    DEFAULT_MIN_BASELINE_SAMPLES,
    FleetRegressionDetector,
    TelemetrySampleV1,
    detect_fleet_regressions,
)
from fractalpus.telemetry_cells.slo_burn_rate_engine import evaluate_fleet_burn_rates

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DETECTOR_PATH = _REPO_ROOT / "fractalpus" / "telemetry_cells" / "fleet_regression_detector.py"
_ENGINE_PATH = _REPO_ROOT / "fractalpus" / "telemetry_cells" / "slo_burn_rate_engine.py"

_ETA_PATTERN = re.compile(r"\beta\b", re.IGNORECASE)
_EST_TIME_PATTERN = re.compile(r"estimated\s+time", re.IGNORECASE)
_TTE_PATTERN = re.compile(r"time[- ]to[- ]exhaustion", re.IGNORECASE)


def _assert_no_eta(text: str) -> None:
    assert _ETA_PATTERN.search(text) is None, f"Unexpected ETA token in: {text!r}"
    assert _EST_TIME_PATTERN.search(text) is None, f"Unexpected estimated time phrase in: {text!r}"
    assert _TTE_PATTERN.search(text) is None, f"Unexpected time-to-exhaustion phrase in: {text!r}"


def test_stable_baseline_returns_no_regressions() -> None:
    samples = [
        TelemetrySampleV1(
            subsystem="router",
            latency_ms=100.0 + (i % 3) * 1.5,
            error_rate=0.01 + (i % 2) * 0.001,
        )
        for i in range(25)
    ]
    report = detect_fleet_regressions(samples)
    assert report.regressions == []
    assert report.baseline_sample_count == DEFAULT_MIN_BASELINE_SAMPLES * 2
    assert report.evaluated_sample_count == (25 - DEFAULT_MIN_BASELINE_SAMPLES) * 2
    _assert_no_eta(json.dumps(report.to_dict()))
    _assert_no_eta(report.render_markdown())


def test_latency_5x_spike_triggers_alert_with_subsystem_and_z_score() -> None:
    samples = [
        TelemetrySampleV1(
            subsystem="scheduler",
            latency_ms=100.0 + (i % 4 - 1.5),
            error_rate=0.01,
        )
        for i in range(12)
    ]
    samples.append(TelemetrySampleV1(subsystem="scheduler", latency_ms=500.0, error_rate=0.01))

    report = detect_fleet_regressions(samples, z_threshold=3.0)
    assert len(report.regressions) >= 1
    latency_alerts = [a for a in report.regressions if a.subsystem == "scheduler" and a.metric == "latency"]
    assert len(latency_alerts) == 1

    alert = latency_alerts[0]
    assert alert.z_score >= 3.0
    assert alert.severity == "CRITICAL"
    assert math.isfinite(alert.ewma)
    assert alert.current_value == 500.0

    formatted = alert.format_alert()
    assert "scheduler" in formatted
    assert f"{alert.z_score:.2f}" in formatted
    _assert_no_eta(formatted)
    _assert_no_eta(alert.reason)
    _assert_no_eta(json.dumps(report.to_dict()))
    md = report.render_markdown()
    assert "scheduler" in md
    assert f"{alert.z_score:.2f}" in md
    _assert_no_eta(md)


def test_error_rate_spike_detected_for_target_subsystem() -> None:
    samples = [
        {"subsystem": "worker-pool", "error_rate": 0.005 + (i % 3) * 0.001}
        for i in range(15)
    ]
    samples.append({"subsystem": "other-svc", "error_rate": 0.005})
    samples.append({"subsystem": "worker-pool", "error_rate": 0.25})

    report = detect_fleet_regressions(samples, z_threshold=3.0)
    assert len(report.regressions) == 1
    alert = report.regressions[0]
    assert alert.subsystem == "worker-pool"
    assert alert.metric == "error_rate"
    assert alert.z_score >= 3.0
    assert "worker-pool" in alert.format_alert()
    _assert_no_eta(alert.format_alert())


def test_zero_variance_baseline_detects_5x_spike_without_zero_division() -> None:
    samples = [
        TelemetrySampleV1(subsystem="bus-gateway", latency_ms=20.0, error_rate=0.0)
        for _ in range(10)
    ]
    samples.append(TelemetrySampleV1(subsystem="bus-gateway", latency_ms=100.0, error_rate=0.0))

    report = detect_fleet_regressions(samples)
    assert len(report.regressions) == 1
    alert = report.regressions[0]
    assert alert.subsystem == "bus-gateway"
    assert alert.metric == "latency"
    assert alert.baseline_std == 0.0
    assert alert.z_score >= 3.0
    assert math.isfinite(alert.z_score)
    _assert_no_eta(alert.format_alert())


def test_insufficient_baseline_samples_does_not_alert() -> None:
    samples = [
        TelemetrySampleV1(subsystem="cold-start", latency_ms=10.0),
        TelemetrySampleV1(subsystem="cold-start", latency_ms=10.0),
        TelemetrySampleV1(subsystem="cold-start", latency_ms=10.0),
        TelemetrySampleV1(subsystem="cold-start", latency_ms=9999.0),
    ]
    report = detect_fleet_regressions(samples, min_baseline_samples=5)
    assert report.regressions == []
    assert report.baseline_sample_count == 4
    assert report.evaluated_sample_count == 0


def test_non_finite_and_negative_values_skipped_safely() -> None:
    samples = [
        TelemetrySampleV1(subsystem="ingest", latency_ms=50.0 + (i % 2))
        for i in range(8)
    ]
    samples.extend(
        [
            TelemetrySampleV1(subsystem="ingest", latency_ms=float("nan")),
            TelemetrySampleV1(subsystem="ingest", latency_ms=float("inf")),
            TelemetrySampleV1(subsystem="ingest", latency_ms=float("-inf")),
            TelemetrySampleV1(subsystem="ingest", latency_ms=-12.0),
            TelemetrySampleV1(subsystem="ingest", latency_ms=51.0),
        ]
    )
    report = detect_fleet_regressions(samples)
    assert report.regressions == []
    assert report.evaluated_sample_count == 4


def test_streaming_detector_supports_metric_name_value_form() -> None:
    detector = FleetRegressionDetector(min_baseline_samples=5, z_threshold=3.0)
    for i in range(6):
        alerts = detector.update_sample(
            TelemetrySampleV1(subsystem="verifier", metric_name="latency", value=40.0 + (i % 2))
        )
        assert alerts == []

    spike_alerts = detector.update_sample(
        TelemetrySampleV1(subsystem="verifier", metric_name="latency", value=250.0)
    )
    assert len(spike_alerts) == 1
    assert spike_alerts[0].subsystem == "verifier"
    assert spike_alerts[0].metric == "latency"
    assert spike_alerts[0].z_score >= 3.0


def test_slo_burn_rate_engine_wiring_backwards_compatible() -> None:
    records = [
        {"workspace": "ws-a", "sli": "ci_first_pass", "window": "1h", "total": 1000, "bad": 5},
        {"workspace": "ws-a", "sli": "ci_first_pass", "window": "6h", "total": 1000, "bad": 5},
    ]
    plain = evaluate_fleet_burn_rates(records)
    assert plain.overall_severity == "HEALTHY"
    assert plain.regression_report is None
    assert "regression_report" not in plain.to_dict()
    assert "## Fleet Telemetry Regressions" not in plain.render_markdown()

    reg_samples = [
        TelemetrySampleV1(subsystem="ci-runner", latency_ms=10.0 + (i % 2) * 0.5)
        for i in range(10)
    ]
    reg_samples.append(TelemetrySampleV1(subsystem="ci-runner", latency_ms=80.0))

    wired = evaluate_fleet_burn_rates(records, regression_samples=reg_samples)
    assert wired.overall_severity == "HEALTHY"
    assert wired.regression_report is not None
    assert len(wired.regression_report.regressions) == 1
    assert wired.regression_report.regressions[0].subsystem == "ci-runner"
    wired_dict = wired.to_dict()
    assert "regression_report" in wired_dict
    wired_md = wired.render_markdown()
    assert "## Fleet Telemetry Regressions" in wired_md
    assert "ci-runner" in wired_md
    _assert_no_eta(json.dumps(wired_dict))
    _assert_no_eta(wired_md)


def test_pure_stdlib_no_numpy_scipy_and_no_datetime_utc() -> None:
    source = _DETECTOR_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported_modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module.split(".")[0])
    assert "numpy" not in imported_modules
    assert "scipy" not in imported_modules
    assert ("from datetime import " + "UTC") not in source
    assert "timezone.utc" in source
    _assert_no_eta(source)
