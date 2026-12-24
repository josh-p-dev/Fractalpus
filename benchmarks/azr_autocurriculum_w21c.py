"""W21-C Absolute Zero (AZR) Autocurriculum 3-Arm Paired Benchmark.

Pure Python 3.10+ stdlib only; ``python -I`` compatible.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sys
from typing import Any, Mapping, Sequence

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from benchmarks.alchemy_grid import paired_sign_flip_permutation_pvalue
from benchmarks.wire_protocol_bench import mcnemar_exact_test, wilson_ci
from benchmarks.rsi.autocurriculum import (
    AZRTask,
    AutocurriculumEngine,
    TASK_TYPES,
    ZPDProposer,
    program_signature,
)

ARMS: tuple[str, ...] = (
    "static_no_curriculum",
    "random_task_curriculum",
    "azr_zpd_ratchet",
)

ARM_TO_MODE: dict[str, str] = {
    "static_no_curriculum": "static",
    "random_task_curriculum": "random",
    "azr_zpd_ratchet": "zpd_ratchet",
}

DEFAULT_N_TASKS: int = 30
DEFAULT_N_GENERATIONS: int = 5
DEFAULT_SEED: int = 20261220


def generate_blind_heldout_tasks(
    n_tasks: int = DEFAULT_N_TASKS,
    *,
    seed: int = DEFAULT_SEED,
) -> list[AZRTask]:
    """Generate a balanced, zero-overlap blind held-out suite of AZR tasks."""
    if n_tasks < 30:
        raise ValueError(f"n_tasks must be >= 30, got {n_tasks}")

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

    return tasks


def _summarize_verdicts(verdicts: Sequence[Any]) -> dict[str, Any]:
    total = len(verdicts)
    passed = sum(1 for v in verdicts if v.passed)
    pass_rate = (passed / total) if total > 0 else 0.0
    ci_low, ci_high = wilson_ci(passed, total)
    mean_accuracy = (sum(float(v.accuracy) for v in verdicts) / total) if total > 0 else 0.0
    mean_steps = (sum(int(v.steps_used) for v in verdicts) / total) if total > 0 else 0.0
    return {
        "total": total,
        "passed": passed,
        "pass_rate": round(pass_rate, 6),
        "wilson_ci_95": [round(ci_low, 6), round(ci_high, 6)],
        "mean_accuracy": round(mean_accuracy, 6),
        "mean_steps": round(mean_steps, 4),
    }


def _paired_comparison(
    baseline_verdicts: Sequence[Any],
    treatment_verdicts: Sequence[Any],
    *,
    seed: int,
) -> dict[str, Any]:
    if len(baseline_verdicts) != len(treatment_verdicts):
        raise ValueError("Paired verdict sequences must have equal length")

    n_pairs = len(baseline_verdicts)
    baseline_only_pass = 0
    treatment_only_pass = 0
    acc_diffs: list[float] = []

    for base_v, treat_v in zip(baseline_verdicts, treatment_verdicts):
        if base_v.passed and not treat_v.passed:
            baseline_only_pass += 1
        elif treat_v.passed and not base_v.passed:
            treatment_only_pass += 1
        acc_diffs.append(float(treat_v.accuracy) - float(base_v.accuracy))

    mcnemar_p = mcnemar_exact_test(baseline_only_pass, treatment_only_pass)
    sign_flip = paired_sign_flip_permutation_pvalue(acc_diffs, seed=seed)
    acc_diff_mean = (sum(acc_diffs) / n_pairs) if n_pairs > 0 else 0.0

    return {
        "n_pairs": n_pairs,
        "baseline_only_pass": baseline_only_pass,
        "treatment_only_pass": treatment_only_pass,
        "mcnemar_exact_p": round(mcnemar_p, 8),
        "accuracy_diff_mean": round(acc_diff_mean, 6),
        "sign_flip_permutation": sign_flip,
    }


def determine_verdict(
    azr_vs_static: Mapping[str, Any],
    azr_vs_random: Mapping[str, Any],
    *,
    alpha: float = 0.05,
) -> str:
    """Determine CONFIRMED / REJECTED / INCONCLUSIVE from paired comparisons."""
    static_diff = float(azr_vs_static["accuracy_diff_mean"])
    random_diff = float(azr_vs_random["accuracy_diff_mean"])

    static_sig = (
        float(azr_vs_static["mcnemar_exact_p"]) < alpha
        or float(azr_vs_static["sign_flip_permutation"]["p_value"]) < alpha
    )
    random_sig = (
        float(azr_vs_random["mcnemar_exact_p"]) < alpha
        or float(azr_vs_random["sign_flip_permutation"]["p_value"]) < alpha
    )

    if static_diff > 0.0 and random_diff > 0.0 and static_sig and random_sig:
        return "CONFIRMED"
    if static_diff < 0.0 and static_sig:
        return "REJECTED"
    return "INCONCLUSIVE"


def run_benchmark(
    *,
    n_tasks: int = DEFAULT_N_TASKS,
    n_generations: int = DEFAULT_N_GENERATIONS,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Run the 3-arm paired AZR autocurriculum benchmark."""
    if n_tasks < 30:
        raise ValueError(f"n_tasks must be >= 30, got {n_tasks}")
    if n_generations < 5:
        raise ValueError(f"n_generations must be >= 5, got {n_generations}")

    heldout_tasks = generate_blind_heldout_tasks(n_tasks=n_tasks, seed=seed)
    heldout_hashes = {program_signature(t.program_ast) for t in heldout_tasks}

    arm_summaries: dict[str, Any] = {}
    arm_verdicts: dict[str, list[Any]] = {}
    train_hashes: set[str] = set()

    for arm in ARMS:
        mode = ARM_TO_MODE[arm]
        engine = AutocurriculumEngine(seed=seed, curriculum_mode=mode)
        trajectory = engine.run(
            n_generations=n_generations,
            excluded_program_hashes=heldout_hashes,
        )
        for attr in ("proposed_program_hashes", "seen_program_hashes"):
            hashes = getattr(engine, attr, None)
            if hashes:
                train_hashes.update(hashes)

        verdicts = engine.evaluate_tasks(heldout_tasks)
        arm_verdicts[arm] = verdicts

        summary = _summarize_verdicts(verdicts)
        summary["generation_trajectory"] = [asdict(m) for m in trajectory]
        summary["by_task_type"] = {
            tt: _summarize_verdicts([v for v in verdicts if v.task_type == tt])
            for tt in TASK_TYPES
        }
        arm_summaries[arm] = summary

    assert len(train_hashes & heldout_hashes) == 0, "Train/held-out program hash overlap detected"

    azr_vs_static = _paired_comparison(
        arm_verdicts["static_no_curriculum"],
        arm_verdicts["azr_zpd_ratchet"],
        seed=seed,
    )
    azr_vs_random = _paired_comparison(
        arm_verdicts["random_task_curriculum"],
        arm_verdicts["azr_zpd_ratchet"],
        seed=seed,
    )
    verdict = determine_verdict(azr_vs_static, azr_vs_random, alpha=0.05)

    payload: dict[str, Any] = {
        "benchmark": "azr_autocurriculum_w21c",
        "seed": seed,
        "n_tasks": n_tasks,
        "n_generations": n_generations,
        "zero_overlap": True,
        "heldout_hash_count": len(heldout_hashes),
        "arms": arm_summaries,
        "paired_comparisons": {
            "azr_vs_static": azr_vs_static,
            "azr_vs_random": azr_vs_random,
        },
        "verdict": verdict,
    }

    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    payload["manifest"] = {
        "algorithm": "sha256",
        "receipt_sha256": hashlib.sha256(canonical).hexdigest(),
    }
    return payload


