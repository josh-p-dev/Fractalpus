"""Hostile red-team behavioral tests for Wave-4A #4067:
SS-31 Intervention-Aware Learning, Plan-Delta Credit Assignment & SS-09..SS-11 Perturbation Sweeps.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from fractalpus.calibration.intervention_metrics import (
    compute_dual_axis_calibration,
    discover_invariant_predicates,
    run_counterfactual_perturbation_sweep,
)
from fractalpus.eval.memory_intervention_credit import MemoryInterventionCreditUpdater
from fractalpus.eval.plan_delta_detector import (
    HEEDED_AND_PREVENTED,
    HEEDED_STILL_FAILED,
    IGNORED_FAILED,
    IGNORED_SUCCEEDED,
    NO_WARNING,
    PlanDeltaTracker,
    benchmark_correlation_latency,
    detect_plan_delta,
)
from fractalpus.graveyard_cells.intervention_credit import GraveyardInterventionCreditLedger


def test_cassandra_paradox_cured_memory_and_graveyard(tmp_path: Path) -> None:
    """A warning that causes a plan delta and prevents a disaster strictly INCREASES
    memory-cone & graveyard trust weight while naive scoring would have dropped."""
    tracker = PlanDeltaTracker()
    tracker.emit_warning(
        warning_id="warn-cassandra-001",
        pre_plan={"action": "git_push", "branch": "main", "force": True},
        source="scar-force-push",
        predicted_risk=0.95,
    )
    receipt = tracker.correlate_execution(
        warning_id="warn-cassandra-001",
        post_plan={"action": "git_push", "branch": "feat/safe", "force": False},
        outcome="success",
    )

    assert receipt.classification == HEEDED_AND_PREVENTED
    assert receipt.plan_delta_detected is True
    assert receipt.plan_delta_score > 0.0
    assert {"branch", "force"} <= set(receipt.changed_fields)

    updater = MemoryInterventionCreditUpdater(initial_trust=0.50)
    upd = updater.update(receipt, source_id="scar-force-push", baseline_failure_risk=0.85)
    assert upd.cassandra_paradox_cured is True
    assert upd.new_trust_weight > upd.previous_trust_weight
    assert upd.new_naive_weight < upd.previous_naive_weight
    assert upd.naive_vs_aware_delta > 0.0
    assert upd.regret_lower_bound < 0.0

    ledger_file = tmp_path / "graveyard_credit.jsonl"
    ledger = GraveyardInterventionCreditLedger(ledger_path=ledger_file)
    snap1 = ledger.record_receipt("scar-force-push", receipt)
    snap2 = ledger.record_receipt("scar-force-push", receipt)
    assert snap2["reinforcement_weight"] > snap1["reinforcement_weight"] > 1.0
    assert snap2["prevented_disaster_count"] == 2
    assert snap2["promotion_ready"] is True

    # Verify durable JSONL replay
    reloaded = GraveyardInterventionCreditLedger(ledger_path=ledger_file)
    reloaded_snap = reloaded.get_scar("scar-force-push")
    assert reloaded_snap is not None
    assert reloaded_snap["prevented_disaster_count"] == 2
    assert reloaded_snap["reinforcement_weight"] == snap2["reinforcement_weight"]


def test_cry_wolf_penalty_strictly_decreases_trust() -> None:
    """Repeated spurious cry-wolf warnings (IGNORED_SUCCEEDED) strictly DECREASE trust weight."""
    updater = MemoryInterventionCreditUpdater(initial_trust=0.70)
    ledger = GraveyardInterventionCreditLedger()

    weights: list[float] = [0.70]
    for idx in range(4):
        receipt = detect_plan_delta(
            pre_plan={"cmd": "pytest -q"},
            post_plan={"cmd": "pytest -q"},
            outcome="success",
            warning_id=f"warn-cw-{idx}",
            source="scar-cry-wolf",
            predicted_risk=0.90,
        )
        assert receipt.classification == IGNORED_SUCCEEDED
        upd = updater.update(receipt, source_id="scar-cry-wolf")
        weights.append(upd.new_trust_weight)
        scar = ledger.record_receipt("scar-cry-wolf", receipt)

    for prev, nxt in zip(weights, weights[1:]):
        assert nxt < prev

    assert scar["cry_wolf_count"] == 4
    assert scar["demotion_ready"] is True
    assert scar["reinforcement_weight"] < 1.0


def test_dual_axis_calibration_separates_predictive_and_intervention() -> None:
    """Dual-axis calibration cleanly separates predictive Brier/ECE (un-intervened)
    from intervention effectiveness uplift (intervened)."""
    receipts = [
        detect_plan_delta(
            pre_plan={"step": "unsafe_write"},
            post_plan={"step": "safe_atomic_write"},
            outcome="success",
            warning_id="w-1",
            predicted_risk=0.92,
        ),
        detect_plan_delta(
            pre_plan={"step": "unsafe_migrate"},
            post_plan={"step": "safe_migrate_v2"},
            outcome="failure",
            warning_id="w-2",
            predicted_risk=0.88,
        ),
        detect_plan_delta(
            pre_plan={"step": "rm_rf"},
            post_plan={"step": "rm_rf"},
            outcome="failure",
            warning_id="w-3",
            predicted_risk=0.95,
        ),
        detect_plan_delta(
            pre_plan={"step": "noop"},
            post_plan={"step": "noop"},
            outcome="success",
            warning_id="w-4",
            predicted_risk=0.80,
        ),
        detect_plan_delta(
            pre_plan={"step": "lint"},
            post_plan={"step": "lint"},
            outcome="success",
            warning_id=None,
            predicted_risk=0.05,
        ),
    ]

    assert receipts[0].classification == HEEDED_AND_PREVENTED
    assert receipts[1].classification == HEEDED_STILL_FAILED
    assert receipts[2].classification == IGNORED_FAILED
    assert receipts[3].classification == IGNORED_SUCCEEDED
    assert receipts[4].classification == NO_WARNING

    cal = compute_dual_axis_calibration(receipts)
    assert {"total_episodes", "predictive_calibration", "intervention_effectiveness"} <= set(cal.keys())

    pred = cal["predictive_calibration"]
    assert pred["sample_count"] == 3
    assert pred["excluded_intervened_count"] == 2
    assert pred["brier_score"] is not None
    assert pred["ece"] is not None

    eff = cal["intervention_effectiveness"]
    assert eff["warnings_total"] == 4
    assert eff["heeded_total"] == 2
    assert eff["prevented_disaster_count"] == 1
    assert eff["heed_rate"] == 0.5
    assert eff["prevented_disaster_uplift"] == 0.5
    assert eff["cry_wolf_rate"] == 0.25


def test_ss09_ss11_perturbation_sweep_and_ast_discovery() -> None:
    """Detects ineffective placebo warnings (delta_failure <= 0) vs causal preventive
    warnings (delta_failure > 0), flags regressions, and AST-discovers invariants."""
    sample_code = """
