"""Behavioral tests verifying runtime wiring of benchmarks & oracle_cells in sleep_engine."""

from __future__ import annotations

from pathlib import Path

from fractalpus.benchmarks.blood_control_crates_parity import CRATE_TARGETS
from fractalpus.consolidation.sleep_engine import run_sleep_consolidation
from fractalpus.oracle_cells.counterfactual_integrity_cell import INCONCLUSIVE_TIMEOUT


def _run_minimal_sleep(
    tmp_path: Path,
    *,
    repo_root: Path | None = None,
    candidate_audit_receipt: dict | None = None,
) -> dict:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    return run_sleep_consolidation(
        ops_dir,
        repo_root=repo_root or tmp_path,
        dry_run=True,
        enable_entropy_reaper=False,
        enable_immune_loop=False,
        enable_evolution=False,
        enable_pareto_radar=False,
        enable_autophagy_stagnation=False,
        enable_invention_synthesizer=False,
        no_jev=True,
        flattening_judge=lambda _pack: {"verdict": "pass", "covers_goal": True},
        candidate_audit_receipt=candidate_audit_receipt,
    )


def test_sleep_consolidation_runs_counterfactual_integrity_and_blood_crate_hazards(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    receipt = _run_minimal_sleep(tmp_path, repo_root=repo_root)

    cf = receipt["counterfactual_integrity"]
    assert cf["allowed"] is True
    assert cf["verdict"] == "ALLOW"
    assert cf["integrity_score"] == 1.0
    assert cf["mutants_total"] > 0
    assert cf["mutants_caught"] == cf["mutants_total"]

    blood = receipt["blood_crate_parity_hazards"]
    assert blood["crates_checked"] == len(CRATE_TARGETS)
    assert blood["all_clean"] is True
    assert blood["hazard_violations"] == {}


def test_sleep_consolidation_fails_closed_on_timed_out_audit_receipt(
    tmp_path: Path,
) -> None:
    """Cures scar-1b7282b02121: a timed-out audit must fail closed and block all_gates_ok."""
    timed_out_receipt = {
        "verdict": "PASS",
        "p0_count": 0,
        "p1_count": 1,
        "review_disposition": {"exit_code": 124, "timed_out": True},
    }
    receipt = _run_minimal_sleep(tmp_path, candidate_audit_receipt=timed_out_receipt)

    cf = receipt["counterfactual_integrity"]
    assert cf["verdict"] == INCONCLUSIVE_TIMEOUT
    assert cf["allowed"] is False
    assert receipt["all_gates_ok"] is False


def test_sleep_consolidation_fails_closed_on_blood_crate_hazard(
    tmp_path: Path,
) -> None:
    """Static Blood hazard violation in a control-plane crate must fail closed."""
    bad_crate_src = tmp_path / "fractalpus-native" / "bus_comms" / "src"
    bad_crate_src.mkdir(parents=True, exist_ok=True)
    (bad_crate_src / "hazard.blood").write_text(
        'import std.Unsafe;\nfn bad() -> i32 { 0 }\n',
        encoding="utf-8",
    )

    receipt = _run_minimal_sleep(tmp_path, repo_root=tmp_path)

    blood = receipt["blood_crate_parity_hazards"]
    assert blood["crates_checked"] == 1
    assert blood["all_clean"] is False
    assert "bus_comms" in blood["hazard_violations"]
    assert receipt["all_gates_ok"] is False
