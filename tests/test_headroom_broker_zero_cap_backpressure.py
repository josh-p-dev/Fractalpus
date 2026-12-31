"""Tests for cross-repo headroom broker fail-closed backpressure & zero-cap scaling."""

from __future__ import annotations

import ast
import math
import threading
from email.utils import formatdate
from pathlib import Path

import pytest

from fractalpus.hardware.cross_repo_headroom_broker import (
    PRESSURE_AMPLE,
    PRESSURE_CRITICAL,
    PRESSURE_ELEVATED,
    PRESSURE_PRESSURED,
    CrossRepoHeadroomBroker,
    HardwareHeadroomSnapshot,
    compute_pressure_state,
    recommend_wave_concurrency,
)
from fractalpus.scale_ops.provider_backoff import (
    ProviderBackoffManager,
    parse_retry_after,
)


def _make_snapshot(
    *,
    ram_total_mb: float = 16384.0,
    ram_available_mb: float = 12000.0,
    cpu_count: int = 16,
    cpu_utilization_pct: float = 20.0,
    vram_total_mb: float | None = 24576.0,
    vram_free_mb: float | None = 20000.0,
    gpu_utilization_pct: float | None = 15.0,
    pressure_level: str | None = None,
    pressure_score: float | None = None,
) -> HardwareHeadroomSnapshot:
    ram_used_pct = (
        round(((ram_total_mb - ram_available_mb) / ram_total_mb) * 100.0, 2)
        if ram_total_mb > 0.0
        else 100.0
    )
    vram_used_pct = (
        round(((vram_total_mb - vram_free_mb) / vram_total_mb) * 100.0, 2)
        if vram_total_mb and vram_free_mb is not None
        else None
    )
    level, score = compute_pressure_state(
        ram_used_pct, cpu_utilization_pct, vram_used_pct, gpu_utilization_pct
    )
    return HardwareHeadroomSnapshot(
        measured_utc="2026-01-01T00:00:00+00:00",
        ram_total_mb=ram_total_mb,
        ram_available_mb=ram_available_mb,
        ram_used_pct=ram_used_pct,
        cpu_count=cpu_count,
        cpu_utilization_pct=cpu_utilization_pct,
        vram_total_mb=vram_total_mb,
        vram_free_mb=vram_free_mb,
        vram_used_pct=vram_used_pct,
        gpu_utilization_pct=gpu_utilization_pct,
        gpu_backend="cuda",
        gpu_available=True,
        gpu_names=("TestGPU",),
        pressure_level=pressure_level if pressure_level is not None else level,
        pressure_score=pressure_score if pressure_score is not None else score,
        source="synthetic",
    )


def test_pressure_levels_and_multi_tenant_arbitration(tmp_path: Path) -> None:
    now = 1000.0

    def _clock() -> float:
        return now

    current_snap = _make_snapshot(ram_available_mb=12000.0, cpu_utilization_pct=20.0)
    broker = CrossRepoHeadroomBroker(
        broker_dir=tmp_path / "broker",
        stale_ttl_seconds=30.0,
        telemetry_sampler=lambda: current_snap,
        clock=_clock,
    )

    broker.heartbeat("repo-stale", active_demand_weight=1.0)
    now = 1040.0
    broker.heartbeat("repo-heavy", active_demand_weight=3.0)
    arb = broker.arbitrate("repo-light", active_demand_weight=1.0)

    assert arb.evicted_stale_tenants == ("repo-stale",)
    assert arb.active_tenants == 2
    assert arb.pressure_level == PRESSURE_AMPLE
    assert arb.fair_cpu_share_pct == pytest.approx(25.0)
    assert arb.fair_ram_share_mb == pytest.approx(3000.0)
    assert arb.should_backpressure is False

    # Elevated
    current_snap = _make_snapshot(ram_total_mb=10000.0, ram_available_mb=3500.0, cpu_utilization_pct=65.0)
    arb_elev = broker.arbitrate("repo-light", active_demand_weight=1.0)
    assert arb_elev.pressure_level == PRESSURE_ELEVATED
    assert arb_elev.pacing_multiplier > 1.0
    assert arb_elev.should_backpressure is False

    # Pressured
    current_snap = _make_snapshot(ram_total_mb=10000.0, ram_available_mb=2000.0, cpu_utilization_pct=80.0)
    arb_press = broker.arbitrate("repo-light", active_demand_weight=1.0)
    assert arb_press.pressure_level == PRESSURE_PRESSURED
    assert arb_press.should_backpressure is True

    # Critical
    current_snap = _make_snapshot(ram_total_mb=10000.0, ram_available_mb=500.0, cpu_utilization_pct=95.0)
    arb_crit = broker.arbitrate("repo-light", active_demand_weight=1.0)
    assert arb_crit.pressure_level == PRESSURE_CRITICAL
    assert arb_crit.should_backpressure is True