def _format_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        "# W21-C AZR Autocurriculum Benchmark Report",
        "",
        f"- **Verdict:** `{report['verdict']}`",
        f"- **Seed:** `{report['seed']}` | **Tasks:** `{report['n_tasks']}` | **Generations:** `{report['n_generations']}`",
        f"- **Zero Overlap:** `{report['zero_overlap']}`",
        f"- **Receipt SHA-256:** `{report['manifest']['receipt_sha256']}`",
        "",
        "## Arm Summaries",
        "",
        "| Arm | Passed / Total | Pass Rate | 95% Wilson CI | Mean Accuracy | Mean Steps |",
        "| :--- | ---: | ---: | :--- | ---: | ---: |",
    ]
    for arm in ARMS:
        s = report["arms"][arm]
        ci = f"[{s['wilson_ci_95'][0]:.3f}, {s['wilson_ci_95'][1]:.3f}]"
        lines.append(
            f"| `{arm}` | {s['passed']}/{s['total']} | {s['pass_rate']:.3f} | {ci} | {s['mean_accuracy']:.3f} | {s['mean_steps']:.2f} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="W21-C Absolute Zero (AZR) Autocurriculum 3-Arm Paired Benchmark"
    )
    parser.add_argument("--n-tasks", type=int, default=DEFAULT_N_TASKS)
    parser.add_argument("--n-generations", type=int, default=DEFAULT_N_GENERATIONS)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--output-json", type=Path, default=None)
    parser.add_argument("--output-md", type=Path, default=None)
    args = parser.parse_args(argv)

    report = run_benchmark(
        n_tasks=args.n_tasks,
        n_generations=args.n_generations,
        seed=args.seed,
    )

    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    if args.output_md is not None:
        args.output_md.parent.mkdir(parents=True, exist_ok=True)
        args.output_md.write_text(_format_markdown(report), encoding="utf-8")

    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
