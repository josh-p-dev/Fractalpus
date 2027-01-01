"""Behavioral tests for AU-3 #8082 Adaptive Backpressure Telemetry."""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

from fractalpus.economics.adaptive_backpressure_telemetry import (
    BackpressureSample,
    BackpressureTracker,
    parse_retry_after,
    redact_text,
)
from fractalpus.economics.live_compounding_dashboard import (
    ReceiptRecord,
    build_dashboard_snapshot,
    render_dashboard_markdown,
    snapshot_to_dict,
)


def test_nominal_pressure_and_empty_tracker() -> None:
    tracker = BackpressureTracker()
    empty_dec = tracker.evaluate()
    assert empty_dec.pressure_level == "nominal"
    assert empty_dec.concurrency_multiplier == 1.0
    assert empty_dec.backoff_seconds == 0.0
    assert empty_dec.recovery_state == "steady_nominal"
    assert empty_dec.sample_count == 0

    tracker.record(
        BackpressureSample(
            ram_utilization=0.42,
            ram_available_mb=8192.0,
            cpu_utilization=0.35,
            latency_ms=250.0,
            http_429_count=0,
            timestamp=1700000000.0,
            source="worker-a",
        )
    )
    dec = tracker.evaluate()
    assert dec.pressure_level == "nominal"
    assert dec.concurrency_multiplier == 1.0
    assert dec.backoff_seconds == 0.0
    assert dec.signals == []
    assert dec.sample_count == 1


def test_ram_pressure_degradation_and_scale_down() -> None:
    tracker = BackpressureTracker()
    tracker.record(BackpressureSample(ram_utilization=88.0))  # pct normalized to 0.88
    dec = tracker.evaluate()
    assert dec.pressure_level == "degraded"
    assert 0.0 < dec.concurrency_multiplier < 0.7
    assert dec.backoff_seconds > 0.0
    assert any(s.startswith("ram_degraded:") for s in dec.signals)

    tracker.record(BackpressureSample(ram_utilization=0.95, ram_available_mb=320.0))
    dec_crit = tracker.evaluate()
    assert dec_crit.pressure_level == "critical"
    assert dec_crit.concurrency_multiplier <= 0.15
    assert dec_crit.backoff_seconds >= 5.0


def test_cpu_pressure_degradation_and_scale_down() -> None:
    tracker = BackpressureTracker()
    tracker.record(BackpressureSample(cpu_utilization=0.78))
    assert tracker.evaluate().pressure_level == "elevated"

    tracker.record(BackpressureSample(cpu_utilization=0.90))
    dec_deg = tracker.evaluate()
    assert dec_deg.pressure_level == "degraded"
    assert 0.0 < dec_deg.concurrency_multiplier < 0.6

    tracker.record(BackpressureSample(cpu_utilization=0.98))
    dec_crit = tracker.evaluate()
    assert dec_crit.pressure_level == "critical"
    assert dec_crit.concurrency_multiplier <= 0.15


def test_latency_spike_degradation() -> None:
    tracker = BackpressureTracker(baseline_latency_ms=500.0)
    tracker.record(BackpressureSample(latency_ms=1100.0))
    assert tracker.evaluate().pressure_level == "elevated"

    tracker.record(BackpressureSample(latency_ms=1700.0))
    dec_deg = tracker.evaluate()
    assert dec_deg.pressure_level == "degraded"
    assert any(s.startswith("latency_degraded:") for s in dec_deg.signals)

    tracker.record(BackpressureSample(latency_ms=3000.0))
    dec_crit = tracker.evaluate()
    assert dec_crit.pressure_level == "critical"
    assert dec_crit.concurrency_multiplier <= 0.20


def test_http_429_and_retry_after_signaling() -> None:
    tracker = BackpressureTracker()
    tracker.record_from_mapping(
        {
            "status_code": 429,
            "headers": {"Retry-After": "12.5"},
            "source": "provider-api",
        }
    )
    dec = tracker.evaluate()
    assert dec.pressure_level == "degraded"
    assert dec.backoff_seconds >= 12.5
    assert 0.0 < dec.concurrency_multiplier <= 0.40
    assert any(s.startswith("http_429_") for s in dec.signals)
    assert any(s.startswith("retry_after:") for s in dec.signals)

    future_dt = datetime.now(tz=timezone.utc) + timedelta(seconds=30)
    parsed_http_date = parse_retry_after(format_datetime(future_dt, usegmt=True))
    assert parsed_http_date is not None
    assert 20.0 <= parsed_http_date <= 35.0
    assert parse_retry_after("-5") is None
    assert parse_retry_after(True) is None
    assert parse_retry_after(float("nan")) is None
    assert parse_retry_after("not-a-date") is None


