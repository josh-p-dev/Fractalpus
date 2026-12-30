"""L1 arena runner and deterministic self-test harness."""

from __future__ import annotations

from typing import Any

from .budget import BudgetSpec
from .constants import (
    ARM_IDS,
    BASELINE_ARM_ID,
    MULTI_AGENT_ARMS,
    REGIME_LABELS,
    REGIME_ROUTING_TABLE,
    REGIMES,
    SCHEMA_VERSION,
    TOPOLOGIES,
)
from .l1_simulation import _run_arm_on_task, generate_regime_tasks
from .peer_audit import run_peer_audit_benchmark
from .statistics import (
    _apply_bh_fdr_to_kill_pivot,
    compute_dynamic_width,
    evaluate_kill_pivot,
    select_topology_for_regime,
)


def run_arena(
    seed: int = 42,
    tasks_per_regime: int = 30,
    budget_spec: BudgetSpec | None = None,
) -> dict[str, Any]:
    """Run all 6 arms across R1/R2/R3 and compute Kill/Pivot summaries."""
    spec = budget_spec if budget_spec is not None else BudgetSpec()
    arena_results: dict[str, dict[str, Any]] = {}
    kill_pivot_summary: dict[str, dict[str, Any]] = {}

    for regime in REGIMES:
        tasks = generate_regime_tasks(regime, n_tasks=tasks_per_regime, seed=seed)
        arm_runs: dict[str, list[dict[str, Any]]] = {}
        arm_outcomes: dict[str, list[int]] = {}
        arm_metrics: dict[str, dict[str, Any]] = {}

        for arm_id in ARM_IDS:
            runs = [_run_arm_on_task(arm_id, task, spec, seed) for task in tasks]
            arm_runs[arm_id] = runs
            outcomes = [1 if r["passed"] else 0 for r in runs]
            arm_outcomes[arm_id] = outcomes
            n = len(runs)
            pass_rate = sum(outcomes) / n
            avg_score = sum(r["score"] for r in runs) / n
            avg_tok = sum(r["budget_usage"]["tokens_used"] for r in runs) / n
            avg_wall = sum(r["budget_usage"]["wall_clock_s"] for r in runs) / n
            avg_tools = sum(r["budget_usage"]["tool_calls"] for r in runs) / n
            avg_coord = sum(r["budget_usage"]["coordination_tokens"] for r in runs) / n
            avg_verif = sum(r["budget_usage"]["verifier_tokens"] for r in runs) / n
            max_tok = max(r["budget_usage"]["tokens_used"] for r in runs)
            max_wall = max(r["budget_usage"]["wall_clock_s"] for r in runs)
            max_tools = max(r["budget_usage"]["tool_calls"] for r in runs)
            truncated_count = sum(1 for r in runs if r["truncated"])
            minority_checked = [r for r in runs if r["minority_hypothesis_checked"]]
            minority_rate = (
                sum(1 for r in minority_checked if r["minority_hypothesis_preserved"])
                / len(minority_checked)
                if minority_checked
                else 0.0
            )
            arm_metrics[arm_id] = {
                "n_tasks": n,
                "pass_at_1": round(pass_rate, 6),
                "mean_score": round(avg_score, 6),
                "mean_tokens_used": round(avg_tok, 2),
                "max_tokens_used": int(max_tok),
                "mean_wall_clock_s": round(avg_wall, 4),
                "max_wall_clock_s": round(max_wall, 4),
                "mean_tool_calls": round(avg_tools, 2),
                "max_tool_calls": int(max_tools),
                "mean_coordination_tokens": round(avg_coord, 2),
                "mean_verifier_tokens": round(avg_verif, 2),
                "truncated_count": truncated_count,
                "minority_hypothesis_preservation_rate": round(minority_rate, 6),
                "budget_compliant": (
                    max_tok <= spec.max_tokens
                    and max_wall <= spec.max_wall_clock_s
                    and max_tools <= spec.max_tool_calls
                ),
            }

        baseline_outcomes = arm_outcomes[BASELINE_ARM_ID]
        kp_regime: dict[str, Any] = {}
        for arm_id in MULTI_AGENT_ARMS:
            kp = evaluate_kill_pivot(
                arm_outcomes[arm_id],
                baseline_outcomes,
                min_delta=0.05,
                alpha=0.05,
                seed=seed,
            )
            kp_regime[arm_id] = kp
            arm_metrics[arm_id]["coordination_tax_dominated"] = kp["coordination_tax_dominated"]
            arm_metrics[arm_id]["kill_pivot_status"] = kp["status"]

        arm_metrics["strong_single_agent"]["coordination_tax_dominated"] = False
        arm_metrics["strong_single_agent"]["kill_pivot_status"] = "single_agent_reference"
        arm_metrics[BASELINE_ARM_ID]["coordination_tax_dominated"] = False
        arm_metrics[BASELINE_ARM_ID]["kill_pivot_status"] = "baseline"

        arena_results[regime] = {
            "regime_label": REGIME_LABELS[regime],
            "n_tasks": len(tasks),
            "arms": arm_metrics,
        }
        _apply_bh_fdr_to_kill_pivot(kp_regime, fdr_q=0.05)
        kill_pivot_summary[regime] = kp_regime

    peer_audit = run_peer_audit_benchmark(seed=seed, n_items=60)
    router = {
        "routing_table": REGIME_ROUTING_TABLE,
        "selected": {r: select_topology_for_regime(r) for r in REGIMES},
        "dynamic_width_sample_24": compute_dynamic_width(
            disjoint_slices=24,
            budget=BudgetSpec(max_tokens=96000, max_wall_clock_s=300.0, max_tool_calls=120),  # anti-spoon-exempt: deterministic offline matched-budget arena control
            tokens_per_slice=1500,
            host_concurrency_limit=64,
        ),
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "seed": seed,
        "tasks_per_regime": tasks_per_regime,
        "budget_spec": spec.to_dict(),
        "topologies": list(TOPOLOGIES),
        "arm_ids": list(ARM_IDS),
        "regimes": {r: REGIME_LABELS[r] for r in REGIMES},
        "arena_results": arena_results,
        "kill_pivot_summary": kill_pivot_summary,
        "regime_router": router,
        "peer_audit_calibration": peer_audit,
    }


