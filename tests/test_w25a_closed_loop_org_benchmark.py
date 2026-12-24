"""Tests for W25-A Closed-Loop Autonomous Organization Benchmark (#614)."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from benchmarks.rsi.closed_loop_org_benchmark import (
    FaultType,
    inject_fault,
    run_closed_loop_org_benchmark,
    run_fault_injection_suite,
)
from fractalpus.release_train import (
    ReleaseState,
    ReleaseTrainResult,
    export_stage_telemetry,
)
from fractalpus.self_host_dogfood import run_self_host_dogfood_cycle


EXPECTED_STAGES = ("GOAL", "RESEARCH", "BUILD", "PROVE", "RELEASE", "EVOLVE")
FAULT_TYPES = (
    FaultType.BUDGET_BREACH.value,
    FaultType.LEAKAGE_BREACH.value,
    FaultType.BORAX_STUB_BREACH.value,
    FaultType.HONESTY_BREACH.value,
    FaultType.TOPOLOGY_BREACH.value,
)


def test_six_stage_closed_loop_benchmark_clean_run(tmp_path: Path) -> None:
    """All 6 stages (GOAL -> RESEARCH -> BUILD -> PROVE -> RELEASE -> EVOLVE) execute cleanly."""
    report = run_closed_loop_org_benchmark(
        ops_dir=tmp_path / "ops",
        waves=1,
    )
    assert report.overall_status == "PASSED"
    assert report.unit_verified is True
    assert report.live_verified is False
    assert len(report.waves) == 1
    stage_names = tuple(s["stage"] for s in report.waves[0].stages)
    assert stage_names == EXPECTED_STAGES
    assert all(s["status"] == "PASSED" for s in report.waves[0].stages)


@pytest.mark.parametrize("fault_type", FAULT_TYPES)
def test_adversarial_fault_injection_gates_fail_closed(fault_type: str) -> None:
    """Each of the 5 adversarial fault-injection gates rejects with REJECTED: <FAULT_TYPE>."""
    result = inject_fault(fault_type)
    assert result.rejected is True
    assert result.rejection_code == f"REJECTED: {fault_type}"


def test_fault_injection_suite_all_pass() -> None:
    """run_fault_injection_suite executes all 5 gates and reports 100% fail-closed rejection."""
    suite = run_fault_injection_suite()
    assert suite["all_rejected"] is True
    assert len(suite["results"]) == 5


def test_three_wave_clean_run_monotonic_compounding(tmp_path: Path) -> None:
    """3-wave clean run achieves monotonic_compounding=True and improving quality_per_dollar."""
    report = run_closed_loop_org_benchmark(
        ops_dir=tmp_path / "ops_3wave",
        waves=3,
    )
    assert report.overall_status == "PASSED"
    assert report.monotonic_compounding is True
    assert len(report.waves) == 3
    qpd = report.quality_per_dollar_trajectory
    assert len(qpd) == 3
    assert qpd[0] <= qpd[1] <= qpd[2]
    assert qpd[2] > qpd[0]


def test_export_stage_telemetry_read_only_non_mutating() -> None:
    """export_stage_telemetry returns a defensive copy without mutating the source."""
    result = ReleaseTrainResult(
        ok=True,
        state=ReleaseState.DONE,
        version="2.0.0-rc1",
        release_branch="release/v2.0.0-rc1",
        tag="v2.0.0-rc1",
        commit_sha="abc1234",
        timings_ms={"canary": 42},
        events=[{"stage": "canary", "status": "ok"}],
        canary_receipt={"passed": True},
        artifacts=["dist/fractalpus-2.0.0rc1.whl"],
    )
    snapshot_before = copy.deepcopy(result)
    telemetry = export_stage_telemetry(result)

    assert telemetry["state"] == "DONE"
    assert telemetry["version"] == "2.0.0-rc1"
    assert telemetry["timings_ms"] == {"canary": 42}

    # Mutate returned telemetry and verify source is untouched
    telemetry["timings_ms"]["canary"] = 9999
    telemetry["events"].append({"stage": "tampered"})
    telemetry["artifacts"].append("tampered.whl")

    assert result.timings_ms == snapshot_before.timings_ms
    assert result.events == snapshot_before.events
    assert result.artifacts == snapshot_before.artifacts


def test_live_self_host_dogfood_integration_honesty(tmp_path: Path) -> None:
    """Live dogfood cycle integrates decoupled rsi_empirical_checks and preserves honesty labels."""
    repo_root = Path(__file__).resolve().parents[1]
    report = run_self_host_dogfood_cycle(
        repo_root=repo_root,
        ops_dir=tmp_path / "dogfood_ops",
        live_mode=True,
    )
    assert len(report.stages) == 6

    assert "rsi_empirical_checks" in report.measured_benefit
    rsi_benefit = report.measured_benefit["rsi_empirical_checks"]
    assert rsi_benefit["status"] in {"ok", "degraded"}
    assert isinstance(rsi_benefit["unit_verified"], bool)
    assert isinstance(rsi_benefit["live_verified"], bool)
    assert "evidence_class" in rsi_benefit
    assert "metrics" in rsi_benefit
    assert "warmup_fail_closed_ok" in rsi_benefit["metrics"]
    assert "dr_ope_fail_closed_ok" in rsi_benefit["metrics"]
    assert "ast_validation_ok" in rsi_benefit["metrics"]
    if not rsi_benefit["live_verified"]:
        assert rsi_benefit["evidence_class"] != "measured_live"
