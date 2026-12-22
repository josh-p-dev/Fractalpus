"""Deterministic simulation comparing 4-tier Fractalpus vs. a flat DAG successor.

Stdlib-only, safe to run with PYTHONPATH="".
"""

from __future__ import annotations

import argparse
import json
import random
from dataclasses import asdict, dataclass
from typing import Dict, List, Tuple


@dataclass(frozen=True)
class WorkloadConfig:
    name: str
    tasks_total: int
    coupling: float
    ambiguity: float
    base_work_turns: int
    base_task_seconds: float


@dataclass(frozen=True)
class ArchitectureConfig:
    name: str
    boot_turns: int
    handoff_turns_per_task: int
    pcp_tax_per_batch: int
    batch_size: int
    guard_turns_per_task: int
    rotation_interval_turns: int
    rotation_cost_turns: int
    drift_base: float
    drift_per_task: float
    coupling_conflict_scale: float
    ambiguity_rework_scale: float
    handoff_seconds: float
    merge_seconds: float


@dataclass(frozen=True)
class SimulationResult:
    regime: str
    architecture: str
    seed: int
    budget: int
    tasks_completed: int
    tasks_total: int
    coordination_turns_wasted: int
    wall_clock_seconds: float
    failure_retries: int
    retry_amplification: float
    registry_drift_risk: float
    throughput_per_100_budget: float


WORKLOADS: Dict[str, WorkloadConfig] = {
    "disjoint_microtasks": WorkloadConfig(
        name="disjoint_microtasks",
        tasks_total=24,
        coupling=0.05,
        ambiguity=0.08,
        base_work_turns=3,
        base_task_seconds=18.0,
    ),
    "coupled_ambiguous_epic": WorkloadConfig(
        name="coupled_ambiguous_epic",
        tasks_total=12,
        coupling=0.75,
        ambiguity=0.70,
        base_work_turns=5,
        base_task_seconds=40.0,
    ),
}

ARCHITECTURES: Dict[str, ArchitectureConfig] = {
    "fractalpus_4tier": ArchitectureConfig(
        name="fractalpus_4tier",
        boot_turns=18,  # L0 -> L1 -> L2 -> L3 bootstrap
        handoff_turns_per_task=2,  # downward dispatch + upward DONE hop
        pcp_tax_per_batch=6,  # PCP prompt tax per batch
        batch_size=4,
        guard_turns_per_task=1,  # L2 guard / review overhead
        rotation_interval_turns=65,  # shift rotation ceremony cadence
        rotation_cost_turns=8,
        drift_base=0.14,  # multi-tier JSON registry sync surface
        drift_per_task=0.008,
        coupling_conflict_scale=0.18,  # hierarchical contract locking contains conflicts
        ambiguity_rework_scale=0.16,
        handoff_seconds=14.0,
        merge_seconds=9.0,
    ),
    "flat_dag_successor": ArchitectureConfig(
        name="flat_dag_successor",
        boot_turns=3,  # scheduler + daemon startup
        handoff_turns_per_task=0,  # direct lease claim, no middle management
        pcp_tax_per_batch=1,
        batch_size=8,
        guard_turns_per_task=0,  # deterministic CI/merge daemon handles checks
        rotation_interval_turns=10_000,  # stateless workers, no rotation ceremony
        rotation_cost_turns=0,
        drift_base=0.02,  # single event-sourced log
        drift_per_task=0.001,
        coupling_conflict_scale=0.78,  # higher merge/contract collisions when coupled
        ambiguity_rework_scale=0.72,
        handoff_seconds=2.5,
        merge_seconds=7.0,
    ),
}


