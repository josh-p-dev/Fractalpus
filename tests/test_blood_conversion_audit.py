"""Behavioral tests for Pure-Blood (.blood) conversion scorecard and regression gate."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.native_cutover.dispatcher import emit_native_dispatch_ledger
from fractalpus.telemetry.blood_conversion_audit import audit_blood_conversion

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def test_live_cli_blood_status_and_alias_json() -> None:
    for invocation in (("blood", "status", "--json"), ("blood-status", "--json")):
        proc = _run_cli(*invocation, "--repo-root", str(REPO_ROOT))
        assert proc.returncode == 0, f"{invocation} failed: {proc.stderr}"
        payload = json.loads(proc.stdout)
        assert payload["summary"]["total_crates"] > 0
        assert isinstance(payload["crates"], list)
        assert len(payload["crates"]) == payload["summary"]["total_crates"]
        assert any(c["relative_path"].startswith("fractalpus-native") for c in payload["crates"])
        assert all(
            isinstance(c["blood_file_count"], int)
            and isinstance(c["compiled"], bool)
            and isinstance(c["native_cutover_status"], str)
            for c in payload["crates"]
        )
        # Honest null RSS when RSS telemetry is not present in the live ledger.
        for domain_metrics in payload["domains"].values():
            assert domain_metrics["rss_savings_mb"] is None


def test_healthy_native_ledger_metrics_and_no_double_counting(tmp_path: Path) -> None:
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    for elapsed in (10.0, 20.0, 30.0, 40.0):
        emit_native_dispatch_ledger(
            ledger,
            domain="bus-comms",
            used_native=True,
            elapsed_ms=elapsed,
            python_baseline_ms=100.0,
            binary_sha256="abc123",
        )

    report = audit_blood_conversion(tmp_path, ledger_path=ledger)
    assert report["gate_passed"] is True
    assert report["regressions"] == []
    # 4 calls emit 8 lines (invoked + effective); only 4 terminal events counted.
    assert report["terminal_event_count"] == 4

    metrics = report["domains"]["bus_comms"]
    assert metrics["total_calls"] == 4
    assert metrics["native_calls"] == 4
    assert metrics["fallback_calls"] == 0
    assert metrics["native_hit_rate"] == 1.0
    assert metrics["native_latency_ms"]["mean_ms"] == 25.0
    assert metrics["native_latency_ms"]["p50_ms"] == 25.0
    assert metrics["native_latency_ms"]["p95_ms"] == 38.5
    assert metrics["python_baseline_ms"]["mean_ms"] == 100.0
    assert metrics["speedup_factor"] == 4.0
    assert metrics["total_saved_ms"] == 300.0
    assert metrics["rss_savings_mb"] is None

    proc = _run_cli(
        "blood",
        "status",
        "--json",
        "--repo-root",
        str(tmp_path),
        "--ledger",
        str(ledger),
        "--fail-on-regression",
    )
    assert proc.returncode == 0, proc.stderr


def test_rss_savings_computed_only_when_present(tmp_path: Path) -> None:
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    emit_native_dispatch_ledger(
        ledger,
        domain="kernel",
        used_native=True,
        elapsed_ms=5.0,
        python_baseline_ms=50.0,
        extra_details={"python_rss_mb": 120.0, "rss_mb": 45.0},
    )
    emit_native_dispatch_ledger(
        ledger,
        domain="kernel",
        used_native=True,
        elapsed_ms=5.0,
        python_baseline_ms=50.0,
        extra_details={"python_rss_mb": 100.0, "rss_mb": 55.0},
    )

    report = audit_blood_conversion(tmp_path, ledger_path=ledger)
    assert report["domains"]["kernel"]["rss_savings_mb"] == 60.0


def test_silent_degradation_triggers_regression_gate_and_nonzero_exit(tmp_path: Path) -> None:
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    emit_native_dispatch_ledger(
        ledger,
        domain="hooks",
        used_native=True,
        elapsed_ms=4.0,
        python_baseline_ms=40.0,
    )
    for _ in range(3):
        emit_native_dispatch_ledger(
            ledger,
            domain="hooks",
            used_native=False,
            elapsed_ms=42.0,
            python_baseline_ms=40.0,
            fallback_reason="binary_unavailable",
        )

    report = audit_blood_conversion(tmp_path, ledger_path=ledger)
    assert report["gate_passed"] is False
    kinds = {r["kind"] for r in report["regressions"]}
    assert "high_fallback_rate" in kinds
    assert "consecutive_degraded" in kinds

    proc = _run_cli(
        "blood-status",
        "--json",
        "--repo-root",
        str(tmp_path),
        "--ledger",
        str(ledger),
        "--fail-on-regression",
    )
    assert proc.returncode != 0
    payload = json.loads(proc.stdout)
    assert payload["gate_passed"] is False
