"""W22b Benchmark: AnytimeScientist calibration & closed-loop EVOLVE-BLOCK mutations.

Pure Python 3.10+ stdlib (`python -I` compatible).
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import random
import sys
import tempfile
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.anytime_scientist import (
    AnytimeConfig,
    AnytimeScientist,
    BettingEProcess,
    StoppedEBHController,
)
from fractalpus.evolve_engine import (
    HeldOutSplitSpec,
    NegativeResultLedger,
    verify_split_isolation,
)
from fractalpus.rsi.policy_mutator import PolicySurface


def run_part_a_calibration(
    *,
    num_null_streams: int = 1000,
    horizon: int = 200,
    alpha: float = 0.05,
    num_ebh_trials: int = 100,
    num_arms: int = 10,
    seed: int = 20261220,
) -> dict[str, Any]:
    """Part A: Adversarial optional-stopping calibration & stopped e-BH FDR."""
    rng = random.Random(seed)
    threshold = 1.0 / alpha

    # 1. Single-arm optional stopping under H0: peek at EVERY step t=1..horizon
    false_rejections = 0
    for _ in range(num_null_streams):
        proc = BettingEProcess(mu0=0.0, bounds=(-1.0, 1.0), eta=0.5)
        rejected = False
        for _ in range(horizon):
            x_t = rng.uniform(-1.0, 1.0)
            proc.step(x_t)
            if proc.e_value >= threshold:
                rejected = True
                break
        if rejected:
            false_rejections += 1

    empirical_type1_error = false_rejections / num_null_streams
    assert empirical_type1_error <= alpha, (
        f"Type-I error {empirical_type1_error:.4f} exceeded {alpha}"
    )

    # 2. Stopped e-BH FDR across M=10 concurrent arms under H0
    fdp_sum = 0.0
    for _ in range(num_ebh_trials):
        ebh = StoppedEBHController()
        for arm_idx in range(num_arms):
            proc = BettingEProcess(mu0=0.0, bounds=(-1.0, 1.0), eta=0.5)
            for _ in range(horizon):
                proc.step(rng.uniform(-1.0, 1.0))
            ebh.register_arm(f"arm-{arm_idx}", proc)
        discoveries = ebh.select_discoveries(fdr_alpha=alpha)
        if discoveries:
            # All arms are null, so FDP = 1.0 whenever |discoveries| > 0
            fdp_sum += 1.0

    empirical_fdr = fdp_sum / num_ebh_trials
    assert empirical_fdr <= alpha, f"Empirical FDR {empirical_fdr:.4f} exceeded {alpha}"

    return {
        "num_null_streams": num_null_streams,
        "horizon": horizon,
        "false_rejections": false_rejections,
        "empirical_type1_error": round(empirical_type1_error, 6),
        "num_ebh_trials": num_ebh_trials,
        "num_arms": num_arms,
        "empirical_fdr": round(empirical_fdr, 6),
    }


def run_part_b_closed_loop(seed: int = 20261220) -> dict[str, Any]:
    """Part B: Closed-loop EVOLVE-BLOCK PolicySurface mutations."""
    rng = random.Random(seed + 1)

    split = HeldOutSplitSpec(
        train_task_ids=("train-001", "train-002", "train-003"),
        heldout_task_ids=("heldout-001", "heldout-002", "heldout-003", "heldout-004"),
        split_digest="sha256:w22b-policy-split",
    )
    eval_ids = ["heldout-001", "heldout-002", "heldout-003", "heldout-004"]
    isolated, reasons = verify_split_isolation(split, eval_ids)
    assert isolated, f"Split isolation failed: {reasons}"

    max_steps = 100
    cfg = AnytimeConfig(
        alpha=0.05,
        fdr_alpha=0.05,
        min_ess=30.0,
        max_clipping_rate=0.25,
        ceiling_window=5,
        max_steps=max_steps,
        ons_eta=0.5,
        value_bounds=(-1.0, 1.0),
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        sci = AnytimeScientist(config=cfg, state_dir=tmpdir)

        # 1. CONFIRMED promotion on positive EVOLVE-BLOCK mutant
        pos_surface = PolicySurface.WATCH_BACKOFF
        pos_obs = [max(-1.0, min(1.0, 0.35 + rng.uniform(-0.1, 0.1))) for _ in range(max_steps)]
        pos_receipt = sci.evaluate_stream(
            hypothesis_id=f"{pos_surface.value}:mutant_pos",
            observations=pos_obs,
            ess=85.0,
            clipping_rate=0.02,
        )
        assert pos_receipt.verdict == "CONFIRMED", f"Expected CONFIRMED, got {pos_receipt}"
        assert pos_receipt.e_value >= 20.0, f"Expected e_value >= 20.0, got {pos_receipt.e_value}"
        assert pos_receipt.cs_low > 0.0, f"Expected cs_low > 0, got {pos_receipt.cs_low}"

        # 2. Early abort (< 50% max_steps) + automatic NegativeResultLedger graveyarding
        neg_surface = PolicySurface.BUDGET_PACING
        neg_obs = [-0.65 for _ in range(max_steps)]
        neg_proposal = {
            "proposal_id": "prop-neg-001",
            "proposal_digest": "sha256:neg001",
            "target_surface": neg_surface.value,
        }
        neg_receipt = sci.evaluate_stream(
            hypothesis_id=f"{neg_surface.value}:mutant_regressing",
            observations=neg_obs,
            ess=85.0,
            clipping_rate=0.02,
            proposal=neg_proposal,
        )
        assert neg_receipt.verdict == "GRAVEYARDED", f"Expected GRAVEYARDED, got {neg_receipt}"
        assert neg_receipt.steps_executed < 0.5 * max_steps, (
            f"Expected early abort < {0.5 * max_steps}, got {neg_receipt.steps_executed}"
        )
        assert neg_receipt.graveyard_entry_id is not None

        ledger = NegativeResultLedger(tmpdir)
        ledger_entries = ledger.list_entries()
        assert any(e.get("proposal_id") == "prop-neg-001" for e in ledger_entries), (
            "Expected prop-neg-001 in NegativeResultLedger"
        )

        # 3. Early abort (< 50% max_steps) on 100%-ceiling-saturated mutant
        ceil_surface = PolicySurface.GEAR_HYSTERESIS
        ceil_obs = [1.0 for _ in range(max_steps)]
        ceil_receipt = sci.evaluate_stream(
            hypothesis_id=f"{ceil_surface.value}:mutant_ceiling",
            observations=ceil_obs,
            ess=85.0,
            clipping_rate=0.02,
        )
        assert ceil_receipt.verdict == "CEILING_ABORT", f"Expected CEILING_ABORT, got {ceil_receipt}"
        assert ceil_receipt.steps_executed < 0.5 * max_steps, (
            f"Expected ceiling abort < {0.5 * max_steps}, got {ceil_receipt.steps_executed}"
        )

        # 4. Strict zero null-to-0.0 coercion check
        null_coercion_blocked = False
        try:
            sci.evaluate_stream(
                hypothesis_id="null-check",
                observations=[0.1, None, 0.2],  # type: ignore[list-item]
                ess=85.0,
                clipping_rate=0.02,
            )
        except ValueError:
            null_coercion_blocked = True
        assert null_coercion_blocked, "Expected ValueError on None observation (no null->0.0 coercion)"

    return {
        "split_isolated": isolated,
        "confirmed": {
            "hypothesis_id": pos_receipt.hypothesis_id,
            "verdict": pos_receipt.verdict,
            "steps_executed": pos_receipt.steps_executed,
            "e_value": round(pos_receipt.e_value, 4),
            "cs_low": round(pos_receipt.cs_low, 6),
        },
        "graveyarded": {
            "hypothesis_id": neg_receipt.hypothesis_id,
            "verdict": neg_receipt.verdict,
            "steps_executed": neg_receipt.steps_executed,
            "max_steps": max_steps,
            "graveyard_entries": len(ledger_entries),
        },
        "ceiling_abort": {
            "hypothesis_id": ceil_receipt.hypothesis_id,
            "verdict": ceil_receipt.verdict,
            "steps_executed": ceil_receipt.steps_executed,
            "max_steps": max_steps,
        },
        "null_coercion_blocked": null_coercion_blocked,
    }


def main() -> int:
    part_a = run_part_a_calibration()
    part_b = run_part_b_closed_loop()
    summary = {
        "benchmark": "anytime_scientist_w22b",
        "status": "PASS",
        "part_a_calibration": part_a,
        "part_b_closed_loop": part_b,
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