def run_self_test(seed: int = 42, tasks_per_regime: int = 30) -> dict[str, Any]:
    """Execute the full arena and verify every Epic L-1 contract invariant."""
    payload = run_arena(seed=seed, tasks_per_regime=tasks_per_regime)
    kp = payload["kill_pivot_summary"]
    res = payload["arena_results"]
    peer = payload["peer_audit_calibration"]

    checks: dict[str, bool] = {}

    # 1. Zero budget leakage across all regimes and all arms.
    checks["all_budgets_compliant"] = all(
        arm_data["budget_compliant"]
        for regime_data in res.values()
        for arm_data in regime_data["arms"].values()
    )
    checks["single_agent_zero_coord_tokens"] = all(
        res[r]["arms"]["strong_single_agent"]["mean_coordination_tokens"] == 0.0
        for r in REGIMES
    )

    # 2. R1: fractalpus_4tier beats matched_budget_best_of_n by >= +5%, p < 0.05.
    r1_fp = kp["R1"]["fractalpus_4tier"]
    checks["r1_fractalpus_validated"] = (
        not r1_fp["coordination_tax_dominated"]
        and r1_fp["delta"] >= 0.05
        and r1_fp["mcnemar_p_value"] < 0.05
        and r1_fp["bootstrap_p_value"] < 0.05
    )

    # 3. R2: ALL multi-agent arms flagged coordination_tax_dominated.
    checks["r2_multi_agent_dominated"] = all(
        kp["R2"][arm_id]["coordination_tax_dominated"]
        for arm_id in MULTI_AGENT_ARMS
    )

    # 4. R3: same_family dominated; cross_family validated + minority preservation.
    r3_same = kp["R3"]["debate_crossover:same_family"]
    r3_cross = kp["R3"]["debate_crossover:cross_family"]
    same_min = res["R3"]["arms"]["debate_crossover:same_family"]["minority_hypothesis_preservation_rate"]
    cross_min = res["R3"]["arms"]["debate_crossover:cross_family"]["minority_hypothesis_preservation_rate"]
    checks["r3_same_family_dominated"] = bool(r3_same["coordination_tax_dominated"])
    checks["r3_cross_family_validated"] = (
        not r3_cross["coordination_tax_dominated"]
        and r3_cross["delta"] >= 0.05
        and r3_cross["mcnemar_p_value"] < 0.05
        and r3_cross["bootstrap_p_value"] < 0.05
    )
    checks["r3_minority_hypothesis_preserved"] = cross_min > same_min and cross_min > 0.0

    # 5. Dynamic width scales past static caps (24+).
    checks["dynamic_width_uncapped"] = payload["regime_router"]["dynamic_width_sample_24"] >= 24

    # 6. Peer-audit calibration invariants.
    checks["peer_audit_passed"] = bool(peer["passed"])

    payload["self_test_checks"] = checks
    payload["self_test_passed"] = all(checks.values())
    return payload
