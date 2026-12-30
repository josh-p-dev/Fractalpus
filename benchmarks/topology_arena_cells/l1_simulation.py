"""L1 stratified task generation, blind evaluation, and arm execution simulation."""

from __future__ import annotations

from typing import Any

from .budget import (
    BudgetSpec,
    BudgetUsage,
    _artifact_digest,
    _derive_rng,
    _require_positive_int,
    _try_charge,
)
from .constants import _EDGE_CASE_POOL, REGIME_LABELS, REGIMES


def generate_regime_tasks(
    regime: str,
    n_tasks: int = 30,
    seed: int = 42,
) -> list[dict[str, Any]]:
    """Generate deterministic stratified tasks for a single regime."""
    if regime not in REGIMES:
        raise ValueError(f"Unknown regime {regime!r}; expected one of {REGIMES}")
    _require_positive_int(n_tasks, "n_tasks")
    rng = _derive_rng(seed, "tasks", regime)
    tasks: list[dict[str, Any]] = []
    for idx in range(n_tasks):
        task_id = f"{regime}-{idx:03d}"
        if regime == "R1":
            disjoint_slices = rng.randint(4, 8)
            coupling = round(rng.uniform(0.05, 0.18), 4)
            has_hidden = False
            edge_cases: list[str] = []
        elif regime == "R2":
            disjoint_slices = 1
            coupling = round(rng.uniform(0.82, 0.96), 4)
            has_hidden = False
            edge_cases = []
        else:  # R3
            disjoint_slices = rng.randint(2, 3)
            coupling = round(rng.uniform(0.40, 0.65), 4)
            has_hidden = True
            k_edges = rng.randint(2, 3)
            edge_cases = sorted(rng.sample(list(_EDGE_CASE_POOL), k_edges))

        expected_digest = _artifact_digest(task_id, disjoint_slices, edge_cases)
        tasks.append(
            {
                "task_id": task_id,
                "regime": regime,
                "regime_label": REGIME_LABELS[regime],
                "disjoint_slices": disjoint_slices,
                "coupling": coupling,
                "has_hidden_contradiction": has_hidden,
                "oracle_spec": {
                    "task_id": task_id,
                    "required_slices": disjoint_slices,
                    "required_edge_cases": edge_cases,
                    "expected_digest": expected_digest,
                },
            }
        )
    return tasks


