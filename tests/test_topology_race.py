"""Tests for scripts/topology_race.py (Addendum V, Epic #1227)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "topology_race.py"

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
    assert report["evidence_mode"] == "simulated"
    assert report["heats_executed"] == 9
    assert report["heats_skipped"] == 0
    assert len(report["overall_standings"]) == 3

    for scenario in ("disjoint_fixes", "coupled_changes", "mixed_emergent"):
        judge_view = report["scenarios"][scenario]["judge_view"]
        anon_ids = [row["anonymous_id"] for row in judge_view]
        assert sorted(anon_ids) == ["contestant_1", "contestant_2", "contestant_3"]
        # Every contestant has isolated state dir
        rankings = report["scenarios"][scenario]["rankings"]
        state_dirs = {row["state_dir"] for row in rankings}
        assert len(state_dirs) == 3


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
    assert dis_row["crash_coronation_details"]["council_dissolved"] is True
    assert dis_row["total_cost"] > en_row["total_cost"]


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
    assert data["evidence_mode"] == "simulated"
    assert feedback_path.is_file()
    fb = json.loads(feedback_path.read_text(encoding="utf-8"))
    assert fb["schema_version"] == "octopus_feedback.v1"
    assert "rehearsal_1389_1404" in fb["rehearsal_scenarios"]
    assert "rehearsal_1389_1404" not in fb["scored_scenarios"]
