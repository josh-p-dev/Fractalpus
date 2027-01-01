"""Behavioral tests for live OS RAM/CPU/429 backpressure wave governor."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.autopilot.os_backpressure_wave_governor import (
    OSBackpressureWaveGovernor,
    evaluate_wave_admission,
    probe_live_os_telemetry,
)


def test_high_headroom_scales_without_static_cap() -> None:
    """Large physical RAM headroom admits proportionally high slot counts."""
    gov = OSBackpressureWaveGovernor(
        min_ram_headroom_gb=2.0,
        per_slot_ram_gb=0.5,
        cpu_pause_threshold=90.0,
    )
    decision = gov.evaluate(free_ram_gb=258.0, cpu_percent=0.0, retry_after_sec=0.0)
    assert decision.can_spawn is True
    assert decision.throttled is False
    assert decision.reason == "headroom_available"
    assert decision.ram_budget_slots == 512
    assert decision.admitted_slots == 512
    assert decision.backoff_sec == 0.0


def test_low_ram_throttles_with_backoff() -> None:
    gov = OSBackpressureWaveGovernor(
        min_ram_headroom_gb=4.0,
        per_slot_ram_gb=1.0,
        cpu_pause_threshold=90.0,
        base_backoff_sec=2.0,
    )
    decision = gov.evaluate(free_ram_gb=2.0, cpu_percent=20.0, retry_after_sec=0.0)
    assert decision.can_spawn is False
    assert decision.throttled is True
    assert decision.reason == "ram_below_headroom"
    assert decision.admitted_slots == 0
    assert decision.backoff_sec >= 2.0


def test_cpu_saturation_throttles_cleanly() -> None:
    gov = OSBackpressureWaveGovernor(
        min_ram_headroom_gb=2.0,
        per_slot_ram_gb=0.75,
        cpu_pause_threshold=85.0,
        base_backoff_sec=1.5,
    )
    decision = gov.evaluate(free_ram_gb=16.0, cpu_percent=92.0, retry_after_sec=0.0)
    assert decision.can_spawn is False
    assert decision.throttled is True
    assert decision.reason == "cpu_saturated"
    assert decision.admitted_slots == 0
    assert decision.cpu_headroom_factor == 0.0
    assert decision.backoff_sec == 3.0


def test_retry_after_takes_precedence_over_headroom() -> None:
    decision = evaluate_wave_admission(
        free_ram_gb=64.0,
        cpu_percent=5.0,
        retry_after_sec=12.5,
    )
    assert decision["can_spawn"] is False
    assert decision["throttled"] is True
    assert decision["reason"] == "rate_limit_backoff_active"
    assert decision["backoff_sec"] == 12.5
    assert decision["admitted_slots"] == 0


def test_requested_slots_respects_physical_budget() -> None:
    gov = OSBackpressureWaveGovernor(
        min_ram_headroom_gb=2.0,
        per_slot_ram_gb=1.0,
        cpu_pause_threshold=90.0,
    )
    decision = gov.evaluate(
        requested_slots=5,
        free_ram_gb=32.0,
        cpu_percent=0.0,
        retry_after_sec=0.0,
    )
    assert decision.admitted_slots == 5
    assert decision.ram_budget_slots == 30


def test_atomic_receipt_persistence(tmp_path: Path) -> None:
    receipt = tmp_path / "wave_governor_receipt.json"
    gov = OSBackpressureWaveGovernor(
        min_ram_headroom_gb=2.0,
        per_slot_ram_gb=1.0,
        receipt_path=receipt,
    )
    decision = gov.evaluate(free_ram_gb=10.0, cpu_percent=10.0, persist=True)
    assert receipt.is_file()
    payload = json.loads(receipt.read_text(encoding="utf-8"))
    assert payload["admitted_slots"] == decision.admitted_slots
    assert payload["reason"] == "headroom_available"
    assert payload["free_ram_gb"] == 10.0


def test_probe_live_os_telemetry_returns_valid_snapshot() -> None:
    snap = probe_live_os_telemetry(retry_after_sec=0.0)
    assert snap.cpu_count >= 1
    assert snap.free_ram_gb >= 0.0
    assert snap.total_ram_gb >= 0.0
    assert snap.observed_at_utc


def test_daemon_supervisor_wires_wave_admission(tmp_path: Path) -> None:
    fake_gov = SimpleNamespace(
        min_ram_headroom_gb=2.0,
        cpu_pause_threshold=90.0,
        evaluate=lambda: {
            "can_spawn": True,
            "free_ram_gb": 20.0,
            "min_ram_headroom_gb": 2.0,
            "cpu_percent": 18.0,
            "retry_after_sec": 0.0,
            "active_worktrees": 3,
            "reason": "headroom_available",
            "recommended_delta": 2,
        },
    )
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        interval_seconds=2.0,
        governor=fake_gov,
    )
    bp = sup.evaluate_backpressure()
    assert bp["throttled"] is False
    assert "wave_admission" in bp
    wave = bp["wave_admission"]
    assert wave["can_spawn"] is True
    assert wave["reason"] == "headroom_available"
    assert wave["admitted_slots"] > 0
    assert wave["active_slots"] == 3