def test_fail_closed_on_memory_exhaustion_and_critical_pressure() -> None:
    snap_zero_ram = _make_snapshot(ram_total_mb=16384.0, ram_available_mb=0.0, pressure_level=PRESSURE_AMPLE, pressure_score=0.2)
    rec_zero = recommend_wave_concurrency(
        10,
        snapshot=snap_zero_ram,
        ram_per_agent_mb=128.0,
    )
    assert rec_zero.recommended_concurrency == 0
    assert rec_zero.batch_size == 0
    assert rec_zero.should_backpressure is True
    assert rec_zero.limiting_factor == "ram"
    assert rec_zero.ram_budget_agents == 0

    snap_low_ram = _make_snapshot(ram_total_mb=16384.0, ram_available_mb=100.0, pressure_level=PRESSURE_AMPLE, pressure_score=0.2)
    rec_low = recommend_wave_concurrency(
        10,
        snapshot=snap_low_ram,
        ram_per_agent_mb=128.0,
        ram_headroom_reserve_ratio=0.15,
    )
    assert rec_low.recommended_concurrency == 0
    assert rec_low.batch_size == 0
    assert rec_low.should_backpressure is True
    assert rec_low.limiting_factor == "ram"

    snap_crit = _make_snapshot(ram_total_mb=16384.0, ram_available_mb=8000.0, pressure_level=PRESSURE_CRITICAL, pressure_score=0.95)
    rec_crit = recommend_wave_concurrency(
        10,
        snapshot=snap_crit,
        ram_per_agent_mb=128.0,
    )
    assert rec_crit.recommended_concurrency == 0
    assert rec_crit.batch_size == 0
    assert rec_crit.should_backpressure is True
    assert rec_crit.limiting_factor == "pressure"


def test_zero_cap_scaling_with_ample_headroom() -> None:
    snap = _make_snapshot(
        ram_total_mb=1_000_000.0,
        ram_available_mb=800_000.0,
        cpu_count=128,
        cpu_utilization_pct=10.0,
        vram_total_mb=100_000.0,
        vram_free_mb=90_000.0,
        gpu_utilization_pct=5.0,
    )
    rec_500 = recommend_wave_concurrency(500, snapshot=snap, ram_per_agent_mb=128.0)
    assert rec_500.recommended_concurrency == 500
    assert rec_500.should_backpressure is False
    assert rec_500.limiting_factor == "none"

    rec_2000 = recommend_wave_concurrency(2000, snapshot=snap, ram_per_agent_mb=128.0)
    assert rec_2000.recommended_concurrency == 2000
    assert rec_2000.should_backpressure is False
    assert rec_2000.limiting_factor == "none"


def test_parse_retry_after_edge_cases() -> None:
    now = 1_700_000_000.0
    assert parse_retry_after(30, now_wall=now) == 30.0
    assert parse_retry_after("12.5", now_wall=now) == 12.5
    assert parse_retry_after(-5, now_wall=now) == 0.0
    assert parse_retry_after("-3.5", now_wall=now) == 0.0
    assert parse_retry_after(math.nan, now_wall=now) is None
    assert parse_retry_after(math.inf, now_wall=now) is None
    assert parse_retry_after(-math.inf, now_wall=now) is None
    assert parse_retry_after("nan", now_wall=now) is None
    assert parse_retry_after("inf", now_wall=now) is None
    assert parse_retry_after("-inf", now_wall=now) is None
    assert parse_retry_after("", now_wall=now) is None
    assert parse_retry_after("   ", now_wall=now) is None
    assert parse_retry_after("not-a-date", now_wall=now) is None
    assert parse_retry_after(None, now_wall=now) is None

    http_future = formatdate(now + 15.0, usegmt=True)
    parsed_future = parse_retry_after(http_future, now_wall=now)
    assert parsed_future is not None
    assert 14.0 <= parsed_future <= 16.0

    http_past = formatdate(now - 20.0, usegmt=True)
    assert parse_retry_after(http_past, now_wall=now) == 0.0


def test_provider_backoff_isolation_and_lock_not_held_during_sleep() -> None:
    entered_sleep = threading.Event()
    release_sleep = threading.Event()
    other_provider_done = threading.Event()

    def _sleep(seconds: float) -> None:
        if seconds > 0.0:
            entered_sleep.set()
            release_sleep.wait(timeout=2.0)

    mgr = ProviderBackoffManager(
        base_delay_seconds=1.0,
        max_delay_seconds=30.0,
        jitter_ratio=0.0,
        sleep_fn=_sleep,
    )

    mgr.record_rate_limit("GitHub", retry_after="5")
    assert mgr.next_delay_seconds("github") > 0.0
    assert mgr.next_delay_seconds("openrouter") == 0.0

    errors: list[BaseException] = []

    def _slow_call() -> None:
        try:
            mgr.execute_with_backoff("github", lambda: "ok", max_attempts=2)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def _fast_other_provider() -> None:
        try:
            val, receipt = mgr.execute_with_backoff("openrouter", lambda: "fast", max_attempts=1)
            assert val == "fast"
            assert receipt.succeeded is True
            other_provider_done.set()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=_slow_call)
    t1.start()
    assert entered_sleep.wait(timeout=2.0)

    t2 = threading.Thread(target=_fast_other_provider)
    t2.start()
    assert other_provider_done.wait(timeout=2.0)

    release_sleep.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert not errors


def test_broker_subprocess_calls_use_windows_silent_kwargs() -> None:
    broker_path = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "hardware"
        / "cross_repo_headroom_broker.py"
    )
    tree = ast.parse(broker_path.read_text(encoding="utf-8"))
    subprocess_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "subprocess"
        and node.func.attr == "run"
    ]
    assert len(subprocess_calls) >= 1
    for call in subprocess_calls:
        has_silent_unpack = any(
            kw.arg is None
            and isinstance(kw.value, ast.Call)
            and isinstance(kw.value.func, ast.Name)
            and kw.value.func.id == "windows_silent_subprocess_kwargs"
            for kw in call.keywords
        )
        assert has_silent_unpack, f"subprocess.run at line {call.lineno} missing **windows_silent_subprocess_kwargs()"