def check_force_push(plan):
    return bool(plan.get("force"))

def warn_unpinned_model(plan):
    return "model" in plan

def helper_not_invariant(x):
    return x + 1
"""
    discovered = discover_invariant_predicates(sample_code)
    names = {item["name"] for item in discovered}
    assert {"check_force_push", "warn_unpinned_model"} <= names
    assert "helper_not_invariant" not in names

    sweep = run_counterfactual_perturbation_sweep(
        [
            {
                "name": "causal_guard",
                "trials": 10,
                "failure_rate_with_warning": 0.10,
                "failure_rate_without_warning": 0.90,
            },
            {
                "name": "placebo_guard",
                "trials": 10,
                "failure_rate_with_warning": 0.40,
                "failure_rate_without_warning": 0.40,
            },
            {
                "name": "regressive_guard",
                "trials": 10,
                "failure_rate_with_warning": 0.70,
                "failure_rate_without_warning": 0.20,
            },
        ]
    )
    assert sweep["causal_preventive_count"] == 1
    assert sweep["ineffective_placebo_count"] == 1
    assert sweep["regression_count"] == 1
    assert sweep["has_regressions"] is True

    by_name = {r["warning_name"]: r for r in sweep["results"]}
    assert by_name["causal_guard"]["verdict"] == "causal_preventive"
    assert by_name["causal_guard"]["delta_failure"] > 0.0
    assert by_name["placebo_guard"]["verdict"] == "ineffective_placebo"
    assert by_name["placebo_guard"]["delta_failure"] == 0.0
    assert by_name["regressive_guard"]["verdict"] == "harmful_regression"
    assert by_name["regressive_guard"]["regression_flagged"] is True


def test_live_cli_verify_and_cross_os_long_inline_json() -> None:
    """Live CLI verify exits 0 with <2ms p95, and >300-char inline JSON works without ENAMETOOLONG."""
    bench = benchmark_correlation_latency(batch_size=100)
    assert bench["under_2ms_p95"] is True

    verify_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-consequential",
            "verify",
            "--json",
            "--fail-on-violation",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert verify_proc.returncode == 0, verify_proc.stderr or verify_proc.stdout
    verify_out = json.loads(verify_proc.stdout)
    assert verify_out["ok"] is True
    assert verify_out["latency_benchmark"]["under_2ms_p95"] is True

    # >300-char inline JSON payloads for plan-delta, credit-update, and perturb-sweep
    long_note = "x" * 320
    delta_payload = json.dumps(
        {
            "warning_id": "warn-long-001",
            "source": "long_payload_test",
            "predicted_risk": 0.91,
            "pre_plan": {"cmd": "push --force", "note": long_note},
            "post_plan": {"cmd": "push --safe", "note": long_note},
            "outcome": "success",
        }
    )
    assert len(delta_payload) > 300
    p_delta = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-consequential",
            "plan-delta",
            "--input-json",
            delta_payload,
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_delta.returncode == 0, p_delta.stderr or p_delta.stdout
    assert json.loads(p_delta.stdout)["receipt"]["classification"] == HEEDED_AND_PREVENTED

    credit_payload = json.dumps(
        {
            "source_id": "scar-long",
            "warning_id": "warn-long-002",
            "classification": HEEDED_AND_PREVENTED,
            "predicted_risk": 0.90,
            "baseline_failure_risk": 0.80,
            "note": long_note,
        }
    )
    assert len(credit_payload) > 300
    p_credit = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-consequential",
            "credit-update",
            "--input-json",
            credit_payload,
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_credit.returncode == 0, p_credit.stderr or p_credit.stdout
    assert json.loads(p_credit.stdout)["ok"] is True

    sweep_payload = json.dumps(
        [
            {
                "name": "long_causal_guard",
                "trials": 15,
                "failure_rate_with_warning": 0.05,
                "failure_rate_without_warning": 0.85,
                "note": long_note,
            }
        ]
    )
    assert len(sweep_payload) > 300
    p_sweep = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-consequential",
            "perturb-sweep",
            "--input-json",
            sweep_payload,
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_sweep.returncode == 0, p_sweep.stderr or p_sweep.stdout
    assert json.loads(p_sweep.stdout)["sweep"]["causal_preventive_count"] == 1
