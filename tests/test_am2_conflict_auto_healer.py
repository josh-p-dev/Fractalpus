"""Behavioral tests for AM-2 conflict auto-healer and zero-stall integration."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.merge_train_cells.conflict_auto_healer import (
    apply_healing_to_plan,
    plan_conflict_healing,
)
from fractalpus.merge_train_cells.zero_stall_coordinator import (
    CandidatePR,
    build_zero_stall_receipt,
    plan_zero_stall_trains,
    plan_zero_stall_with_healing,
)


def test_conflicting_and_red_prs_do_not_stall_green_disjoint_trains() -> None:
    candidates = [
        CandidatePR(pr_ref="PR-101", touched_files=["src/alpha.py"], ci_state="green"),
        CandidatePR(pr_ref="PR-102", touched_files=["src/beta.py"], ci_state="green"),
        CandidatePR(pr_ref="PR-103", touched_files=["src/gamma.py"], ci_state="green"),
        CandidatePR(
            pr_ref="PR-104",
            touched_files=["src/delta.py"],
            ci_state="conflicting",
            reason="behind main",
        ),
        CandidatePR(
            pr_ref="PR-105",
            touched_files=["src/epsilon.py"],
            ci_state="red",
            reason="unit test failed",
        ),
    ]

    healing = plan_conflict_healing(candidates)
    actions_by_pr = {action.pr_ref: action for action in healing.actions}

    assert healing.unstalled_green_prs == ["PR-101", "PR-102", "PR-103"]
    assert healing.auto_rebase_prs == ["PR-104"]
    assert healing.quarantined_prs == ["PR-105"]
    assert healing.total_evaluated == 5
    assert healing.verification_tier == "unit_verified"

    assert actions_by_pr["PR-104"].classification == "disjoint_auto_rebase"
    assert actions_by_pr["PR-104"].recommended_action == "auto_rebase_and_requeue"
    assert actions_by_pr["PR-104"].blocking_prs == []

    assert actions_by_pr["PR-105"].classification == "red_ci_quarantine"
    assert actions_by_pr["PR-105"].recommended_action == "quarantine_and_fix_ci"


def test_overlapping_green_prs_serialize_with_blocking_provenance() -> None:
    candidates = [
        CandidatePR(pr_ref="PR-201", touched_files=["src/shared.py"], ci_state="green"),
        CandidatePR(pr_ref="PR-202", touched_files=["src/shared.py"], ci_state="green"),
    ]

    healing = plan_conflict_healing(candidates)
    actions_by_pr = {action.pr_ref: action for action in healing.actions}

    assert healing.unstalled_green_prs == ["PR-201"]
    assert healing.serialized_prs == ["PR-202"]

    ser_action = actions_by_pr["PR-202"]
    assert ser_action.classification == "overlapping_serialize"
    assert ser_action.target_wave >= 1
    assert "PR-201" in ser_action.blocking_prs
    assert ser_action.overlapping_files == ["src/shared.py"]


def test_shared_hotfile_overlap_classified_as_shared_registry_hotfile() -> None:
    candidates = [
        CandidatePR(
            pr_ref="PR-301",
            touched_files=[".github/workflows/ci.yml"],
            ci_state="green",
        ),
        CandidatePR(
            pr_ref="PR-302",
            touched_files=[".github/workflows/ci.yml"],
            ci_state="green",
        ),
        CandidatePR(
            pr_ref="PR-303",
            touched_files=["pkg/tool_registry.py"],
            ci_state="green",
        ),
        CandidatePR(
            pr_ref="PR-304",
            touched_files=["pkg/tool_registry.py"],
            ci_state="stale",
        ),
    ]

    healing = plan_conflict_healing(candidates)
    actions_by_pr = {action.pr_ref: action for action in healing.actions}

    assert actions_by_pr["PR-302"].classification == "shared_registry_hotfile"
    assert actions_by_pr["PR-302"].overlapping_files == [".github/workflows/ci.yml"]
    assert actions_by_pr["PR-302"].blocking_prs == ["PR-301"]

    assert actions_by_pr["PR-304"].classification == "shared_registry_hotfile"
    assert actions_by_pr["PR-304"].overlapping_files == ["pkg/tool_registry.py"]
    assert actions_by_pr["PR-304"].blocking_prs == ["PR-303"]
    assert healing.escalated_prs == ["PR-301", "PR-302", "PR-304"]


def test_zero_stall_with_healing_preserves_existing_api_compatibility() -> None:
    candidates = [
        CandidatePR(pr_ref="PR-401", touched_files=["a.py"], ci_state="green"),
        CandidatePR(pr_ref="PR-402", touched_files=["b.py"], ci_state="green"),
        CandidatePR(pr_ref="PR-403", touched_files=["c.py"], ci_state="behind"),
    ]

    base_plan = plan_zero_stall_trains(candidates)
    receipt = build_zero_stall_receipt(base_plan)
    assert receipt.ok is True
    assert receipt.bypassed_prs == ["PR-403"]

    merged = plan_zero_stall_with_healing(candidates)
    assert merged["plan"] == base_plan.to_dict()
    assert merged["verification_tier"] == "unit_verified"
    assert merged["unstalled_green_prs"] == ["PR-401", "PR-402"]
    assert merged["auto_rebase_prs"] == ["PR-403"]
    assert merged["healing_plan"]["total_evaluated"] == 3


def test_atomic_json_persistence_round_trip(tmp_path: Path) -> None:
    candidates = [
        CandidatePR(pr_ref="PR-501", touched_files=["x.py"], ci_state="green"),
        CandidatePR(pr_ref="PR-502", touched_files=["y.py"], ci_state="unknown"),
    ]
    out_file = tmp_path / "nested" / "healing_report.json"

    plan = plan_zero_stall_trains(candidates)
    healing = plan_conflict_healing(candidates, base_plan=plan)
    report = apply_healing_to_plan(plan, healing, output_path=out_file)

    assert out_file.exists()
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert loaded == report
    assert loaded["verification_tier"] == "unit_verified"
    assert loaded["escalated_prs"] == ["PR-502"]