def simulate_pair(
    workload: WorkloadConfig,
    arch: ArchitectureConfig,
    seed: int,
    budget: int,
) -> SimulationResult:
    """Run a single deterministic simulation for one (workload, architecture) pair."""
    rng = random.Random(f"{seed}:{workload.name}:{arch.name}")

    turns_spent = 0
    coord_wasted = 0
    wall_clock = 0.0
    tasks_completed = 0
    failure_retries = 0
    next_rotation = arch.rotation_interval_turns

    # Initial architecture bootstrap.
    boot = min(arch.boot_turns, budget)
    turns_spent += boot
    coord_wasted += boot
    wall_clock += boot * arch.handoff_seconds

    for idx in range(workload.tasks_total):
        if turns_spent >= budget:
            break

        # Periodic batch PCP tax.
        if idx % arch.batch_size == 0 and arch.pcp_tax_per_batch > 0:
            tax = arch.pcp_tax_per_batch
            if turns_spent + tax > budget:
                coord_wasted += budget - turns_spent
                turns_spent = budget
                break
            turns_spent += tax
            coord_wasted += tax
            wall_clock += tax * 1.5

        # Shift rotation ceremony.
        if turns_spent >= next_rotation and arch.rotation_cost_turns > 0:
            rot = arch.rotation_cost_turns
            if turns_spent + rot > budget:
                coord_wasted += budget - turns_spent
                turns_spent = budget
                break
            turns_spent += rot
            coord_wasted += rot
            wall_clock += rot * arch.handoff_seconds
            next_rotation += arch.rotation_interval_turns

        # Per-task coordination overhead (handoff hops + guard overhead).
        task_coord = arch.handoff_turns_per_task + arch.guard_turns_per_task
        if turns_spent + task_coord > budget:
            coord_wasted += budget - turns_spent
            turns_spent = budget
            break
        turns_spent += task_coord
        coord_wasted += task_coord
        wall_clock += task_coord * arch.handoff_seconds

        # Task execution + probabilistic retries driven by coupling & ambiguity.
        conflict_prob = min(
            0.92,
            workload.coupling * arch.coupling_conflict_scale
            + workload.ambiguity * arch.ambiguity_rework_scale,
        )
        retries_for_task = 0
        while retries_for_task < 3 and rng.random() < conflict_prob:
            retries_for_task += 1
            retry_cost = max(2, workload.base_work_turns - 1)
            if turns_spent + retry_cost > budget:
                coord_wasted += budget - turns_spent
                turns_spent = budget
                failure_retries += 1
                break
            turns_spent += retry_cost
            coord_wasted += retry_cost
            failure_retries += 1
            wall_clock += workload.base_task_seconds * 0.65 + arch.merge_seconds
        else:
            # Final attempt completes the task.
            work_cost = workload.base_work_turns
            if turns_spent + work_cost > budget:
                turns_spent = budget
                break
            turns_spent += work_cost
            wall_clock += workload.base_task_seconds + arch.merge_seconds
            tasks_completed += 1
            continue

        # Broke out of retry loop due to budget exhaustion.
        break

    retry_amplification = round(failure_retries / max(1, tasks_completed), 4)
    registry_drift_risk = round(
        min(
            1.0,
            arch.drift_base
            + arch.drift_per_task * tasks_completed
            + 0.01 * (failure_retries if arch.name == "fractalpus_4tier" else 0.25 * failure_retries),
        ),
        4,
    )
    throughput_per_100 = round((tasks_completed / max(1, budget)) * 100.0, 2)

    return SimulationResult(
        regime=workload.name,
        architecture=arch.name,
        seed=seed,
        budget=budget,
        tasks_completed=tasks_completed,
        tasks_total=workload.tasks_total,
        coordination_turns_wasted=coord_wasted,
        wall_clock_seconds=round(wall_clock, 2),
        failure_retries=failure_retries,
        retry_amplification=retry_amplification,
        registry_drift_risk=registry_drift_risk,
        throughput_per_100_budget=throughput_per_100,
    )


def run_simulation(
    seed: int = 42,
    budget: int = 200,
    regime: str = "all",
) -> Dict[str, object]:
    """Run the simulation across the requested regime(s) and return a JSON-safe dict."""
    if regime == "all":
        selected_regimes: Tuple[str, ...] = ("disjoint_microtasks", "coupled_ambiguous_epic")
    elif regime in WORKLOADS:
        selected_regimes = (regime,)
    else:
        raise ValueError(f"Unknown regime: {regime}")

    results: Dict[str, Dict[str, Dict[str, object]]] = {}
    for reg_name in selected_regimes:
        workload = WORKLOADS[reg_name]
        results[reg_name] = {}
        for arch_name, arch in ARCHITECTURES.items():
            res = simulate_pair(workload=workload, arch=arch, seed=seed, budget=budget)
            results[reg_name][arch_name] = asdict(res)

    return {
        "seed": seed,
        "budget": budget,
        "regime": regime,
        "results": results,
    }


def _format_text(payload: Dict[str, object]) -> str:
    lines: List[str] = [
        f"Anti-Fractalpus Simulation (seed={payload['seed']}, budget={payload['budget']})",
        "=" * 78,
    ]
    results = payload["results"]
    assert isinstance(results, dict)
    for reg_name, arch_map in results.items():
        lines.append(f"\nRegime: {reg_name}")
        lines.append(
            f"{'Architecture':<22} {'Done':>7} {'Wasted':>7} {'Wall(s)':>8} "
            f"{'Retries':>7} {'Amp':>6} {'Drift':>6} {'Tput/100':>8}"
        )
        lines.append("-" * 78)
        for arch_name, metrics in arch_map.items():
            done = f"{metrics['tasks_completed']}/{metrics['tasks_total']}"
            lines.append(
                f"{arch_name:<22} {done:>7} {metrics['coordination_turns_wasted']:>7} "
                f"{metrics['wall_clock_seconds']:>8.1f} {metrics['failure_retries']:>7} "
                f"{metrics['retry_amplification']:>6.2f} {metrics['registry_drift_risk']:>6.3f} "
                f"{metrics['throughput_per_100_budget']:>8.2f}"
            )
    return "\n".join(lines)


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare 4-tier Fractalpus vs. flat DAG successor under equal budgets."
    )
    parser.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed")
    parser.add_argument("--budget", type=int, default=200, help="Equal LLM turn budget")
    parser.add_argument(
        "--regime",
        choices=("all", "disjoint_microtasks", "coupled_ambiguous_epic"),
        default="all",
        help="Workload regime to simulate",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format",
    )
    args = parser.parse_args(argv)

    payload = run_simulation(seed=args.seed, budget=args.budget, regime=args.regime)
    if args.format == "json":
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(_format_text(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
