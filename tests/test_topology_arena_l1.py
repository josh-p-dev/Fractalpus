"""Deterministic and falsification tests for benchmarks/topology_arena_l1.py."""

from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from benchmarks.topology_arena_l1 import (  # noqa: E402
    ARM_IDS,
    BASELINE_ARM_ID,
    MULTI_AGENT_ARMS,
    REGIME_ROUTING_TABLE,
    REGIMES,
    TOPOLOGIES,
    BudgetSpec,
    BudgetUsage,
    _run_arm_on_task,
    compute_brier_score,
    compute_bts_scores,
    compute_dynamic_width,
    compute_ece,
    evaluate_kill_pivot,
    evaluate_submission_blind,
    generate_regime_tasks,
    mcnemar_exact_p_value,
    paired_bootstrap_ci,
    run_arena,
    run_peer_audit_benchmark,
    select_topology_for_regime,
)


def _reject_non_finite_json(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant encountered: {token}")


# ---------------------------------------------------------------------------
# 1. BudgetSpec & BudgetUsage (Zero Leakage)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_tokens": 0},
        {"max_tokens": -10},
        {"max_tokens": True},
        {"max_tokens": False},
        {"max_tokens": 12.5},
        {"max_wall_clock_s": 0.0},
        {"max_wall_clock_s": -1.0},
        {"max_wall_clock_s": math.nan},
        {"max_wall_clock_s": math.inf},
        {"max_wall_clock_s": -math.inf},
        {"max_wall_clock_s": True},
        {"max_tool_calls": 0},
        {"max_tool_calls": -1},
        {"max_tool_calls": False},
    ],
)
def test_budget_spec_rejects_invalid_values(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        BudgetSpec(**kwargs)


def test_budget_usage_is_within_and_assert_within() -> None:
    spec = BudgetSpec(max_tokens=1000, max_wall_clock_s=10.0, max_tool_calls=5)

    valid = BudgetUsage(
        tokens_used=1000,
        wall_clock_s=10.0,
        tool_calls=5,
        coordination_tokens=400,
        verifier_tokens=600,
    )
    assert valid.is_within(spec) is True
    valid.assert_within(spec)

    invalid_cases = [
        BudgetUsage(tokens_used=1001, wall_clock_s=1.0, tool_calls=1),
        BudgetUsage(tokens_used=100, wall_clock_s=10.001, tool_calls=1),
        BudgetUsage(tokens_used=100, wall_clock_s=1.0, tool_calls=6),
        BudgetUsage(tokens_used=100, wall_clock_s=1.0, tool_calls=1, coordination_tokens=60, verifier_tokens=50),
        BudgetUsage(tokens_used=-1, wall_clock_s=1.0, tool_calls=1),
        BudgetUsage(tokens_used=10, wall_clock_s=-0.1, tool_calls=1),
        BudgetUsage(tokens_used=10, wall_clock_s=math.nan, tool_calls=1),
        BudgetUsage(tokens_used=10, wall_clock_s=math.inf, tool_calls=1),
        BudgetUsage(tokens_used=10, wall_clock_s=1.0, tool_calls=-1),
        BudgetUsage(tokens_used=10, wall_clock_s=1.0, tool_calls=1, coordination_tokens=-1),
        BudgetUsage(tokens_used=10, wall_clock_s=1.0, tool_calls=1, verifier_tokens=-1),
    ]
    for usage in invalid_cases:
        assert usage.is_within(spec) is False
        with pytest.raises(ValueError):
            usage.assert_within(spec)


def test_full_arena_budget_compliance_and_single_agent_zero_coord() -> None:
    spec = BudgetSpec()
    result = run_arena(seed=42, tasks_per_regime=30, budget_spec=spec)

    for regime in REGIMES:
        arms = result["arena_results"][regime]["arms"]
        for arm_id in ARM_IDS:
            metrics = arms[arm_id]
            assert metrics["n_tasks"] == 30
            assert metrics["budget_compliant"] is True
            assert metrics["max_tokens_used"] <= spec.max_tokens
            assert metrics["max_wall_clock_s"] <= spec.max_wall_clock_s
            assert metrics["max_tool_calls"] <= spec.max_tool_calls

        single = arms["strong_single_agent"]
        assert single["mean_coordination_tokens"] == 0.0


def test_tight_budget_truncates_cleanly_without_leakage() -> None:
    tight = BudgetSpec(max_tokens=2000, max_wall_clock_s=5.0, max_tool_calls=5)
    result = run_arena(seed=42, tasks_per_regime=10, budget_spec=tight)

    total_truncated = 0
    for regime in REGIMES:
        for arm_id in ARM_IDS:
            metrics = result["arena_results"][regime]["arms"][arm_id]
            assert metrics["budget_compliant"] is True
            assert metrics["max_tokens_used"] <= tight.max_tokens
            assert metrics["max_wall_clock_s"] <= tight.max_wall_clock_s
            assert metrics["max_tool_calls"] <= tight.max_tool_calls
            total_truncated += metrics["truncated_count"]

    assert total_truncated > 0


def test_truncated_execution_rejected_with_zero_score() -> None:
    task = generate_regime_tasks("R1", n_tasks=1, seed=42)[0]
    budget = BudgetSpec(max_tool_calls=14)
    run = _run_arm_on_task("fractalpus_4tier", task, budget, seed=42)
    assert run["completed"] is False
    assert run["truncated"] is True
    assert run["budget_usage"]["verifier_tokens"] == 0
    assert run["passed"] is False
    assert run["score"] == 0.0
    assert run["failure_reason"] == "budget_truncated"


# ---------------------------------------------------------------------------
# 2. Determinism & Seed Sensitivity
# ---------------------------------------------------------------------------


def test_determinism_identical_seed() -> None:
    r1 = run_arena(seed=42, tasks_per_regime=30)
    r2 = run_arena(seed=42, tasks_per_regime=30)
    assert r1 == r2


def test_seed_sensitivity() -> None:
    tasks_42 = generate_regime_tasks("R1", n_tasks=30, seed=42)
    tasks_99 = generate_regime_tasks("R1", n_tasks=30, seed=99)
    assert tasks_42 != tasks_99

    r_42 = run_arena(seed=42, tasks_per_regime=30)
    r_99 = run_arena(seed=99, tasks_per_regime=30)
    assert r_42["arena_results"] != r_99["arena_results"]


# ---------------------------------------------------------------------------
# 3. Regime Outcomes & Kill/Pivot Flagging
# ---------------------------------------------------------------------------


def test_topology_and_arm_counts() -> None:
    assert len(TOPOLOGIES) >= 1
    assert len(ARM_IDS) >= 2
    assert BASELINE_ARM_ID in ARM_IDS
    assert len(MULTI_AGENT_ARMS) >= 1
    assert set(MULTI_AGENT_ARMS) <= set(ARM_IDS)
    assert BASELINE_ARM_ID not in MULTI_AGENT_ARMS
    assert len(MULTI_AGENT_ARMS) < len(ARM_IDS)


def test_regime_outcomes_and_kill_pivot_flags() -> None:
    result = run_arena(seed=42, tasks_per_regime=30)
    kp = result["kill_pivot_summary"]
    res = result["arena_results"]

    # R1: fractalpus_4tier validated, beats baseline by >= 0.05 with both p < 0.05.
    r1_fp = kp["R1"]["fractalpus_4tier"]
    assert r1_fp["status"] == "validated"
    assert r1_fp["coordination_tax_dominated"] is False
    assert r1_fp["delta"] >= 0.05
    assert r1_fp["mcnemar_p_value"] < 0.05
    assert r1_fp["bootstrap_p_value"] < 0.05

    # R2: ALL 4 multi-agent arms flagged coordination_tax_dominated.
    for arm_id in MULTI_AGENT_ARMS:
        entry = kp["R2"][arm_id]
        assert entry["coordination_tax_dominated"] is True
        assert entry["status"] == "coordination_tax_dominated"

    # R3: same_family dominated; cross_family validated + minority preservation.
    r3_same = kp["R3"]["debate_crossover:same_family"]
    assert r3_same["coordination_tax_dominated"] is True

    r3_cross = kp["R3"]["debate_crossover:cross_family"]
    assert r3_cross["status"] == "validated"
    assert r3_cross["coordination_tax_dominated"] is False
    assert r3_cross["delta"] >= 0.05
    assert r3_cross["mcnemar_p_value"] < 0.05
    assert r3_cross["bootstrap_p_value"] < 0.05

    same_min = res["R3"]["arms"]["debate_crossover:same_family"]["minority_hypothesis_preservation_rate"]
    cross_min = res["R3"]["arms"]["debate_crossover:cross_family"]["minority_hypothesis_preservation_rate"]
    assert cross_min > same_min
    assert cross_min > 0.0


# ---------------------------------------------------------------------------
# 4. Independent Topology-Blind Evaluator
# ---------------------------------------------------------------------------


def test_evaluate_submission_blind_ignores_metadata() -> None:
    task = generate_regime_tasks("R3", n_tasks=1, seed=42)[0]
    oracle = dict(task["oracle_spec"])
    required_edges = list(oracle["required_edge_cases"])
    required_slices = int(oracle["required_slices"])

    passing_sub = {
        "task_id": oracle["task_id"],
        "solved_slices": required_slices,
        "resolved_edge_cases": required_edges,
        "artifact_digest": oracle["expected_digest"],
    }
    contaminated_oracle = {
        **oracle,
        "arm_id": "fractalpus_4tier",
        "topology": "debate_crossover",
        "model_family": "alpha",
    }
    contaminated_sub = {
        **passing_sub,
        "arm_id": "strong_single_agent",
        "topology": "flat_peer_guild",
        "model_family": "beta",
    }

    clean_eval = evaluate_submission_blind(oracle, passing_sub)
    dirty_eval = evaluate_submission_blind(contaminated_oracle, contaminated_sub)
    assert clean_eval == dirty_eval
    assert clean_eval["passed"] is True
    assert clean_eval["score"] == 1.0
    assert clean_eval["failure_reason"] is None

    # Incomplete slices failure.
    incomplete = evaluate_submission_blind(
        oracle,
        {**passing_sub, "solved_slices": required_slices - 1},
    )
    assert incomplete["passed"] is False
    assert incomplete["failure_reason"].startswith("incomplete_slices:")

    # Unresolved edge cases failure.
    missing_edge = evaluate_submission_blind(
        oracle,
        {**passing_sub, "resolved_edge_cases": required_edges[:-1]},
    )
    assert missing_edge["passed"] is False
    assert missing_edge["failure_reason"].startswith("unresolved_edge_cases:")

    # Digest mismatch failure.
    bad_digest = evaluate_submission_blind(
        oracle,
        {**passing_sub, "artifact_digest": "0000000000000000"},
    )
    assert bad_digest["passed"] is False
    assert bad_digest["failure_reason"] == "artifact_digest_mismatch"
    assert bad_digest["score"] <= 0.99


# ---------------------------------------------------------------------------
# 5. Statistical Tests & Kill/Pivot Rule
# ---------------------------------------------------------------------------


def test_mcnemar_exact_p_value() -> None:
    assert mcnemar_exact_p_value(0, 0) == 1.0
    assert mcnemar_exact_p_value(4, 11) == mcnemar_exact_p_value(11, 4)
    assert mcnemar_exact_p_value(15, 0) < 0.001

    # Large-n numerical stability (must not raise OverflowError).
    p_close = mcnemar_exact_p_value(500, 450)
    assert math.isfinite(p_close)
    assert 0.0 <= p_close <= 1.0

    p_far = mcnemar_exact_p_value(600, 400)
    assert math.isfinite(p_far)
    assert 0.0 <= p_far < 1e-6

    for bad_b, bad_c in [(-1, 0), (0, -1), (True, 0), (0, False)]:
        with pytest.raises(ValueError):
            mcnemar_exact_p_value(bad_b, bad_c)  # type: ignore[arg-type]


def test_paired_bootstrap_ci() -> None:
    same = [1, 0, 1, 1, 0, 0, 1, 0]
    aa = paired_bootstrap_ci(same, same, seed=42, n_resamples=500)
    assert aa == {"delta": 0.0, "ci_low": 0.0, "ci_high": 0.0, "p_value": 1.0}

    arm = [1] * 18 + [0] * 2
    base = [0] * 12 + [1] * 6 + [0] * 2
    improved = paired_bootstrap_ci(arm, base, seed=42, n_resamples=1000)
    assert improved["delta"] > 0.0
    assert improved["ci_low"] > 0.0
    assert improved["p_value"] < 0.05
    for val in improved.values():
        assert math.isfinite(val)

    with pytest.raises(ValueError):
        paired_bootstrap_ci([], [])
    with pytest.raises(ValueError):
        paired_bootstrap_ci([1, 0], [1])
    with pytest.raises(ValueError):
        paired_bootstrap_ci([1, 0], [0, 1], n_resamples=0)
    with pytest.raises(ValueError):
        paired_bootstrap_ci([1, 0], [0, 1], n_resamples=-5)


def test_paired_bootstrap_singleton_is_null_calibrated() -> None:
    singleton = paired_bootstrap_ci([1], [0], seed=42, n_resamples=2000)
    assert singleton["delta"] == 1.0
    assert singleton["p_value"] == 1.0


def test_evaluate_kill_pivot_full_precision_threshold() -> None:
    # 6/9 = 0.6666666666... < 0.6666669, must NOT pass due to rounding to 0.666667.
    arm = [1] * 6 + [0] * 3
    base = [0] * 9
    res = evaluate_kill_pivot(arm, base, min_delta=0.6666669, alpha=0.05, seed=42)
    assert res["coordination_tax_dominated"] is True
    assert res["status"] == "coordination_tax_dominated"


def test_evaluate_kill_pivot() -> None:
    # Null A/A sequence -> coordination_tax_dominated.
    seq = [1, 0, 1, 0, 1, 1, 0, 0] * 4
    aa = evaluate_kill_pivot(seq, seq, min_delta=0.05, alpha=0.05, seed=42)
    assert aa["coordination_tax_dominated"] is True
    assert aa["status"] == "coordination_tax_dominated"

    # Small delta (< min_delta) even with low variance -> flagged.
    base_large = [0] * 100
    arm_tiny = [1] * 3 + [0] * 97
    tiny = evaluate_kill_pivot(arm_tiny, base_large, min_delta=0.05, alpha=0.05, seed=42)
    assert tiny["delta"] == pytest.approx(0.03, abs=1e-6)
    assert tiny["coordination_tax_dominated"] is True

    # Clear improvement >= min_delta with both p < alpha -> validated.
    base_clear = [0] * 20 + [1] * 10
    arm_clear = [1] * 24 + [0] * 6
    clear = evaluate_kill_pivot(arm_clear, base_clear, min_delta=0.05, alpha=0.05, seed=42)
    assert clear["delta"] >= 0.05
    assert clear["mcnemar_p_value"] < 0.05
    assert clear["bootstrap_p_value"] < 0.05
    assert clear["coordination_tax_dominated"] is False
    assert clear["status"] == "validated"


# ---------------------------------------------------------------------------
# 6. Regime Router & Zero Static Width Caps
# ---------------------------------------------------------------------------


def test_regime_router_and_table() -> None:
    assert select_topology_for_regime("R1") == "fractalpus_4tier"
    assert select_topology_for_regime("R2") == "strong_single_agent"
    assert select_topology_for_regime("R3") == "cross_family_oracle_anchored"
    with pytest.raises(ValueError):
        select_topology_for_regime("R99")

    assert REGIME_ROUTING_TABLE["R2"]["fallback_arm_id"] == "matched_budget_best_of_n"
    assert REGIME_ROUTING_TABLE["R3"]["arm_id"] == "debate_crossover:cross_family"


def test_compute_dynamic_width_uncapped_and_bottlenecks() -> None:
    big_budget = BudgetSpec(max_tokens=200000, max_wall_clock_s=600.0, max_tool_calls=500)
    assert compute_dynamic_width(24, big_budget, tokens_per_slice=1500, host_concurrency_limit=64) == 24
    assert compute_dynamic_width(48, big_budget, tokens_per_slice=1500, host_concurrency_limit=64) == 48

    # Budget bottleneck.
    small_budget = BudgetSpec(max_tokens=9000, max_wall_clock_s=60.0, max_tool_calls=50)
    assert compute_dynamic_width(48, small_budget, tokens_per_slice=1500, host_concurrency_limit=64) == 6

    # Host concurrency bottleneck.
    assert compute_dynamic_width(48, big_budget, tokens_per_slice=1500, host_concurrency_limit=12) == 12

    # Minimum width is 1.
    assert compute_dynamic_width(0, small_budget, tokens_per_slice=50000, host_concurrency_limit=0) == 1


# ---------------------------------------------------------------------------
# 7. Peer-Audit Mechanism-Design Calibrator
# ---------------------------------------------------------------------------


def test_compute_brier_score() -> None:
    assert compute_brier_score(0.0, 0) == 0.0
    assert compute_brier_score(1.0, 1) == 0.0
    assert compute_brier_score(0.5, 1) == 0.25
    assert compute_brier_score(0.2, 1) == 0.64
    assert compute_brier_score(0.2, True) == 0.64
    assert compute_brier_score(0.8, False) == 0.64

    for bad_p, bad_y in [
        (-0.01, 0),
        (1.01, 1),
        (math.nan, 1),
        (math.inf, 0),
        (True, 1),
        (0.5, 2.0),
        (0.5, -0.1),
    ]:
        with pytest.raises(ValueError):
            compute_brier_score(bad_p, bad_y)  # type: ignore[arg-type]


def test_compute_ece() -> None:
    assert compute_ece([0.0, 1.0, 0.0, 1.0], [0, 1, 0, 1], n_bins=10) == 0.0
    assert compute_ece([0.0, 1.0, 0.0, 1.0], [1, 0, 1, 0], n_bins=10) == 1.0

    ece = compute_ece([0.2, 0.8, 0.4, 0.9], [0, 1, 1, 1], n_bins=5)
    assert math.isfinite(ece)
    assert 0.0 <= ece <= 1.0

    with pytest.raises(ValueError):
        compute_ece([], [])
    with pytest.raises(ValueError):
        compute_ece([0.5, 0.5], [1])
    with pytest.raises(ValueError):
        compute_ece([0.5], [1], n_bins=0)


def test_compute_bts_scores() -> None:
    assert compute_bts_scores([], []) == []
    assert compute_bts_scores([1], [0.5]) == [0.0]

    # Degenerate all-0 and all-1 reports must remain strictly finite.
    all_zero = compute_bts_scores([0, 0, 0, 0], [0.0, 0.0, 0.0, 0.0])
    all_one = compute_bts_scores([1, 1, 1, 1], [1.0, 1.0, 1.0, 1.0])
    assert all(math.isfinite(x) for x in all_zero)
    assert all(math.isfinite(x) for x in all_one)

    # Surprisingly-common minority report (x_bar > y_bar_1) outscores majority.
    reports = [1, 0, 0, 0]
    surprising = compute_bts_scores(reports, [0.25, 0.05, 0.05, 0.05])
    assert len(surprising) == len(reports)
    assert surprising[0] > surprising[1]

    # Given identical report, well-calibrated predictor outscores miscalibrated predictor.
    calibrated = compute_bts_scores([0, 0, 1, 1], [0.5, 0.05, 0.5, 0.5])
    assert calibrated[0] > calibrated[1]

    with pytest.raises(ValueError):
        compute_bts_scores([1, 0], [0.5])
    with pytest.raises(ValueError):
        compute_bts_scores([2, 0], [0.5, 0.5])
    with pytest.raises(ValueError):
        compute_bts_scores([True, 0], [0.5, 0.5])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        compute_bts_scores([1, 0], [1.2, 0.5])


def test_run_peer_audit_benchmark() -> None:
    res = run_peer_audit_benchmark(seed=42, n_items=60)
    assert res["passed"] is True
    assert res["calibration_cohort_size"] == 60
    assert res["correlated_same_family_breaks_raw_bts"] is True
    assert res["correlated_raw_bts_scenario"]["f1"] < res["modes"]["bts_brier_calibrated"]["f1"]

    weights = res["reviewer_weights"]
    cal_w = weights["calibrated_cross_family"]
    rub_w = weights["rubber_stamper"]
    nit_w = weights["nitpicker"]
    assert rub_w < cal_w
    assert rub_w < 0.25
    assert nit_w < cal_w
    assert nit_w < 0.25

    modes = res["modes"]
    best = modes["bts_brier_calibrated"]
    for baseline_mode in ("unscored_majority", "raw_bts_vote"):
        other = modes[baseline_mode]
        assert best["brier"] < other["brier"]
        assert best["ece"] < other["ece"]
        assert best["f1"] > other["f1"]


# ---------------------------------------------------------------------------
# 8. CLI Subprocess Contract
# ---------------------------------------------------------------------------


def test_cli_self_test_json_contract() -> None:
    script = _REPO_ROOT / "benchmarks" / "topology_arena_l1.py"
    proc = subprocess.run(
        [sys.executable, "-B", str(script), "--self-test", "--json"],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout[:500]!r}"

    payload = json.loads(proc.stdout, parse_constant=_reject_non_finite_json)
    expected_keys = {
        "schema_version",
        "seed",
        "tasks_per_regime",
        "budget_spec",
        "topologies",
        "arm_ids",
        "regimes",
        "arena_results",
        "kill_pivot_summary",
        "regime_router",
        "peer_audit_calibration",
        "self_test_checks",
        "self_test_passed",
    }
    assert set(payload.keys()) == expected_keys
    assert payload["self_test_passed"] is True
