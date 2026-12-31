"""Behavioral hardening tests for AdaptiveScheduler and TickLatencyGuard (BI-3, #6244)."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from fractalpus.autopilot.adaptive_scheduler import (
    AdaptiveScheduler,
    AdaptiveSchedulerConfig,
)
from fractalpus.autopilot.tick_latency_guard import (
    CIRCUIT_CLOSED,
    CIRCUIT_OPEN,
    CLASS_OK,
    CLASS_SLOW_LIVE,
    CLASS_STALE_POST_RESTART,
    TickLatencyGuard,
    classify_latency,
    inspect_autopilot_health,
)


class TestAdaptiveSchedulerConfigValidation:
    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, 0.0, -1.0])
    def test_rejects_invalid_backoff_schedule_values(self, bad_val: float) -> None:
        with pytest.raises(ValueError, match="backoff_schedule"):
            AdaptiveSchedulerConfig(backoff_schedule=(1.0, bad_val))

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf])
    def test_rejects_non_finite_jitter_ratio(self, bad_val: float) -> None:
        with pytest.raises(ValueError, match="jitter_ratio"):
            AdaptiveSchedulerConfig(jitter_ratio=bad_val)

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, 0.0, -5.0])
    def test_rejects_invalid_cpu_budget_pct(self, bad_val: float) -> None:
        with pytest.raises(ValueError, match="cpu_budget_pct"):
            AdaptiveSchedulerConfig(cpu_budget_pct=bad_val)

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, 0.0, -128.0])
    def test_rejects_invalid_rss_soft_limit_mb(self, bad_val: float) -> None:
        with pytest.raises(ValueError, match="rss_soft_limit_mb"):
            AdaptiveSchedulerConfig(rss_soft_limit_mb=bad_val)

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, 0.5, -1.0])
    def test_rejects_invalid_max_throttle_factor(self, bad_val: float) -> None:
        with pytest.raises(ValueError, match="max_throttle_factor"):
            AdaptiveSchedulerConfig(max_throttle_factor=bad_val)

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, 0.0, -0.1])
    def test_rejects_invalid_watch_poll_interval(self, bad_val: float) -> None:
        with pytest.raises(ValueError, match="watch_poll_interval"):
            AdaptiveSchedulerConfig(watch_poll_interval=bad_val)


class TestAdaptiveSchedulerRuntimeHardening:
    @pytest.mark.parametrize("bad_timeout", [math.nan, math.inf, -math.inf])
    def test_wait_rejects_invalid_timeout(self, bad_timeout: float) -> None:
        scheduler = AdaptiveScheduler()
        with pytest.raises(ValueError, match="timeout"):
            scheduler.wait(timeout=bad_timeout)

    def test_wait_clamps_negative_timeout_to_zero(self) -> None:
        scheduler = AdaptiveScheduler()
        event = scheduler.wait(timeout=-0.5)
        assert event.interval_seconds == 0.0

    @pytest.mark.parametrize("bad_rss", [math.nan, math.inf, -math.inf, -10.0])
    def test_sample_resources_sanitizes_invalid_rss(self, bad_rss: float) -> None:
        wall_values = iter([10.0, 11.0])
        cpu_values = iter([1.0, 1.0])
        scheduler = AdaptiveScheduler(
            wall_clock=lambda: next(wall_values),
            cpu_clock=lambda: next(cpu_values),
            rss_sampler=lambda: bad_rss,
        )
        snap = scheduler.sample_resources()
        assert snap["rss_mb"] is None
        assert math.isfinite(snap["throttle_factor"])
        assert snap["throttled"] is False

    def test_sample_resources_handles_non_finite_cpu_delta(self) -> None:
        wall_values = iter([10.0, 11.0])
        cpu_values = iter([1.0, math.nan])
        scheduler = AdaptiveScheduler(
            wall_clock=lambda: next(wall_values),
            cpu_clock=lambda: next(cpu_values),
            rss_sampler=lambda: 64.0,
        )
        snap = scheduler.sample_resources()
        assert math.isfinite(snap["cpu_pct"])
        assert snap["cpu_pct"] == 0.0

    def test_backoff_and_activity_reset_prevent_starvation(self) -> None:
        scheduler = AdaptiveScheduler(backoff_schedule=(0.5, 1.0, 2.0))
        assert scheduler.current_interval == 0.5
        assert scheduler.record_idle() == 1.0
        assert scheduler.record_idle() == 2.0
        assert scheduler.record_idle() == 2.0
        assert scheduler.record_activity() == 0.5


class TestTickLatencyGuardHardening:
    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, 0.0, -10.0])
    def test_rejects_invalid_default_budget_ms(self, bad_val: float) -> None:
        with pytest.raises(ValueError, match="default_budget_ms"):
            TickLatencyGuard(default_budget_ms=bad_val)

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, 0.0, -5.0])
    def test_rejects_invalid_subsystem_budget(self, bad_val: float) -> None:
        with pytest.raises(ValueError, match="subsystem_budgets"):
            TickLatencyGuard(subsystem_budgets={"heartbeat": bad_val})

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, -1.0])
    def test_rejects_invalid_cooldown_s(self, bad_val: float) -> None:
        with pytest.raises(ValueError, match="cooldown_s"):
            TickLatencyGuard(cooldown_s=bad_val)

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, -1.0])
    def test_rejects_invalid_max_cooldown_s(self, bad_val: float) -> None:
        with pytest.raises(ValueError, match="max_cooldown_s"):
            TickLatencyGuard(max_cooldown_s=bad_val)

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, 0.0, -100.0])
    def test_rejects_invalid_stale_threshold_ms(self, bad_val: float) -> None:
        with pytest.raises(ValueError, match="stale_threshold_ms"):
            TickLatencyGuard(stale_threshold_ms=bad_val)

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, 0.0, -50.0])
    def test_run_tick_rejects_invalid_budget_ms(self, bad_val: float) -> None:
        guard = TickLatencyGuard()
        with pytest.raises(ValueError, match="budget_ms"):
            guard.run_tick("heartbeat", lambda: "ok", budget_ms=bad_val)

    @pytest.mark.parametrize("bad_latency", [math.nan, math.inf, -math.inf, -1.0])
    def test_record_observed_latency_does_not_poison_last_ms(self, bad_latency: float) -> None:
        guard = TickLatencyGuard()
        assert guard.record_observed_latency("heartbeat", 12.5) == CLASS_OK
        assert guard.record_observed_latency("heartbeat", bad_latency) == CLASS_STALE_POST_RESTART
        tel = guard.telemetry("heartbeat")
        assert tel.last_ms == 12.5
        assert tel.stale_count == 1
        assert math.isfinite(tel.p50_ms)

    def test_circuit_opens_after_failure_threshold_and_recovers(self) -> None:
        now = [0.0]
        guard = TickLatencyGuard(
            default_budget_ms=100.0,
            failure_threshold=2,
            cooldown_s=5.0,
            clock=lambda: now[0],
        )
        assert guard.record_observed_latency("sub", 200.0) == CLASS_SLOW_LIVE
        assert guard.telemetry("sub").circuit_state == CIRCUIT_CLOSED
        assert guard.record_observed_latency("sub", 250.0) == CLASS_SLOW_LIVE
        assert guard.telemetry("sub").circuit_state == CIRCUIT_OPEN
        assert classify_latency(50.0, budget_ms=100.0) == CLASS_OK

    def test_inspect_autopilot_health_ignores_non_finite_json_latency(self, tmp_path: Path) -> None:
        status_file = tmp_path / "autopilot_daemon.json"
        status_file.write_text('{"tick_latency_ms": NaN, "subsystems": {}}', encoding="utf-8")
        report = inspect_autopilot_health(tmp_path, status_path=status_file)
        assert report["observed_tick_latency_ms"] is None
        assert report["healthy"] is True
