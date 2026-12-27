"""Tests for Stage 4 S4-1: Unified Sleep Brain, THE_LEGIBLE_NET, and Consequential Intelligence.

Covers:
- #2685: Expensive Success Detector with fitted Pareto cost band + run_perturbation_suite
- #2684: 'Where to Taste the Sauce' Decision-Preserving Trajectory Compiler + run_perturbation_suite
- #2701: Semantic Correction Propagation (conceptual invariant families + Reason+Expiry)
- #2704: SS-31 Intervention-Aware Credit, Clock-Entropy Firewall, 7-Noul Flattening Realm,
         Unified Sleep Brain wiring, and close_wave default-ON scoreboard emission
"""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.consolidation.expensive_success import (
    evaluate_expensive_success,
    fit_pareto_cost_band,
    scan_expensive_successes,
)
from fractalpus.consolidation.semantic_correction import (
    extract_invariant_family,
    propagate_semantic_corrections,
)
from fractalpus.consolidation.sleep_engine import run_sleep_consolidation
from fractalpus.eval.consequential_perturbation import (
    canonical_semantic_state_digest,
    run_perturbation_suite,
    should_trigger_intelligence,
)
from fractalpus.smartscripts.taste_sauce_compiler import (
    classify_trajectory_step,
    compile_taste_sauce_trajectory,
)


def test_expensive_success_pareto_band_and_perturbation_gate() -> None:
    baseline_records = [
        {"task_id": "t1", "exit_code": 0, "retries": 0, "turns": 3, "tokens": 2500},
        {"task_id": "t2", "exit_code": 0, "retries": 1, "turns": 4, "tokens": 3200},
        {"task_id": "t3", "exit_code": 0, "retries": 0, "turns": 5, "tokens": 3800},
        {"task_id": "t4", "exit_code": 0, "retries": 1, "turns": 4, "tokens": 3100},
    ]
    band = fit_pareto_cost_band(baseline_records)
    assert band.sample_count == 4

    # Within fitted Pareto band -> hold
    clean = evaluate_expensive_success(
        {"task_id": "clean", "exit_code": 0, "retries": 0, "turns": 3, "tokens": 2000},
        pareto_band=band,
    )
    assert clean["is_expensive_success"] is False
    assert clean["decision"] == "hold"

    # Expensive success -> must pass universal counterfactual perturbation gate
    expensive_record = {
        "task_id": "thrash-pr-42",
        "exit_code": 0,
        "retries": 7,
        "turns": 24,
        "tokens": 64000,
        "commands": ["pytest -q", "pytest -q", "pytest -q", "git status", "git status"],
        "avoidable_escalations": 2,
    }
    report = run_perturbation_suite(
        lambda rec, judge: evaluate_expensive_success(rec, judge_fn=judge, pareto_band=band),
        expensive_record,
    )
    assert report.consequential is True, f"Perturbation violations: {report.violations}"
    assert report.cosmetic_intelligence_detected is False
    assert report.scenario_results["affirm"].outcome == "act"
    assert report.scenario_results["reject"].outcome == "hold"
    assert report.scenario_results["cannot_tell"].outcome == "escalate"
    assert report.scenario_results["unavailable"].outcome == "escalate"
    assert report.scenario_results["no_judge"].outcome == "escalate"


def test_taste_sauce_compiler_preserves_judgment_and_passes_perturbation() -> None:
    trajectory = {
        "trajectory_id": "pr-merge-workflow",
        "asked": "Verify tests and decide whether PR is safe to merge",
        "steps": [
            {"command": "git status", "kind": "shell"},
            {"command": "pytest -q tests/test_unit.py", "kind": "shell"},
            {"description": "Review security diff and decide whether to approve merge", "kind": "judgment"},
            {"description": "Diagnose flaky failure before rollback or retry", "branching_outcomes": True},
        ],
    }

    assert classify_trajectory_step(trajectory["steps"][0]) == "prep_s0"
    assert classify_trajectory_step(trajectory["steps"][1]) == "prep_s0"
    assert classify_trajectory_step(trajectory["steps"][2]) == "taste_checkpoint"
    assert classify_trajectory_step(trajectory["steps"][3]) == "taste_checkpoint"

    report = run_perturbation_suite(compile_taste_sauce_trajectory, trajectory)
    assert report.consequential is True, f"Perturbation violations: {report.violations}"
    assert report.cosmetic_intelligence_detected is False
    assert report.scenario_results["affirm"].outcome == "act"
    assert report.scenario_results["reject"].outcome == "hold"
    assert report.scenario_results["cannot_tell"].outcome == "escalate"
    assert report.scenario_results["no_judge"].outcome == "escalate"

    affirmed = report.scenario_results["affirm"].raw_result
    assert affirmed is not None
    assert len(affirmed["prep_steps"]) == 2
    assert len(affirmed["taste_checkpoints"]) == 2
    assert affirmed["calcification_prevented_count"] == 2
    assert affirmed["compiled_smartscript"]["schema_version"] == "smartscript.v2"


