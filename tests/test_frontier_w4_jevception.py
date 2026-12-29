"""Hostile red-team behavioral tests for Wave-4A #4069 (Jevception SS-04)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.jev_cells.cyclic_permutation import (
    debiased_choice_aggregate,
    generate_cyclic_permutations,
)
from fractalpus.jev_cells.semantic_dag import SemanticDependencyDAG
from fractalpus.jev_cells.tuner import (
    JAGGEDNESS_MODES,
    OutcomeCollector,
    PromotionManager,
    autofix_pack_jaggedness,
    evaluate_pack_blinded,
    lint_pack_jaggedness,
)
from fractalpus.jev_cells.vision_precrop import (
    NormalizedBox,
    generate_multiscale_tiles,
    map_frame_box_to_tile,
    map_tile_box_to_frame,
    plan_saliency_rois,
    verify_target_coverage,
)


def _clean_base_pack() -> dict:
    return {
        "type": "noul",
        "prompt": "Does {{subject_artifact}} satisfy the latency SLA?",
        "subject_ref": "{{subject_artifact}}",
        "allow_abstention": True,
        "abstention_option": "CANNOT_TELL",
        "output_schema": {
            "type": "object",
            "required": ["label", "probability", "abstained"],
        },
    }


@pytest.mark.parametrize(
    ("mode", "mutated_pack"),
    [
        (
            "negation_trap",
            {
                **_clean_base_pack(),
                "prompt": "Is it not true that {{subject_artifact}} is not invalid?",
            },
        ),
        (
            "double_barreled",
            {
                **_clean_base_pack(),
                "prompt": "Does {{subject_artifact}} pass tests and also is it under 100ms?",
            },
        ),
        (
            "uncalibrated_scale",
            {
                **_clean_base_pack(),
                "type": "score",
                "scale": {"min": 0},
            },
        ),
        (
            "missing_abstention",
            {
                "type": "noul",
                "prompt": "Does {{subject_artifact}} satisfy the latency SLA?",
                "subject_ref": "{{subject_artifact}}",
                "output_schema": {"type": "object"},
            },
        ),
        (
            "leading_anchor",
            {
                **_clean_base_pack(),
                "prompt": "Obviously, does {{subject_artifact}} satisfy the latency SLA?",
            },
        ),
        (
            "option_length_bias",
            {
                **_clean_base_pack(),
                "type": "choice",
                "options": [
                    "Pass",
                    "Fail with an excessively verbose explanation describing every single possible edge case and latency spike",
                    "CANNOT_TELL",
                ],
            },
        ),
        (
            "ambiguous_rubric_boundaries",
            {
                **_clean_base_pack(),
                "rubric": {"low": "0 to 5", "medium": "4 to 8", "high": "7 to 10"},
            },
        ),
        (
            "implicit_context_leak",
            {
                "type": "noul",
                "prompt": "Check if the above satisfies the latency SLA?",
                "allow_abstention": True,
                "abstention_option": "CANNOT_TELL",
                "output_schema": {"type": "object"},
            },
        ),
        (
            "unbounded_output_format",
            {
                "type": "noul",
                "prompt": "Does {{subject_artifact}} satisfy the latency SLA?",
                "subject_ref": "{{subject_artifact}}",
                "allow_abstention": True,
                "abstention_option": "CANNOT_TELL",
            },
        ),
    ],
)
def test_all_9_jaggedness_modes_detected_and_autofixed(mode: str, mutated_pack: dict) -> None:
    before = lint_pack_jaggedness(mutated_pack)
    assert mode in before.modes_detected

    res = autofix_pack_jaggedness(mutated_pack)
    assert mode in res.fixes_applied
    assert mode not in res.after_report.modes_detected
    assert res.rubric_score_after > res.rubric_score_before
    assert res.improved is True


def test_jaggedness_modes_catalog_has_all_9() -> None:
    assert len(JAGGEDNESS_MODES) == 9


def test_cyclic_permutation_cancels_severe_slot0_bias() -> None:
    options = ["alpha", "beta", "gamma", "delta"]
    true_probs = [0.12, 0.48, 0.28, 0.12]
    # Severe +0.35 additive bias on slot 0 (compensated across remaining slots)
    slot_bias = [0.35, -0.15, -0.10, -0.10]

    perms = generate_cyclic_permutations(options)
    assert len(perms) == 4

    biased_dists = [
        [true_probs[p.slot_to_canonical[s]] + slot_bias[s] for s in range(len(options))]
        for p in perms
    ]
    res = debiased_choice_aggregate(options, biased_dists, mode="linear")
    max_err = max(abs(a - b) for a, b in zip(res.debiased_probs, true_probs))
    assert max_err < 1e-6
    assert res.winner == "beta"
    assert res.before_variance > 0.0
    assert res.after_variance == 0.0

    # Also verify non-zero-sum raw +0.35 on slot 0 only cancels cleanly
    raw_slot0_bias = [0.35, 0.0, 0.0, 0.0]
    raw_biased_dists = [
        [true_probs[p.slot_to_canonical[s]] + raw_slot0_bias[s] for s in range(len(options))]
        for p in perms
    ]
    res_raw = debiased_choice_aggregate(options, raw_biased_dists, mode="linear")
    max_err_raw = max(abs(a - b) for a, b in zip(res_raw.debiased_probs, true_probs))
    assert max_err_raw < 1e-6


def test_vision_precrop_roundtrip_and_high_density_coverage() -> None:
    tiles = generate_multiscale_tiles(scales=(1, 2, 3), overlap=0.25)
    targets = [
        NormalizedBox(0.05, 0.05, 0.14, 0.16),
        NormalizedBox(0.46, 0.46, 0.54, 0.54),
        NormalizedBox(0.82, 0.78, 0.95, 0.92),
    ]
    for target in targets:
        # Find a scale-2 or scale-3 tile that fully contains the target
        containing = [
            t
            for t in tiles
            if t.scale >= 2
            and t.bounds.x1 <= target.x1
            and t.bounds.y1 <= target.y1
            and t.bounds.x2 >= target.x2
            and t.bounds.y2 >= target.y2
        ]
        assert containing, f"No fine tile fully contained {target}"
        tile = containing[0]
        local = map_frame_box_to_tile(target, tile.bounds)
        assert local is not None
        restored = map_tile_box_to_frame(local, tile.bounds)
        max_abs_err = max(
            abs(restored.x1 - target.x1),
            abs(restored.y1 - target.y1),
            abs(restored.x2 - target.x2),
            abs(restored.y2 - target.y2),
        )
        assert max_abs_err < 1e-6

    roi_tiles = plan_saliency_rois([(targets[1], 0.95)], scales=(1, 2, 3), overlap=0.25)
    cov = verify_target_coverage(targets, roi_tiles, min_containment=0.99)
    assert cov.coverage_ratio == 1.0
    assert cov.uncovered_indices == ()


def test_semantic_dag_exact_cone_invalidation_and_cache_hits() -> None:
    dag = SemanticDependencyDAG(default_project="fractalpus")
    dag.register_node("src_a", state={"rev": 1})
    dag.register_node("src_b", state={"rev": 1})
    dag.register_node("mid_a", state={"op": "lint"}, dependencies=("src_a",))
    dag.register_node("leaf_a", state={"op": "score"}, dependencies=("mid_a",))
    dag.register_node("leaf_b", state={"op": "score"}, dependencies=("src_b",))

    calls: list[str] = []

    def _eval(nid: str, deps: dict) -> dict:
        calls.append(nid)
        return {"nid": nid, "deps": sorted(deps.keys())}

    first = dag.execute(_eval)
    assert set(first.recomputed) == {"src_a", "src_b", "mid_a", "leaf_a", "leaf_b"}
    assert first.cache_hits == ()

    # Re-run unchanged -> 100% cache hits
    calls.clear()
    second = dag.execute(_eval)
    assert second.hit_rate == 1.0
    assert second.recomputed == ()
    assert calls == []

    # Mutate ONLY src_a -> ONLY {src_a, mid_a, leaf_a} invalidated; {src_b, leaf_b} 100% cached
    cone = dag.mutate_state("src_a", new_state={"rev": 2})
    assert set(cone) == {"src_a", "mid_a", "leaf_a"}

    third = dag.execute(_eval)
    assert set(third.recomputed) == {"src_a", "mid_a", "leaf_a"}
    assert set(third.cache_hits) == {"src_b", "leaf_b"}
    assert len(third.co_batches) >= 1


def test_outcome_collector_and_shadow_canary_promotion_and_rollback(tmp_path: Path) -> None:
    ledger = tmp_path / "outcomes.jsonl"
    collector = OutcomeCollector(ledger_path=ledger, baseline_abstention_rate=0.1)
    collector.record_decision("dec-1", "n1", 0.9, "PASS")
    collector.record_decision("dec-2", "n1", 0.1, "FAIL")
    collector.record_decision("dec-3", "n1", 0.5, "CANNOT_TELL", abstained=True)
    collector.resolve_outcome("dec-1", "PASS", ground_truth_positive=True)
    collector.resolve_outcome("dec-2", "FAIL", ground_truth_positive=False)

    receipt = collector.auto_reconcile()
    assert receipt.resolved_count == 2
    assert receipt.abstained_count == 1
    assert receipt.brier_score is not None and receipt.brier_score < 0.02

    baseline = {
        "type": "noul",
        "prompt": "Obviously, is it not true that the above is valid?",
    }
    improved = autofix_pack_jaggedness(baseline).fixed_pack
    holdout = [{"expected": True}, {"expected": False}, {"expected": True}]
    probes = [{"target_absent": True}, {"target_absent": True}]

    pm = PromotionManager(baseline, ledger_path=tmp_path / "promo.jsonl")
    initial_hash = pm.active_hash

    # Reject a regressive/hallucinating candidate
    bad_eval = evaluate_pack_blinded(baseline, improved, holdout, probes)
    rejected = pm.evaluate_and_promote(baseline, bad_eval)
    assert rejected.promoted is False
    assert pm.active_hash == initial_hash

    # Promote a genuinely improved candidate with 0 target-absent hallucinations
    good_eval = evaluate_pack_blinded(improved, baseline, holdout, probes)
    promoted = pm.evaluate_and_promote(improved, good_eval)
    assert promoted.promoted is True
    assert pm.active_hash == promoted.candidate_hash
    assert pm.active_hash != initial_hash

    # Atomic N-1 rollback restores initial hash
    rb = pm.rollback()
    assert rb.to_hash == initial_hash
    assert pm.active_hash == initial_hash


def test_cli_verify_and_long_inline_input_json() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-jevception",
            "verify",
            "--json",
            "--fail-on-violation",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert {"jaggedness_9mode_autofix", "cyclic_permutation_debias", "semantic_dag_invalidation"} <= set(
        payload["checks"].keys()
    )

    # >300-char inline JSON must not trigger OS ENAMETOOLONG
    long_pack = {
        "type": "noul",
        "prompt": "Obviously, is it not true that " + ("x" * 320) + "?",
    }
    raw_json = json.dumps(long_pack)
    assert len(raw_json) > 300
    proc_af = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-jevception",
            "autofix",
            "--input-json",
            raw_json,
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_af.returncode == 0, proc_af.stderr or proc_af.stdout
    af_payload = json.loads(proc_af.stdout)
    assert af_payload["improved"] is True
