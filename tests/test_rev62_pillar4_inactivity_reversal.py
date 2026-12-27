"""Behavioral tests for Rev 62 Pillar 4: Reverse Inactivity Interpretation Everywhere.

Hard law verified across Python consolidation autophagy, runtime autophagy,
effective_work, organ_activation_audit, octopus_brain cycle, and persistent instructions:
1. Zero invocation (invoked == 0) across 2+ waves NEVER enters compost_ids,
   compost_recommendations, graveyard Borax scars, or entropy-reaper deletion plans,
   and IS classified as UNREALIZED_POTENTIAL / INTEGRATION_GAP with
   recommended_action == "diagnose_and_integrate" and diagnostic checks.
2. Active-but-unproven organs (0 < invoked < fair floor, or invoked >= floor without
   comparative evaluation) are classified ACTIVE_LOW_EFFECT and NEVER composted.
3. A legitimately integrated organ (invoked >= floor across >= 2 waves) WITH proven
   negative, harmful, or redundant comparative utility CAN be flagged for comparative
   retirement review (while Bucket-A prevention guards remain protected).
4. effective_work, organ_activation_audit, and octopus_brain/cycle cleanly distinguish
   UNREALIZED_POTENTIAL, ACTIVE_LOW_EFFECT, and ACTIVE_EFFECTIVE.
5. pcp/base.md and skills/borax-party/SKILL.md encode Pillar 4 with zero residual
   inactivity-compost rules.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
from typing import Any

from fractalpus.autophagy.runtime import score_organ_roi_from_ledger
from fractalpus.consolidation.autophagy import (
    ACTIVE_LOW_EFFECT_TAG,
    BORAX_SHELFWARE_TAG,
    INTEGRATION_GAP_TAG,
    UNREALIZED_POTENTIAL_TAG,
    build_entropy_reaper_pr_plan,
    detect_borax_shelfware_organs,
    detect_stagnant_overlays_and_organs,
    emit_graveyard_antibodies,
)
from fractalpus.effective_work import (
    DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
    STATUS_ACTIVE_EFFECTIVE,
    STATUS_ACTIVE_LOW_EFFECT,
    STATUS_UNREALIZED_POTENTIAL,
    classify_organ_utilization,
)
from fractalpus.octopus_brain.cycle import run_self_tooling_cycle
from fractalpus.organ_activation_audit import summarize_organ_effective_work

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n", encoding="utf-8")


def _init_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "p4@example.invalid"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Pillar4 Test"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("# Pillar 4 Test Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return repo


def test_zero_invocation_across_multiple_waves_is_unrealized_potential_never_compost(
    tmp_path: Path,
) -> None:
    """Pillar 4 (a): invoked == 0 across 3 waves MUST NEVER enter compost_ids or deletion plans."""
    repo = _init_git_repo(tmp_path)
    ops_dir = repo / ".ops"

    # Write 3 waves of history where unused_arm has invoked == 0, while active_arm works.
    _write_jsonl(
        ops_dir / "consolidation" / "organ_effectiveness_history.jsonl",
        [
            {"wave_id": "wave-1", "organ_id": "active_arm", "invoked": 4, "effective": 4},
            {"wave_id": "wave-2", "organ_id": "active_arm", "invoked": 5, "effective": 5},
            {"wave_id": "wave-3", "organ_id": "active_arm", "invoked": 3, "effective": 3},
            {"wave_id": "wave-1", "organ_id": "unused_arm", "invoked": 0, "effective": 0},
            {"wave_id": "wave-2", "organ_id": "unused_arm", "invoked": 0, "effective": 0},
            {"wave_id": "wave-3", "organ_id": "unused_arm", "invoked": 0, "effective": 0},
        ],
    )

    # Also write capability_ledger.jsonl with available/enabled (invoked == 0) rows across 3 waves.
    _write_jsonl(
        ops_dir / "capability_ledger.jsonl",
        [
            {
                "schema_version": "1.0",
                "capability_id": "unused_arm",
                "kind": "organ",
                "state": "enabled",
                "provenance": "live_execution",
                "detail": {"wave_id": w},
            }
            for w in ("wave-1", "wave-2", "wave-3")
        ],
    )

    # 1. Consolidation autophagy
    cons = detect_borax_shelfware_organs(
        ops_dir,
        min_zero_effective_waves=2,
        organ_ids=["active_arm", "unused_arm"],
    )
    assert "unused_arm" not in cons["compost_ids"]
    assert cons["borax_shelfware_count"] == 0
    assert cons["integration_gap_ids"] == ["unused_arm"]
    gap = cons["unrealized_potential_organs"][0]
    assert gap["classification"] == UNREALIZED_POTENTIAL_TAG
    assert gap["gap_type"] == INTEGRATION_GAP_TAG
    assert gap["recommended_action"] == "diagnose_and_integrate"
    assert gap["compost_candidate"] is False
    assert set(gap["diagnostic_checks"]) >= {"check_trigger", "check_discovery", "check_consumer"}

    # 2. Stagnant overlay/organ merge
    stagnant = detect_stagnant_overlays_and_organs(ops_dir, min_zero_effective_waves=2)
    assert "unused_arm" not in stagnant["compost_ids"]
    assert "unused_arm" in stagnant["integration_gap_ids"]

    # 3. Runtime autophagy
    rt = score_organ_roi_from_ledger(repo, min_observation_waves=2, emit_ledger=False)
    assert rt["compost_recommendations"] == []
    assert "unused_arm" in rt["unrealized_potential_organs"]
    score = rt["organ_scores"]["unused_arm"]
    assert score["status"] == "integration_gap"
    assert score["classification"] == STATUS_UNREALIZED_POTENTIAL
    assert score["compost_candidate"] is False
    assert score["recommended_action"] == "diagnose_and_integrate"
    assert set(score["diagnostic_checks"]) >= {"check_trigger", "check_discovery", "check_consumer"}

    # 4. Fail-closed entropy-reaper PR plan & graveyard antibodies refuse invoked==0 items
    forced_findings = {
        "cement_tests": {"cement_tests": []},
        "ssot_drift": {"literal_drifts": []},
        "borax_shelfware": {
            "borax_shelfware_organs": [
                {
                    "organ_id": "unused_arm",
                    "path": "fractalpus/organ_probes/unused_arm.py",
                    "total_invoked": 0,
                    "classification": UNREALIZED_POTENTIAL_TAG,
                    "recommended_action": "diagnose_and_integrate",
                }
            ]
        },
    }
    plan = build_entropy_reaper_pr_plan(repo, forced_findings, ops_dir=ops_dir, dry_run=True)
    assert plan["safe_candidates"] == []
    assert plan["status"] == "clean"
    assert len(plan["skipped_unrealized_potential_candidates"]) == 1
    assert plan["skipped_unrealized_potential_candidates"][0]["organ_id"] == "unused_arm"

    grav = emit_graveyard_antibodies(ops_dir, forced_findings, repo_root=repo, dry_run=False)
    assert grav["appended_count"] == 0
    assert grav["candidates_seen"] == 0


def test_fair_integration_and_comparative_evaluation_gates_retirement(tmp_path: Path) -> None:
    """Pillar 4 (b): Retirement requires fair invocation floor AND demonstrated redundancy/harm/negative utility."""
    ops_dir = tmp_path / ".ops"

    # Organ A: invoked 2 times (< default floor 3), even with comparative negative eval -> NOT composted
    # Organ B: invoked 5 times (>= floor 3) across 2 waves, effective == 0, NO comparative eval -> ACTIVE_LOW_EFFECT
    # Organ C: invoked 4 times (>= floor 3) across 2 waves, WITH comparative redundancy/negative utility -> FLAGGED
    # Organ D: Bucket-A prevention guard invoked 4 times with effective == 0 -> PROTECTED
    _write_jsonl(
        ops_dir / "capability_ledger.jsonl",
        [
            # Organ A (under invocation floor: 2 < 3)
            *[
                {
                    "schema_version": "1.0",
                    "execution_id": f"a-{w}",
                    "capability_id": "under_invoked_organ",
                    "kind": "organ",
                    "state": "invoked",
                    "provenance": "live_execution",
                    "detail": {"wave_id": w, "redundant": True},
                }
                for w in ("w1", "w2")
            ],
            # Organ B (fair invocations >= 3, but no comparative evaluation)
            *[
                {
                    "schema_version": "1.0",
                    "execution_id": f"b-{w}-{i}",
                    "capability_id": "uncompared_low_effect_organ",
                    "kind": "organ",
                    "state": "invoked",
                    "provenance": "live_execution",
                    "detail": {"wave_id": w},
                }
                for w in ("w1", "w2")
                for i in (1, 2, 3)
            ],
            # Organ C (fair invocations >= 3 across 2 waves + proven harmful/negative comparative utility)
            *[
                {
                    "schema_version": "1.0",
                    "execution_id": f"c-{w}-{i}",
                    "capability_id": "proven_redundant_organ",
                    "kind": "organ",
                    "state": "invoked",
                    "provenance": "live_execution",
                    "detail": {
                        "wave_id": w,
                        "comparative_evaluation": {
                            "evaluated": True,
                            "harmful": True,
                            "marginal_utility": -0.35,
                        },
                    },
                }
                for w in ("w1", "w2")
                for i in (1, 2)
            ],
            # Organ D (Bucket-A prevention guard)
            *[
                {
                    "schema_version": "1.0",
                    "execution_id": f"d-{w}-{i}",
                    "capability_id": "oss_shield",
                    "kind": "organ",
                    "state": "invoked",
                    "provenance": "live_execution",
                    "detail": {"wave_id": w, "organ_role": "prevention_guard", "bucket": "A"},
                }
                for w in ("w1", "w2")
                for i in (1, 2)
            ],
        ],
    )

    assert DEFAULT_MIN_FAIR_EVAL_INVOCATIONS >= 3

    # Runtime autophagy
    rt = score_organ_roi_from_ledger(tmp_path, min_observation_waves=2, emit_ledger=False)
    rt_compost_ids = [rec["capability_id"] for rec in rt["compost_recommendations"]]
    assert rt_compost_ids == ["proven_redundant_organ"]
    assert rt["organ_scores"]["under_invoked_organ"]["status"] == "active_low_effect"
    assert rt["organ_scores"]["under_invoked_organ"]["compost_candidate"] is False
    assert rt["organ_scores"]["uncompared_low_effect_organ"]["status"] == "active_low_effect"
    assert rt["organ_scores"]["uncompared_low_effect_organ"]["compost_candidate"] is False
    assert rt["organ_scores"]["proven_redundant_organ"]["status"] == "review_for_compost"
    assert rt["organ_scores"]["proven_redundant_organ"]["compost_candidate"] is True
    assert rt["organ_scores"]["oss_shield"]["status"] == "protected_prevention_guard"

    # Consolidation autophagy
    cons = detect_borax_shelfware_organs(
        ops_dir,
        min_zero_effective_waves=2,
        organ_ids=[
            "under_invoked_organ",
            "uncompared_low_effect_organ",
            "proven_redundant_organ",
            "oss_shield",
        ],
    )
    assert cons["compost_ids"] == ["proven_redundant_organ"]
    assert set(cons["active_low_effect_ids"]) == {
        "under_invoked_organ",
        "uncompared_low_effect_organ",
    }
    for entry in cons["active_low_effect_organs"]:
        assert entry["classification"] == ACTIVE_LOW_EFFECT_TAG
        assert entry["compost_candidate"] is False
        assert entry["recommended_action"] == "investigate_and_comparatively_evaluate"
    flagged = cons["borax_shelfware_organs"][0]
    assert flagged["classification"] == BORAX_SHELFWARE_TAG
    assert flagged["fair_eval_invocations_met"] is True
    assert flagged["comparative_evidence"]["harmful"] is True


def test_effective_work_audit_and_cycle_distinguish_three_utilization_states(
    tmp_path: Path,
) -> None:
    """effective_work, organ_activation_audit, and octopus_brain/cycle distinguish all 3 states."""
    u0 = classify_organ_utilization(invoked=0, effective=0)
    u_low = classify_organ_utilization(invoked=4, effective=0)
    u_eff = classify_organ_utilization(invoked=4, effective=2)

    assert u0["status"] == STATUS_UNREALIZED_POTENTIAL
    assert u0["recommended_action"] == "diagnose_and_integrate"
    assert u0["compost_eligible"] is False

    assert u_low["status"] == STATUS_ACTIVE_LOW_EFFECT
    assert u_low["recommended_action"] == "investigate_and_comparatively_evaluate"
    assert u_low["compost_eligible"] is False

    assert u_eff["status"] == STATUS_ACTIVE_EFFECTIVE
    assert u_eff["recommended_action"] == "keep_compounding"

    # organ_activation_audit.summarize_organ_effective_work
    ops_dir = tmp_path / ".ops"
    _write_jsonl(
        ops_dir / "capability_ledger.jsonl",
        [
            # active_effective organ
            {
                "capability_id": "organ:org_effective",
                "state": "invoked",
                "provenance": "live_execution",
                "detail": {"wave_id": "w1"},
            },
            {
                "capability_id": "organ:org_effective",
                "state": "effective",
                "provenance": "live_execution",
                "detail": {"wave_id": "w1", "saved_ms": 25.0},
            },
            # active_low_effect organ (invoked > 0, effective == 0)
            {
                "capability_id": "organ:org_low_effect",
                "state": "invoked",
                "provenance": "live_execution",
                "detail": {"wave_id": "w1"},
            },
            # unrealized_potential organ (only enabled, invoked == 0)
            {
                "capability_id": "organ:org_unrealized",
                "state": "enabled",
                "provenance": "live_execution",
                "detail": {"wave_id": "w1"},
            },
        ],
    )

    summary = summarize_organ_effective_work(
        ops_dir,
        organ_ids=["org_effective", "org_low_effect", "org_unrealized"],
    )
    assert summary["active_effective_organs"] == ["org_effective"]
    assert summary["active_low_effect_organs"] == ["org_low_effect"]
    assert summary["unrealized_potential_organs"] == ["org_unrealized"]
    assert summary["per_organ"]["org_unrealized"]["utilization_state"] == STATUS_UNREALIZED_POTENTIAL
    assert summary["per_organ"]["org_low_effect"]["utilization_state"] == STATUS_ACTIVE_LOW_EFFECT
    assert summary["per_organ"]["org_effective"]["utilization_state"] == STATUS_ACTIVE_EFFECTIVE

    # octopus_brain/cycle.run_self_tooling_cycle attaches utilization_summary & per-organ states
    cycle_report = run_self_tooling_cycle(tmp_path, wave_id="w1", min_observation_waves=2)
    util_sum = cycle_report["utilization_summary"]
    assert "organ:org_unrealized" in util_sum["unrealized_potential"]
    assert "organ:org_low_effect" in util_sum["active_low_effect"]
    assert "organ:org_effective" in util_sum["active_effective"]
    assert (
        util_sum["per_organ"]["organ:org_unrealized"]["utilization_state"]
        == STATUS_UNREALIZED_POTENTIAL
    )
    assert (
        util_sum["per_organ"]["organ:org_low_effect"]["utilization_state"]
        == STATUS_ACTIVE_LOW_EFFECT
    )
    assert (
        util_sum["per_organ"]["organ:org_effective"]["utilization_state"]
        == STATUS_ACTIVE_EFFECTIVE
    )


def test_persistent_instructions_encode_pillar4_without_inactivity_compost_rules() -> None:
    """Pillar 4 (c): pcp/base.md & skills/borax-party/SKILL.md encode Pillar 4 with zero
    residual inactivity-as-compost directives.
    """
    forbidden_patterns = (
        re.compile(r"2[-\s]wave[^.\n]*effective\s*==\s*0[^.\n]*(?:compost|delete|prune)", re.IGNORECASE),
        re.compile(r"unused\s+organs?[^.\n]*->[^.\n]*(?:borax[-\s]?compost|delete|prune)", re.IGNORECASE),
    )
    for rel_path in ("pcp/base.md", "skills/borax-party/SKILL.md"):
        text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        assert "UNREALIZED_POTENTIAL" in text, f"{rel_path} must encode UNREALIZED_POTENTIAL"
        assert "INTEGRATION_GAP" in text, f"{rel_path} must encode INTEGRATION_GAP"
        assert "invoked == 0" in text, f"{rel_path} must explicitly guard invoked == 0"
        assert "comparative evaluation" in text.lower(), (
            f"{rel_path} must require comparative evaluation before retirement"
        )
        for pat in forbidden_patterns:
            assert not pat.search(text), f"{rel_path} contains residual inactivity-compost rule: {pat.pattern}"


def test_astra_p1_cures_stagnation_unevaluated_planner_and_scorecard(tmp_path: Path) -> None:
    """Regression coverage for Shift-Left Astra Pass-1 P1 findings #1, #2, #3, #5."""
    from fractalpus.effective_work import extract_comparative_evaluation_evidence
    from fractalpus.rsi.wave_scorecard import compute_wave_scorecard

    # P1 #1: Legacy release history without invocation counts + enabled event NEVER enters compost_ids
    repo = _init_git_repo(tmp_path)
    ops_dir = repo / ".ops"
    _write_jsonl(
        ops_dir / "consolidation" / "organ_release_history.jsonl",
        [
            {"organ_id": "silent_legacy_organ", "release_tag": "r1", "pareto_dominates": False},
            {"organ_id": "silent_legacy_organ", "release_tag": "r2", "pareto_dominates": False},
        ],
    )
    _write_jsonl(
        ops_dir / "capability_ledger.jsonl",
        [
            {
                "schema_version": "1.0",
                "capability_id": "silent_legacy_organ",
                "kind": "organ",
                "state": "enabled",
                "provenance": "live_execution",
                "detail": {"wave_id": "w1"},
            }
        ],
    )
    stag = detect_stagnant_overlays_and_organs(ops_dir, max_non_dominating_releases=2)
    assert "silent_legacy_organ" not in stag["compost_ids"]

    # P1 #2: Explicitly unevaluated comparative block & enclosing estimated=True MUST NOT justify retirement
    ev_uneval = extract_comparative_evaluation_evidence(
        {"detail": {"comparative_evaluation": {"evaluated": False, "verdict": "harmful"}}}
    )
    assert ev_uneval["evaluated"] is False
    assert ev_uneval["retirement_justified"] is False

    ev_est = extract_comparative_evaluation_evidence(
        {"estimated": True, "detail": {"measured_benefit": {"saved_ms": -5.0}}}
    )
    assert ev_est["retirement_justified"] is False

    # P1 #3: Fail-closed deletion planner blocks invoked_count=0, total_invoked="0",
    # utilization_state="UNREALIZED_POTENTIAL", and missing comparative evidence.
    bad_findings = {
        "cement_tests": {"cement_tests": []},
        "ssot_drift": {"literal_drifts": []},
        "borax_shelfware": {
            "borax_shelfware_organs": [
                {"organ_id": "b1", "path": "fractalpus/organ_probes/b1.py", "invoked_count": 0},
                {"organ_id": "b2", "path": "fractalpus/organ_probes/b2.py", "total_invoked": "0"},
                {
                    "organ_id": "b3",
                    "path": "fractalpus/organ_probes/b3.py",
                    "total_invoked": 5,
                    "utilization_state": UNREALIZED_POTENTIAL_TAG,
                },
                {"organ_id": "b4", "path": "fractalpus/organ_probes/b4.py", "total_invoked": 5},
            ]
        },
    }
    plan = build_entropy_reaper_pr_plan(repo, bad_findings, ops_dir=ops_dir, dry_run=True)
    assert plan["safe_candidates"] == []
    assert len(plan["skipped_unrealized_potential_candidates"]) == 4

    # P1 #5: wave_scorecard ignores enabled-only events and honors detail.wave_id
    sc = compute_wave_scorecard(
        repo,
        wave_id="w2",
        ledger_events=[
            {
                "capability_id": "organ:enabled_only",
                "state": "enabled",
                "provenance": {"source": "live_execution"},
                "detail": {"wave_id": "w2"},
            },
            {
                "capability_id": "organ:prev_wave_only",
                "state": "invoked",
                "provenance": {"source": "live_execution"},
                "detail": {"wave_id": "w1", "files_checked": 2},
            },
        ],
        prev_scorecard={
            "wave_id": "w1",
            "organ_breakdown": {
                "organ:enabled_only": {"invoked": 1, "effective_with_benefit": 0},
                "organ:prev_wave_only": {"invoked": 1, "effective_with_benefit": 0},
            },
        },
    )
    assert sc["autophagy_due"] == []
    assert sc["live_invoked_organs_count"] == 0

    # Verify close_wave live wiring of wave_scorecard (dry_run non-mutating, live writes latest JSON)
    import argparse
    from fractalpus.bus.close_wave import _record_wave_scorecard

    ns = argparse.Namespace(wave="w2", repo_root=str(repo), ops_dir=str(ops_dir), dry_run=True)
    dry_rcpt = _record_wave_scorecard(ns, repo_root=repo, ops_dir=ops_dir, wave_id="w2", dry_run=True)
    assert dry_rcpt["ok"] is True
    assert dry_rcpt["dry_run"] is True
    assert not (ops_dir / "rsi" / "latest_wave_scorecard.json").exists()

    live_rcpt = _record_wave_scorecard(ns, repo_root=repo, ops_dir=ops_dir, wave_id="w2", dry_run=False)
    assert live_rcpt["ok"] is True
    assert live_rcpt["dry_run"] is False
    assert (ops_dir / "rsi" / "latest_wave_scorecard.json").is_file()
