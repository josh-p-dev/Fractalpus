"""SW06 paired Python-vs-Blood control-plane crate parity & hazard guard tests.

Covers Issues #3351 (bus_comms), #3352 (board_ship), and #3353 (mcp, lifecycle).
Zero mock benchmarks: builds/runs real native Blood binaries when the Blood
toolchain is available and always validates static Wave-1 Blood hazard guards
and the pure-Python reference helpers.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import pytest

from fractalpus.benchmarks.blood_control_crates_parity import (
    CRATE_TARGETS,
    NATIVE_ROOT,
    audit_crate_hazards,
    resolve_blood_bin,
    run_all_parity_checks,
    summarize_latencies,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _blood_available() -> bool:
    try:
        resolve_blood_bin()
        return True
    except FileNotFoundError:
        return False


def test_sw06_crates_pass_static_blood_hazard_guards() -> None:
    """All 4 SW06 crate groups must contain zero std.Unsafe and zero unaudited crypto/TLS."""
    all_violations: list[str] = []
    for rel_dir in ("bus_comms", "board_ship", "mcp", "lifecycle"):
        crate_dir = NATIVE_ROOT / rel_dir
        assert crate_dir.is_dir(), f"Missing crate directory: {crate_dir}"
        all_violations.extend(audit_crate_hazards(crate_dir))
    assert all_violations == [], f"Blood hazard violations found: {all_violations}"


def test_sw06_latency_summary_math_is_honest() -> None:
    stats = summarize_latencies([12.0, 2.0, 5.0, 8.0, 100.0])
    assert stats.samples == 5
    assert stats.min_ms == 2.0
    assert stats.p50_ms == 8.0
    assert stats.max_ms == 100.0
    assert stats.p95_ms >= stats.p50_ms
    assert stats.mean_ms > 0.0


@pytest.mark.skipif(not _blood_available(), reason="blood toolchain not installed")
def test_sw06_paired_python_vs_blood_control_crates_parity(tmp_path: Path) -> None:
    """Run real paired Python-vs-Blood differential parity & latency checks on all 6 binaries."""
    env_bin_dir = os.environ.get("SW06_BLOOD_BIN_DIR", "").strip()
    bin_dir = Path(env_bin_dir) if env_bin_dir else (REPO_ROOT / ".ops" / "sw06_blood_bins")
    db_ws = tmp_path / "blood-db-ws"
    db_lc = tmp_path / "blood-db-lc"

    report = run_all_parity_checks(
        bin_dir=bin_dir,
        db_ws=db_ws,
        db_lc=db_lc,
        rebuild=False,
        iterations=3,
    )

    assert report["schema_version"] == "BloodControlCratesParityV1"
    assert report["crates_total"] == len(CRATE_TARGETS)
    failures = [
        {
            "crate_id": r["crate_id"],
            "hazards": r["hazard_violations"],
            "failed_cases": [c for c in r["cases"] if not c["passed"]],
        }
        for r in report["reports"]
        if not r["all_passed"]
    ]
    assert report["all_passed"] is True, f"SW06 parity failures: {failures}"

    for r in report["reports"]:
        assert re.fullmatch(r"[0-9a-f]{64}", r["binary_sha256"])
        assert r["binary_bytes"] > 0
        assert r["blood_cli_latency"]["samples"] == 3
        assert r["blood_cli_latency"]["p50_ms"] > 0.0
        assert r["python_cli_latency"]["p50_ms"] > 0.0