def evaluate_submission_blind(
    task_oracle: dict[str, Any],
    submission: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate a task submission using only oracle specification and artifacts.

    Explicitly ignores any topology or arm metadata keys if present.
    """
    required_slices = int(task_oracle["required_slices"])
    required_edges = set(task_oracle.get("required_edge_cases", ()))
    expected_digest = str(task_oracle["expected_digest"])

    raw_slices = submission.get("solved_slices", 0)
    solved_slices = int(raw_slices) if isinstance(raw_slices, int) and not isinstance(raw_slices, bool) else 0
    solved_slices = max(0, min(solved_slices, required_slices))

    raw_edges = submission.get("resolved_edge_cases", ())
    resolved_edges = {str(e) for e in raw_edges} if isinstance(raw_edges, (list, tuple, set)) else set()
    matched_edges = resolved_edges & required_edges

    digest_match = str(submission.get("artifact_digest", "")) == expected_digest
    slice_frac = solved_slices / max(1, required_slices)
    edge_frac = (len(matched_edges) / len(required_edges)) if required_edges else 1.0
    score = round(0.6 * slice_frac + 0.4 * edge_frac, 6)

    if solved_slices < required_slices:
        return {
            "passed": False,
            "score": score,
            "failure_reason": f"incomplete_slices:{solved_slices}/{required_slices}",
        }
    if matched_edges != required_edges:
        missing = sorted(required_edges - matched_edges)
        return {
            "passed": False,
            "score": score,
            "failure_reason": f"unresolved_edge_cases:{','.join(missing)}",
        }
    if not digest_match:
        return {
            "passed": False,
            "score": round(min(score, 0.99), 6),
            "failure_reason": "artifact_digest_mismatch",
        }
    return {
        "passed": True,
        "score": 1.0,
        "failure_reason": None,
    }


def _run_arm_on_task(
    arm_id: str,
    task: dict[str, Any],
    budget: BudgetSpec,
    seed: int,
) -> dict[str, Any]:
    """Execute one arm on one task with strict zero-leakage budget accounting."""
    rng = _derive_rng(seed, task["task_id"], arm_id)
    regime = str(task["regime"])
    slices = int(task["disjoint_slices"])
    coupling = float(task["coupling"])
    edge_cases = list(task["oracle_spec"]["required_edge_cases"])
    usage = BudgetUsage()
    completed = True
    truncated = False
    minority_checked = False
    minority_preserved = False

    solved_slices = 0
    resolved_edges: list[str] = []

    if arm_id == "fractalpus_4tier":
        # Hierarchical L0 -> L1 -> L2 -> L3 -> disjoint workers + verification.
        coord_overhead = 1200 + int(1800 * coupling)
        coord_wall = 2.0 + 4.0 * coupling
        if not _try_charge(
            usage,
            budget,
            tokens=coord_overhead,
            wall_clock_s=coord_wall,
            tool_calls=2,
            coordination_tokens=coord_overhead,
        ):
            completed = False
            truncated = True
        else:
            # Parallel slice execution with modest per-slice token cost.
            per_slice_tok = 900 if regime == "R1" else 2200
            per_slice_wall = 1.6 if regime == "R1" else 6.0
            for _ in range(slices):
                if not _try_charge(
                    usage,
                    budget,
                    tokens=per_slice_tok,
                    wall_clock_s=per_slice_wall,
                    tool_calls=2,
                ):
                    completed = False
                    truncated = True
                    break
                p_slice = 0.99 if regime == "R1" else (0.58 if regime == "R2" else 0.72)
                if rng.random() < p_slice:
                    solved_slices += 1
            if completed:
                # Hierarchical verification pass.
                if _try_charge(
                    usage,
                    budget,
                    tokens=1100,
                    wall_clock_s=2.5,
                    tool_calls=2,
                    verifier_tokens=1100,
                ):
                    if regime == "R3":
                        minority_checked = True
                        minority_preserved = rng.random() < 0.28
                        for edge in edge_cases:
                            if rng.random() < (0.76 if minority_preserved else 0.52):
                                resolved_edges.append(edge)
                else:
                    completed = False
                    truncated = True

    elif arm_id == "flat_peer_guild":
        # Stigmergic blackboard + optimistic peer claim + TTL notes.
        bb_overhead = 1400 + int(1600 * coupling)
        if not _try_charge(
            usage,
            budget,
            tokens=bb_overhead,
            wall_clock_s=2.5 + 3.5 * coupling,
            tool_calls=3,
            coordination_tokens=bb_overhead,
        ):
            completed = False
            truncated = True
        else:
            per_slice_tok = 1050 if regime == "R1" else 2300
            per_slice_wall = 2.0 if regime == "R1" else 5.5
            for _ in range(slices):
                if not _try_charge(
                    usage,
                    budget,
                    tokens=per_slice_tok,
                    wall_clock_s=per_slice_wall,
                    tool_calls=2,
                ):
                    completed = False
                    truncated = True
                    break
                p_slice = 0.92 if regime == "R1" else (0.60 if regime == "R2" else 0.74)
                if rng.random() < p_slice:
                    solved_slices += 1
            if completed:
                if _try_charge(
                    usage,
                    budget,
                    tokens=950,
                    wall_clock_s=2.0,
                    tool_calls=2,
                    verifier_tokens=950,
                ):
                    if regime == "R3":
                        minority_checked = True
                        minority_preserved = rng.random() < 0.45
                        for edge in edge_cases:
                            if rng.random() < (0.80 if minority_preserved else 0.55):
                                resolved_edges.append(edge)
                else:
                    completed = False
                    truncated = True

    elif arm_id == "debate_crossover:same_family":
        # Multi-agent debate with correlated same-family models (sycophancy risk).
        debate_coord = 2600 + int(1500 * coupling)
        if not _try_charge(
            usage,
            budget,
            tokens=debate_coord,
            wall_clock_s=4.5 + 4.0 * coupling,
            tool_calls=3,
            coordination_tokens=debate_coord,
        ):
            completed = False
            truncated = True
        else:
            per_slice_tok = 1150 if regime == "R1" else 2400
            for _ in range(slices):
                if not _try_charge(
                    usage,
                    budget,
                    tokens=per_slice_tok,
                    wall_clock_s=2.4,
                    tool_calls=2,
                ):
                    completed = False
                    truncated = True
                    break
                p_slice = 0.90 if regime == "R1" else (0.55 if regime == "R2" else 0.72)
                if rng.random() < p_slice:
                    solved_slices += 1
            if completed:
                # Same-family critic round: correlated blind spots suppress minority hypotheses.
                if _try_charge(
                    usage,
                    budget,
                    tokens=1300,
                    wall_clock_s=3.0,
                    tool_calls=2,
                    verifier_tokens=1300,
                ):
                    if regime == "R3":
                        minority_checked = True
                        minority_preserved = rng.random() < 0.14
                        sycophancy_failure = rng.random() < 0.58
                        for edge in edge_cases:
                            p_edge = 0.38 if sycophancy_failure else 0.76
                            if rng.random() < p_edge:
                                resolved_edges.append(edge)
                else:
                    completed = False
                    truncated = True

    elif arm_id == "debate_crossover:cross_family":
        # Orthogonal cross-family debate + oracle-anchored distinguishing inputs.
        debate_coord = 2400 + int(1300 * coupling)
        if not _try_charge(
            usage,
            budget,
            tokens=debate_coord,
            wall_clock_s=4.0 + 3.5 * coupling,
            tool_calls=3,
            coordination_tokens=debate_coord,
        ):
            completed = False
            truncated = True
        else:
            per_slice_tok = 1100 if regime == "R1" else 2200
            for _ in range(slices):
                if not _try_charge(
                    usage,
                    budget,
                    tokens=per_slice_tok,
                    wall_clock_s=2.2,
                    tool_calls=2,
                ):
                    completed = False
                    truncated = True
                    break
                p_slice = 0.93 if regime == "R1" else (0.62 if regime == "R2" else 0.95)
                if rng.random() < p_slice:
                    solved_slices += 1
            if completed:
                # Oracle-anchored distinguishing-input check preserves minority hypotheses.
                if _try_charge(
                    usage,
                    budget,
                    tokens=1500,
                    wall_clock_s=3.5,
                    tool_calls=3,
                    verifier_tokens=1500,
                ):
                    if regime == "R3":
                        minority_checked = True
                        minority_preserved = rng.random() < 0.88
                        for edge in edge_cases:
                            p_edge = 0.96 if minority_preserved else 0.78
                            if rng.random() < p_edge:
                                resolved_edges.append(edge)
                else:
                    completed = False
                    truncated = True

    elif arm_id == "strong_single_agent":
        # Full scratchpad + tools, strictly zero coordination tokens.
        scratchpad_tok = 1800
        if not _try_charge(
            usage,
            budget,
            tokens=scratchpad_tok,
            wall_clock_s=3.0,
            tool_calls=2,
        ):
            completed = False
            truncated = True
        else:
            per_slice_tok = 1400 if regime == "R1" else 3400
            per_slice_wall = 4.0 if regime == "R1" else 9.0
            for _ in range(slices):
                if not _try_charge(
                    usage,
                    budget,
                    tokens=per_slice_tok,
                    wall_clock_s=per_slice_wall,
                    tool_calls=3,
                ):
                    completed = False
                    truncated = True
                    break
                p_slice = 0.91 if regime == "R1" else (0.94 if regime == "R2" else 0.82)
                if rng.random() < p_slice:
                    solved_slices += 1
            if completed:
                if _try_charge(
                    usage,
                    budget,
                    tokens=1000,
                    wall_clock_s=2.0,
                    tool_calls=2,
                    verifier_tokens=1000,
                ):
                    if regime == "R3":
                        for edge in edge_cases:
                            if rng.random() < 0.68:
                                resolved_edges.append(edge)
                else:
                    completed = False
                    truncated = True

    elif arm_id == "matched_budget_best_of_n":
        # Best-of-N independent sampling + external deterministic verifier (zero coord).
        n_samples = 3
        sample_tok = 2600 if regime == "R1" else 3200
        best_slices = -1
        best_edges: list[str] = []
        any_sample = False
        for _ in range(n_samples):
            if not _try_charge(
                usage,
                budget,
                tokens=sample_tok,
                wall_clock_s=5.0,
                tool_calls=3,
            ):
                completed = False
                truncated = True
                break
            any_sample = True
            cand_slices = 0
            p_slice = 0.82 if regime == "R1" else (0.76 if regime == "R2" else 0.72)
            for _ in range(slices):
                if rng.random() < p_slice:
                    cand_slices += 1
            cand_edges: list[str] = []
            if regime == "R3":
                for edge in edge_cases:
                    if rng.random() < 0.54:
                        cand_edges.append(edge)
            # External deterministic verifier check for this candidate.
            if not _try_charge(
                usage,
                budget,
                tokens=700,
                wall_clock_s=1.2,
                tool_calls=1,
                verifier_tokens=700,
            ):
                completed = False
                truncated = True
                break
            if (cand_slices, len(cand_edges)) > (best_slices, len(best_edges)):
                best_slices = cand_slices
                best_edges = cand_edges
        if any_sample:
            solved_slices = max(0, best_slices)
            resolved_edges = best_edges
    else:
        raise ValueError(f"Unknown arm_id: {arm_id!r}")

    usage.assert_within(budget)

    if not completed or truncated:
        eval_result = {
            "passed": False,
            "score": 0.0,
            "failure_reason": "budget_truncated",
        }
    else:
        submission: dict[str, Any] = {
            "task_id": task["task_id"],
            "solved_slices": solved_slices,
            "resolved_edge_cases": sorted(resolved_edges),
            "artifact_digest": _artifact_digest(task["task_id"], solved_slices, resolved_edges),
        }
        eval_result = evaluate_submission_blind(task["oracle_spec"], submission)
    return {
        "task_id": task["task_id"],
        "regime": regime,
        "arm_id": arm_id,
        "completed": completed,
        "truncated": truncated,
        "passed": bool(eval_result["passed"]),
        "score": float(eval_result["score"]),
        "failure_reason": eval_result["failure_reason"],
        "minority_hypothesis_checked": minority_checked,
        "minority_hypothesis_preserved": minority_preserved,
        "budget_usage": usage.to_dict(),
    }
