"""Behavioral and live CLI tests for autopilot tick latency guard & circuit breaker."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

from fractalpus.autopilot.tick_latency_guard import (
    CIRCUIT_CLOSED,
    CIRCUIT_OPEN,
    CLASS_OK,
    CLASS_SKIPPED_CIRCUIT_OPEN,
    CLASS_SLOW_LIVE,
    CLASS_STALE_POST_RESTART,
    CLASS_TIMEOUT,
    TickLatencyGuard,
    classify_latency,
    inspect_autopilot_health,
)
from fractalpus.commands import discover_commands


def test_hung_subsystem_isolated_trips_circuit_and_recovers() -> None:
    """Hung subsystem must timeout without blocking siblings, trip OPEN, then recover."""
    release_hung = threading.Event()
    guard = TickLatencyGuard(
        default_budget_ms=60.0,
        failure_threshold=2,
        cooldown_s=0.15,
        max_cooldown_s=1.0,
    )

    def hung_tick() -> str:
        release_hung.wait(timeout=5.0)
        return "finally"

    def fast_tick() -> str:
        return "ok"

    try:
        r1 = guard.run_tick("hung", hung_tick)
        sibling = guard.run_tick("sibling", fast_tick)

        assert r1.ok is False
        assert r1.timed_out is True
        assert r1.classification == CLASS_TIMEOUT
        assert r1.circuit_state == CIRCUIT_CLOSED

        assert sibling.ok is True
        assert sibling.classification == CLASS_OK
        assert sibling.elapsed_ms < 60.0
        assert sibling.circuit_state == CIRCUIT_CLOSED

        # Second breach trips circuit to OPEN
        r2 = guard.run_tick("hung", hung_tick)
        assert r2.timed_out is True
        assert r2.circuit_state == CIRCUIT_OPEN

        # While OPEN, execution is skipped immediately without waiting for budget
        t0 = time.monotonic()
        r_skip = guard.run_tick("hung", fast_tick)
        skip_elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert r_skip.ok is False
        assert r_skip.skipped_circuit_open is True
        assert r_skip.classification == CLASS_SKIPPED_CIRCUIT_OPEN
        assert r_skip.cooldown_remaining_s > 0.0
        assert skip_elapsed_ms < 50.0

        tel = guard.telemetry("hung")
        assert tel.circuit_state == CIRCUIT_OPEN
        assert tel.breach_count == 2
        assert tel.sample_count == 2
        assert tel.max_ms >= 50.0
        assert tel.p50_ms >= 50.0
        assert tel.last_classification == CLASS_SKIPPED_CIRCUIT_OPEN

        # Wait for cooldown expiration -> HALF_OPEN -> CLOSED recovery
        time.sleep(0.2)
        r_recover = guard.run_tick("hung", fast_tick)
        assert r_recover.ok is True
        assert r_recover.classification == CLASS_OK
        assert r_recover.circuit_state == CIRCUIT_CLOSED
        assert guard.telemetry("hung").circuit_state == CIRCUIT_CLOSED
    finally:
        release_hung.set()


def test_stale_post_restart_distinct_from_slow_live(tmp_path: Path) -> None:
    """Bogus multi-hour post-restart delta must be classified as stale_post_restart."""
    assert (
        classify_latency(5988802.0, budget_ms=500.0, stale_threshold_ms=60000.0)
        == CLASS_STALE_POST_RESTART
    )
    assert (
        classify_latency(1200.0, budget_ms=500.0, stale_threshold_ms=60000.0)
        == CLASS_SLOW_LIVE
    )
    assert (
        classify_latency(120.0, budget_ms=500.0, stale_threshold_ms=60000.0)
        == CLASS_OK
    )

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    status_file = ops_dir / "autopilot_daemon.json"
    status_file.write_text(
        json.dumps({"tick_latency_ms": 5988802.0}),
        encoding="utf-8",
    )

    report = inspect_autopilot_health(tmp_path, stale_threshold_ms=60000.0, budget_ms=500.0)
    assert report["status"] == "stale"
    assert report["healthy"] is False
    assert report["tick_classification"] == CLASS_STALE_POST_RESTART
    assert report["observed_tick_latency_ms"] == 5988802.0


def test_cli_json_and_strict_exit_codes(tmp_path: Path) -> None:
    """Live CLI must emit valid JSON and honor --strict for stale vs healthy states."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    status_file = ops_dir / "autopilot_daemon.json"

    # Stale case -> --strict exits non-zero
    status_file.write_text(json.dumps({"tick_latency_ms": 5988802.0}), encoding="utf-8")
    stale_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.commands.autopilot_health_cmd",
            "--repo",
            str(tmp_path),
            "--json",
            "--strict",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert stale_proc.returncode != 0
    stale_payload = json.loads(stale_proc.stdout)
    assert stale_payload["status"] == "stale"
    assert stale_payload["tick_classification"] == CLASS_STALE_POST_RESTART

    # Healthy case -> --strict exits 0
    status_file.write_text(json.dumps({"tick_latency_ms": 42.5}), encoding="utf-8")
    ok_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.commands.autopilot_health_cmd",
            "--repo",
            str(tmp_path),
            "--json",
            "--strict",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok_proc.returncode == 0
    ok_payload = json.loads(ok_proc.stdout)
    assert ok_payload["status"] == "healthy"
    assert ok_payload["healthy"] is True
    assert ok_payload["tick_classification"] == CLASS_OK


def test_autopilot_health_command_auto_discovered() -> None:
    """Drop-in CLI cell must be auto-discovered by fractalpus.commands."""
    registry = discover_commands()
    assert "autopilot-health" in registry
    spec = registry["autopilot-health"]
    assert spec.group == "autopilot"
    assert spec.handler is not None
