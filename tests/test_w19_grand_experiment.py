"""Unit tests for W19 Grand Experiment Power (L-4, J-5, C-5R)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from benchmarks import active_tablet_harness as ath
from benchmarks import topology_arena_l1 as tal1
from benchmarks import wire_protocol_bench as wpb


# ---------------------------------------------------------------------------
# L-4: Benjamini-Hochberg FDR, freeze_experiment_manifest, evaluate_live_arena_trials
# ---------------------------------------------------------------------------


def test_l4_benjamini_hochberg_fdr_ordering_and_q_values() -> None:
    p_vals = [0.04, 0.001, 0.5, 0.015]
    adjusted, rejected = tal1.benjamini_hochberg_fdr(p_vals, q=0.05)

    assert len(adjusted) == len(p_vals)
    assert len(rejected) == len(p_vals)
    # Sorted p-values: 0.001 (rank 1), 0.015 (rank 2), 0.04 (rank 3), 0.5 (rank 4)
    # Raw BH: 0.004, 0.030, 0.05333..., 0.5
    assert adjusted[1] == pytest.approx(0.004)
    assert adjusted[3] == pytest.approx(0.030)
    assert adjusted[0] == pytest.approx(0.04 * 4 / 3)
    assert adjusted[2] == pytest.approx(0.5)
    assert rejected == [False, True, False, True]

    assert tal1.benjamini_hochberg_fdr([], q=0.05) == ([], [])
    with pytest.raises(ValueError):
        tal1.benjamini_hochberg_fdr([0.1], q=0.0)
    with pytest.raises(ValueError):
        tal1.benjamini_hochberg_fdr([1.2], q=0.05)


def _make_minimal_l3_task(task_id: str, regime: str) -> dict:
    return {
        "task_id": task_id,
        "regime": regime,
        "difficulty": 1,
        "entry_point": "solve",
        "files": {"solution.py": "def solve(x):\n    return x + 1\n"},
        "tests": "assert solve(1) == 2\n",
    }


def test_l4_freeze_experiment_manifest_accepts_in_band() -> None:
    regime = tal1.REGIMES[0]
    tasks_by_regime = {regime: [_make_minimal_l3_task("T1", regime)]}
    budget_spec = tal1.BudgetSpec(
        max_tokens=10000,
        max_wall_clock_s=60.0,
        max_tool_calls=20,
    )

    cal_in_band = {
        "all_regimes_calibrated": False,
        "regimes": {regime: {"in_band": True, "pass_rate": 0.5}},
    }
    manifest = tal1.freeze_experiment_manifest(
        tasks_by_regime, cal_in_band, budget_spec, regimes=[regime], seed=42
    )
    assert manifest["included_regimes"] == [regime]
    assert isinstance(manifest["manifest_sha256"], str)
    assert len(manifest["manifest_sha256"]) == 64

    cal_uncalibrated = {
        "all_regimes_calibrated": False,
        "regimes": {regime: {"in_band": False, "calibrated": False}},
    }
    with pytest.raises(ValueError, match="not calibrated"):
        tal1.freeze_experiment_manifest(
            tasks_by_regime, cal_uncalibrated, budget_spec, regimes=[regime], seed=42
        )


def test_l4_evaluate_live_arena_trials_fdr_and_expected_model() -> None:
    regime = tal1.REGIMES[0]
    tasks_by_regime = {
        regime: [
            _make_minimal_l3_task("T1", regime),
            _make_minimal_l3_task("T2", regime),
        ]
    }
    budget_spec = tal1.BudgetSpec(
        max_tokens=10000,
        max_wall_clock_s=60.0,
        max_tool_calls=20,
    )
    cal = {"all_regimes_calibrated": False, "regimes": {regime: {"in_band": True}}}
    manifest = tal1.freeze_experiment_manifest(
        tasks_by_regime, cal, budget_spec, regimes=[regime], seed=7
    )

    trials = []
    for tid in ("T1", "T2"):
        for topo in tal1.L3_LIVE_TOPOLOGIES:
            coord_tok = 0 if topo == "strong_single_agent" else 20
            trials.append(
                {
                    "task_id": tid,
                    "topology": topo,
                    "model": "gemini-helium-medium",
                    "budget_usage": {
                        "tokens_used": 100 + coord_tok,
                        "coordination_tokens": coord_tok,
                        "wall_clock_s": 1.0,
                        "tool_calls": 1,
                    },
                    "files": {"solution.py": "def solve(x):\n    return x + 1\n"},
                }
            )

    report = tal1.evaluate_live_arena_trials(
        manifest, trials, expected_model="gemini-helium-medium"
    )
    assert "fdr_summary" in report
    kp_topo = report["kill_pivot_summary"][regime]["fractalpus_4tier"]
    assert "mcnemar_fdr_q" in kp_topo
    assert "bootstrap_fdr_q" in kp_topo
    assert "fdr_rejected" in kp_topo
    assert isinstance(kp_topo["fdr_rejected"], bool)

    with pytest.raises(ValueError, match="model provenance mismatch"):
        tal1.evaluate_live_arena_trials(
            manifest, trials, expected_model="other-model"
        )


# ---------------------------------------------------------------------------
# J-5: Active Tablet Harness constants, C6_adaptive, validate_declarative_free
# ---------------------------------------------------------------------------


def test_j5_constants_and_budget_receipt_arms() -> None:
    assert ath.J5_DEFAULT_REACTION_BUDGET == 5
    assert ath.J5_ARMS == ("B0", "C6_adaptive", "C7_procedural")

    ref_world = ath.generate_world(101)
    target_world = ath.generate_world(102)
    harness = ath.ActiveTabletHarness(target_world=target_world, reference_world=ref_world, reaction_budget=ath.J5_DEFAULT_REACTION_BUDGET, max_auto_probes=ath.J5_DEFAULT_REACTION_BUDGET)
    for arm in ath.J5_ARMS:
        receipt, sha = harness.build_budget_receipt(arm=arm)
        assert receipt["arm"] == arm
        assert receipt["reaction_budget"] == 5
        assert len(sha) == 64

    with pytest.raises(ath.InvalidProbeSpecError):
        harness.build_budget_receipt(arm="INVALID_ARM")


def test_j5_c6_adaptive_eviction_vs_escalation_and_declarative_free() -> None:
    ref_world = ath.generate_world(202)
    shifted_world = ath.make_successor_world(ref_world, shift_type="modulus_shift", seed=203)

    # Probe 1 falsified -> immediate 1-probe eviction
    harness_evict = ath.ActiveTabletHarness(target_world=shifted_world, reference_world=ref_world, reaction_budget=5, max_auto_probes=5)
    tablets = [
        {"element_a": a, "element_b": b, "theta": 0.5}
        for a in ath.ELEMENTS[:3]
        for b in ath.ELEMENTS[:3]
    ]
    report_evict = harness_evict.run_surgical_canary(
        tablets, max_canary_probes=1, tablet_summary_text="Prior law: modulus is 3"
    )
    assert report_evict.canary_probes_used == 1
    assert report_evict.evicted_declarative_laws is True
    assert report_evict.budget_receipt["evicted_declarative_laws"] is True
    is_clean, violations = ath.validate_declarative_free(report_evict.turn1_context, ref_world)
    assert is_clean, f"Expected clean context, got {violations}"

    # Probe 1 not falsified + confidence_threshold=1.0 -> escalates to Probe 2
    same_params_world = ath.generate_world(202)
    harness_keep = ath.ActiveTabletHarness(target_world=same_params_world, reference_world=ref_world, reaction_budget=5, max_auto_probes=5)
    report_keep = harness_keep.run_surgical_canary(
        tablets,
        max_canary_probes=2,
        tablet_summary_text="Retained summary",
    )
    assert report_keep.canary_probes_used == 2
    assert report_keep.evicted_declarative_laws is False
    assert "Retained summary" in report_keep.turn1_context

    # validate_declarative_free catches anchoring headers and declarative patterns
    bad_ok, bad_violations = ath.validate_declarative_free(
        "## Retained Prior Summary\nmodulus is 5", ref_world
    )
    assert bad_ok is False
    assert bad_violations


# ---------------------------------------------------------------------------
# C-5R: Blinded benchmark manifest_sha256, execution_provenance, CLI flag
# ---------------------------------------------------------------------------


def _build_answers_file(bench_dir: Path, out_path: Path) -> None:
    packets_dir = bench_dir / "blinded" / "packets"
    answers = []
    for pfile in sorted(packets_dir.glob("*.json")):
        pkt = json.loads(pfile.read_text(encoding="utf-8"))
        answers.append(
            {
                "trial_id": pkt["trial_id"],
                "answer": {
                    "final_owner": "alice",
                    "final_status": "OPEN",
                    "total_cost": 0,
                    "active_blockers": [],
                },
            }
        )
    out_path.write_text(json.dumps(answers, indent=2), encoding="utf-8")


def test_c5r_export_and_grade_manifest_sha256_and_provenance(tmp_path: Path) -> None:
    bench_dir = tmp_path / "bench"
    wpb.export_blinded_benchmark(bench_dir, count=3, difficulty_tier=1, seed=20261220, batch_size=3)

    gt_path = bench_dir / "private" / "ground_truth.json"
    pub_path = bench_dir / "blinded" / "manifest_public.json"
    gt = json.loads(gt_path.read_text(encoding="utf-8"))
    pub = json.loads(pub_path.read_text(encoding="utf-8"))
    assert gt["manifest_sha256"] == pub["manifest_sha256"]
    assert len(gt["manifest_sha256"]) == 64

    answers_path = tmp_path / "answers.json"
    _build_answers_file(bench_dir, answers_path)

    # Valid provenance matching model
    res_ok = wpb.grade_blinded_benchmark(
        bench_dir,
        answers_path,
        tmp_path / "results_ok.json",
        tmp_path / "summary_ok.md",
        model="gemini-helium-medium",
        execution_provenance={
            "verified": True,
            "model": "gemini-helium-medium",
            "worker_receipts": [{"worker": "w1"}],
        },
    )
    assert res_ok["execution_provenance_verified"] is True
    assert res_ok["receipt_kind"] == "provenance_bound"
    assert res_ok["model"] == "gemini-helium-medium"

    # Mismatched provenance model -> fails closed to unverified_submission
    res_bad_model = wpb.grade_blinded_benchmark(
        bench_dir,
        answers_path,
        tmp_path / "results_bad_model.json",
        tmp_path / "summary_bad_model.md",
        model="gemini-helium-medium",
        execution_provenance={
            "verified": True,
            "model": "other-model",
            "worker_receipts": [{"worker": "w1"}],
        },
    )
    assert res_bad_model["execution_provenance_verified"] is False
    assert res_bad_model["receipt_kind"] == "integrity_only"
    assert res_bad_model["model"] == "unverified_submission"

    # CLI --execution-provenance flag
    prov_file = tmp_path / "prov.json"
    prov_file.write_text(
        json.dumps(
            {
                "verified": True,
                "model": "gemini-helium-medium",
                "worker_receipts": [{"worker": "w1"}],
            }
        ),
        encoding="utf-8",
    )
    cli_results = tmp_path / "cli_results.json"
    rc = wpb.main(
        [
            "--grade-blinded",
            str(bench_dir),
            "--answers",
            str(answers_path),
            "--results-json",
            str(cli_results),
            "--summary-md",
            str(tmp_path / "cli_summary.md"),
            "--model",
            "gemini-helium-medium",
            "--execution-provenance",
            str(prov_file),
        ]
    )
    assert rc == 0
    cli_data = json.loads(cli_results.read_text(encoding="utf-8"))
    assert cli_data["execution_provenance_verified"] is True

    # Fail-closed manifest_sha256 tampering
    pub["manifest_sha256"] = "0" * 64
    pub_path.write_text(json.dumps(pub, indent=2), encoding="utf-8")
    with pytest.raises(ValueError, match="manifest_sha256 mismatch"):
        wpb.grade_blinded_benchmark(
            bench_dir,
            answers_path,
            tmp_path / "results_tamper_pub.json",
            tmp_path / "summary_tamper_pub.md",
        )

    gt["manifest_sha256"] = "0" * 64
    gt_path.write_text(json.dumps(gt, indent=2), encoding="utf-8")
    with pytest.raises(ValueError, match="manifest_sha256 mismatch"):
        wpb.grade_blinded_benchmark(
            bench_dir,
            answers_path,
            tmp_path / "results_tamper_gt.json",
            tmp_path / "summary_tamper_gt.md",
        )
