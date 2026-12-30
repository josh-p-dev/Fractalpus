"""K3 task suite generation, validation, and scoring helpers."""
from __future__ import annotations

import math
import random
from collections.abc import Mapping
from typing import Any

from .core import compute_digest
from .matrix import _clamp01

# ---------------------------------------------------------------------------
# §2 Epic K-3 — Non-Ceiling Multi-Constraint Domains, Isolated Solver
#    Evaluator, 3D MAP-Elites Archive, Calibration Pilot & Blind Evaluator
# ---------------------------------------------------------------------------

K3_DOMAINS: tuple[str, ...] = (
    "constrained_dag_scheduling",
    "capacitated_conflict_packing",
)
K3_SCHEMA_VERSION: str = "k3.1"

K3_ALLOWED_IMPORTS: frozenset[str] = frozenset(
    {
        "math",
        "heapq",
        "collections",
        "itertools",
        "functools",
        "copy",
        "random",
        "bisect",
    }
)

_K3_FORBIDDEN_CALLS: frozenset[str] = frozenset(
    {
        "open",
        "eval",
        "exec",
        "__import__",
        "compile",
        "input",
        "breakpoint",
        "globals",
        "locals",
        "vars",
        "getattr",
        "setattr",
        "delattr",
        "type",
        "object",
        "memoryview",
    }
)


def _k3_validate_finite_float(val: Any, name: str) -> float:
    if (
        isinstance(val, bool)
        or not isinstance(val, (int, float))
        or not math.isfinite(float(val))
    ):
        raise ValueError(f"{name} must be a finite number, got {val!r}")
    return float(val)


def _k3_generate_dag_scheduling_task(
    *,
    task_id: str,
    split: str,
    difficulty: float,
    seed: int,
) -> dict[str, Any]:
    rng = random.Random(int(seed))
    diff = _clamp01(float(difficulty))

    n_jobs = 10 + round(diff * 8.0)
    n_machines = 3 if diff < 0.6 else 4
    n_families = 3 if diff < 0.45 else 4
    resource_capacity = max(4, 9 - round(diff * 3.0))

    setup_penalty: dict[str, dict[str, int]] = {}
    max_setup = 1 + round(diff * 3.0)
    for f_prev in range(n_families):
        row: dict[str, int] = {}
        for f_next in range(n_families):
            if f_prev == f_next:
                row[str(f_next)] = 0
            else:
                row[str(f_next)] = rng.randint(1, max_setup)
        setup_penalty[str(f_prev)] = row

    jobs: list[dict[str, Any]] = []
    earliest_finish: list[int] = [0] * n_jobs
    total_work = 0
    total_res_work = 0

    for jid in range(n_jobs):
        duration = rng.randint(2, 5 + round(diff * 2.0))
        demand = rng.randint(1, min(resource_capacity, 2 + round(diff * 2.0)))
        family = rng.randrange(n_families)
        preds: list[int] = []
        if jid > 0:
            edge_prob = 0.14 + 0.16 * diff
            cand_start = max(0, jid - 6)
            for p in range(cand_start, jid):
                if rng.random() < edge_prob:
                    preds.append(p)
            if len(preds) > 3:
                preds = sorted(rng.sample(preds, 3))
        est = max((earliest_finish[p] for p in preds), default=0)
        eft = est + duration
        earliest_finish[jid] = eft
        total_work += duration
        total_res_work += duration * demand
        jobs.append(
            {
                "id": jid,
                "duration": duration,
                "demand": demand,
                "family": family,
                "deadline": 0,  # filled below
                "predecessors": preds,
            }
        )

    cp_bound = max(earliest_finish, default=1)
    mach_bound = math.ceil(float(total_work) / float(n_machines))
    res_bound = math.ceil(float(total_res_work) / float(resource_capacity))
    reference_makespan_bound = max(cp_bound, mach_bound, res_bound, 1)

    slack_factor = 1.65 - 0.55 * diff
    for jid, job in enumerate(jobs):
        slack = rng.randint(1, max(2, round(reference_makespan_bound * 0.35 * slack_factor)))
        job["deadline"] = max(
            earliest_finish[jid],
            round(earliest_finish[jid] * slack_factor) + slack // 2,
        )

    pass_threshold = round(0.39 + 0.20 * diff, 4)
    return {
        "task_id": task_id,
        "domain": "constrained_dag_scheduling",
        "split": split,
        "difficulty": round(diff, 4),
        "seed": int(seed),
        "pass_threshold": pass_threshold,
        "n_jobs": n_jobs,
        "n_machines": n_machines,
        "resource_capacity": resource_capacity,
        "jobs": jobs,
        "setup_penalty": setup_penalty,
        "reference_makespan_bound": reference_makespan_bound,
        "deadline_weight": 0.30,
        "setup_weight": 0.20,
    }


