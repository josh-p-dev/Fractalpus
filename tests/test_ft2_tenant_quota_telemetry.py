"""Behavioral and adversarial tests for FT-2 #9024 Tenant Quota Telemetry Aggregator."""

from __future__ import annotations

import ast
import hashlib
import json
import math
import re
from pathlib import Path

from fractalpus.telemetry_cells.fleet_regression_detector import (
    FleetRegressionDetector,
    detect_fleet_regressions,
    ingest_tenant_quota_telemetry,
)
from fractalpus.telemetry_cells.tenant_quota_telemetry import (
    ANONYMOUS_TENANT_SENTINEL,
    TenantQuotaSampleV1,
    TenantQuotaTelemetryAggregator,
    hash_tenant_id,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TENANT_PATH = _REPO_ROOT / "fractalpus" / "telemetry_cells" / "tenant_quota_telemetry.py"
_DETECTOR_PATH = _REPO_ROOT / "fractalpus" / "telemetry_cells" / "fleet_regression_detector.py"

_ETA_PATTERN = re.compile(r"\beta\b", re.IGNORECASE)
_EST_TIME_PATTERN = re.compile(r"estimated\s+time", re.IGNORECASE)
_REM_TIME_PATTERN = re.compile(r"remaining\s+time", re.IGNORECASE)
_TTE_PATTERN = re.compile(r"time[- ]to[- ]exhaustion", re.IGNORECASE)
_INVENTED_CAP_PATTERN = re.compile(
    r"\b(HARD_CAP_[A-Z0-9_]*|MAX_WORKERS|MAX_TABS|clamp_[a-z0-9_]*_concurrency)\b"
)


def _assert_no_eta(text: str) -> None:
    assert _ETA_PATTERN.search(text) is None, f"Unexpected ETA token in: {text!r}"
    assert _EST_TIME_PATTERN.search(text) is None, f"Unexpected estimated time phrase in: {text!r}"
    assert _REM_TIME_PATTERN.search(text) is None, f"Unexpected remaining time phrase in: {text!r}"
    assert _TTE_PATTERN.search(text) is None, f"Unexpected time-to-exhaustion phrase in: {text!r}"


def test_hash_tenant_id_sha384_and_anonymous_normalization() -> None:
    expected_anon = hashlib.sha384(ANONYMOUS_TENANT_SENTINEL.encode("utf-8")).hexdigest()
    assert hash_tenant_id(None) == expected_anon
    assert hash_tenant_id("") == expected_anon
    assert hash_tenant_id("   \t\n  ") == expected_anon

    expected_org = hashlib.sha384(b"org-alpha").hexdigest()
    assert hash_tenant_id("org-alpha") == expected_org
    assert hash_tenant_id("  org-alpha  ") == expected_org
    assert len(expected_org) == hashlib.sha384(b"").digest_size * 2


def test_multi_tenant_isolation_prevents_cross_tenant_pollution() -> None:
    agg = TenantQuotaTelemetryAggregator()
    key_a = agg.record(
        TenantQuotaSampleV1(
            tenant_id="org-alpha",
            requests=10.0,
            http_429_count=6.0,
            retry_after_seconds=45.0,
            latency_ms=1200.0,
            ram_used_ratio=0.92,
            cpu_used_ratio=0.88,
            error_rate=0.40,
        )
    )
    key_b = agg.record(
        TenantQuotaSampleV1(
            tenant_id="org-beta",
            requests=20.0,
            http_429_count=0.0,
            latency_ms=40.0,
            ram_used_ratio=0.25,
            cpu_used_ratio=0.20,
            error_rate=0.005,
        )
    )

    assert key_a != key_b
    sum_a = agg.tenant_summary("org-alpha")
    sum_b = agg.tenant_summary("org-beta")
    assert sum_a is not None and sum_b is not None
    assert sum_a.recommendation is not None and sum_b.recommendation is not None
    assert sum_a.recommendation.action == "shed_and_backoff"
    assert sum_b.recommendation.action == "proceed"
    assert sum_b.http_429_count == 0.0
    assert sum_b.max_retry_after_seconds == 0.0

    # Raw tenant IDs must never appear in serialized outputs.
    snapshot_json = json.dumps(agg.fleet_snapshot())
    assert "org-alpha" not in snapshot_json
    assert "org-beta" not in snapshot_json
    _assert_no_eta(snapshot_json)


def test_backpressure_recommendation_transitions() -> None:
    # proceed
    agg = TenantQuotaTelemetryAggregator()
    agg.record(
        TenantQuotaSampleV1(
            tenant_id="t-1",
            requests=100.0,
            http_429_count=0.0,
            latency_ms=50.0,
            ram_used_ratio=0.3,
            cpu_used_ratio=0.2,
            error_rate=0.0,
        )
    )
    s_proceed = agg.tenant_summary("t-1")
    assert s_proceed is not None and s_proceed.recommendation is not None
    assert s_proceed.recommendation.action == "proceed"
    assert s_proceed.recommendation.backoff_seconds == 0.0
    assert s_proceed.recommendation.throttle_ratio == 0.0

    # throttle
    agg.reset("t-1")
    agg.record(
        TenantQuotaSampleV1(
            tenant_id="t-1",
            requests=100.0,
            http_429_count=8.0,
            retry_after_seconds=5.0,
            latency_ms=250.0,
            ram_used_ratio=0.55,
            cpu_used_ratio=0.50,
            error_rate=0.02,
        )
    )
    s_throttle = agg.tenant_summary("t-1")
    assert s_throttle is not None and s_throttle.recommendation is not None
    assert s_throttle.recommendation.action == "throttle"
    assert s_throttle.recommendation.backoff_seconds >= 5.0
    assert 0.0 < s_throttle.recommendation.throttle_ratio <= 0.75

    # shed_and_backoff
    agg.reset("t-1")
    agg.record(
        TenantQuotaSampleV1(
            tenant_id="t-1",
            requests=10.0,
            http_429_count=4.0,
            retry_after_seconds=35.0,
            latency_ms=900.0,
            ram_used_ratio=0.9,
            cpu_used_ratio=0.85,
            error_rate=0.2,
        )
    )
    s_shed = agg.tenant_summary("t-1")
    assert s_shed is not None and s_shed.recommendation is not None
    assert s_shed.recommendation.action == "shed_and_backoff"
    assert s_shed.recommendation.backoff_seconds >= 35.0
    assert s_shed.recommendation.throttle_ratio >= 0.75


def test_non_finite_bool_negative_and_out_of_range_ratios_safe() -> None:
    agg = TenantQuotaTelemetryAggregator()
    agg.record_many(
        [
            {
                "tenant_id": "t-safe",
                "requests": float("nan"),
                "compute_units": float("inf"),
                "http_429_count": float("-inf"),
                "retry_after_seconds": -5.0,
                "latency_ms": True,
                "ram_used_ratio": 1.8,
                "cpu_used_ratio": -0.2,
                "error_rate": 2.5,
            },
            {
                "tenant_id": "t-safe",
                "requests": 4.0,
                "compute_units": 12.0,
                "http_429_count": False,
                "latency_ms": 100.0,
                "ram_used_ratio": 0.4,
                "cpu_used_ratio": 0.2,
                "error_rate": 0.0,
            },
        ]
    )
    summary = agg.tenant_summary("t-safe")
    assert summary is not None
    assert summary.total_requests == 4.0
    assert summary.total_compute_units == 12.0
    assert summary.http_429_count == 0.0
    assert summary.max_retry_after_seconds == 0.0
    assert summary.avg_latency_ms == 100.0
    assert summary.avg_ram_used_ratio == 0.7
    assert summary.ram_headroom_ratio == 0.3
    assert summary.avg_cpu_used_ratio == 0.2
    assert summary.cpu_headroom_ratio == 0.8
    assert summary.avg_error_rate == 0.5
    assert math.isfinite(summary.pressure_score)


def test_wiring_into_fleet_regression_detector() -> None:
    detector = FleetRegressionDetector(min_baseline_samples=5, z_threshold=3.0)
    tenant_key = hash_tenant_id("org-wired")
    subsystem = f"tenant_quota:{tenant_key[:12]}"

    # Seed baseline
    for _ in range(6):
        detector.update_sample({"subsystem": subsystem, "metric_name": "pressure_score", "value": 0.1})

    agg = TenantQuotaTelemetryAggregator()
    agg.record(
        TenantQuotaSampleV1(
            tenant_id="org-wired",
            requests=10.0,
            http_429_count=8.0,
            retry_after_seconds=40.0,
            ram_used_ratio=0.95,
        )
    )

    alerts = ingest_tenant_quota_telemetry(agg, detector=detector)
    assert len(alerts) >= 1
    assert any(a.subsystem == subsystem and a.metric == "pressure_score" for a in alerts)

    report = detect_fleet_regressions(
        [{"subsystem": subsystem, "metric_name": "pressure_score", "value": 0.1} for _ in range(6)],
        min_baseline_samples=5,
        z_threshold=3.0,
        tenant_quota_telemetry=agg,
    )
    assert len(report.regressions) >= 1
    assert any(a.subsystem == subsystem for a in report.regressions)
    _assert_no_eta(json.dumps(report.to_dict()))


def test_pure_stdlib_no_datetime_utc_no_invented_caps_no_eta() -> None:
    for path in (_TENANT_PATH, _DETECTOR_PATH):
        source = path.read_text(encoding="utf-8")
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
        assert _INVENTED_CAP_PATTERN.search(source) is None, f"Found INVENTED_CAP in {path}"
        _assert_no_eta(source)
