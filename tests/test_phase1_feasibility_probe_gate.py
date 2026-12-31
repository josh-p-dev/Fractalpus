"""Behavioral tests for Phase 1 Real-Target Feasibility Probe & Fail-Closed Proxy Gate."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.research import (
    FeasibilityProbeReceiptV1,
    compute_receipt_sha256,
    detect_external_targets,
    detect_proxy_or_simulation_plan,
    enforce_phase1_feasibility_gate,
    evaluate_phase1_proxy_gate,
    run_feasibility_probe,
    verify_receipt_integrity,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def test_detect_external_targets_realistic_and_negative() -> None:
    brief = (
        "Run SWE-bench Verified and Terminal-Bench evaluations against our patch, "
        "plus OSWorld desktop tasks."
    )
    targets = detect_external_targets(brief)
    assert targets == ["SWE-bench Verified", "Terminal-Bench", "OSWorld"]

    non_benchmark = "Refactor the internal logging formatter and update unit tests."
    assert detect_external_targets(non_benchmark) == []


def test_detect_proxy_or_simulation_plan_with_negation_guard() -> None:
    proxy_plan = "Build a discrete-event simulation and synthetic proxy to approximate SWE-bench."
    signals = detect_proxy_or_simulation_plan(proxy_plan)
    assert "discrete-event simulation" in signals
    assert "synthetic proxy" in signals

    negated_plan = (
        "Do NOT use a synthetic proxy or discrete-event simulation — "
        "run the real SWE-bench harness directly."
    )
    assert detect_proxy_or_simulation_plan(negated_plan) == []


def test_run_feasibility_probe_real_passing_and_failing_commands() -> None:
    ok_receipt = run_feasibility_probe(
        target_name="HumanEval",
        require_docker=False,
        probe_commands_override=[[sys.executable, "--version"]],
    )
    assert ok_receipt.schema_version == "FeasibilityProbeReceiptV1"
    assert ok_receipt.real_target_feasible is True
    assert ok_receipt.blocking_reasons == []
    assert len(ok_receipt.probe_commands) == 1
    assert ok_receipt.probe_commands[0]["ok"] is True
    assert ok_receipt.resources["free_disk_gb"] >= 0
    assert ok_receipt.resources["total_disk_gb"] > 0
    valid, detail = verify_receipt_integrity(ok_receipt)
    assert valid is True
    assert detail == "ok"

    missing_bin = "__fractalpus_guaranteed_nonexistent_binary_99999__"
    fail_receipt = run_feasibility_probe(
        target_name="SWE-bench Verified",
        require_docker=False,
        required_binaries=[missing_bin],
    )
    assert fail_receipt.real_target_feasible is False
    assert any(missing_bin in reason for reason in fail_receipt.blocking_reasons)
    assert len(fail_receipt.probe_commands) == 1
    assert fail_receipt.probe_commands[0]["ok"] is False
    assert verify_receipt_integrity(fail_receipt) == (True, "ok")


def test_gate_fail_closed_rejections() -> None:
    brief = "Evaluate agent on SWE-bench Verified."
    proxy_plan = "Replace SWE-bench with a discrete-event simulation and synthetic proxy."

    # 1. Missing receipt
    d_missing = evaluate_phase1_proxy_gate(brief, proxy_plan, receipt=None, provenance="synthetic_test")
    assert d_missing.approved is False
    assert d_missing.reason == "missing_feasibility_probe_receipt"

    # 2. Real target is feasible -> proxy forbidden
    feasible_receipt = run_feasibility_probe(
        target_name="SWE-bench Verified",
        require_docker=False,
        probe_commands_override=[[sys.executable, "--version"]],
    )
    d_feasible = evaluate_phase1_proxy_gate(
        brief, proxy_plan, receipt=feasible_receipt, provenance="synthetic_test"
    )
    assert d_feasible.approved is False
    assert d_feasible.reason == "real_target_is_feasible_proxy_forbidden"

    # 3. Tampered receipt_sha256
    tampered = feasible_receipt.to_dict()
    tampered["real_target_feasible"] = False
    tampered["blocking_reasons"] = ["forged_blocker"]
    d_tampered = evaluate_phase1_proxy_gate(
        brief, proxy_plan, receipt=tampered, provenance="synthetic_test"
    )
    assert d_tampered.approved is False
    assert d_tampered.reason == "invalid_or_tampered_feasibility_probe_receipt"

    # 4. Incomplete failed probe receipt (empty blocking_reasons / probe_commands)
    incomplete_payload = {
        "schema_version": "FeasibilityProbeReceiptV1",
        "target_name": "SWE-bench Verified",
        "detected_targets": ["SWE-bench Verified"],
        "real_target_feasible": False,
        "blocking_reasons": [],
        "probe_commands": [],
        "resources": {"free_disk_gb": 10.0, "total_disk_gb": 100.0},
        "probed_utc": "2026-12-30T00:00:00Z",
    }
    incomplete_payload["receipt_sha256"] = compute_receipt_sha256(incomplete_payload)
    d_incomplete = evaluate_phase1_proxy_gate(
        brief, proxy_plan, receipt=incomplete_payload, provenance="synthetic_test"
    )
    assert d_incomplete.approved is False
    assert d_incomplete.reason == "incomplete_failed_probe_receipt"


def test_gate_approvals_real_target_and_verified_blocker() -> None:
    brief = "Evaluate agent on SWE-bench Verified."
    real_plan = (
        "Do NOT use a synthetic proxy or discrete-event simulation — "
        "run the real SWE-bench Verified harness directly."
    )
    d_real = evaluate_phase1_proxy_gate(brief, real_plan, provenance="synthetic_test")
    assert d_real.approved is True
    assert d_real.reason == "real_target_execution_approved"

    proxy_plan = "Fall back to a discrete-event simulation for SWE-bench Verified."
    failed_receipt = run_feasibility_probe(
        target_name="SWE-bench Verified",
        require_docker=False,
        required_binaries=["__fractalpus_guaranteed_nonexistent_binary_99999__"],
    )
    d_fallback = evaluate_phase1_proxy_gate(
        brief, proxy_plan, receipt=failed_receipt, provenance="synthetic_test"
    )
    assert d_fallback.approved is True
    assert d_fallback.reason == "proxy_fallback_approved_with_verified_blocker"
    assert d_fallback.receipt_verified is True


def test_enforce_phase1_feasibility_gate_live_entrypoint() -> None:
    decision = enforce_phase1_feasibility_gate(
        mission_brief="Benchmark on OSWorld.",
        plan_text="Use a mocked benchmark instead of OSWorld.",
        receipt=None,
        auto_probe=False,
        provenance="synthetic_test",
    )
    assert decision.approved is False
    assert decision.reason == "missing_feasibility_probe_receipt"


def test_cli_probe_and_gate_exit_codes(tmp_path: Path) -> None:
    receipt_path = tmp_path / "receipt.json"
    probe_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.research.feasibility_probe",
            "probe",
            "--target",
            "SWE-bench Verified",
            "--no-docker",
            "--binary",
            "__fractalpus_guaranteed_nonexistent_binary_99999__",
            "--out",
            str(receipt_path),
        ],
        check=False,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )
    assert probe_proc.returncode == 0
    assert receipt_path.is_file()
    loaded = FeasibilityProbeReceiptV1.from_dict(json.loads(receipt_path.read_text(encoding="utf-8")))
    assert loaded.real_target_feasible is False

    # Rejected without receipt -> exit 2
    reject_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.research.feasibility_probe",
            "gate",
            "--brief",
            "Run SWE-bench Verified.",
            "--plan",
            "Use a synthetic proxy for SWE-bench Verified.",
            "--json",
        ],
        check=False,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )
    assert reject_proc.returncode == 2
    reject_data = json.loads(reject_proc.stdout)
    assert reject_data["approved"] is False
    assert reject_data["reason"] == "missing_feasibility_probe_receipt"

    # Approved with verified failed-probe receipt -> exit 0
    approve_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.research.feasibility_probe",
            "gate",
            "--brief",
            "Run SWE-bench Verified.",
            "--plan",
            "Use a synthetic proxy for SWE-bench Verified.",
            "--receipt",
            str(receipt_path),
            "--json",
        ],
        check=False,
        capture_output=True,
        text=True,
        **windows_silent_subprocess_kwargs(),
    )
    assert approve_proc.returncode == 0
    approve_data = json.loads(approve_proc.stdout)
    assert approve_data["approved"] is True
    assert approve_data["reason"] == "proxy_fallback_approved_with_verified_blocker"
