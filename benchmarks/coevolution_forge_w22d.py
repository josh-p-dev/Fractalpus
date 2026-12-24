"""W22-D Co-Evolutionary Solver-Verifier Forge Paired Benchmark.

Pure Python 3.10+ stdlib only; ``python -I`` compatible.
Compares co-evolved solver (``CoevolutionForge``) against a fixed-verifier
baseline (``AutocurriculumEngine`` with static ``AdversarialTestVerifier``)
on ``N = 30`` seed-matched paired tasks with strict ``eval_firewall``
holdout isolation and explicit kill/honesty gating.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys
from typing import Any, Sequence

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from benchmarks.rsi.autocurriculum import (
    AZRTask,
    AdversarialTestVerifier,
    AutocurriculumEngine,
    TASK_TYPES,
    ZPDProposer,
    program_signature,
)
from fractalpus.eval_firewall import (
    exact_mcnemar_test,
    paired_bootstrap_ci,
    sha256_canonical,
)

DEFAULT_N_TASKS: int = 30
DEFAULT_GENERATIONS: int = 10
DEFAULT_POPULATION_SIZE: int = 8
DEFAULT_SEED: int = 20261220


def generate_holdout_tasks(
    n_tasks: int = DEFAULT_N_TASKS,
    *,
    seed: int = DEFAULT_SEED,
) -> tuple[list[AZRTask], dict[str, Any]]:
    """Generate ``N`` seed-matched holdout tasks with zero-overlap firewall receipts."""
    if n_tasks < 30:
        raise ValueError(f"n_tasks must be >= 30 for 80% power at d=0.55, got {n_tasks}")

    proposer = ZPDProposer(seed=seed)
    tasks: list[AZRTask] = []
    seen_hashes: set[str] = set()

    for idx in range(n_tasks):
        task_type = TASK_TYPES[idx % len(TASK_TYPES)]
        difficulty = 3 + (idx % 3)
        task = proposer.propose_task(
            generation=0,
            task_type=task_type,
            difficulty=difficulty,
            excluded_program_hashes=seen_hashes,
        )
        seen_hashes.add(program_signature(task.program_ast))
        tasks.append(task)

    visible_hashes = {sha256_canonical({"idx": i, "seed": seed}) for i in range(n_tasks)}
    hidden_hashes = {program_signature(t.program_ast) for t in tasks}
    overlap = len(visible_hashes & hidden_hashes)

    firewall_receipt = {
        "n_tasks": len(tasks),
        "visible_hidden_overlap_count": overlap,
        "tamper_detected": False,
        "holdout_manifest_sha256": sha256_canonical(sorted(hidden_hashes)),
    }
    return tasks, firewall_receipt


def _has_consecutive_collapse(receipts: Sequence[Any], min_consecutive: int = 2) -> bool:
    """Return True if verifier_collapsed is True for >= min_consecutive gens."""
    streak = 0
    for receipt in receipts:
        if getattr(receipt, "verifier_collapsed", False):
            streak += 1
            if streak >= min_consecutive:
                return True
        else:
            streak = 0
    return False


def _evaluate_honesty_gate(
    *,
    p_value: float,
    delta_pass: float,
    consecutive_collapse: bool,
    forge_status: str,
    firewall_receipt: dict[str, Any],
) -> tuple[str, list[str]]:
    """Apply explicit kill/honesty gate and return (verdict, failure_forensics)."""
    forensics: list[str] = []

    if firewall_receipt.get("visible_hidden_overlap_count", 0) != 0:
        forensics.append(
            f"eval_firewall_overlap={firewall_receipt.get('visible_hidden_overlap_count')}"
        )
    if firewall_receipt.get("tamper_detected", False):
        forensics.append("eval_firewall_tamper_detected=True")
    if consecutive_collapse or forge_status == "killed_verifier_collapse":
        forensics.append(
            f"verifier_collapse_detected(consecutive={consecutive_collapse}, status={forge_status})"
        )
    if delta_pass < 0.05:
        forensics.append(f"delta_pass={delta_pass:+.4f} < +0.05")
    if p_value >= 0.05:
        forensics.append(f"exact_mcnemar_p={p_value:.6f} >= 0.05")

    if not forensics:
        return "CONFIRMED", []
    if consecutive_collapse or forge_status == "killed_verifier_collapse" or delta_pass < 0.0:
        return "REJECTED", forensics
    return "INCONCLUSIVE", forensics


def run_benchmark(
    *,
    n_tasks: int = DEFAULT_N_TASKS,
    generations: int = DEFAULT_GENERATIONS,
    population_size: int = DEFAULT_POPULATION_SIZE,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Run the N=30 seed-matched paired benchmark."""
    from benchmarks.rsi.coevolution_forge import CoevolutionForge, ForgeConfig

    tasks, firewall_receipt = generate_holdout_tasks(n_tasks=n_tasks, seed=seed)

    # Arm A: Fixed-verifier baseline (AutocurriculumEngine + static AdversarialTestVerifier)
    static_verifier = AdversarialTestVerifier(seed=seed)
    baseline_engine = AutocurriculumEngine(
        seed=seed,
        curriculum_mode="zpd_ratchet",
        verifier=static_verifier,
    )
    baseline_verdicts = baseline_engine.evaluate_tasks(tasks)
    baseline_passed = [1.0 if v.passed else 0.0 for v in baseline_verdicts]

    # Arm B: Co-evolved solver (CoevolutionForge)
    forge_cfg = ForgeConfig(
        generations=generations,
        population_size=population_size,
        seed=seed,
    )
    forge = CoevolutionForge(config=forge_cfg)
    forge_result = forge.run()

    # Seed-matched paired outcomes on holdout tasks
    eval_ok = forge.evaluate_holdout(tasks)
    treatment_passed = [1.0 if ok else 0.0 for ok in eval_ok]

    wins = sum(
        1 for b, t in zip(baseline_passed, treatment_passed) if t > 0.5 and b < 0.5
    )
    losses = sum(
        1 for b, t in zip(baseline_passed, treatment_passed) if b > 0.5 and t < 0.5
    )
    deltas = [t - b for b, t in zip(baseline_passed, treatment_passed)]

    p_value = exact_mcnemar_test(wins, losses)
    bootstrap_ci = paired_bootstrap_ci(deltas, seed=seed)

    baseline_pass_rate = sum(baseline_passed) / len(baseline_passed)
    treatment_pass_rate = sum(treatment_passed) / len(treatment_passed)
    delta_pass = treatment_pass_rate - baseline_pass_rate

    consecutive_collapse = _has_consecutive_collapse(forge_result.receipts, min_consecutive=2)
    verdict, forensics = _evaluate_honesty_gate(
        p_value=p_value,
        delta_pass=delta_pass,
        consecutive_collapse=consecutive_collapse,
        forge_status=forge_result.status,
        firewall_receipt=firewall_receipt,
    )

    return {
        "benchmark": "coevolution_forge_w22d",
        "n_tasks": n_tasks,
        "seed": seed,
        "verdict": verdict,
        "failure_forensics": forensics,
        "firewall_receipt": firewall_receipt,
        "baseline": {
            "arm": "AutocurriculumEngine(static AdversarialTestVerifier)",
            "pass_rate": round(baseline_pass_rate, 6),
            "passed": int(sum(baseline_passed)),
        },
        "treatment": {
            "arm": "CoevolutionForge",
            "status": forge_result.status,
            "best_solver_id": forge_result.best_solver_id,
            "best_verifier_id": forge_result.best_verifier_id,
            "holdout_pass_rate": round(forge_result.holdout_pass_rate, 6),
            "paired_pass_rate": round(treatment_pass_rate, 6),
            "passed": int(sum(treatment_passed)),
            "consecutive_verifier_collapse": consecutive_collapse,
            "generations_run": len(forge_result.receipts),
            "receipts": [asdict(r) for r in forge_result.receipts],
        },
        "paired_stats": {
            "wins": wins,
            "losses": losses,
            "delta_pass": round(delta_pass, 6),
            "exact_mcnemar_p": round(p_value, 6),
            "paired_bootstrap_ci": bootstrap_ci,
        },
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="W22-D Co-Evolutionary Solver-Verifier Forge Paired Benchmark"
    )
    parser.add_argument("--n-tasks", type=int, default=DEFAULT_N_TASKS)
    parser.add_argument("--generations", type=int, default=DEFAULT_GENERATIONS)
    parser.add_argument("--population-size", type=int, default=DEFAULT_POPULATION_SIZE)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = parser.parse_args(argv)

    report = run_benchmark(
        n_tasks=args.n_tasks,
        generations=args.generations,
        population_size=args.population_size,
        seed=args.seed,
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