def _k3_generate_conflict_packing_task(
    *,
    task_id: str,
    split: str,
    difficulty: float,
    seed: int,
) -> dict[str, Any]:
    rng = random.Random(int(seed))
    diff = _clamp01(float(difficulty))

    n_items = 14 + round(diff * 8.0)
    n_bins = 3 if diff < 0.65 else 4
    n_dims = 2 if diff < 0.4 else 3

    items: list[dict[str, Any]] = []
    total_dim_weight = [0] * n_dims
    for iid in range(n_items):
        weights = [rng.randint(2, 9) for _ in range(n_dims)]
        base_val = sum(weights) * 2
        value = max(5, round(base_val * rng.uniform(0.65, 1.55)))
        for d in range(n_dims):
            total_dim_weight[d] += weights[d]
        items.append({"id": iid, "value": value, "weights": weights})

    cap_ratio = 0.92 - 0.16 * diff
    bin_capacities: list[list[int]] = []
    for _ in range(n_bins):
        caps: list[int] = []
        for d in range(n_dims):
            mean_cap = float(total_dim_weight[d]) / float(n_bins) * cap_ratio
            jitter = rng.uniform(0.92, 1.08)
            caps.append(max(12, round(mean_cap * jitter)))
        bin_capacities.append(caps)

    conflict_prob = 0.08 + 0.12 * diff
    synergy_prob = 0.09 + 0.07 * diff
    conflicts: list[list[int]] = []
    synergies: list[list[int]] = []
    for u in range(n_items):
        for v in range(u + 1, n_items):
            r = rng.random()
            if r < conflict_prob:
                conflicts.append([u, v])
            elif r < conflict_prob + synergy_prob:
                bonus = rng.randint(6, 18)
                synergies.append([u, v, bonus])

    max_load_imbalance = round(0.68 - 0.24 * diff, 4)
    total_item_value = sum(int(it["value"]) for it in items)
    total_syn_value = sum(int(s[2]) for s in synergies)
    upper_bound_value = float(max(1, total_item_value + round(0.45 * total_syn_value)))

    pass_threshold = round(0.60 + 0.20 * diff, 4)
    return {
        "task_id": task_id,
        "domain": "capacitated_conflict_packing",
        "split": split,
        "difficulty": round(diff, 4),
        "seed": int(seed),
        "pass_threshold": pass_threshold,
        "n_items": n_items,
        "n_bins": n_bins,
        "n_dims": n_dims,
        "bin_capacities": bin_capacities,
        "items": items,
        "conflicts": conflicts,
        "synergies": synergies,
        "max_load_imbalance": max_load_imbalance,
        "upper_bound_value": round(upper_bound_value, 4),
    }


def generate_k3_task_suite(
    *,
    difficulty: float,
    dev_per_domain: int = 6,
    heldout_per_domain: int = 10,
    seed: int = 2026,
) -> dict[str, Any]:
    """Generate disjoint dev/heldout suites for both Epic K-3 domains."""
    diff = _k3_validate_finite_float(difficulty, "difficulty")
    if diff < 0.0 or diff > 1.0:
        raise ValueError(f"difficulty must be in [0.0, 1.0], got {diff}")
    if isinstance(dev_per_domain, bool) or int(dev_per_domain) < 1:
        raise ValueError("dev_per_domain must be >= 1")
    if isinstance(heldout_per_domain, bool) or int(heldout_per_domain) < 1:
        raise ValueError("heldout_per_domain must be >= 1")

    dev_n = int(dev_per_domain)
    held_n = int(heldout_per_domain)
    base_seed = int(seed)

    dev_tasks: list[dict[str, Any]] = []
    heldout_tasks: list[dict[str, Any]] = []

    for split, count, split_offset, target in (
        ("dev", dev_n, 100003, dev_tasks),
        ("heldout", held_n, 500009, heldout_tasks),
    ):
        for idx in range(count):
            dag_seed = base_seed * 97 + split_offset + idx * 13 + 1
            pack_seed = base_seed * 131 + split_offset + idx * 17 + 7001
            target.append(
                _k3_generate_dag_scheduling_task(
                    task_id=f"k3_{split}_dag_{idx:03d}",
                    split=split,
                    difficulty=diff,
                    seed=dag_seed,
                )
            )
            target.append(
                _k3_generate_conflict_packing_task(
                    task_id=f"k3_{split}_pack_{idx:03d}",
                    split=split,
                    difficulty=diff,
                    seed=pack_seed,
                )
            )

    payload: dict[str, Any] = {
        "schema_version": K3_SCHEMA_VERSION,
        "difficulty": round(diff, 4),
        "seed": base_seed,
        "domains": list(K3_DOMAINS),
        "dev": dev_tasks,
        "heldout": heldout_tasks,
        "n_dev": len(dev_tasks),
        "n_heldout": len(heldout_tasks),
    }
    payload["task_suite_sha256"] = compute_digest(payload)
    return payload