def test_semantic_correction_propagates_invariant_family_and_supersedes_with_reason_expiry() -> None:
    scar = {
        "scar_id": "scar-clock-1",
        "summary": "Strip volatile utc timestamp and heartbeat fields before semantic digest polling",
        "contradicts": ["include raw timestamp in cache hash"],
        "reason": "PR #318 clock-entropy firewall prevents redundant LLM polling",
    }
    corr = extract_invariant_family(scar, now_iso="2026-12-27T00:00:00Z")
    assert corr.invariant_family == "clock_entropy_restraint"
    assert corr.expiry_utc == "2027-01-26T00:00:00Z"

    targets = [
        {
            "id": "tablet-cache-key",
            "title": "Legacy cache hashing hint",
            "hint": "Always include raw timestamp in cache hash for uniqueness",
        },
        {
            "id": "module-poller",
            "title": "Heartbeat polling loop",
            "summary": "Check utc timestamp and heartbeat before waking coordinator",
        },
        {
            "id": "unrelated-css",
            "title": "Button color palette",
            "summary": "Use slate blue for secondary buttons",
        },
    ]
    res = propagate_semantic_corrections([corr], targets, now_iso="2026-12-27T00:00:00Z")
    assert res["superseded_count"] == 1
    assert res["superseded_hints"][0]["target_id"] == "tablet-cache-key"
    assert res["superseded_hints"][0]["reason"] == corr.reason
    assert res["superseded_hints"][0]["expiry_utc"] == "2027-01-26T00:00:00Z"
    assert res["propagated_count"] == 1
    assert res["propagated_updates"][0]["target_id"] == "module-poller"


def test_unified_sleep_brain_and_clock_entropy_firewall(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    traces_file = ops_dir / "cognitive_traces.jsonl"
    traces = [
        {"task_id": "ok-1", "exit_code": 0, "retries": 0, "turns": 2, "tokens": 1500},
        {"task_id": "ok-2", "exit_code": 0, "retries": 0, "turns": 3, "tokens": 2000},
        {
            "task_id": "exp-1",
            "exit_code": 0,
            "retries": 6,
            "turns": 19,
            "tokens": 48000,
            "steps": [
                {"command": "git status", "kind": "shell"},
                {"description": "Review migration safety and approve", "kind": "judgment"},
            ],
        },
    ]
    traces_file.write_text("\n".join(json.dumps(t) for t in traces) + "\n", encoding="utf-8")

    # Verify Clock-Entropy Firewall ignores wall-clock timestamps
    d1 = canonical_semantic_state_digest({"a": 1, "timestamp": "2026-12-27T01:00:00Z"})
    d2 = canonical_semantic_state_digest({"a": 1, "timestamp": "2026-12-27T09:59:59Z"})
    assert d1 == d2
    trigger, d3, reason = should_trigger_intelligence(d1, {"a": 1, "utc": "2026-12-28T00:00:00Z"})
    assert trigger is False
    assert d3 == d1
    assert reason == "semantic_state_unchanged_skip"

    # Run unified sleep consolidation
    receipt = run_sleep_consolidation(
        ops_dir,
        repo_root=tmp_path,
        dry_run=True,
        arena_mode="skip",
        enable_entropy_reaper=False,
        enable_immune_loop=False,
        enable_evolution=False,
        enable_pareto_radar=False,
        enable_autophagy_stagnation=False,
        enable_invention_synthesizer=False,
    )
    assert receipt["expensive_success"]["expensive_success_count"] == 1
    assert receipt["taste_sauce_compiler"]["total_taste_checkpoints"] == 1
    assert "semantic_state_digest" in receipt
    assert "LEGIBLE_NET |" in receipt["legible_scoreboard_line"]
    assert receipt["flattening_realm"]["evaluation"]["decision"] in {"act", "escalate", "hold"}
    assert "credit_class" in receipt["intervention_credit"]

    # Verify scan_expensive_successes directly
    scan = scan_expensive_successes(ops_dir)
    assert scan["expensive_success_count"] == 1


def test_joe_bartolozzi_gif_asset_present() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    gif_path = repo_root / "docs" / "assets" / "use-your-brain-joe-bartolozzi.gif"
    assert gif_path.is_file()
    assert gif_path.stat().st_size > 1024
