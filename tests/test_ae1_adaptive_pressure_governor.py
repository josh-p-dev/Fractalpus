"""Behavioral tests for AdaptivePressureGovernor and machine_pressure_broker wiring."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

from fractalpus.bus.adaptive_pressure_governor import (
    AdaptivePressureGovernor,
    GovernorDecision,
    PressureTelemetry,
    parse_retry_after,
)
from fractalpus.bus.machine_pressure_broker import (
    acquire_machine_lease,
    evaluate_machine_backpressure,
    release_machine_lease,
)


def test_healthy_telemetry_admits_unbounded_concurrency() -> None:
    governor = AdaptivePressureGovernor()
    telemetry = PressureTelemetry(
        total_ram_mb=512_000.0,
        avail_ram_mb=480_000.0,
        cpu_busy_ratio=0.15,
        estimated_ram_per_worker_mb=64.0,
    )
    decision = governor.evaluate(telemetry, requested_concurrency=1000)

    assert isinstance(decision, GovernorDecision)
    assert decision.admitted is True
    assert decision.recommended_concurrency == 1000
    assert decision.backoff_seconds == 0.0
    assert decision.retry_after_seconds == 0.0
    assert decision.pressure_score == 0.0
    assert decision.dominant_signal == "none"


def test_ram_pressure_scales_concurrency_and_backs_off() -> None:
    governor = AdaptivePressureGovernor(min_free_ram_ratio=0.20)
    telemetry = PressureTelemetry(
        total_ram_mb=10_000.0,
        avail_ram_mb=1_000.0,
        cpu_busy_ratio=0.20,
        estimated_ram_per_worker_mb=256.0,
    )
    decision = governor.evaluate(telemetry, requested_concurrency=16)

    assert decision.admitted is False
    assert decision.dominant_signal == "ram"
    assert decision.pressure_score > 0.0
    assert decision.backoff_seconds > 0.0
    assert any("low_free_ram_ratio" in r for r in decision.reasons)


def test_cpu_saturation_emits_proportional_backoff() -> None:
    governor = AdaptivePressureGovernor(high_cpu_busy_ratio=0.80)
    moderate = governor.evaluate(
        PressureTelemetry(total_ram_mb=32_000.0, avail_ram_mb=24_000.0, cpu_busy_ratio=0.85),
        requested_concurrency=40,
    )
    saturated = governor.evaluate(
        PressureTelemetry(total_ram_mb=32_000.0, avail_ram_mb=24_000.0, cpu_busy_ratio=0.98),
        requested_concurrency=40,
    )

    assert moderate.dominant_signal == "cpu"
    assert saturated.dominant_signal == "cpu"
    assert saturated.pressure_score > moderate.pressure_score
    assert saturated.backoff_seconds > moderate.backoff_seconds
    assert saturated.recommended_concurrency < moderate.recommended_concurrency


def test_parse_retry_after_delta_and_http_date() -> None:
    now = 1_700_000_000.0
    assert parse_retry_after("12", now_epoch=now) == 12.0
    assert parse_retry_after(7.5, now_epoch=now) == 7.5
    assert parse_retry_after("bad-header", now_epoch=now) == 0.0
    assert parse_retry_after(float("nan"), now_epoch=now) == 0.0

    future_dt = datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(seconds=30)
    http_date = format_datetime(future_dt, usegmt=True)
    parsed = parse_retry_after(http_date, now_epoch=now)
    assert math.isclose(parsed, 30.0, abs_tol=1.0)


def test_http_429_burst_and_retry_after_block_admission() -> None:
    governor = AdaptivePressureGovernor(rate_limit_window_seconds=60.0)
    now = 1_700_000_000.0
    governor.record_http_429(retry_after="5", now_epoch=now)
    governor.record_http_429(now_epoch=now + 1.0)

    decision = governor.evaluate(
        PressureTelemetry(total_ram_mb=64_000.0, avail_ram_mb=50_000.0, cpu_busy_ratio=0.10),
        requested_concurrency=20,
        now_epoch=now + 2.0,
    )
    assert decision.admitted is False
    assert decision.dominant_signal == "rate_limit"
    assert decision.recommended_concurrency == 0
    assert math.isclose(decision.retry_after_seconds, 3.0, abs_tol=0.1)
    assert decision.backoff_seconds >= 3.0
    assert any("retry_after_active" in r for r in decision.reasons)


def test_latency_ema_pressure_scales_down() -> None:
    governor = AdaptivePressureGovernor(latency_target_ms=500.0, latency_ema_alpha=0.5)
    governor.record_latency_ms(2000.0)
    decision = governor.evaluate(
        PressureTelemetry(total_ram_mb=64_000.0, avail_ram_mb=50_000.0, cpu_busy_ratio=0.10),
        requested_concurrency=20,
    )
    assert governor.latency_ema_ms == 2000.0
    assert decision.dominant_signal == "latency"
    assert decision.backoff_seconds > 0.0
    assert decision.recommended_concurrency < 20


def test_broker_evaluate_machine_backpressure_and_lease_wiring(tmp_path: Path) -> None:
    def healthy_sampler() -> dict[str, float]:
        return {
            "total_ram_mb": 64_000.0,
            "avail_ram_mb": 48_000.0,
            "cpu_busy_ratio": 0.20,
        }

    eval_result = evaluate_machine_backpressure(
        requested_concurrency=500,
        estimated_ram_per_worker_mb=32.0,
        lease_dir=tmp_path,
        pressure_sampler=healthy_sampler,
        pid_alive_fn=lambda _pid: True,
    )
    assert eval_result["ok"] is True
    assert eval_result["decision"]["admitted"] is True
    assert eval_result["decision"]["recommended_concurrency"] == 500

    lease = acquire_machine_lease(
        "unit_test",
        estimated_ram_mb=256.0,
        timeout_seconds=0.5,
        lease_dir=tmp_path,
        pressure_sampler=healthy_sampler,
        pid_alive_fn=lambda _pid: True,
    )
    assert lease["acquired"] is True
    assert lease["governor_decision"]["admitted"] is True
    released = release_machine_lease(lease["lease_id"], lease_dir=tmp_path)
    assert released["released"] is True


def test_broker_respects_retry_after_timeout(tmp_path: Path) -> None:
    def rate_limited_sampler() -> dict[str, float]:
        return {
            "total_ram_mb": 64_000.0,
            "avail_ram_mb": 48_000.0,
            "cpu_busy_ratio": 0.10,
            "recent_429_count": 2,
            "retry_after_seconds": 2.0,
        }

    lease = acquire_machine_lease(
        "rate_limited_test",
        estimated_ram_mb=128.0,
        timeout_seconds=0.05,
        lease_dir=tmp_path,
        pressure_sampler=rate_limited_sampler,
        pid_alive_fn=lambda _pid: True,
    )
    assert lease["acquired"] is False
    assert lease["reason"] == "pressure_timeout"
    assert lease["governor_decision"]["dominant_signal"] == "rate_limit"
    assert lease["governor_decision"]["retry_after_seconds"] >= 2.0