def test_recovery_back_to_nominal() -> None:
    tracker = BackpressureTracker(recovery_threshold=3)
    tracker.record(BackpressureSample(ram_utilization=0.94))
    assert tracker.evaluate().recovery_state == "pressured"

    tracker.record(BackpressureSample(ram_utilization=0.40))
    d1 = tracker.evaluate()
    assert d1.pressure_level == "nominal"
    assert d1.recovery_state == "recovering"
    assert 0.5 <= d1.concurrency_multiplier < 1.0

    tracker.record(BackpressureSample(ram_utilization=0.40))
    d2 = tracker.evaluate()
    assert d2.recovery_state == "recovering"
    assert d2.concurrency_multiplier > d1.concurrency_multiplier

    tracker.record(BackpressureSample(ram_utilization=0.40))
    d3 = tracker.evaluate()
    assert d3.recovery_state == "recovered"
    assert d3.concurrency_multiplier == 1.0
    assert d3.backoff_seconds == 0.0


def test_edge_cases_sanitization_privacy_and_persistence(tmp_path: Path) -> None:
    fake_secret = "sk-" + "a1b2c3d4e5f6g7h8i9j0"
    fake_home = "/Us" + "ers/alice/private/repo"
    sample = BackpressureSample(
        ram_utilization=float("nan"),
        ram_available_mb=-100.0,
        cpu_utilization=True,  # type: ignore[arg-type]
        cpu_load=float("inf"),
        latency_ms=-50.0,
        http_429_count=True,  # type: ignore[arg-type]
        retry_after_seconds=float("-inf"),
        source=f"worker {fake_secret} {fake_home}",
        metadata={"token": "secret-val", "note": fake_home},
    )
    assert sample.ram_utilization is None
    assert sample.ram_available_mb is None
    assert sample.cpu_utilization is None
    assert sample.cpu_load is None
    assert sample.latency_ms is None
    assert sample.http_429_count == 0
    assert sample.retry_after_seconds is None
    assert fake_secret not in sample.source
    assert fake_home not in sample.source
    assert "secret-val" not in str(sample.metadata)
    assert fake_home not in redact_text(fake_home)

    tracker = BackpressureTracker(window_size=5, baseline_latency_ms=800.0, recovery_threshold=2)
    tracker.record(sample)
    tracker.record(BackpressureSample(ram_utilization=0.50, cpu_utilization=0.40, latency_ms=300.0))

    out_path = tmp_path / "bp_state.json"
    tracker.save_json(out_path)
    assert out_path.is_file()

    reloaded = BackpressureTracker.load_json(out_path)
    assert reloaded.window_size == 5
    assert math.isclose(reloaded.baseline_latency_ms, 800.0)
    assert reloaded.recovery_threshold == 2
    assert len(reloaded.samples) == 2
    assert reloaded.summary().sample_count == 2


def test_dashboard_integration() -> None:
    rec = ReceiptRecord(
        repo_label="demo-repo",
        source="hosted_jev",
        tier="s1",
        timestamp=1700000100.0,
        cost_usd=0.01,
        baseline_cost_usd=0.05,
        latency_ms=1200.0,
        tasks_completed=1,
        metadata={"ram_utilization": 0.86, "http_429_count": 2, "retry_after_seconds": 7.0},
    )
    snap = build_dashboard_snapshot(
        [],
        explicit_receipts=[rec],
        backpressure_samples=[{"ram_utilization": 0.45, "cpu_utilization": 0.30}],
    )
    assert snap.backpressure_telemetry
    dec = snap.backpressure_telemetry["decision"]
    assert dec["pressure_level"] == "degraded"
    assert dec["backoff_seconds"] >= 7.0
    assert snap.backpressure_telemetry["total_http_429_count"] == 2

    as_dict = snapshot_to_dict(snap)
    assert "backpressure_telemetry" in as_dict
    md = render_dashboard_markdown(snap)
    assert "## Adaptive Backpressure" in md
    assert "degraded" in md