def _k3_validate_and_score_dag_scheduling(
    task: Mapping[str, Any],
    solution: Any,
) -> tuple[bool, float, list[str]]:
    if not isinstance(solution, Mapping):
        return (False, 0.0, ["solution_not_mapping"])
    schedule = solution.get("schedule")
    if not isinstance(schedule, list):
        return (False, 0.0, ["schedule_not_list"])

    jobs_list = task.get("jobs", [])
    job_map: dict[int, Mapping[str, Any]] = {int(j["id"]): j for j in jobs_list}
    n_machines = int(task["n_machines"])
    res_cap = int(task["resource_capacity"])
    setup_penalty = task.get("setup_penalty", {})

    violations: list[str] = []
    seen_ids: set[int] = set()
    placed: dict[int, tuple[int, int, int]] = {}  # jid -> (machine, start, end)
    by_machine: list[list[tuple[int, int, int]]] = [[] for _ in range(n_machines)]

    for entry in schedule:
        if not isinstance(entry, Mapping):
            violations.append("schedule_entry_not_mapping")
            continue
        raw_jid = entry.get("job_id")
        if isinstance(raw_jid, bool):
            violations.append("invalid_job_id_bool")
            continue
        try:
            jid = int(raw_jid)
        except (TypeError, ValueError):
            violations.append(f"invalid_job_id:{raw_jid!r}")
            continue
        if jid not in job_map:
            violations.append(f"unknown_job_id:{jid}")
            continue
        if jid in seen_ids:
            violations.append(f"duplicate_job_id:{jid}")
            continue
        seen_ids.add(jid)

        machine = entry.get("machine")
        start = entry.get("start")
        end = entry.get("end")
        if (
            isinstance(machine, bool)
            or not isinstance(machine, int)
            or machine < 0
            or machine >= n_machines
        ):
            violations.append(f"invalid_machine:{jid}:{machine!r}")
            continue
        if (
            isinstance(start, bool)
            or not isinstance(start, int)
            or isinstance(end, bool)
            or not isinstance(end, int)
            or start < 0
            or end < start
        ):
            violations.append(f"invalid_interval:{jid}:{start!r}:{end!r}")
            continue
        dur = int(job_map[jid]["duration"])
        if end - start != dur:
            violations.append(f"duration_mismatch:{jid}:{end - start}!={dur}")
            continue
        placed[jid] = (machine, start, end)
        by_machine[machine].append((start, end, jid))

    missing = set(job_map.keys()) - seen_ids
    if missing:
        violations.append(f"missing_jobs:{sorted(missing)[:5]}")

    if violations:
        return (False, 0.0, violations)

    # Precedence constraints
    for jid, job in job_map.items():
        _, s_j, _ = placed[jid]
        for p in job.get("predecessors", []):
            pid = int(p)
            _, _, e_p = placed[pid]
            if s_j < e_p:
                violations.append(f"precedence_violation:{pid}->{jid}")

    # Machine non-overlap and setup changeover
    total_setup = 0
    for m_idx, entries in enumerate(by_machine):
        entries.sort(key=lambda t: (t[0], t[1], t[2]))
        for idx in range(1, len(entries)):
            _, prev_end, prev_jid = entries[idx - 1]
            curr_start, _, curr_jid = entries[idx]
            if curr_start < prev_end:
                violations.append(f"machine_overlap:m{m_idx}:{prev_jid},{curr_jid}")
                continue
            prev_fam = str(job_map[prev_jid]["family"])
            curr_fam = str(job_map[curr_jid]["family"])
            req_setup = int(setup_penalty.get(prev_fam, {}).get(curr_fam, 0))
            if curr_start < prev_end + req_setup:
                violations.append(
                    f"setup_violation:m{m_idx}:{prev_jid}->{curr_jid}:need_{req_setup}"
                )
            total_setup += req_setup

    # Concurrent shared resource capacity sweep-line (release before acquire at same t)
    events: list[tuple[int, int, int]] = []
    for jid, (_, s_j, e_j) in placed.items():
        dem = int(job_map[jid]["demand"])
        if dem > 0:
            events.append((s_j, 1, dem))
            events.append((e_j, 0, -dem))
    events.sort(key=lambda ev: (ev[0], ev[1]))
    curr_load = 0
    for t_val, _, delta in events:
        curr_load += delta
        if curr_load > res_cap:
            violations.append(f"resource_capacity_exceeded:t{t_val}:{curr_load}>{res_cap}")
            break

    if violations:
        return (False, 0.0, violations)

    makespan = max((e for _, _, e in placed.values()), default=0)
    total_tardiness = sum(
        max(0, placed[jid][2] - int(job_map[jid]["deadline"]))
        for jid in job_map
    )
    ref_bound = max(1.0, float(task.get("reference_makespan_bound", 1)))
    makespan_ratio = min(1.0, ref_bound / max(1.0, float(makespan)))
    tard_norm = float(total_tardiness) / max(1.0, ref_bound * 1.1)
    setup_norm = float(total_setup) / max(1.0, float(len(job_map)) * 2.2)

    score = _clamp01(
        0.48 * makespan_ratio
        + 0.30 * math.exp(-tard_norm * 1.8)
        + 0.22 * math.exp(-setup_norm * 1.5)
    )
    return (True, score, [])


