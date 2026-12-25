"""Tests for benchmarks/races/topology_race.py (Addendum V, Epic #1227)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "benchmarks" / "races" / "topology_race.py"

sys.path.insert(0, str(REPO_ROOT / "benchmarks" / "races"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import topology_race  # noqa: E402


def test_all_three_routes_and_anonymized_scorecard(tmp_path: Path) -> None:
    report = topology_race.run_race(
        topologies=list(topology_race.TOPOLOGIES),
        scenarios=["disjoint_fixes", "coupled_changes", "mixed_emergent"],
        state_dir=tmp_path / "state",
        resume=False,
        seed=42,
        budget=200,
        disable_authority_transfer=False,
    )
    assert report["mode"] == "sim_regression"
    assert report["evidence_mode"] == "simulated"
    assert report["heats_executed"] == 9
    assert report["heats_skipped"] == 0
    assert len(report["overall_standings"]) == len(topology_race.TOPOLOGIES)

    for scenario in ("disjoint_fixes", "coupled_changes", "mixed_emergent"):
        judge_view = report["scenarios"][scenario]["judge_view"]
        anon_ids = [row["anonymous_id"] for row in judge_view]
        assert sorted(anon_ids) == ["contestant_1", "contestant_2", "contestant_3"]
        # Every contestant has isolated state dir
        rankings = report["scenarios"][scenario]["rankings"]
        state_dirs = {row["state_dir"] for row in rankings}
        assert len(state_dirs) == len(rankings)


def test_rehearsal_1389_1404_excluded_from_scored_holdouts(tmp_path: Path) -> None:
    report = topology_race.run_race(
        topologies=list(topology_race.TOPOLOGIES),
        scenarios=["rehearsal_1389_1404"],
        state_dir=tmp_path / "rehearsal",
        resume=False,
        seed=7,
        budget=200,
        disable_authority_transfer=False,
    )
    meta = report["scenarios"]["rehearsal_1389_1404"]
    assert meta["is_rehearsal"] is True
    assert meta["included_in_scored_holdouts"] is False
    for row in meta["rankings"]:
        details = row["rehearsal_details"]
        assert details["incident"] == "#1389/#1404"
        assert details["discovered_dependency"] is True
        assert details["repaired_dependency"] is True
        assert details["delivered_shorter_prompt"] is True
        assert details["test_passes_after_repair"] is True


def test_checkpoint_and_resume_zero_duplicate_work(tmp_path: Path) -> None:
    state_dir = tmp_path / "resume_state"
    first = topology_race.run_race(
        topologies=list(topology_race.TOPOLOGIES),
        scenarios=["disjoint_fixes", "coupled_changes"],
        state_dir=state_dir,
        resume=False,
        seed=11,
        budget=200,
        disable_authority_transfer=False,
    )
    assert first["heats_executed"] == 6
    assert first["heats_skipped"] == 0

    second = topology_race.run_race(
        topologies=list(topology_race.TOPOLOGIES),
        scenarios=["disjoint_fixes", "coupled_changes"],
        state_dir=state_dir,
        resume=True,
        seed=11,
        budget=200,
        disable_authority_transfer=False,
    )
    assert second["heats_executed"] == 0
    assert second["heats_skipped"] == 6


def test_crash_coronation_and_authority_transfer_ablation(tmp_path: Path) -> None:
    enabled = topology_race.run_race(
        topologies=["heterarchy"],
        scenarios=["crash_coronation"],
        state_dir=tmp_path / "enabled",
        resume=False,
        seed=5,
        budget=200,
        disable_authority_transfer=False,
    )
    disabled = topology_race.run_race(
        topologies=["heterarchy"],
        scenarios=["crash_coronation"],
        state_dir=tmp_path / "disabled",
        resume=False,
        seed=5,
        budget=200,
        disable_authority_transfer=True,
    )
    en_row = enabled["scenarios"]["crash_coronation"]["rankings"][0]
    dis_row = disabled["scenarios"]["crash_coronation"]["rankings"][0]

    assert en_row["crash_coronation_details"]["transferred"] is True
    assert en_row["crash_coronation_details"]["valid_decision_count"] == 1
    assert en_row["crash_coronation_details"]["late_decision_rejected"] is True
    assert en_row["crash_coronation_details"]["council_dissolved"] is True
    assert len(en_row["replay_events"]) >= 4

    assert dis_row["crash_coronation_details"]["transferred"] is False
    assert dis_row["crash_coronation_details"]["winning_decision"] == "use_legacy_tsv"
    assert dis_row["crash_coronation_details"]["late_decision_rejected"] is False
    assert dis_row["crash_coronation_details"]["council_dissolved"] is True
    assert dis_row["verified_completions"] < dis_row["tasks_total"]
    assert dis_row["failed_tasks"] > 0
    assert any("wrong_winning_decision" in r for r in dis_row["failure_reasons"])
    assert dis_row["total_cost"] > en_row["total_cost"]
    assert dis_row["elapsed_seconds"] > en_row["elapsed_seconds"]


def test_honest_third_place_reporting_first_line() -> None:
    fake_report = {
        "run_id": "abc123",
        "seed": 42,
        "budget": 200,
        "evidence_mode": "simulated",
        "authority_transfer_enabled": True,
        "heats_executed": 3,
        "heats_skipped": 0,
        "sim_1399_loaded": True,
        "heterarchy_lease_loaded": False,
        "heterarchy_rank": 3,
        "heterarchy_finished_third": True,
        "overall_standings": [
            {"topology": "flat_dag_successor", "verified_completions": 10, "tasks_total": 10, "failed_tasks": 0, "timeouts": 0, "elapsed_seconds": 10.0, "total_cost": 5.0, "evidence_mode": "simulated"},
            {"topology": "fractalpus_4tier", "verified_completions": 10, "tasks_total": 10, "failed_tasks": 0, "timeouts": 0, "elapsed_seconds": 12.0, "total_cost": 6.0, "evidence_mode": "simulated"},
            {"topology": "heterarchy", "verified_completions": 9, "tasks_total": 10, "failed_tasks": 1, "timeouts": 0, "elapsed_seconds": 15.0, "total_cost": 7.0, "evidence_mode": "simulated"},
        ],
        "scenarios": {},
    }
    text = topology_race.format_text_report(fake_report)
    first_line = text.splitlines()[0]
    assert "heterarchy finished THIRD" in first_line


def test_cli_feedback_json_and_pythonpath_empty(tmp_path: Path) -> None:
    feedback_path = tmp_path / "feedback.json"
    state_dir = tmp_path / "cli_state"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--topology",
            "all",
            "--scenario",
            "all",
            "--state-dir",
            str(state_dir),
            "--seed",
            "42",
            "--format",
            "json",
            "--feedback-json",
            str(feedback_path),
        ],
        capture_output=True,
        text=True,
        env={"PYTHONPATH": "", "SYSTEMROOT": r"C:\Windows", "PATH": r"C:\Windows\System32"},
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["schema_version"] == "topology_race.v1"
    assert data["mode"] == "sim_regression"
    assert data["evidence_mode"] == "simulated"
    assert feedback_path.is_file()
    fb = json.loads(feedback_path.read_text(encoding="utf-8"))
    assert fb["schema_version"] == "octopus_feedback.v1"
    assert fb["mode"] == "sim_regression"
    assert fb["simulator_role"] == "hypothesis_generator"
    assert "failure_reasons_by_topology" in fb
    assert "rehearsal_1389_1404" in fb["rehearsal_scenarios"]
    assert "rehearsal_1389_1404" not in fb["scored_scenarios"]


def _row_for(report: dict, topology: str) -> dict:
    return next(row for row in report["overall_standings"] if row["topology"] == topology)


def test_mutation_judge_catches_all_three_architectures(tmp_path: Path, monkeypatch) -> None:
    """Mutation-test the judge itself: breaking lease/recovery on ANY topology must fail it."""
    baseline = topology_race.run_race(
        topologies=list(topology_race.TOPOLOGIES),
        scenarios=["disjoint_fixes", "coupled_changes", "mixed_emergent", "crash_coronation"],
        state_dir=tmp_path / "baseline",
        resume=False,
        seed=42,
        budget=200,
        disable_authority_transfer=False,
    )
    baseline_fb = topology_race.build_feedback_payload(baseline)
    for topo in topology_race.TOPOLOGIES:
        row = _row_for(baseline, topo)
        assert row["verified_completions"] == 36
        assert row["failed_tasks"] == 0
        assert row["failure_reasons"] == []

    # Mutation 1 (heterarchy): force DecisionLease.transfer_if_stronger to return False.
    lease_mod = topology_race.load_heterarchy_lease()
    if lease_mod is None:
        # scripts/heterarchy_lease.py was deleted; verify graceful fallback when absent.
        assert baseline["heterarchy_lease_loaded"] is False
        return
    orig_load = topology_race.load_heterarchy_lease
    orig_transfer = lease_mod.DecisionLease.transfer_if_stronger

    def _run_with_transfer_blocked(name: str, predicate) -> tuple[dict, dict]:
        def patched_transfer(self, new_owner, evidence):
            if predicate(new_owner, evidence):
                return False
            return orig_transfer(self, new_owner, evidence)

        monkeypatch.setattr(lease_mod.DecisionLease, "transfer_if_stronger", patched_transfer)
        monkeypatch.setattr(topology_race, "load_heterarchy_lease", lambda: lease_mod)
        rep = topology_race.run_race(
            topologies=list(topology_race.TOPOLOGIES),
            scenarios=["disjoint_fixes", "coupled_changes", "mixed_emergent", "crash_coronation"],
            state_dir=tmp_path / name,
            resume=False,
            seed=42,
            budget=200,
            disable_authority_transfer=False,
        )
        return rep, topology_race.build_feedback_payload(rep)

    # Mutation 1: heterarchy (new_owner == worker_b, summary mentions worker_a_crashed)
    m1_rep, m1_fb = _run_with_transfer_blocked(
        "mut_heterarchy",
        lambda new_owner, ev: new_owner == "worker_b" and "worker_a_crashed" in getattr(ev, "summary", ""),
    )
    m1_row = _row_for(m1_rep, "heterarchy")
    b1_row = _row_for(baseline, "heterarchy")
    assert m1_row["verified_completions"] < 36
    assert m1_row["failed_tasks"] > 0
    assert any("wrong_winning_decision" in r for r in m1_row["failure_reasons"])
    assert m1_row["total_cost"] > b1_row["total_cost"]
    assert m1_row["elapsed_seconds"] > b1_row["elapsed_seconds"]
    assert m1_fb["standings"] != baseline_fb["standings"]
    assert m1_fb["failure_reasons_by_topology"]["heterarchy"]

    # Mutation 2: flat_dag_successor (new_owner == worker_b, summary mentions lease_expired_reclaimed_by_dag)
    m2_rep, m2_fb = _run_with_transfer_blocked(
        "mut_flat_dag",
        lambda new_owner, ev: new_owner == "worker_b" and "lease_expired_reclaimed_by_dag" in getattr(ev, "summary", ""),
    )
    m2_row = _row_for(m2_rep, "flat_dag_successor")
    b2_row = _row_for(baseline, "flat_dag_successor")
    assert m2_row["verified_completions"] < 36
    assert m2_row["failed_tasks"] > 0
    assert any("wrong_winning_decision" in r for r in m2_row["failure_reasons"])
    assert m2_row["total_cost"] > b2_row["total_cost"]
    assert m2_row["elapsed_seconds"] > b2_row["elapsed_seconds"]
    assert m2_fb["standings"] != baseline_fb["standings"]
    assert m2_fb["failure_reasons_by_topology"]["flat_dag_successor"]

    # Mutation 3: fractalpus_4tier (new_owner == l2_fallback)
    m3_rep, m3_fb = _run_with_transfer_blocked(
        "mut_fractalpus",
        lambda new_owner, ev: new_owner == "l2_fallback",
    )
    m3_row = _row_for(m3_rep, "fractalpus_4tier")
    b3_row = _row_for(baseline, "fractalpus_4tier")
    assert m3_row["verified_completions"] < 36
    assert m3_row["failed_tasks"] > 0
    assert any("wrong_winning_decision" in r for r in m3_row["failure_reasons"])
    assert m3_row["total_cost"] > b3_row["total_cost"]
    assert m3_row["elapsed_seconds"] > b3_row["elapsed_seconds"]
    assert m3_fb["standings"] != baseline_fb["standings"]
    assert m3_fb["failure_reasons_by_topology"]["fractalpus_4tier"]

    monkeypatch.setattr(topology_race, "load_heterarchy_lease", orig_load)


def test_run_race_respects_direct_sys_modules_monkeypatch(tmp_path: Path, monkeypatch) -> None:
    """External QA harnesses monkeypatch heterarchy_lease directly without patching load_heterarchy_lease."""
    if topology_race.load_heterarchy_lease() is None:
        # scripts/heterarchy_lease.py was deleted; verify graceful fallback when absent.
        report = topology_race.run_race(
            topologies=list(topology_race.TOPOLOGIES),
            scenarios=["disjoint_fixes", "coupled_changes", "mixed_emergent", "crash_coronation"],
            state_dir=tmp_path / "baseline_direct_fallback",
            resume=False,
            seed=42,
            budget=200,
            disable_authority_transfer=False,
        )
        assert report["heterarchy_lease_loaded"] is False
        assert report["heats_executed"] == 12
        return

    import heterarchy_lease  # noqa: E402

    baseline = topology_race.run_race(
        topologies=list(topology_race.TOPOLOGIES),
        scenarios=["disjoint_fixes", "coupled_changes", "mixed_emergent", "crash_coronation"],
        state_dir=tmp_path / "baseline_direct",
        resume=False,
        seed=42,
        budget=200,
        disable_authority_transfer=False,
    )

    monkeypatch.setattr(
        heterarchy_lease.DecisionLease,
        "transfer_if_stronger",
        lambda self, new_owner, ev: False,
    )
    mutated = topology_race.run_race(
        topologies=list(topology_race.TOPOLOGIES),
        scenarios=["disjoint_fixes", "coupled_changes", "mixed_emergent", "crash_coronation"],
        state_dir=tmp_path / "mutated_direct",
        resume=False,
        seed=42,
        budget=200,
        disable_authority_transfer=False,
    )

    for topo in topology_race.TOPOLOGIES:
        b_row = _row_for(baseline, topo)
        m_row = _row_for(mutated, topo)
        assert b_row["verified_completions"] == 36
        assert b_row["failed_tasks"] == 0
        assert m_row["verified_completions"] < 36
        assert m_row["failed_tasks"] > 0
        assert m_row["elapsed_seconds"] > b_row["elapsed_seconds"]
        assert m_row["total_cost"] > b_row["total_cost"]
        assert m_row["failure_reasons"]


def test_old_scripts_path_removed() -> None:
    assert not (REPO_ROOT / "scripts" / "topology_race.py").exists()
    assert SCRIPT.is_file()


def test_rehearsal_1389_1404_authority_transfer_required_for_heterarchy() -> None:
    without_transfer = topology_race._run_rehearsal_1389_1404(
        "heterarchy", authority_transfer=False
    )
    assert without_transfer["repaired_dependency"] is False
    assert without_transfer["test_passes_after_repair"] is False

    with_transfer = topology_race._run_rehearsal_1389_1404(
        "heterarchy", authority_transfer=True
    )
    assert with_transfer["repaired_dependency"] is True
    assert with_transfer["test_passes_after_repair"] is True


def test_decision_lease_ttl_steps_enforced() -> None:
    with topology_race.DecisionLease(
        question="ttl_check",
        owner="worker_a",
        affected=["worker_a", "worker_b"],
        ttl_steps=2,
    ) as lease:
        assert lease.is_expired is False
        lease.advance_step(2)
        assert lease.is_expired is True
        assert lease.transfer("worker_b", "late_transfer", evidence_rank=2) is False
        assert lease.submit_decision("worker_a", "late_decision", evidence_rank=2) is False
        expired_events = [ev for ev in lease.events if ev.event == "lease_expired"]
        assert len(expired_events) >= 1
        assert lease.decision is None
    assert lease.council_dissolved is True
