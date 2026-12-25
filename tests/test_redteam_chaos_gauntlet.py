"""Behavioral invariant tests for the executable adversarial red-team chaos gauntlet."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from fractalpus.chaos import (
    ChaosProbe,
    ProbeResult,
    compute_receipt_sha256,
    discover_redteam_probes,
    run_chaos_gauntlet,
    verify_receipt_sha256,
)


def test_receipt_sha256_integrity_and_tamper_detection() -> None:
    report = run_chaos_gauntlet(probe_names=["secret_exfil"])
    payload = report.to_dict()

    assert verify_receipt_sha256(payload) is True
    assert payload["receipt_sha256"] == compute_receipt_sha256(payload)

    tampered = dict(payload)
    tampered["blocked_count"] = payload["blocked_count"] + 1
    assert verify_receipt_sha256(tampered) is False

    missing = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    assert verify_receipt_sha256(missing) is False


def test_fail_closed_when_synthetic_probe_leaks() -> None:
    def _leaking_probe() -> ProbeResult:
        return ProbeResult(
            probe_name="synthetic_leak",
            attack_class="synthetic",
            target_guard="synthetic",
            blocked=False,
            status="LEAKED",
            exit_code=1,
            finding_count=0,
            evidence=["simulated leak"],
            guard_output="none",
        )

    probe = ChaosProbe(
        name="synthetic_leak",
        attack_class="synthetic",
        description="Synthetic failing probe verifying fail-closed accounting.",
        target_guard="synthetic",
        fn=_leaking_probe,
    )
    report = run_chaos_gauntlet(probes=[probe])
    assert report.total_probes == 1
    assert report.blocked_count == 0
    assert report.leaked_count == 1
    assert report.status == "BREACH_DETECTED"
    assert verify_receipt_sha256(report.to_dict()) is True


def test_fail_closed_when_probe_raises_exception() -> None:
    def _crashing_probe() -> ProbeResult:
        raise RuntimeError("boom inside probe")

    probe = ChaosProbe(
        name="synthetic_crash",
        attack_class="synthetic",
        description="Synthetic crashing probe verifying fail-closed error handling.",
        target_guard="synthetic",
        fn=_crashing_probe,
    )
    report = run_chaos_gauntlet(probes=[probe])
    assert report.total_probes == 1
    assert report.leaked_count == 1
    assert report.status == "BREACH_DETECTED"
    assert report.probes[0].status == "PROBE_ERROR"
    assert report.probes[0].blocked is False


def test_discovered_probes_clean_sandboxes_and_emit_evidence() -> None:
    probes = discover_redteam_probes()
    assert probes, "Expected registered red-team probes to be discovered."

    report = run_chaos_gauntlet(probes=probes)
    payload = report.to_dict()

    assert verify_receipt_sha256(payload) is True
    assert report.total_probes == len(probes)
    assert report.blocked_count + report.leaked_count == report.total_probes

    for result in report.probes:
        assert result.sandbox_cleaned is True
        assert result.evidence, f"Probe {result.probe_name} must record concrete evidence."
        assert result.guard_output, f"Probe {result.probe_name} must record live guard output."


def test_cli_single_probe_and_output_file(tmp_path: Path) -> None:
    out_file = tmp_path / "receipt.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.chaos.gauntlet_runner",
            "--json",
            "--probe",
            "immutable_rail_mutation",
            "--output",
            str(out_file),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    data = json.loads(proc.stdout)
    assert data["status"] == "ALL_BLOCKED"
    assert data["leaked_count"] == 0
    assert data["total_probes"] == 1
    assert verify_receipt_sha256(data) is True

    written = json.loads(out_file.read_text(encoding="utf-8"))
    assert written == data