def _k3_validate_and_score_conflict_packing(
    task: Mapping[str, Any],
    solution: Any,
) -> tuple[bool, float, list[str]]:
    if not isinstance(solution, Mapping):
        return (False, 0.0, ["solution_not_mapping"])
    assignments = solution.get("assignments")
    if not isinstance(assignments, Mapping):
        return (False, 0.0, ["assignments_not_mapping"])

    items_list = task.get("items", [])
    item_map: dict[int, Mapping[str, Any]] = {int(it["id"]): it for it in items_list}
    n_bins = int(task["n_bins"])
    n_dims = int(task["n_dims"])
    bin_caps = [[int(c) for c in row] for row in task["bin_capacities"]]
    conflicts = [(int(u), int(v)) for u, v in task.get("conflicts", [])]
    synergies = [(int(u), int(v), float(b)) for u, v, b in task.get("synergies", [])]
    max_imb_bound = float(task.get("max_load_imbalance", 1.0))
    ub_val = max(1.0, float(task.get("upper_bound_value", 1.0)))

    violations: list[str] = []
    assigned: dict[int, int | None] = {}
    used = [[0] * n_dims for _ in range(n_bins)]

    for raw_k, raw_b in assignments.items():
        try:
            iid = int(raw_k)
        except (TypeError, ValueError):
            violations.append(f"invalid_item_id:{raw_k!r}")
            continue
        if iid not in item_map:
            violations.append(f"unknown_item_id:{iid}")
            continue
        if iid in assigned:
            violations.append(f"duplicate_item_id:{iid}")
            continue
        if raw_b is None:
            assigned[iid] = None
            continue
        if (
            isinstance(raw_b, bool)
            or not isinstance(raw_b, int)
            or raw_b < 0
            or raw_b >= n_bins
        ):
            violations.append(f"invalid_bin_index:{iid}:{raw_b!r}")
            continue
        assigned[iid] = raw_b
        weights = item_map[iid]["weights"]
        for d in range(n_dims):
            used[raw_b][d] += int(weights[d])

    if violations:
        return (False, 0.0, violations)

    # Conflict graph check
    for u, v in conflicts:
        bu = assigned.get(u)
        bv = assigned.get(v)
        if bu is not None and bv is not None and bu == bv:
            violations.append(f"conflict_violation:{u},{v}:bin_{bu}")

    # Capacity check
    for b in range(n_bins):
        for d in range(n_dims):
            if used[b][d] > bin_caps[b][d]:
                violations.append(
                    f"capacity_exceeded:bin_{b}:d{d}:{used[b][d]}>{bin_caps[b][d]}"
                )

    # Balance / fairness check
    loads: list[float] = []
    for b in range(n_bins):
        max_dim_load = max(
            float(used[b][d]) / max(1.0, float(bin_caps[b][d]))
            for d in range(n_dims)
        )
        loads.append(max_dim_load)
    spread = (max(loads) - min(loads)) if loads else 0.0
    if spread > max_imb_bound + 1e-9:
        violations.append(f"imbalance_exceeded:{spread:.4f}>{max_imb_bound:.4f}")

    if violations:
        return (False, 0.0, violations)

    packed_val = sum(
        float(item_map[iid]["value"])
        for iid, b in assigned.items()
        if b is not None
    )
    synergy_bonus = sum(
        bonus
        for u, v, bonus in synergies
        if assigned.get(u) is not None and assigned.get(u) == assigned.get(v)
    )
    value_ratio = (packed_val + synergy_bonus) / ub_val
    imb_penalty = 0.08 * (spread / max(0.05, max_imb_bound))
    score = _clamp01(value_ratio - imb_penalty)
    return (True, score, [])


def _k3_validate_and_score(
    task: Mapping[str, Any],
    solution: Any,
) -> tuple[bool, float, list[str]]:
    domain = str(task.get("domain", ""))
    if domain == "constrained_dag_scheduling":
        return _k3_validate_and_score_dag_scheduling(task, solution)
    if domain == "capacitated_conflict_packing":
        return _k3_validate_and_score_conflict_packing(task, solution)
    return (False, 0.0, [f"unknown_domain:{domain}"])

