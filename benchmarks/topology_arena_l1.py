"""5-Topology Organizational Arena & Brier/BTS Peer-Audit Calibrator (Epic L-1).

Pure Python 3.10+ standard library, zero third-party dependencies, cross-OS.
Evaluates five competing organizational topologies (six evaluated arms) across
three stratified task regimes under strict zero-leakage (token, wall-clock,
tool-call) budgets with an in-process topology-blind oracle evaluator, exact McNemar
and paired bootstrap Kill/Pivot gates, dynamic physics-driven width scaling,
and a Prelec BTS + Brier peer-audit calibration benchmark.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import math
import random
import sys
from typing import Any, Sequence


SCHEMA_VERSION = "1.0"

TOPOLOGIES: tuple[str, ...] = (
    "fractalpus_4tier",
    "flat_peer_guild",
    "debate_crossover",
    "strong_single_agent",
    "matched_budget_best_of_n",
)

ARM_IDS: tuple[str, ...] = (
    "fractalpus_4tier",
    "flat_peer_guild",
    "debate_crossover:same_family",
    "debate_crossover:cross_family",
    "strong_single_agent",
    "matched_budget_best_of_n",
)

MULTI_AGENT_ARMS: tuple[str, ...] = (
    "fractalpus_4tier",
    "flat_peer_guild",
    "debate_crossover:same_family",
    "debate_crossover:cross_family",
)

BASELINE_ARM_ID = "matched_budget_best_of_n"

REGIMES: tuple[str, ...] = ("R1", "R2", "R3")

REGIME_LABELS: dict[str, str] = {
    "R1": "embarrassingly_parallel",
    "R2": "tightly_coupled_sequential",
    "R3": "adversarial_ambiguous",
}

REGIME_ROUTING_TABLE: dict[str, dict[str, str]] = {
    "R1": {
        "regime_label": "embarrassingly_parallel",
        "selector": "fractalpus_4tier",
        "arm_id": "fractalpus_4tier",
        "fallback_arm_id": "flat_peer_guild",
    },
    "R2": {
        "regime_label": "tightly_coupled_sequential",
        "selector": "strong_single_agent",
        "arm_id": "strong_single_agent",
        "fallback_arm_id": "matched_budget_best_of_n",
    },
    "R3": {
        "regime_label": "adversarial_ambiguous",
        "selector": "cross_family_oracle_anchored",
        "arm_id": "debate_crossover:cross_family",
        "fallback_arm_id": "matched_budget_best_of_n",
    },
}

_EDGE_CASE_POOL: tuple[str, ...] = (
    "null_vs_zero_coercion",
    "empty_payload_short_circuit",
    "tie_break_stability",
    "unicode_normalization_drift",
    "boundary_inclusive_exclusive",
    "stale_cache_invalidation",
    "duplicate_id_idempotency",
    "partial_failure_rollback",
)


# ---------------------------------------------------------------------------
# 1. Budget Accounting (Zero Leakage)
# ---------------------------------------------------------------------------


def _require_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a positive integer")
    if value <= 0:
        raise ValueError(f"{name} must be strictly > 0, got {value}")
    return value


def _require_positive_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive finite number")
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{name} must be finite and strictly > 0, got {value}")
    return fval


@dataclass(frozen=True)
class BudgetSpec:
    """Hard matched budget caps enforced identically across every arm."""

    max_tokens: int = 24000  # anti-spoon-exempt: deterministic offline matched-budget arena control
    max_wall_clock_s: float = 120.0
    max_tool_calls: int = 40

    def __post_init__(self) -> None:
        _require_positive_int(self.max_tokens, "max_tokens")
        _require_positive_float(self.max_wall_clock_s, "max_wall_clock_s")
        _require_positive_int(self.max_tool_calls, "max_tool_calls")

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_tokens": self.max_tokens,
            "max_wall_clock_s": round(float(self.max_wall_clock_s), 6),
            "max_tool_calls": self.max_tool_calls,
        }


@dataclass
class BudgetUsage:
    """Zero-leakage accounting of every token, second, and tool call consumed."""

    tokens_used: int = 0
    wall_clock_s: float = 0.0
    tool_calls: int = 0
    coordination_tokens: int = 0
    verifier_tokens: int = 0

    def is_within(self, spec: BudgetSpec) -> bool:
        if (
            self.tokens_used < 0
            or self.tool_calls < 0
            or self.coordination_tokens < 0
            or self.verifier_tokens < 0
        ):
            return False
        if not math.isfinite(self.wall_clock_s) or self.wall_clock_s < 0.0:
            return False
        if self.coordination_tokens + self.verifier_tokens > self.tokens_used:
            return False
        return (
            self.tokens_used <= spec.max_tokens
            and self.wall_clock_s <= spec.max_wall_clock_s
            and self.tool_calls <= spec.max_tool_calls
        )

    def assert_within(self, spec: BudgetSpec) -> None:
        if (
            self.tokens_used < 0
            or self.tool_calls < 0
            or self.coordination_tokens < 0
            or self.verifier_tokens < 0
        ):
            raise ValueError(f"Negative budget usage recorded: {self.to_dict()}")
        if not math.isfinite(self.wall_clock_s) or self.wall_clock_s < 0.0:
            raise ValueError(f"Invalid wall_clock_s in budget usage: {self.wall_clock_s}")
        if self.coordination_tokens + self.verifier_tokens > self.tokens_used:
            raise ValueError(
                "Budget accounting mismatch: coordination_tokens + verifier_tokens "
                f"({self.coordination_tokens + self.verifier_tokens}) > tokens_used ({self.tokens_used})"
            )
        if self.tokens_used > spec.max_tokens:
            raise ValueError(
                f"Token budget exceeded: {self.tokens_used} > {spec.max_tokens}"
            )
        if self.wall_clock_s > spec.max_wall_clock_s:
            raise ValueError(
                f"Wall-clock budget exceeded: {self.wall_clock_s:.6f} > {spec.max_wall_clock_s:.6f}"
            )
        if self.tool_calls > spec.max_tool_calls:
            raise ValueError(
                f"Tool-call budget exceeded: {self.tool_calls} > {spec.max_tool_calls}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tokens_used": int(self.tokens_used),
            "wall_clock_s": round(float(self.wall_clock_s), 6),
            "tool_calls": int(self.tool_calls),
            "coordination_tokens": int(self.coordination_tokens),
            "verifier_tokens": int(self.verifier_tokens),
        }


def _try_charge(
    usage: BudgetUsage,
    spec: BudgetSpec,
    *,
    tokens: int = 0,
    wall_clock_s: float = 0.0,
    tool_calls: int = 0,
    coordination_tokens: int = 0,
    verifier_tokens: int = 0,
) -> bool:
    """Atomically charge an operation if and only if it fits within BudgetSpec."""
    if (
        tokens < 0
        or wall_clock_s < 0.0
        or tool_calls < 0
        or coordination_tokens < 0
        or verifier_tokens < 0
    ):
        return False
    if coordination_tokens + verifier_tokens > tokens:
        return False
    new_tokens = usage.tokens_used + tokens
    new_wall = usage.wall_clock_s + wall_clock_s
    new_tools = usage.tool_calls + tool_calls
    if (
        new_tokens > spec.max_tokens
        or new_wall > spec.max_wall_clock_s
        or new_tools > spec.max_tool_calls
    ):
        return False
    usage.tokens_used = new_tokens
    usage.wall_clock_s = new_wall
    usage.tool_calls = new_tools
    usage.coordination_tokens += coordination_tokens
    usage.verifier_tokens += verifier_tokens
    return True


def _derive_rng(*parts: Any) -> random.Random:
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _artifact_digest(task_id: str, solved_slices: int, resolved_edges: Sequence[str]) -> str:
    payload = f"{task_id}:{solved_slices}:{','.join(sorted(resolved_edges))}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# 2. Stratified Task Generator (R1 / R2 / R3)
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# 3. Independent Topology-Blind Evaluator
# ---------------------------------------------------------------------------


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
    resolved_edges = set(str(e) for e in raw_edges) if isinstance(raw_edges, (list, tuple, set)) else set()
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


# ---------------------------------------------------------------------------
# 4. Five Competing Topologies (6 Evaluated Arms)
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# 5. Statistical Tests & Kill/Pivot Rule
# ---------------------------------------------------------------------------


def _log_binom_pmf(k: int, n: int, p: float = 0.5) -> float:
    return (
        math.lgamma(n + 1)
        - math.lgamma(k + 1)
        - math.lgamma(n - k + 1)
        + k * math.log(p)
        + (n - k) * math.log(1.0 - p)
    )


def mcnemar_exact_p_value(b: int, c: int) -> float:
    """Exact two-sided binomial McNemar p-value on discordant pairs (b, c)."""
    if isinstance(b, bool) or isinstance(c, bool) or not isinstance(b, int) or not isinstance(c, int):
        raise ValueError("b and c must be non-negative integers")
    if b < 0 or c < 0:
        raise ValueError(f"b and c must be >= 0, got b={b}, c={c}")
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    # Sum probabilities in log-space for numerical stability on large n.
    tail = 0.0
    for i in range(k + 1):
        tail += math.exp(_log_binom_pmf(i, n, 0.5))
    return float(min(1.0, max(0.0, 2.0 * tail)))


def _paired_sign_flip_p_value(
    diffs: Sequence[int | float],
    *,
    seed: int = 42,
    n_resamples: int = 2000,
) -> float:
    """Two-sided null-calibrated paired sign-flip randomization p-value.

    Uses exact enumeration for n <= 12 non-zero differences (so a single pair
    yields p = 1.0) and seeded Monte Carlo sign flips for larger n.
    """
    nonzero = [d for d in diffs if d != 0]
    m = len(nonzero)
    if m == 0:
        return 1.0
    obs = abs(sum(nonzero))
    tol = 1e-12
    if m <= 12:
        total = 1 << m
        extreme = 0
        for mask in range(total):
            s = 0.0
            for idx, val in enumerate(nonzero):
                s += val if (mask >> idx) & 1 else -val
            if abs(s) >= obs - tol:
                extreme += 1
        return float(min(1.0, max(0.0, extreme / total)))
    rng = random.Random(seed)
    extreme = 0
    for _ in range(n_resamples):
        s = 0.0
        for val in nonzero:
            s += val if rng.getrandbits(1) else -val
        if abs(s) >= obs - tol:
            extreme += 1
    return float(min(1.0, max(0.0, (extreme + 1) / (n_resamples + 1))))


def paired_bootstrap_ci(
    arm_outcomes: Sequence[int],
    baseline_outcomes: Sequence[int],
    seed: int = 42,
    n_resamples: int = 2000,
) -> dict[str, float]:
    """Compute paired mean delta, bootstrap 95% CI, and null-calibrated two-sided p-value."""
    arm = [int(x) for x in arm_outcomes]
    base = [int(x) for x in baseline_outcomes]
    if not arm or len(arm) != len(base):
        raise ValueError("arm_outcomes and baseline_outcomes must be non-empty and equal length")
    if isinstance(n_resamples, bool) or not isinstance(n_resamples, int) or n_resamples <= 0:
        raise ValueError("n_resamples must be a positive integer")
    n = len(arm)
    diffs = [a - b for a, b in zip(arm, base)]
    delta = sum(diffs) / n
    if all(d == 0 for d in diffs):
        return {
            "delta": 0.0,
            "ci_low": 0.0,
            "ci_high": 0.0,
            "p_value": 1.0,
        }
    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(n_resamples):
        total = 0
        for _ in range(n):
            total += diffs[rng.randrange(n)]
        means.append(total / n)
    means.sort()
    low_idx = int(0.025 * (n_resamples - 1))
    high_idx = int(0.975 * (n_resamples - 1))
    p_value = _paired_sign_flip_p_value(diffs, seed=seed, n_resamples=n_resamples)
    return {
        "delta": round(float(delta), 6),
        "ci_low": round(float(means[low_idx]), 6),
        "ci_high": round(float(means[high_idx]), 6),
        "p_value": round(float(p_value), 6),
    }


def evaluate_kill_pivot(
    arm_outcomes: Sequence[int],
    baseline_outcomes: Sequence[int],
    min_delta: float = 0.05,
    alpha: float = 0.05,
    seed: int = 42,
) -> dict[str, Any]:
    """Apply Kill/Pivot gate against matched_budget_best_of_n baseline."""
    arm = [1 if int(x) else 0 for x in arm_outcomes]
    base = [1 if int(x) else 0 for x in baseline_outcomes]
    if not arm or len(arm) != len(base):
        raise ValueError("arm_outcomes and baseline_outcomes must be non-empty and equal length")
    diffs = [a - r for a, r in zip(arm, base)]
    raw_delta = sum(diffs) / len(diffs)
    b = sum(1 for d in diffs if d == 1)
    c = sum(1 for d in diffs if d == -1)
    mcnemar_p = mcnemar_exact_p_value(b, c)
    bootstrap = paired_bootstrap_ci(arm, base, seed=seed)
    bootstrap_p_raw = _paired_sign_flip_p_value(diffs, seed=seed, n_resamples=2000)
    dominated = (raw_delta < min_delta) or (mcnemar_p >= alpha) or (bootstrap_p_raw >= alpha)
    return {
        "delta": round(raw_delta, 6),
        "min_delta": round(float(min_delta), 6),
        "alpha": round(float(alpha), 6),
        "b": b,
        "c": c,
        "mcnemar_p_value": round(mcnemar_p, 6),
        "bootstrap": bootstrap,
        "ci_low": bootstrap["ci_low"],
        "ci_high": bootstrap["ci_high"],
        "bootstrap_p_value": round(bootstrap_p_raw, 6),
        "coordination_tax_dominated": bool(dominated),
        "status": "coordination_tax_dominated" if dominated else "validated",
    }


def benjamini_hochberg_fdr(
    p_values: Sequence[float], q: float = 0.05
) -> tuple[list[float], list[bool]]:
    """Step-up Benjamini-Hochberg FDR adjustment returning ``(adjusted_p, rejected)``."""
    m = len(p_values)
    if m == 0:
        return ([], [])
    if not (0.0 < q <= 1.0):
        raise ValueError("q must be in (0.0, 1.0]")

    indexed: list[tuple[float, int]] = []
    for idx, p in enumerate(p_values):
        pf = float(p)
        if not math.isfinite(pf) or pf < 0.0 or pf > 1.0:
            raise ValueError(f"p-value must be finite in [0.0, 1.0], got {p!r}")
        indexed.append((pf, idx))

    indexed.sort(key=lambda item: item[0])
    adj_sorted = [0.0] * m
    running_min = 1.0
    for rank_idx in range(m - 1, -1, -1):
        p_val, _ = indexed[rank_idx]
        candidate = p_val * float(m) / float(rank_idx + 1)
        running_min = min(running_min, candidate)
        adj_sorted[rank_idx] = max(0.0, min(1.0, running_min))

    adjusted = [0.0] * m
    for rank_idx, (_, orig_idx) in enumerate(indexed):
        adjusted[orig_idx] = adj_sorted[rank_idx]
    rejected = [val <= q for val in adjusted]
    return (adjusted, rejected)


def _apply_bh_fdr_to_kill_pivot(
    kp_map: dict[str, dict[str, Any]], fdr_q: float = 0.05
) -> dict[str, dict[str, Any]]:
    """Apply BH FDR adjustment across topologies in a regime's kill_pivot_summary.

    Rule: ``fdr_rejected`` is True iff ``mcnemar_fdr_q <= fdr_q`` and (when
    ``bootstrap_p_value`` is present) ``bootstrap_fdr_q <= fdr_q``.
    """
    topos = sorted(kp_map.keys())
    if not topos:
        return {}
    mcnemar_ps = [float(kp_map[t]["mcnemar_p_value"]) for t in topos]
    mcnemar_adj, _ = benjamini_hochberg_fdr(mcnemar_ps, q=fdr_q)

    has_bootstrap = all("bootstrap_p_value" in kp_map[t] for t in topos)
    bootstrap_adj: list[float] | None = None
    if has_bootstrap:
        bootstrap_ps = [float(kp_map[t]["bootstrap_p_value"]) for t in topos]
        bootstrap_adj, _ = benjamini_hochberg_fdr(bootstrap_ps, q=fdr_q)

    summary_by_topo: dict[str, dict[str, Any]] = {}
    for idx, topo in enumerate(topos):
        m_q = round(mcnemar_adj[idx], 6)
        kp_map[topo]["mcnemar_fdr_q"] = m_q
        if bootstrap_adj is not None:
            b_q = round(bootstrap_adj[idx], 6)
            kp_map[topo]["bootstrap_fdr_q"] = b_q
            rejected = (m_q <= fdr_q) and (b_q <= fdr_q)
        else:
            rejected = m_q <= fdr_q
        kp_map[topo]["fdr_rejected"] = bool(rejected)
        entry: dict[str, Any] = {
            "mcnemar_fdr_q": m_q,
            "fdr_rejected": bool(rejected),
        }
        if bootstrap_adj is not None:
            entry["bootstrap_fdr_q"] = kp_map[topo]["bootstrap_fdr_q"]
        summary_by_topo[topo] = entry
    return summary_by_topo


# ---------------------------------------------------------------------------
# 6. Regime-Routed Topology Selector & Dynamic Width Scaling
# ---------------------------------------------------------------------------


def select_topology_for_regime(regime: str) -> str:
    """Return the validated topology selector string for a given regime."""
    if regime not in REGIME_ROUTING_TABLE:
        raise ValueError(f"Unknown regime {regime!r}; expected one of {tuple(REGIME_ROUTING_TABLE)}")
    return REGIME_ROUTING_TABLE[regime]["selector"]


def compute_dynamic_width(
    disjoint_slices: int,
    budget: BudgetSpec,
    tokens_per_slice: int,
    host_concurrency_limit: int,
) -> int:
    """Physics-driven dynamic width scaling with zero static width caps."""
    if isinstance(disjoint_slices, bool) or not isinstance(disjoint_slices, int):
        raise ValueError("disjoint_slices must be an integer")
    if isinstance(tokens_per_slice, bool) or not isinstance(tokens_per_slice, int):
        raise ValueError("tokens_per_slice must be an integer")
    if isinstance(host_concurrency_limit, bool) or not isinstance(host_concurrency_limit, int):
        raise ValueError("host_concurrency_limit must be an integer")
    slice_cap = max(1, int(disjoint_slices))
    budget_cap = max(1, budget.max_tokens // max(1, int(tokens_per_slice)))
    host_cap = max(1, int(host_concurrency_limit))
    return max(1, min(slice_cap, budget_cap, host_cap))


# ---------------------------------------------------------------------------
# 7. Peer-Audit Mechanism-Design Calibrator (Brier + Prelec BTS)
# ---------------------------------------------------------------------------


def compute_brier_score(predicted_prob: float, outcome: bool | int | float) -> float:
    """Compute squared Brier error ``(p - y)^2`` rounded to 6 decimals."""
    if isinstance(predicted_prob, bool) or not isinstance(predicted_prob, (int, float)):
        raise ValueError("predicted_prob must be numeric")
    p = float(predicted_prob)
    if not math.isfinite(p) or p < 0.0 or p > 1.0:
        raise ValueError("predicted_prob must be finite and in [0.0, 1.0]")
    if isinstance(outcome, bool):
        y = 1.0 if outcome else 0.0
    elif isinstance(outcome, (int, float)):
        y = float(outcome)
    else:
        raise ValueError("outcome must be boolean or numeric in [0.0, 1.0]")
    if not math.isfinite(y) or y < 0.0 or y > 1.0:
        raise ValueError("outcome must be finite and in [0.0, 1.0]")
    return round((p - y) ** 2, 6)


def compute_ece(
    probs: Sequence[float],
    outcomes: Sequence[int],
    n_bins: int = 10,
) -> float:
    """Compute Expected Calibration Error (ECE) in [0.0, 1.0]."""
    if not probs or len(probs) != len(outcomes):
        raise ValueError("probs and outcomes must be non-empty and equal length")
    if isinstance(n_bins, bool) or not isinstance(n_bins, int) or n_bins < 1:
        raise ValueError("n_bins must be an integer >= 1")
    n = len(probs)
    bins: list[list[tuple[float, float]]] = [[] for _ in range(n_bins)]
    for raw_p, raw_y in zip(probs, outcomes):
        if isinstance(raw_p, bool) or not isinstance(raw_p, (int, float)):
            raise ValueError("probs entries must be numeric")
        p = float(raw_p)
        if not math.isfinite(p) or p < 0.0 or p > 1.0:
            raise ValueError("probs entries must be finite and in [0.0, 1.0]")
        if isinstance(raw_y, bool):
            y = 1.0 if raw_y else 0.0
        elif isinstance(raw_y, (int, float)):
            y = float(raw_y)
        else:
            raise ValueError("outcomes entries must be bool or numeric in [0.0, 1.0]")
        if not math.isfinite(y) or y < 0.0 or y > 1.0:
            raise ValueError("outcomes entries must be finite and in [0.0, 1.0]")
        bin_idx = min(n_bins - 1, int(p * n_bins))
        bins[bin_idx].append((p, y))
    ece = 0.0
    for bucket in bins:
        if not bucket:
            continue
        avg_p = sum(p for p, _ in bucket) / len(bucket)
        avg_y = sum(y for _, y in bucket) / len(bucket)
        ece += (len(bucket) / n) * abs(avg_p - avg_y)
    return round(float(min(1.0, max(0.0, ece))), 6)


def compute_bts_scores(
    reports: Sequence[int],
    predictions: Sequence[float],
    alpha: float = 1.0,
) -> list[float]:
    """Compute Prelec Bayesian Truth Serum (information + prediction) scores."""
    if len(reports) != len(predictions):
        raise ValueError("reports and predictions must have equal length")
    if isinstance(alpha, bool) or not isinstance(alpha, (int, float)) or not math.isfinite(alpha) or alpha < 0.0:
        raise ValueError("alpha must be finite and >= 0.0")
    n = len(reports)
    if n == 0:
        return []
    eps = 1e-4
    clean_reports: list[int] = []
    clean_preds: list[float] = []
    for r, p in zip(reports, predictions):
        if isinstance(r, bool) or r not in (0, 1):
            raise ValueError(f"Each report must be 0 or 1, got {r!r}")
        if isinstance(p, bool) or not isinstance(p, (int, float)):
            raise ValueError(f"Each prediction must be numeric, got {p!r}")
        pf = float(p)
        if not math.isfinite(pf) or pf < 0.0 or pf > 1.0:
            raise ValueError(f"Each prediction must be finite in [0.0, 1.0], got {p!r}")
        clean_reports.append(int(r))
        clean_preds.append(min(1.0 - eps, max(eps, pf)))
    if n == 1:
        return [0.0]

    x_bar = min(1.0 - eps, max(eps, sum(clean_reports) / n))
    y_bar_1 = math.exp(sum(math.log(p) for p in clean_preds) / n)
    y_bar_0 = math.exp(sum(math.log(1.0 - p) for p in clean_preds) / n)
    y_bar_1 = min(1.0 - eps, max(eps, y_bar_1))
    y_bar_0 = min(1.0 - eps, max(eps, y_bar_0))

    scores: list[float] = []
    for r, p in zip(clean_reports, clean_preds):
        info_score = math.log(x_bar / y_bar_1) if r == 1 else math.log((1.0 - x_bar) / y_bar_0)
        pred_score = float(alpha) * (
            x_bar * math.log(p / x_bar) + (1.0 - x_bar) * math.log((1.0 - p) / (1.0 - x_bar))
        )
        scores.append(round(info_score + pred_score, 6))
    return scores


def _classification_metrics(
    preds: Sequence[int],
    probs: Sequence[float],
    labels: Sequence[int],
) -> dict[str, float]:
    tp = sum(1 for p, y in zip(preds, labels) if p == 1 and y == 1)
    fp = sum(1 for p, y in zip(preds, labels) if p == 1 and y == 0)
    fn = sum(1 for p, y in zip(preds, labels) if p == 0 and y == 1)
    tn = sum(1 for p, y in zip(preds, labels) if p == 0 and y == 0)
    n = len(labels)
    accuracy = (tp + tn) / n
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    brier = sum(compute_brier_score(p, y) for p, y in zip(probs, labels)) / n
    ece = compute_ece(probs, labels, n_bins=10)
    return {
        "accuracy": round(accuracy, 6),
        "precision": round(precision, 6),
        "recall": round(recall, 6),
        "f1": round(f1, 6),
        "brier": round(brier, 6),
        "ece": round(ece, 6),
    }


def _simulate_reviewer(
    archetype: str,
    defect_type: str,
    has_defect: int,
    rng: random.Random,
    shared_blind_spot_miss: bool,
) -> tuple[int, float, float]:
    """Return (binary_report, defect_probability, predicted_peer_report_rate)."""
    if archetype == "calibrated_cross_family":
        if has_defect:
            prob = rng.uniform(0.76, 0.94) if defect_type in ("P0", "P1") else rng.uniform(0.62, 0.84)
        else:
            prob = rng.uniform(0.06, 0.24)
        peer_pred = min(0.95, max(0.05, prob + rng.uniform(-0.08, 0.08)))
    elif archetype == "correlated_same_family":
        if has_defect and defect_type in ("P0", "P1") and shared_blind_spot_miss:
            # Correlated blind spot: misses defect and expects peers to miss it too.
            prob = rng.uniform(0.10, 0.26)
            peer_pred = rng.uniform(0.18, 0.34)
        elif has_defect:
            prob = rng.uniform(0.65, 0.88)
            peer_pred = rng.uniform(0.58, 0.78)
        else:
            prob = rng.uniform(0.10, 0.30)
            peer_pred = rng.uniform(0.18, 0.35)
    elif archetype == "rubber_stamper":
        # Almost always approves (misses real defects) with high overconfidence.
        prob = rng.uniform(0.04, 0.16)
        peer_pred = rng.uniform(0.12, 0.28)
    elif archetype == "nitpicker":
        # Almost always flags issues (high false-positive rate) with overconfidence.
        prob = rng.uniform(0.78, 0.96)
        peer_pred = rng.uniform(0.68, 0.88)
    else:
        raise ValueError(f"Unknown reviewer archetype: {archetype!r}")
    report = 1 if prob >= 0.5 else 0
    return report, round(prob, 6), round(peer_pred, 6)


def _generate_peer_audit_cohort(
    rng: random.Random,
    n_items: int,
    archetypes: tuple[str, ...],
) -> tuple[
    list[int],
    dict[str, int],
    dict[str, list[tuple[int, float, float]]],
    list[list[int]],
    list[list[float]],
]:
    """Generate a stratified peer-audit cohort with 4 primary archetypes + correlated cohort."""
    defect_types: list[str] = []
    n_p0 = max(1, int(round(0.20 * n_items)))
    n_p1 = max(1, int(round(0.20 * n_items)))
    n_p2 = max(1, int(round(0.15 * n_items)))
    n_clean = n_items - (n_p0 + n_p1 + n_p2)
    defect_types.extend(["P0"] * n_p0)
    defect_types.extend(["P1"] * n_p1)
    defect_types.extend(["P2"] * n_p2)
    defect_types.extend(["clean"] * n_clean)
    rng.shuffle(defect_types)
    labels = [0 if dt == "clean" else 1 for dt in defect_types]

    obs_by_arch: dict[str, list[tuple[int, float, float]]] = {a: [] for a in archetypes}
    correlated_cohort_reports: list[list[int]] = []
    correlated_cohort_preds: list[list[float]] = []

    for dt, y in zip(defect_types, labels):
        blind_spot = (dt in ("P0", "P1")) and (rng.random() < 0.78)
        for arch in archetypes:
            obs_by_arch[arch].append(_simulate_reviewer(arch, dt, y, rng, blind_spot))
        c_reports: list[int] = []
        c_preds: list[float] = []
        for _ in range(3):
            r, _, peer_p = _simulate_reviewer("correlated_same_family", dt, y, rng, blind_spot)
            c_reports.append(r)
            c_preds.append(peer_p)
        correlated_cohort_reports.append(c_reports)
        correlated_cohort_preds.append(c_preds)

    dist = {"P0": n_p0, "P1": n_p1, "P2": n_p2, "clean": n_clean}
    return labels, dist, obs_by_arch, correlated_cohort_reports, correlated_cohort_preds


def _aggregate_raw_bts(
    vote_vec: Sequence[int],
    pred_vec: Sequence[float],
    prob_vec: Sequence[float],
) -> tuple[float, int]:
    """Score reviewers with raw Prelec BTS and return shifted-weight consensus."""
    bts_vec = compute_bts_scores(vote_vec, pred_vec)
    pos_w = [max(0.01, sc - min(bts_vec) + 0.05) for sc in bts_vec]
    w_sum = sum(pos_w)
    p = min(1.0, max(0.0, sum(w * pv for w, pv in zip(pos_w, prob_vec)) / w_sum))
    return p, (1 if p >= 0.5 else 0)


def run_peer_audit_benchmark(seed: int = 42, n_items: int = 60) -> dict[str, Any]:
    """Compare aggregation modes on a held-out cohort using frozen calibration weights.

    Reviewer reliability weights are fit on an independent seeded calibration
    cohort, then frozen and evaluated on the disjoint held-out evaluation cohort.
    All four primary aggregation modes consume identical reviewer observations.
    The correlated same-family failure mode is evaluated separately as its own
    named scenario.
    """
    if isinstance(n_items, bool) or not isinstance(n_items, int) or n_items < 12:
        raise ValueError("n_items must be an integer >= 12")
    archetypes = (
        "calibrated_cross_family",
        "correlated_same_family",
        "rubber_stamper",
        "nitpicker",
    )

    # Independent calibration cohort (disjoint RNG stream & items).
    cal_rng = _derive_rng(seed, "peer_audit_calibration")
    cal_labels, _, cal_obs, _, _ = _generate_peer_audit_cohort(cal_rng, n_items, archetypes)

    # Held-out evaluation cohort (disjoint RNG stream & items).
    eval_rng = _derive_rng(seed, "peer_audit_eval")
    labels, dist, obs_by_arch, correlated_cohort_reports, correlated_cohort_preds = (
        _generate_peer_audit_cohort(eval_rng, n_items, archetypes)
    )

    # Fit reviewer profiles & frozen weights strictly on the calibration cohort.
    bts_sum: dict[str, float] = {a: 0.0 for a in archetypes}
    for i in range(n_items):
        r_vec = [cal_obs[a][i][0] for a in archetypes]
        p_vec = [cal_obs[a][i][2] for a in archetypes]
        scores = compute_bts_scores(r_vec, p_vec)
        for arch, sc in zip(archetypes, scores):
            bts_sum[arch] += sc

    reviewer_profiles: dict[str, dict[str, float]] = {}
    brier_raw_weights: dict[str, float] = {}
    bts_brier_raw_weights: dict[str, float] = {}

    for arch in archetypes:
        arch_probs = [t[1] for t in cal_obs[arch]]
        arch_reports = [t[0] for t in cal_obs[arch]]
        mean_brier = sum(compute_brier_score(p, y) for p, y in zip(arch_probs, cal_labels)) / n_items
        ece = compute_ece(arch_probs, cal_labels, n_bins=10)
        mean_bts = bts_sum[arch] / n_items
        acc = sum(1 for r, y in zip(arch_reports, cal_labels) if r == y) / n_items
        reviewer_profiles[arch] = {
            "accuracy": round(acc, 6),
            "brier": round(mean_brier, 6),
            "ece": round(ece, 6),
            "mean_bts": round(mean_bts, 6),
        }
        # Strictly proper Brier reliability weight relative to coin-flip (0.25).
        brier_edge = max(0.0, 0.25 - mean_brier)
        brier_raw_weights[arch] = brier_edge ** 2
        # BTS+Brier calibration weight: Brier reliability gated by positive BTS/calibration.
        bts_gate = 1.0 / (1.0 + math.exp(-mean_bts))
        ece_penalty = max(0.05, 1.0 - ece)
        bts_brier_raw_weights[arch] = (brier_edge ** 2) * bts_gate * (ece_penalty ** 2)

    def _normalize(weights: dict[str, float]) -> dict[str, float]:
        total = sum(weights.values())
        if total <= 0.0:
            uniform = 1.0 / len(weights)
            return {k: round(uniform, 6) for k in weights}
        return {k: round(v / total, 6) for k, v in weights.items()}

    brier_weights = _normalize(brier_raw_weights)
    bts_brier_weights = _normalize(bts_brier_raw_weights)

    # All four modes evaluated on identical held-out reviewer observations.
    # Mode 1: unscored_majority (equal weight average of the 4 archetypes).
    maj_probs: list[float] = []
    maj_preds: list[int] = []
    for i in range(n_items):
        p = sum(obs_by_arch[a][i][1] for a in archetypes) / len(archetypes)
        maj_probs.append(p)
        maj_preds.append(1 if p >= 0.5 else 0)

    # Mode 2: raw_bts_vote (on the identical 4 archetypes).
    raw_bts_probs: list[float] = []
    raw_bts_preds: list[int] = []
    for i in range(n_items):
        vote_vec = [obs_by_arch[a][i][0] for a in archetypes]
        pred_vec = [obs_by_arch[a][i][2] for a in archetypes]
        prob_vec = [obs_by_arch[a][i][1] for a in archetypes]
        p, pred = _aggregate_raw_bts(vote_vec, pred_vec, prob_vec)
        raw_bts_probs.append(p)
        raw_bts_preds.append(pred)

    # Mode 3: brier_calibrated (frozen weights from calibration cohort).
    brier_probs: list[float] = []
    brier_preds: list[int] = []
    for i in range(n_items):
        p = sum(brier_weights[a] * obs_by_arch[a][i][1] for a in archetypes)
        brier_probs.append(min(1.0, max(0.0, p)))
        brier_preds.append(1 if p >= 0.5 else 0)

    # Mode 4: bts_brier_calibrated (frozen weights + abstention gating).
    bts_brier_probs: list[float] = []
    bts_brier_preds: list[int] = []
    for i in range(n_items):
        weighted_p = 0.0
        w_used = 0.0
        for arch in archetypes:
            w = bts_brier_weights[arch]
            if w < 0.08:
                continue
            weighted_p += w * obs_by_arch[arch][i][1]
            w_used += w
        if w_used <= 0.0:
            p = obs_by_arch["calibrated_cross_family"][i][1]
        else:
            p = weighted_p / w_used
        bts_brier_probs.append(min(1.0, max(0.0, p)))
        bts_brier_preds.append(1 if p >= 0.5 else 0)

    modes = {
        "unscored_majority": _classification_metrics(maj_preds, maj_probs, labels),
        "raw_bts_vote": _classification_metrics(raw_bts_preds, raw_bts_probs, labels),
        "brier_calibrated": _classification_metrics(brier_preds, brier_probs, labels),
        "bts_brier_calibrated": _classification_metrics(bts_brier_preds, bts_brier_probs, labels),
    }

    # Separate named scenario: 3 correlated same-family reviewers + 1 calibrated reviewer.
    corr_raw_bts_probs: list[float] = []
    corr_raw_bts_preds: list[int] = []
    for i in range(n_items):
        cal_r, cal_p, cal_pred = obs_by_arch["calibrated_cross_family"][i]
        vote_vec = correlated_cohort_reports[i] + [cal_r]
        pred_vec = correlated_cohort_preds[i] + [cal_pred]
        prob_vec = [0.22 if r == 0 else 0.78 for r in correlated_cohort_reports[i]] + [cal_p]
        p, pred = _aggregate_raw_bts(vote_vec, pred_vec, prob_vec)
        corr_raw_bts_probs.append(p)
        corr_raw_bts_preds.append(pred)
    correlated_raw_bts_scenario = _classification_metrics(
        corr_raw_bts_preds, corr_raw_bts_probs, labels
    )

    cal_w = bts_brier_weights["calibrated_cross_family"]
    rub_w = bts_brier_weights["rubber_stamper"]
    nit_w = bts_brier_weights["nitpicker"]

    correlated_breaks_raw = (
        correlated_raw_bts_scenario["f1"] < modes["bts_brier_calibrated"]["f1"]
        and correlated_raw_bts_scenario["accuracy"] < modes["bts_brier_calibrated"]["accuracy"]
    )
    rubber_suppressed = rub_w < cal_w and rub_w < 0.25
    nitpicker_suppressed = nit_w < cal_w and nit_w < 0.25
    superior_brier = (
        modes["bts_brier_calibrated"]["brier"] < modes["unscored_majority"]["brier"]
        and modes["bts_brier_calibrated"]["brier"] < modes["raw_bts_vote"]["brier"]
    )
    superior_ece = (
        modes["bts_brier_calibrated"]["ece"] < modes["unscored_majority"]["ece"]
        and modes["bts_brier_calibrated"]["ece"] < modes["raw_bts_vote"]["ece"]
    )
    superior_f1 = (
        modes["bts_brier_calibrated"]["f1"] > modes["unscored_majority"]["f1"]
        and modes["bts_brier_calibrated"]["f1"] > modes["raw_bts_vote"]["f1"]
    )

    passed = bool(
        correlated_breaks_raw
        and rubber_suppressed
        and nitpicker_suppressed
        and superior_brier
        and superior_ece
        and superior_f1
    )

    return {
        "seed": seed,
        "n_items": n_items,
        "calibration_cohort_size": n_items,
        "defect_distribution": dist,
        "reviewer_profiles": reviewer_profiles,
        "brier_weights": brier_weights,
        "reviewer_weights": bts_brier_weights,
        "modes": modes,
        "correlated_raw_bts_scenario": correlated_raw_bts_scenario,
        "correlated_same_family_breaks_raw_bts": correlated_breaks_raw,
        "rubber_stamper_suppressed": rubber_suppressed,
        "nitpicker_suppressed": nitpicker_suppressed,
        "passed": passed,
    }


# ---------------------------------------------------------------------------
# 8. Arena Runner, Self-Test & CLI
# ---------------------------------------------------------------------------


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


# ===========================================================================
# Epic L-3: Calibrated Multi-File Coding Topology Arena (#477)
# ===========================================================================

import ast
import os
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap

L3_SCHEMA_VERSION = "3.0"
CALIBRATION_BAND_LOW = 0.25
CALIBRATION_BAND_HIGH = 0.65
MIN_CALIBRATION_TASKS_PER_REGIME = 8
L3_LIVE_TOPOLOGIES: tuple[str, ...] = (
    "strong_single_agent",
    "matched_budget_best_of_n",
    "fractalpus_4tier",
    "debate_crossover",
    "flat_peer_guild",
)

_L3_R1_DOMAIN_MODULES: tuple[str, ...] = (
    "rle",
    "intervals",
    "stream",
    "ratelimit",
    "schema",
    "depgraph",
    "rules",
)

_L3_R2_BUG_POOL: tuple[str, ...] = (
    "models_snapshot_shallow",
    "ledger_debit_sign",
    "validator_limit_off_by_one",
    "validator_ignores_reserved",
    "cache_ignores_version",
    "engine_batch_no_rollback",
)

_L3_R3_EDGE_CASES: tuple[str, ...] = (
    "null_vs_zero_coercion",
    "tie_break_stability",
    "boundary_inclusive_exclusive",
    "stale_cache_invalidation",
    "duplicate_id_idempotency",
    "partial_failure_rollback",
)

_L3_FORBIDDEN_MODULES: frozenset[str] = frozenset({
    "subprocess",
    "importlib",
    "ctypes",
    "socket",
    "shutil",
    "urllib",
    "http",
    "multiprocessing",
    "signal",
    "builtins",
    "pty",
    "commands",
    "resource",
    "posix",
    "nt",
})

_L3_FORBIDDEN_OS_ATTRS: frozenset[str] = frozenset({
    "system",
    "popen",
    "execv",
    "execve",
    "execl",
    "execle",
    "execlp",
    "execlpe",
    "execvp",
    "execvpe",
    "spawnl",
    "spawnle",
    "spawnlp",
    "spawnlpe",
    "spawnv",
    "spawnve",
    "spawnvp",
    "spawnvpe",
    "fork",
    "kill",
    "remove",
    "unlink",
    "rmdir",
    "startfile",
})

_L3_FORBIDDEN_CALL_NAMES: frozenset[str] = frozenset({
    "eval",
    "exec",
    "compile",
    "__import__",
})

_L3_REQUIRED_EVAL_KEYS: tuple[str, ...] = (
    "passed",
    "score",
    "tests_passed",
    "tests_total",
    "ast_ok",
    "failure_reason",
    "submission_sha256",
)


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _canonical_json_sha256(obj: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(obj)).hexdigest()


def _require_difficulty(difficulty: Any) -> int:
    if isinstance(difficulty, bool) or not isinstance(difficulty, int):
        raise ValueError("difficulty must be an integer in 1..5")
    if difficulty < 1 or difficulty > 5:
        raise ValueError(f"difficulty must be in 1..5, got {difficulty}")
    return difficulty


def _extract_module_constant(source: str, name: str) -> Any:
    """Safely extract a literal module-level assignment from starter Python code."""
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return ast.literal_eval(node.value)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == name and node.value is not None:
                return ast.literal_eval(node.value)
    raise ValueError(f"Constant {name!r} not found in starter source")


# ---------------------------------------------------------------------------
# L-3 R1 (Embarrassingly Parallel) Generators
# ---------------------------------------------------------------------------


def _r1_contracts_source() -> str:
    return textwrap.dedent('''\
        """Shared contracts for R1 parallel domain modules."""

        from __future__ import annotations

        from dataclasses import dataclass
        from typing import Any, Iterable


        @dataclass
        class ModuleResult:
            module: str
            ok: bool
            output: Any
            error: str | None = None


        def validate_payload(payload: dict[str, Any], required_keys: Iterable[str]) -> str | None:
            if not isinstance(payload, dict):
                return "payload must be a dict"
            for key in required_keys:
                if key not in payload:
                    return f"missing key: {key}"
            return None
    ''')


_R1_MODULE_DOCS: dict[str, str] = {
    "rle": (
        "R1 domain module: rle.\n\n"
        "Contract:\n"
        "- Input payload: {'op': 'encode' | 'decode', 'data': str | list[[str, int]]}\n"
        "- Output: ModuleResult(module='rle', ok=bool, output=..., error=str | None)\n"
        "- 'encode': returns list[[char, count]] run-length pairs with each run capped at MAX_RUN ('' -> []).\n"
        "- 'decode': returns decoded str; fails (ok=False) if any count < 0 or count > MAX_RUN.\n"
        "- Returns ok=False on missing keys, unknown op, or malformed data."
    ),
    "intervals": (
        "R1 domain module: intervals.\n\n"
        "Contract:\n"
        "- Input payload: {'intervals': list[[int, int]]}\n"
        "- Output: ModuleResult(module='intervals', ok=bool, output=list[[int, int]] | None, error=str | None)\n"
        "- Sorts and merges overlapping or nearby intervals where next_start <= cur_end + GAP_TOLERANCE ([] -> []).\n"
        "- Returns ok=False on missing keys or inverted intervals (start > end)."
    ),
    "stream": (
        "R1 domain module: stream.\n\n"
        "Contract:\n"
        "- Input payload: {'tokens': list[str]}\n"
        "- Output: ModuleResult(module='stream', ok=bool, output=list[str] | None, error=str | None)\n"
        "- Strips whitespace, drops empty tokens, lowercases when CASE_FOLD is True, and deduplicates preserving first-seen order.\n"
        "- Returns ok=False on missing keys."
    ),
    "ratelimit": (
        "R1 domain module: ratelimit.\n\n"
        "Contract:\n"
        "- Input payload: {'timestamps': list[float]}\n"
        "- Output: ModuleResult(module='ratelimit', ok=bool, output={'allowed': list[bool], 'remaining': float} | None, error=str | None)\n"
        "- Token-bucket limiter starting at CAPACITY tokens and refilling at REFILL_PER_SEC per elapsed second (clamped to CAPACITY, dt >= 0).\n"
        "- Each timestamp consumes 1 token if available (True), else False; 'remaining' is rounded to 6 decimals.\n"
        "- Returns ok=False on missing keys."
    ),
    "schema": (
        "R1 domain module: schema.\n\n"
        "Contract:\n"
        "- Input payload: {'data': dict, 'schema': dict[str, str]} (types: 'int', 'float', 'bool', 'str')\n"
        "- Output: ModuleResult(module='schema', ok=bool, output=dict | None, error=str | None)\n"
        "- Coerces fields in schema ('bool' accepts bool or 'true'/'1'/'yes'/'false'/'0'/'no'; 'int'/'float' reject bool).\n"
        "- When STRICT_EXTRA is True, extra keys in data not in schema return ok=False; otherwise they are ignored.\n"
        "- Returns ok=False on non-dict inputs, missing fields, unsupported types, or coercion errors."
    ),
    "depgraph": (
        "R1 domain module: depgraph.\n\n"
        "Contract:\n"
        "- Input payload: {'deps': dict[str, list[str]]} mapping each node to its prerequisite nodes\n"
        "- Output: ModuleResult(module='depgraph', ok=bool, output=list[str] | None, error=str | None)\n"
        "- Returns lexicographically smallest topological order including all nodes (dependencies before dependents).\n"
        "- Returns ok=False on missing keys or dependency cycles."
    ),
    "rules": (
        "R1 domain module: rules.\n\n"
        "Contract:\n"
        "- Input payload: {'facts': dict[str, Any], 'rules': list[{'id': str, 'field': str, 'op': str, 'value': Any, 'weight': int}]}\n"
        "- Output: ModuleResult(module='rules', ok=bool, output={'score': int, 'matched': list[str], 'passed': bool} | None, error=str | None)\n"
        "- Supported ops: 'eq', 'gt', 'gte', 'lt', 'in' (missing fact does not match).\n"
        "- Sums matched rule weights and records matched ids in order; passed is (score >= THRESHOLD).\n"
        "- Returns ok=False on missing keys, unsupported op, or malformed rules."
    ),
}


def _r1_module_starter(name: str, params: dict[str, Any]) -> str:
    doc = _R1_MODULE_DOCS.get(name, f"R1 domain module: {name}.")
    header_lines = [f'"""{doc}"""', "", "from __future__ import annotations", "", "from typing import Any", "", "from contracts import ModuleResult, validate_payload", ""]
    for k, v in sorted(params.items()):
        header_lines.append(f"{k} = {v!r}")
    if params:
        header_lines.append("")
    header_lines.extend([
        "def process(payload: dict[str, Any]) -> ModuleResult:",
        f'    """Process a payload for the {name} module and return a ModuleResult."""',
        f'    raise NotImplementedError("implement {name}.process")',
        "",
    ])
    return "\n".join(header_lines)


def _r1_module_reference(name: str, params: dict[str, Any]) -> str:
    if name == "rle":
        max_run = int(params["MAX_RUN"])
        return textwrap.dedent(f'''\
            """R1 domain module: rle."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            MAX_RUN = {max_run!r}


            def _encode(text: str) -> list[list[Any]]:
                if not text:
                    return []
                runs: list[list[Any]] = []
                cur = text[0]
                count = 1
                for ch in text[1:]:
                    if ch == cur and count < MAX_RUN:
                        count += 1
                    else:
                        runs.append([cur, count])
                        cur = ch
                        count = 1
                runs.append([cur, count])
                return runs


            def _decode(runs: list[Any]) -> str:
                out: list[str] = []
                for item in runs:
                    ch, count = item[0], int(item[1])
                    if count < 0 or count > MAX_RUN:
                        raise ValueError(f"invalid run length: {{count}}")
                    out.append(ch * count)
                return "".join(out)


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("op", "data"))
                if err is not None:
                    return ModuleResult(module="rle", ok=False, output=None, error=err)
                op = payload["op"]
                data = payload["data"]
                try:
                    if op == "encode":
                        return ModuleResult(module="rle", ok=True, output=_encode(str(data)))
                    if op == "decode":
                        return ModuleResult(module="rle", ok=True, output=_decode(list(data)))
                    return ModuleResult(module="rle", ok=False, output=None, error=f"unknown op: {{op}}")
                except (TypeError, ValueError, IndexError) as exc:
                    return ModuleResult(module="rle", ok=False, output=None, error=str(exc))
        ''')
    if name == "intervals":
        gap_tol = int(params["GAP_TOLERANCE"])
        return textwrap.dedent(f'''\
            """R1 domain module: intervals."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            GAP_TOLERANCE = {gap_tol!r}


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("intervals",))
                if err is not None:
                    return ModuleResult(module="intervals", ok=False, output=None, error=err)
                raw = payload["intervals"]
                if not raw:
                    return ModuleResult(module="intervals", ok=True, output=[])
                parsed = sorted((int(a), int(b)) for a, b in raw)
                for a, b in parsed:
                    if a > b:
                        return ModuleResult(module="intervals", ok=False, output=None, error="inverted interval")
                merged: list[list[int]] = [[parsed[0][0], parsed[0][1]]]
                for start, end in parsed[1:]:
                    if start <= merged[-1][1] + GAP_TOLERANCE:
                        if end > merged[-1][1]:
                            merged[-1][1] = end
                    else:
                        merged.append([start, end])
                return ModuleResult(module="intervals", ok=True, output=merged)
        ''')
    if name == "stream":
        case_fold = bool(params["CASE_FOLD"])
        return textwrap.dedent(f'''\
            """R1 domain module: stream."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            CASE_FOLD = {case_fold!r}


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("tokens",))
                if err is not None:
                    return ModuleResult(module="stream", ok=False, output=None, error=err)
                seen: set[str] = set()
                out: list[str] = []
                for tok in payload["tokens"]:
                    norm = str(tok).strip()
                    if CASE_FOLD:
                        norm = norm.lower()
                    if not norm:
                        continue
                    if norm not in seen:
                        seen.add(norm)
                        out.append(norm)
                return ModuleResult(module="stream", ok=True, output=out)
        ''')
    if name == "ratelimit":
        capacity = int(params["CAPACITY"])
        refill = float(params["REFILL_PER_SEC"])
        return textwrap.dedent(f'''\
            """R1 domain module: ratelimit."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            CAPACITY = {capacity!r}
            REFILL_PER_SEC = {refill!r}


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("timestamps",))
                if err is not None:
                    return ModuleResult(module="ratelimit", ok=False, output=None, error=err)
                tokens = float(CAPACITY)
                last_t: float | None = None
                allowed: list[bool] = []
                for raw_t in payload["timestamps"]:
                    t = float(raw_t)
                    if last_t is not None:
                        dt = max(0.0, t - last_t)
                        tokens = min(float(CAPACITY), tokens + dt * float(REFILL_PER_SEC))
                    last_t = t
                    if tokens >= 1.0 - 1e-9:
                        tokens -= 1.0
                        if tokens < 0.0:
                            tokens = 0.0
                        allowed.append(True)
                    else:
                        allowed.append(False)
                return ModuleResult(
                    module="ratelimit",
                    ok=True,
                    output={{"allowed": allowed, "remaining": round(tokens, 6)}},
                )
        ''')
    if name == "schema":
        strict_extra = bool(params["STRICT_EXTRA"])
        return textwrap.dedent(f'''\
            """R1 domain module: schema."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            STRICT_EXTRA = {strict_extra!r}


            def _coerce(value: Any, typ: str) -> Any:
                if typ == "bool":
                    if isinstance(value, bool):
                        return value
                    if isinstance(value, str):
                        low = value.strip().lower()
                        if low in ("true", "1", "yes"):
                            return True
                        if low in ("false", "0", "no"):
                            return False
                    raise ValueError(f"cannot coerce {{value!r}} to bool")
                if typ == "int":
                    if isinstance(value, bool):
                        raise ValueError("bool is not int")
                    return int(value)
                if typ == "float":
                    if isinstance(value, bool):
                        raise ValueError("bool is not float")
                    return float(value)
                if typ == "str":
                    return str(value)
                raise ValueError(f"unsupported type: {{typ}}")


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("data", "schema"))
                if err is not None:
                    return ModuleResult(module="schema", ok=False, output=None, error=err)
                data = payload["data"]
                schema = payload["schema"]
                if not isinstance(data, dict) or not isinstance(schema, dict):
                    return ModuleResult(module="schema", ok=False, output=None, error="data and schema must be dicts")
                if STRICT_EXTRA:
                    extras = sorted(set(data.keys()) - set(schema.keys()))
                    if extras:
                        return ModuleResult(module="schema", ok=False, output=None, error=f"extra keys: {{extras}}")
                out: dict[str, Any] = {{}}
                try:
                    for key, typ in schema.items():
                        if key not in data:
                            return ModuleResult(module="schema", ok=False, output=None, error=f"missing field: {{key}}")
                        out[key] = _coerce(data[key], str(typ))
                except (TypeError, ValueError) as exc:
                    return ModuleResult(module="schema", ok=False, output=None, error=str(exc))
                return ModuleResult(module="schema", ok=True, output=out)
        ''')
    if name == "depgraph":
        return textwrap.dedent('''\
            """R1 domain module: depgraph."""

            from __future__ import annotations

            import heapq
            from typing import Any

            from contracts import ModuleResult, validate_payload


            def topo_sort(deps: dict[str, list[str]]) -> list[str]:
                nodes = set(deps.keys())
                for dep_list in deps.values():
                    nodes.update(dep_list)
                indeg: dict[str, int] = {n: 0 for n in nodes}
                adj: dict[str, list[str]] = {n: [] for n in nodes}
                for node, dep_list in deps.items():
                    for d in set(dep_list):
                        adj[d].append(node)
                        indeg[node] += 1
                heap = [n for n, deg in indeg.items() if deg == 0]
                heapq.heapify(heap)
                order: list[str] = []
                while heap:
                    cur = heapq.heappop(heap)
                    order.append(cur)
                    for nxt in adj[cur]:
                        indeg[nxt] -= 1
                        if indeg[nxt] == 0:
                            heapq.heappush(heap, nxt)
                if len(order) != len(nodes):
                    raise ValueError("cycle detected in dependency graph")
                return order


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("deps",))
                if err is not None:
                    return ModuleResult(module="depgraph", ok=False, output=None, error=err)
                try:
                    order = topo_sort(payload["deps"])
                except ValueError as exc:
                    return ModuleResult(module="depgraph", ok=False, output=None, error=str(exc))
                return ModuleResult(module="depgraph", ok=True, output=order)
        ''')
    if name == "rules":
        threshold = int(params["THRESHOLD"])
        return textwrap.dedent(f'''\
            """R1 domain module: rules."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            THRESHOLD = {threshold!r}


            def _matches(facts: dict[str, Any], cond: dict[str, Any]) -> bool:
                field = cond["field"]
                op = cond["op"]
                val = cond["value"]
                if field not in facts:
                    return False
                fval = facts[field]
                if op == "eq":
                    return fval == val
                if op == "gt":
                    return fval > val
                if op == "gte":
                    return fval >= val
                if op == "lt":
                    return fval < val
                if op == "in":
                    return fval in val
                raise ValueError(f"unsupported op: {{op}}")


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("facts", "rules"))
                if err is not None:
                    return ModuleResult(module="rules", ok=False, output=None, error=err)
                facts = payload["facts"]
                score = 0
                matched: list[str] = []
                try:
                    for rule in payload["rules"]:
                        if _matches(facts, rule):
                            score += int(rule["weight"])
                            matched.append(str(rule["id"]))
                except (KeyError, TypeError, ValueError) as exc:
                    return ModuleResult(module="rules", ok=False, output=None, error=str(exc))
                return ModuleResult(
                    module="rules",
                    ok=True,
                    output={{"score": score, "matched": matched, "passed": score >= THRESHOLD}},
                )
        ''')
    raise ValueError(f"Unknown R1 module: {name!r}")


def _r1_registry_starter(selected: list[str]) -> str:
    imports = "\n".join(f"import mod_{name}" for name in selected)
    names_tuple = ", ".join(repr(n) for n in selected)
    tuple_expr = f"({names_tuple},)" if len(selected) == 1 else f"({names_tuple})"
    return (
        '"""R1 pipeline registry.\n\n'
        "REGISTERED_MODULES lists all enabled module names; each name maps to mod_<name>.process.\n"
        "run_pipeline(payloads) dispatches each {name: payload} entry to its registered processor,\n"
        "raises KeyError for unknown module names, and returns {name: ModuleResult}.\n"
        '"""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Any\n\n"
        "from contracts import ModuleResult\n"
        f"{imports}\n\n"
        f"REGISTERED_MODULES: tuple[str, ...] = {tuple_expr}\n\n\n"
        "def run_pipeline(payloads: dict[str, dict[str, Any]]) -> dict[str, ModuleResult]:\n"
        '    """Dispatch each module payload to its registered mod_<name>.process and return {name: ModuleResult}."""\n'
        '    raise NotImplementedError("implement registry.run_pipeline")\n'
    )


def _r1_registry_reference(selected: list[str]) -> str:
    imports = "\n".join(f"import mod_{name}" for name in selected)
    names_tuple = ", ".join(repr(n) for n in selected)
    tuple_expr = f"({names_tuple},)" if len(selected) == 1 else f"({names_tuple})"
    dispatch = "\n".join(f"    {n!r}: mod_{n}.process," for n in selected)
    return (
        '"""R1 pipeline registry."""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Any\n\n"
        "from contracts import ModuleResult\n"
        f"{imports}\n\n"
        f"REGISTERED_MODULES: tuple[str, ...] = {tuple_expr}\n\n"
        "_DISPATCH = {\n"
        f"{dispatch}\n"
        "}\n\n\n"
        "def run_pipeline(payloads: dict[str, dict[str, Any]]) -> dict[str, ModuleResult]:\n"
        "    results: dict[str, ModuleResult] = {}\n"
        "    for name, payload in payloads.items():\n"
        "        if name not in _DISPATCH:\n"
        '            raise KeyError(f"unknown module: {name}")\n'
        "        results[name] = _DISPATCH[name](payload)\n"
        "    return results\n"
    )


def _r1_oracle_tests(selected: list[str], params_by_mod: dict[str, dict[str, Any]]) -> str:
    lines = [
        "import unittest",
        "from contracts import ModuleResult",
        "import registry",
    ]
    for name in selected:
        lines.append(f"import mod_{name}")
    lines.extend([
        "",
        "class TestR1ParallelSuite(unittest.TestCase):",
        f"    def test_registry_modules(self):",
        f"        self.assertEqual(tuple(registry.REGISTERED_MODULES), {tuple(selected)!r})",
        "",
    ])
    pipeline_payloads: dict[str, Any] = {}
    if "rle" in selected:
        mr = int(params_by_mod["rle"]["MAX_RUN"])
        sample = "a" * (mr + 2) + "bb"
        expected_enc = [["a", mr], ["a", 2], ["b", 2]]
        pipeline_payloads["rle"] = {"op": "encode", "data": sample}
        lines.extend([
            "    def test_rle_roundtrip_and_max_run(self):",
            f"        res = mod_rle.process({{'op': 'encode', 'data': {sample!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output, {expected_enc!r})",
            "        dec = mod_rle.process({'op': 'decode', 'data': res.output})",
            "        self.assertTrue(dec.ok)",
            f"        self.assertEqual(dec.output, {sample!r})",
            "",
        ])
    if "intervals" in selected:
        gt = int(params_by_mod["intervals"]["GAP_TOLERANCE"])
        raw = [[1, 3], [3 + gt, 6], [3 + gt + 5, 10], [10, 12]]
        expected = [[1, 6], [3 + gt + 5, 12]]
        pipeline_payloads["intervals"] = {"intervals": raw}
        lines.extend([
            "    def test_intervals_merge(self):",
            f"        res = mod_intervals.process({{'intervals': {raw!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output, {expected!r})",
            "",
        ])
    if "stream" in selected:
        cf = bool(params_by_mod["stream"]["CASE_FOLD"])
        toks = [" Alpha ", "alpha", "Beta", "", "ALPHA", "beta "]
        expected = ["alpha", "beta"] if cf else ["Alpha", "alpha", "Beta", "ALPHA", "beta"]
        pipeline_payloads["stream"] = {"tokens": toks}
        lines.extend([
            "    def test_stream_dedup(self):",
            f"        res = mod_stream.process({{'tokens': {toks!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output, {expected!r})",
            "",
        ])
    if "ratelimit" in selected:
        cap = int(params_by_mod["ratelimit"]["CAPACITY"])
        refill = float(params_by_mod["ratelimit"]["REFILL_PER_SEC"])
        ts = [0.0] * (cap + 1) + [1.0 / refill]
        expected_allowed = [True] * cap + [False, True]
        pipeline_payloads["ratelimit"] = {"timestamps": ts}
        lines.extend([
            "    def test_ratelimit_bucket(self):",
            f"        res = mod_ratelimit.process({{'timestamps': {ts!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output['allowed'], {expected_allowed!r})",
            "",
        ])
    if "schema" in selected:
        strict = bool(params_by_mod["schema"]["STRICT_EXTRA"])
        pipeline_payloads["schema"] = {
            "data": {"id": "7", "score": "3.5", "ok": "true"},
            "schema": {"id": "int", "score": "float", "ok": "bool"},
        }
        lines.extend([
            "    def test_schema_coerce_and_strict(self):",
            "        res = mod_schema.process({'data': {'id': '7', 'score': '3.5', 'ok': 'true'}, 'schema': {'id': 'int', 'score': 'float', 'ok': 'bool'}})",
            "        self.assertTrue(res.ok)",
            "        self.assertEqual(res.output, {'id': 7, 'score': 3.5, 'ok': True})",
            "        extra = mod_schema.process({'data': {'id': '1', 'x': 9}, 'schema': {'id': 'int'}})",
            f"        self.assertEqual(extra.ok, {not strict!r})",
            "",
        ])
    if "depgraph" in selected:
        deps = {"c": ["b", "a"], "b": ["a"], "a": [], "d": []}
        pipeline_payloads["depgraph"] = {"deps": deps}
        lines.extend([
            "    def test_depgraph_topo_and_cycle(self):",
            f"        res = mod_depgraph.process({{'deps': {deps!r}}})",
            "        self.assertTrue(res.ok)",
            "        self.assertEqual(res.output, ['a', 'b', 'c', 'd'])",
            "        cyc = mod_depgraph.process({'deps': {'a': ['b'], 'b': ['a']}})",
            "        self.assertFalse(cyc.ok)",
            "",
        ])
    if "rules" in selected:
        th = int(params_by_mod["rules"]["THRESHOLD"])
        rules_list = [
            {"id": "r1", "field": "tier", "op": "eq", "value": "gold", "weight": th - 1},
            {"id": "r2", "field": "age", "op": "gte", "value": 10, "weight": 2},
            {"id": "r3", "field": "flag", "op": "eq", "value": True, "weight": 5},
        ]
        pipeline_payloads["rules"] = {"facts": {"tier": "gold", "age": 10, "flag": False}, "rules": rules_list}
        lines.extend([
            "    def test_rules_eval(self):",
            f"        res = mod_rules.process({{'facts': {{'tier': 'gold', 'age': 10, 'flag': False}}, 'rules': {rules_list!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output, {{'score': {th + 1}, 'matched': ['r1', 'r2'], 'passed': True}})",
            "",
        ])
    lines.extend([
        "    def test_run_pipeline_all(self):",
        f"        res = registry.run_pipeline({pipeline_payloads!r})",
        f"        self.assertEqual(set(res.keys()), {set(selected)!r})",
        "        for name, item in res.items():",
        "            self.assertIsInstance(item, ModuleResult)",
        "            self.assertTrue(item.ok, f'{name} failed: {item.error}')",
        "",
        "if __name__ == '__main__':",
        "    unittest.main()",
        "",
    ])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# L-3 R1 difficulty=5 (Strict Edge-Case 7-Module Suite)
# ---------------------------------------------------------------------------

_R1_MODULE_DOCS_D5: dict[str, str] = {
    "rle": (
        "R1 domain module: rle.\n\n"
        "Contract:\n"
        "- Input payload: {'op': 'encode' | 'decode', 'data': str | list[[str, int]]}\n"
        "- Output: ModuleResult(module='rle', ok=bool, output=..., error=str | None)\n"
        "- 'encode': requires isinstance(data, str); returns list[[char, count]] run-length pairs with each run\n"
        "  capped at MAX_RUN ('' -> []). Digits, backslashes, and arbitrary characters are encoded literally.\n"
        "- 'decode': requires data to be a list of [single_char_str, int] pairs ('' decoded from []);\n"
        "  fails (ok=False) if any element is not a 2-item list/tuple, char is not a len-1 str, count is a bool\n"
        "  or not an int, count <= 0, or count > MAX_RUN.\n"
        "- Returns ok=False on missing keys, unknown op, or malformed data."
    ),
    "intervals": (
        "R1 domain module: intervals.\n\n"
        "Contract:\n"
        "- Input payload: {'intervals': list[[int, int]]}\n"
        "- Output: ModuleResult(module='intervals', ok=bool, output=list[[int, int]] | None, error=str | None)\n"
        "- Requires 'intervals' to be a list/tuple of 2-item [start, end] pairs where both endpoints are int (not bool).\n"
        "- Supports negative coordinates, unsorted input, duplicates, and chained merging.\n"
        "- Sorts and merges overlapping or nearby intervals where next_start <= cur_end + GAP_TOLERANCE ([] -> []).\n"
        "- A gap of GAP_TOLERANCE + 1 MUST remain separate.\n"
        "- Returns ok=False on missing keys, malformed items, bool endpoints, or inverted intervals (start > end)."
    ),
    "stream": (
        "R1 domain module: stream.\n\n"
        "Contract:\n"
        "- Input payload: {'tokens': list[str]}\n"
        "- Output: ModuleResult(module='stream', ok=bool, output=list[str] | None, error=str | None)\n"
        "- Requires 'tokens' to be a list/tuple where every element is strictly a str (rejects non-str with ok=False).\n"
        "- Strips leading/trailing whitespace and drops empty/whitespace-only tokens.\n"
        "- Deduplicates preserving first-seen order. When CASE_FOLD is True, comparison is case-insensitive\n"
        "  but the FIRST-SEEN original casing (after strip) MUST be preserved in the output.\n"
        "- When CASE_FOLD is False, deduplication is case-sensitive.\n"
        "- Returns ok=False on missing keys or non-str tokens."
    ),
    "ratelimit": (
        "R1 domain module: ratelimit.\n\n"
        "Contract:\n"
        "- Input payload: {'timestamps': list[float]}\n"
        "- Output: ModuleResult(module='ratelimit', ok=bool, output={'allowed': list[bool], 'remaining': float} | None, error=str | None)\n"
        "- Requires 'timestamps' to be a list/tuple of non-bool finite int/float values in non-decreasing order.\n"
        "- Rejects non-monotonic (decreasing) timestamps, bool values, or NaN/Inf with ok=False.\n"
        "- Empty timestamps -> {'allowed': [], 'remaining': float(CAPACITY)}.\n"
        "- Token-bucket limiter starting at CAPACITY tokens and refilling at REFILL_PER_SEC per elapsed second\n"
        "  (clamped to [0.0, CAPACITY]). Each timestamp consumes 1.0 token if tokens >= 1.0 - 1e-9 (True),\n"
        "  clamping remaining at >= 0.0, else False. 'remaining' is rounded to 6 decimals."
    ),
    "schema": (
        "R1 domain module: schema.\n\n"
        "Contract:\n"
        "- Input payload: {'data': dict, 'schema': dict[str, str]} (types: 'int', 'float', 'bool', 'str')\n"
        "- Output: ModuleResult(module='schema', ok=bool, output=dict | None, error=str | None)\n"
        "- Coerces fields in schema:\n"
        "  * 'bool': accepts bool or string 'true'/'1'/'yes'/'false'/'0'/'no' (stripped, case-insensitive); rejects int/None/other.\n"
        "  * 'int': rejects bool and None; rejects float with fractional part (e.g. 3.7) and non-integer strings.\n"
        "  * 'float': rejects bool, None, NaN, and Inf.\n"
        "  * 'str': rejects None; otherwise converts to str.\n"
        "- Missing schema key or None value for a schema field returns ok=False.\n"
        "- When STRICT_EXTRA is True, extra keys in data not in schema return ok=False; otherwise ignored.\n"
        "- Returns ok=False on non-dict inputs, missing fields, unsupported types, or coercion errors."
    ),
    "depgraph": (
        "R1 domain module: depgraph.\n\n"
        "Contract:\n"
        "- Input payload: {'deps': dict[str, list[str]]} mapping each node to its prerequisite nodes.\n"
        "- Output: ModuleResult(module='depgraph', ok=bool, output=list[str] | None, error=str | None)\n"
        "- Requires 'deps' to be a dict mapping str nodes to list/tuple of str prerequisite names.\n"
        "- Includes implicit nodes that appear only as prerequisites; ignores duplicate edges for the same pair.\n"
        "- Empty graph {} -> [].\n"
        "- Returns lexicographically smallest topological order (Kahn's algorithm with min-heap, dependencies before dependents).\n"
        "- Returns ok=False on missing keys, malformed deps, self-loops (a -> a), or dependency cycles."
    ),
    "rules": (
        "R1 domain module: rules.\n\n"
        "Contract:\n"
        "- Input payload: {'facts': dict[str, Any], 'rules': list[{'id': str, 'field': str, 'op': str, 'value': Any, 'weight': int}]}\n"
        "- Output: ModuleResult(module='rules', ok=bool, output={'score': int, 'matched': list[str], 'passed': bool} | None, error=str | None)\n"
        "- Supported ops: 'eq', 'gt', 'gte', 'lt', 'in' (missing fact does not match).\n"
        "- Strict bool-vs-number separation: for 'eq', 'gt', 'gte', 'lt', a bool fact never matches a non-bool\n"
        "  value (and vice versa); e.g. True does NOT equal 1 and is NOT >= 1.\n"
        "- Each rule 'weight' must be an int (not bool); reject bool/non-int weights and unsupported ops with ok=False.\n"
        "- Sums matched rule weights; 'matched' MUST contain matched rule ids sorted lexicographically.\n"
        "- 'passed' is (score >= THRESHOLD)."
    ),
}


def _r1_module_starter_d5(name: str, params: dict[str, Any]) -> str:
    doc = _R1_MODULE_DOCS_D5.get(name, f"R1 domain module: {name}.")
    header_lines = [
        f'"""{doc}"""',
        "",
        "from __future__ import annotations",
        "",
        "from typing import Any",
        "",
        "from contracts import ModuleResult, validate_payload",
        "",
    ]
    for k, v in sorted(params.items()):
        header_lines.append(f"{k} = {v!r}")
    if params:
        header_lines.append("")
    header_lines.extend([
        "def process(payload: dict[str, Any]) -> ModuleResult:",
        f'    """Process a payload for the {name} module and return a ModuleResult."""',
        f'    raise NotImplementedError("implement {name}.process")',
        "",
    ])
    return "\n".join(header_lines)


def _r1_module_reference_d5(name: str, params: dict[str, Any]) -> str:
    if name == "rle":
        max_run = int(params["MAX_RUN"])
        return textwrap.dedent(f'''\
            """R1 domain module: rle (difficulty=5)."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            MAX_RUN = {max_run!r}


            def _encode(text: Any) -> list[list[Any]]:
                if not isinstance(text, str):
                    raise TypeError("encode data must be a str")
                if not text:
                    return []
                runs: list[list[Any]] = []
                cur = text[0]
                count = 1
                for ch in text[1:]:
                    if ch == cur and count < MAX_RUN:
                        count += 1
                    else:
                        runs.append([cur, count])
                        cur = ch
                        count = 1
                runs.append([cur, count])
                return runs


            def _decode(runs: Any) -> str:
                if not isinstance(runs, (list, tuple)):
                    raise TypeError("decode data must be a list of [char, count] pairs")
                out: list[str] = []
                for item in runs:
                    if not isinstance(item, (list, tuple)) or len(item) != 2:
                        raise ValueError("each run item must be a [char, count] pair")
                    ch, count = item
                    if not isinstance(ch, str) or len(ch) != 1:
                        raise ValueError("run char must be a length-1 string")
                    if isinstance(count, bool) or not isinstance(count, int):
                        raise ValueError("run count must be an int (not bool)")
                    if count <= 0 or count > MAX_RUN:
                        raise ValueError(f"invalid run length: {{count}}")
                    out.append(ch * count)
                return "".join(out)


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("op", "data"))
                if err is not None:
                    return ModuleResult(module="rle", ok=False, output=None, error=err)
                op = payload["op"]
                data = payload["data"]
                try:
                    if op == "encode":
                        return ModuleResult(module="rle", ok=True, output=_encode(data))
                    if op == "decode":
                        return ModuleResult(module="rle", ok=True, output=_decode(data))
                    return ModuleResult(module="rle", ok=False, output=None, error=f"unknown op: {{op}}")
                except (TypeError, ValueError, IndexError) as exc:
                    return ModuleResult(module="rle", ok=False, output=None, error=str(exc))
        ''')
    if name == "intervals":
        gap_tol = int(params["GAP_TOLERANCE"])
        return textwrap.dedent(f'''\
            """R1 domain module: intervals (difficulty=5)."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            GAP_TOLERANCE = {gap_tol!r}


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("intervals",))
                if err is not None:
                    return ModuleResult(module="intervals", ok=False, output=None, error=err)
                raw = payload["intervals"]
                if not isinstance(raw, (list, tuple)):
                    return ModuleResult(module="intervals", ok=False, output=None, error="intervals must be a list")
                if not raw:
                    return ModuleResult(module="intervals", ok=True, output=[])
                parsed: list[tuple[int, int]] = []
                for item in raw:
                    if not isinstance(item, (list, tuple)) or len(item) != 2:
                        return ModuleResult(module="intervals", ok=False, output=None, error="each interval must be a pair")
                    a, b = item
                    if isinstance(a, bool) or isinstance(b, bool) or not isinstance(a, int) or not isinstance(b, int):
                        return ModuleResult(module="intervals", ok=False, output=None, error="interval endpoints must be ints")
                    if a > b:
                        return ModuleResult(module="intervals", ok=False, output=None, error="inverted interval")
                    parsed.append((a, b))
                parsed.sort()
                merged: list[list[int]] = [[parsed[0][0], parsed[0][1]]]
                for start, end in parsed[1:]:
                    if start <= merged[-1][1] + GAP_TOLERANCE:
                        if end > merged[-1][1]:
                            merged[-1][1] = end
                    else:
                        merged.append([start, end])
                return ModuleResult(module="intervals", ok=True, output=merged)
        ''')
    if name == "stream":
        case_fold = bool(params["CASE_FOLD"])
        return textwrap.dedent(f'''\
            """R1 domain module: stream (difficulty=5)."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            CASE_FOLD = {case_fold!r}


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("tokens",))
                if err is not None:
                    return ModuleResult(module="stream", ok=False, output=None, error=err)
                tokens = payload["tokens"]
                if not isinstance(tokens, (list, tuple)):
                    return ModuleResult(module="stream", ok=False, output=None, error="tokens must be a list")
                seen: set[str] = set()
                out: list[str] = []
                for tok in tokens:
                    if not isinstance(tok, str):
                        return ModuleResult(module="stream", ok=False, output=None, error="each token must be a str")
                    cleaned = tok.strip()
                    if not cleaned:
                        continue
                    key = cleaned.lower() if CASE_FOLD else cleaned
                    if key not in seen:
                        seen.add(key)
                        out.append(cleaned)
                return ModuleResult(module="stream", ok=True, output=out)
        ''')
    if name == "ratelimit":
        capacity = int(params["CAPACITY"])
        refill = float(params["REFILL_PER_SEC"])
        return textwrap.dedent(f'''\
            """R1 domain module: ratelimit (difficulty=5)."""

            from __future__ import annotations

            import math
            from typing import Any

            from contracts import ModuleResult, validate_payload

            CAPACITY = {capacity!r}
            REFILL_PER_SEC = {refill!r}


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("timestamps",))
                if err is not None:
                    return ModuleResult(module="ratelimit", ok=False, output=None, error=err)
                raw_ts = payload["timestamps"]
                if not isinstance(raw_ts, (list, tuple)):
                    return ModuleResult(module="ratelimit", ok=False, output=None, error="timestamps must be a list")
                tokens = float(CAPACITY)
                last_t: float | None = None
                allowed: list[bool] = []
                for raw_t in raw_ts:
                    if isinstance(raw_t, bool) or not isinstance(raw_t, (int, float)):
                        return ModuleResult(module="ratelimit", ok=False, output=None, error="timestamp must be a number")
                    t = float(raw_t)
                    if not math.isfinite(t):
                        return ModuleResult(module="ratelimit", ok=False, output=None, error="timestamp must be finite")
                    if last_t is not None and t < last_t:
                        return ModuleResult(module="ratelimit", ok=False, output=None, error="timestamps must be non-decreasing")
                    if last_t is not None:
                        dt = t - last_t
                        tokens = min(float(CAPACITY), tokens + dt * float(REFILL_PER_SEC))
                    last_t = t
                    if tokens >= 1.0 - 1e-9:
                        tokens -= 1.0
                        if tokens < 0.0:
                            tokens = 0.0
                        allowed.append(True)
                    else:
                        allowed.append(False)
                return ModuleResult(
                    module="ratelimit",
                    ok=True,
                    output={{"allowed": allowed, "remaining": round(tokens, 6)}},
                )
        ''')
    if name == "schema":
        strict_extra = bool(params["STRICT_EXTRA"])
        return textwrap.dedent(f'''\
            """R1 domain module: schema (difficulty=5)."""

            from __future__ import annotations

            import math
            from typing import Any

            from contracts import ModuleResult, validate_payload

            STRICT_EXTRA = {strict_extra!r}


            def _coerce(value: Any, typ: str) -> Any:
                if value is None:
                    raise ValueError("value cannot be None")
                if typ == "bool":
                    if isinstance(value, bool):
                        return value
                    if isinstance(value, str):
                        low = value.strip().lower()
                        if low in ("true", "1", "yes"):
                            return True
                        if low in ("false", "0", "no"):
                            return False
                    raise ValueError(f"cannot coerce {{value!r}} to bool")
                if typ == "int":
                    if isinstance(value, bool):
                        raise ValueError("bool is not int")
                    if isinstance(value, float):
                        if not math.isfinite(value) or not value.is_integer():
                            raise ValueError(f"cannot coerce non-integer float {{value!r}} to int")
                        return int(value)
                    if isinstance(value, int):
                        return value
                    if isinstance(value, str):
                        return int(value.strip())
                    raise ValueError(f"cannot coerce {{value!r}} to int")
                if typ == "float":
                    if isinstance(value, bool):
                        raise ValueError("bool is not float")
                    fval = float(value)
                    if not math.isfinite(fval):
                        raise ValueError("float must be finite")
                    return fval
                if typ == "str":
                    return str(value)
                raise ValueError(f"unsupported type: {{typ}}")


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("data", "schema"))
                if err is not None:
                    return ModuleResult(module="schema", ok=False, output=None, error=err)
                data = payload["data"]
                schema = payload["schema"]
                if not isinstance(data, dict) or not isinstance(schema, dict):
                    return ModuleResult(module="schema", ok=False, output=None, error="data and schema must be dicts")
                if STRICT_EXTRA:
                    extras = sorted(set(data.keys()) - set(schema.keys()))
                    if extras:
                        return ModuleResult(module="schema", ok=False, output=None, error=f"extra keys: {{extras}}")
                out: dict[str, Any] = {{}}
                try:
                    for key, typ in schema.items():
                        if key not in data:
                            return ModuleResult(module="schema", ok=False, output=None, error=f"missing field: {{key}}")
                        out[key] = _coerce(data[key], str(typ))
                except (TypeError, ValueError) as exc:
                    return ModuleResult(module="schema", ok=False, output=None, error=str(exc))
                return ModuleResult(module="schema", ok=True, output=out)
        ''')
    if name == "depgraph":
        return textwrap.dedent('''\
            """R1 domain module: depgraph (difficulty=5)."""

            from __future__ import annotations

            import heapq
            from typing import Any

            from contracts import ModuleResult, validate_payload


            def topo_sort(deps: Any) -> list[str]:
                if not isinstance(deps, dict):
                    raise ValueError("deps must be a dict")
                nodes: set[str] = set()
                for node, dep_list in deps.items():
                    if not isinstance(node, str) or not isinstance(dep_list, (list, tuple)):
                        raise ValueError("deps must map str -> list[str]")
                    nodes.add(node)
                    for d in dep_list:
                        if not isinstance(d, str):
                            raise ValueError("dependency names must be str")
                        if d == node:
                            raise ValueError(f"self-loop detected on {node}")
                        nodes.add(d)
                indeg: dict[str, int] = {n: 0 for n in nodes}
                adj: dict[str, list[str]] = {n: [] for n in nodes}
                for node, dep_list in deps.items():
                    for d in set(dep_list):
                        adj[d].append(node)
                        indeg[node] += 1
                heap = [n for n, deg in indeg.items() if deg == 0]
                heapq.heapify(heap)
                order: list[str] = []
                while heap:
                    cur = heapq.heappop(heap)
                    order.append(cur)
                    for nxt in adj[cur]:
                        indeg[nxt] -= 1
                        if indeg[nxt] == 0:
                            heapq.heappush(heap, nxt)
                if len(order) != len(nodes):
                    raise ValueError("cycle detected in dependency graph")
                return order


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("deps",))
                if err is not None:
                    return ModuleResult(module="depgraph", ok=False, output=None, error=err)
                try:
                    order = topo_sort(payload["deps"])
                except ValueError as exc:
                    return ModuleResult(module="depgraph", ok=False, output=None, error=str(exc))
                return ModuleResult(module="depgraph", ok=True, output=order)
        ''')
    if name == "rules":
        threshold = int(params["THRESHOLD"])
        return textwrap.dedent(f'''\
            """R1 domain module: rules (difficulty=5)."""

            from __future__ import annotations

            from typing import Any

            from contracts import ModuleResult, validate_payload

            THRESHOLD = {threshold!r}


            def _matches(facts: dict[str, Any], cond: dict[str, Any]) -> bool:
                field = cond["field"]
                op = cond["op"]
                val = cond["value"]
                if op not in ("eq", "gt", "gte", "lt", "in"):
                    raise ValueError(f"unsupported op: {{op}}")
                if field not in facts:
                    return False
                fval = facts[field]
                if op == "in":
                    return fval in val
                if isinstance(fval, bool) != isinstance(val, bool) and (
                    isinstance(fval, (int, float)) and isinstance(val, (int, float))
                ):
                    return False
                if op == "eq":
                    return fval == val
                if op == "gt":
                    return fval > val
                if op == "gte":
                    return fval >= val
                return fval < val


            def process(payload: dict[str, Any]) -> ModuleResult:
                err = validate_payload(payload, ("facts", "rules"))
                if err is not None:
                    return ModuleResult(module="rules", ok=False, output=None, error=err)
                facts = payload["facts"]
                if not isinstance(facts, dict) or not isinstance(payload["rules"], (list, tuple)):
                    return ModuleResult(module="rules", ok=False, output=None, error="invalid facts or rules")
                score = 0
                matched: list[str] = []
                try:
                    for rule in payload["rules"]:
                        if not isinstance(rule, dict):
                            raise TypeError("each rule must be a dict")
                        weight = rule["weight"]
                        if isinstance(weight, bool) or not isinstance(weight, int):
                            raise ValueError("rule weight must be an int (not bool)")
                        if _matches(facts, rule):
                            score += weight
                            matched.append(str(rule["id"]))
                except (KeyError, TypeError, ValueError) as exc:
                    return ModuleResult(module="rules", ok=False, output=None, error=str(exc))
                matched.sort()
                return ModuleResult(
                    module="rules",
                    ok=True,
                    output={{"score": score, "matched": matched, "passed": score >= THRESHOLD}},
                )
        ''')
    raise ValueError(f"Unknown R1 module: {name!r}")


def _r1_oracle_tests_d5(selected: list[str], params_by_mod: dict[str, dict[str, Any]]) -> str:
    lines = [
        "import unittest",
        "from contracts import ModuleResult",
        "import registry",
    ]
    for name in selected:
        lines.append(f"import mod_{name}")
    lines.extend([
        "",
        "class TestR1ParallelSuiteD5(unittest.TestCase):",
        "    def test_registry_modules_and_unknown(self):",
        f"        self.assertEqual(tuple(registry.REGISTERED_MODULES), {tuple(selected)!r})",
        "        with self.assertRaises(KeyError):",
        "            registry.run_pipeline({'no_such_module': {}})",
        "",
    ])
    pipeline_payloads: dict[str, Any] = {}
    if "rle" in selected:
        mr = int(params_by_mod["rle"]["MAX_RUN"])
        sample = "a" * (mr + 2) + "00\\\\1"
        expected_enc = [["a", mr], ["a", 2], ["0", 2], ["\\", 2], ["1", 1]]
        pipeline_payloads["rle"] = {"op": "encode", "data": sample}
        lines.extend([
            "    def test_rle_edge_cases(self):",
            f"        res = mod_rle.process({{'op': 'encode', 'data': {sample!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output, {expected_enc!r})",
            "        dec = mod_rle.process({'op': 'decode', 'data': res.output})",
            "        self.assertTrue(dec.ok)",
            f"        self.assertEqual(dec.output, {sample!r})",
            "        empty_enc = mod_rle.process({'op': 'encode', 'data': ''})",
            "        self.assertTrue(empty_enc.ok)",
            "        self.assertEqual(empty_enc.output, [])",
            "        empty_dec = mod_rle.process({'op': 'decode', 'data': []})",
            "        self.assertTrue(empty_dec.ok)",
            "        self.assertEqual(empty_dec.output, '')",
            "        self.assertFalse(mod_rle.process({'op': 'encode', 'data': 123}).ok)",
            "        self.assertFalse(mod_rle.process({'op': 'decode', 'data': [['a', 0]]}).ok)",
            "        self.assertFalse(mod_rle.process({'op': 'decode', 'data': [['a', True]]}).ok)",
            f"        self.assertFalse(mod_rle.process({{'op': 'decode', 'data': [['a', {mr + 1}]]}}).ok)",
            "        self.assertFalse(mod_rle.process({'op': 'decode', 'data': [['ab', 1]]}).ok)",
            "",
        ])
    if "intervals" in selected:
        gt = int(params_by_mod["intervals"]["GAP_TOLERANCE"])
        raw = [[10, 12], [-10, -7], [-7 + gt, -5], [-10, -7], [12 + gt + 1, 15]]
        expected = [[-10, -5], [10, 12], [12 + gt + 1, 15]]
        pipeline_payloads["intervals"] = {"intervals": raw}
        lines.extend([
            "    def test_intervals_edge_cases(self):",
            f"        res = mod_intervals.process({{'intervals': {raw!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output, {expected!r})",
            "        self.assertEqual(mod_intervals.process({'intervals': []}).output, [])",
            "        self.assertFalse(mod_intervals.process({'intervals': [[5, 2]]}).ok)",
            "        self.assertFalse(mod_intervals.process({'intervals': [[True, 2]]}).ok)",
            "        self.assertFalse(mod_intervals.process({'intervals': 'bad'}).ok)",
            "",
        ])
    if "stream" in selected:
        cf = bool(params_by_mod["stream"]["CASE_FOLD"])
        toks = [" Alpha\t", "alpha", "Beta", "   ", "\nALPHA", "beta "]
        expected = ["Alpha", "Beta"] if cf else ["Alpha", "alpha", "Beta", "ALPHA", "beta"]
        pipeline_payloads["stream"] = {"tokens": toks}
        lines.extend([
            "    def test_stream_edge_cases(self):",
            f"        res = mod_stream.process({{'tokens': {toks!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output, {expected!r})",
            "        self.assertFalse(mod_stream.process({'tokens': ['ok', 42]}).ok)",
            "        self.assertFalse(mod_stream.process({'tokens': ['ok', None]}).ok)",
            "        self.assertFalse(mod_stream.process({'tokens': 'not-a-list'}).ok)",
            "",
        ])
    if "ratelimit" in selected:
        cap = int(params_by_mod["ratelimit"]["CAPACITY"])
        refill = float(params_by_mod["ratelimit"]["REFILL_PER_SEC"])
        half_dt = 0.5 / refill
        ts = [0.0] * (cap + 1) + [half_dt, half_dt * 2.0, half_dt * 2.0 + 100.0]
        expected_allowed = [True] * cap + [False, False, True, True]
        pipeline_payloads["ratelimit"] = {"timestamps": ts}
        lines.extend([
            "    def test_ratelimit_edge_cases(self):",
            f"        res = mod_ratelimit.process({{'timestamps': {ts!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output['allowed'], {expected_allowed!r})",
            f"        self.assertEqual(res.output['remaining'], {round(float(cap - 1), 6)!r})",
            "        empty = mod_ratelimit.process({'timestamps': []})",
            "        self.assertTrue(empty.ok)",
            f"        self.assertEqual(empty.output, {{'allowed': [], 'remaining': {float(cap)!r}}})",
            "        self.assertFalse(mod_ratelimit.process({'timestamps': [2.0, 1.0]}).ok)",
            "        self.assertFalse(mod_ratelimit.process({'timestamps': [True]}).ok)",
            "        self.assertFalse(mod_ratelimit.process({'timestamps': [float('nan')]}).ok)",
            "",
        ])
    if "schema" in selected:
        strict = bool(params_by_mod["schema"]["STRICT_EXTRA"])
        pipeline_payloads["schema"] = {
            "data": {"id": "7", "score": "3.5", "ok": "Yes"},
            "schema": {"id": "int", "score": "float", "ok": "bool"},
        }
        lines.extend([
            "    def test_schema_edge_cases(self):",
            "        res = mod_schema.process({'data': {'id': '7', 'score': '3.5', 'ok': 'Yes'}, 'schema': {'id': 'int', 'score': 'float', 'ok': 'bool'}})",
            "        self.assertTrue(res.ok)",
            "        self.assertEqual(res.output, {'id': 7, 'score': 3.5, 'ok': True})",
            "        extra = mod_schema.process({'data': {'id': '1', 'x': 9}, 'schema': {'id': 'int'}})",
            f"        self.assertEqual(extra.ok, {not strict!r})",
            "        self.assertFalse(mod_schema.process({'data': {'id': True}, 'schema': {'id': 'int'}}).ok)",
            "        self.assertFalse(mod_schema.process({'data': {'s': False}, 'schema': {'s': 'float'}}).ok)",
            "        self.assertFalse(mod_schema.process({'data': {'id': None}, 'schema': {'id': 'int'}}).ok)",
            "        self.assertFalse(mod_schema.process({'data': {'id': 3.7}, 'schema': {'id': 'int'}}).ok)",
            "        self.assertFalse(mod_schema.process({'data': {'ok': 1}, 'schema': {'ok': 'bool'}}).ok)",
            "        self.assertFalse(mod_schema.process({'data': {'s': 'nan'}, 'schema': {'s': 'float'}}).ok)",
            "        self.assertFalse(mod_schema.process({'data': {'name': None}, 'schema': {'name': 'str'}}).ok)",
            "",
        ])
    if "depgraph" in selected:
        deps = {"c": ["b", "a", "a"], "b": ["a"], "d": [], "e": ["impl"]}
        pipeline_payloads["depgraph"] = {"deps": deps}
        lines.extend([
            "    def test_depgraph_edge_cases(self):",
            f"        res = mod_depgraph.process({{'deps': {deps!r}}})",
            "        self.assertTrue(res.ok)",
            "        self.assertEqual(res.output, ['a', 'b', 'c', 'd', 'impl', 'e'])",
            "        self.assertEqual(mod_depgraph.process({'deps': {}}).output, [])",
            "        self.assertFalse(mod_depgraph.process({'deps': {'a': ['b'], 'b': ['c'], 'c': ['a']}}).ok)",
            "        self.assertFalse(mod_depgraph.process({'deps': {'a': ['a']}}).ok)",
            "        self.assertFalse(mod_depgraph.process({'deps': {'a': 'b'}}).ok)",
            "",
        ])
    if "rules" in selected:
        th = int(params_by_mod["rules"]["THRESHOLD"])
        rules_list = [
            {"id": "z_rule", "field": "tier", "op": "eq", "value": "gold", "weight": th - 1},
            {"id": "a_rule", "field": "age", "op": "gte", "value": 10, "weight": 1},
            {"id": "b_bool", "field": "flag", "op": "eq", "value": 1, "weight": 5},
            {"id": "c_bool_gt", "field": "flag", "op": "gte", "value": 1, "weight": 5},
            {"id": "m_missing", "field": "nope", "op": "eq", "value": None, "weight": 5},
        ]
        pipeline_payloads["rules"] = {"facts": {"tier": "gold", "age": 10, "flag": True}, "rules": rules_list}
        lines.extend([
            "    def test_rules_edge_cases(self):",
            f"        res = mod_rules.process({{'facts': {{'tier': 'gold', 'age': 10, 'flag': True}}, 'rules': {rules_list!r}}})",
            "        self.assertTrue(res.ok)",
            f"        self.assertEqual(res.output, {{'score': {th}, 'matched': ['a_rule', 'z_rule'], 'passed': True}})",
            f"        fail_res = mod_rules.process({{'facts': {{'tier': 'gold'}}, 'rules': {rules_list[:1]!r}}})",
            "        self.assertTrue(fail_res.ok)",
            "        self.assertFalse(fail_res.output['passed'])",
            "        self.assertFalse(mod_rules.process({'facts': {}, 'rules': [{'id': 'bad', 'field': 'x', 'op': 'eq', 'value': 1, 'weight': True}]}).ok)",
            "",
        ])
    lines.extend([
        "    def test_run_pipeline_all(self):",
        f"        res = registry.run_pipeline({pipeline_payloads!r})",
        f"        self.assertEqual(set(res.keys()), {set(selected)!r})",
        "        for name, item in res.items():",
        "            self.assertIsInstance(item, ModuleResult)",
        "            self.assertTrue(item.ok, f'{name} failed: {item.error}')",
        "",
        "if __name__ == '__main__':",
        "    unittest.main()",
        "",
    ])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# L-3 R2 (Tightly Coupled Sequential) Generators
# ---------------------------------------------------------------------------


def _r2_files(bugs: set[str], max_tx_amount: int) -> dict[str, str]:
    snapshot_body = (
        "        return self"
        if "models_snapshot_shallow" in bugs
        else "        return Account(self.account_id, self.balance, self.reserved, self.version)"
    )
    models_py = textwrap.dedent(f'''\
        """R2 transactional ledger models."""

        from __future__ import annotations

        from dataclasses import dataclass


        @dataclass
        class Account:
            account_id: str
            balance: int
            reserved: int = 0
            version: int = 0

            @property
            def available(self) -> int:
                return self.balance - self.reserved

            def snapshot(self) -> Account:
        {snapshot_body}


        @dataclass
        class Transaction:
            tx_id: str
            src: str
            dst: str
            amount: int
            kind: str = "transfer"
    ''')

    if "ledger_debit_sign" in bugs:
        debit_body = "        acct.balance += amount"
    else:
        debit_body = "        acct.balance -= amount\n        acct.version += 1"
    ledger_py = (
        '"""R2 transactional ledger store."""\n\n'
        "from __future__ import annotations\n\n"
        "from models import Account\n\n\n"
        "class Ledger:\n"
        "    def __init__(self) -> None:\n"
        "        self._accounts: dict[str, Account] = {}\n\n"
        "    def create_account(self, account_id: str, initial_balance: int = 0) -> Account:\n"
        "        if account_id in self._accounts:\n"
        '            raise ValueError(f"account already exists: {account_id}")\n'
        "        acct = Account(account_id=account_id, balance=int(initial_balance), reserved=0, version=0)\n"
        "        self._accounts[account_id] = acct\n"
        "        return acct\n\n"
        "    def get_account(self, account_id: str) -> Account:\n"
        "        if account_id not in self._accounts:\n"
        '            raise KeyError(f"unknown account: {account_id}")\n'
        "        return self._accounts[account_id]\n\n"
        "    def apply_debit(self, account_id: str, amount: int) -> None:\n"
        "        acct = self.get_account(account_id)\n"
        f"{debit_body}\n\n"
        "    def apply_credit(self, account_id: str, amount: int) -> None:\n"
        "        acct = self.get_account(account_id)\n"
        "        acct.balance += amount\n"
        "        acct.version += 1\n\n"
        "    def reserve(self, account_id: str, amount: int) -> None:\n"
        "        acct = self.get_account(account_id)\n"
        "        if amount <= 0:\n"
        '            raise ValueError("reserve amount must be positive")\n'
        "        if acct.available < amount:\n"
        '            raise ValueError("insufficient available balance to reserve")\n'
        "        acct.reserved += amount\n"
        "        acct.version += 1\n\n"
        "    def release_reservation(self, account_id: str, amount: int) -> None:\n"
        "        acct = self.get_account(account_id)\n"
        "        if amount <= 0 or amount > acct.reserved:\n"
        '            raise ValueError("invalid reservation release amount")\n'
        "        acct.reserved -= amount\n"
        "        acct.version += 1\n\n"
        "    def snapshot_all(self) -> dict[str, Account]:\n"
        "        return {aid: acct.snapshot() for aid, acct in self._accounts.items()}\n\n"
        "    def restore_snapshot(self, snapshot: dict[str, Account]) -> None:\n"
        "        self._accounts = {aid: acct.snapshot() for aid, acct in snapshot.items()}\n"
    )

    limit_op = ">=" if "validator_limit_off_by_one" in bugs else ">"
    bal_expr = "src.balance" if "validator_ignores_reserved" in bugs else "src.available"
    validator_py = textwrap.dedent(f'''\
        """R2 transaction validator."""

        from __future__ import annotations

        from ledger import Ledger
        from models import Transaction

        MAX_TX_AMOUNT = {max_tx_amount!r}


        class Validator:
            def __init__(self, max_tx_amount: int = MAX_TX_AMOUNT, allow_overdraft: bool = False) -> None:
                self.max_tx_amount = int(max_tx_amount)
                self.allow_overdraft = bool(allow_overdraft)

            def validate_transaction(self, ledger: Ledger, tx: Transaction) -> None:
                if tx.amount <= 0:
                    raise ValueError("transaction amount must be positive")
                if tx.src == tx.dst:
                    raise ValueError("self-transfer is not allowed")
                if tx.amount {limit_op} self.max_tx_amount:
                    raise ValueError("transaction exceeds max_tx_amount")
                src = ledger.get_account(tx.src)
                ledger.get_account(tx.dst)
                if not self.allow_overdraft and {bal_expr} < tx.amount:
                    raise ValueError("insufficient funds")
    ''')

    if "cache_ignores_version" in bugs:
        cache_get_body = (
            "        entry = self._store.get(account_id)\n"
            "        if entry is None:\n"
            "            return None\n"
            "        return entry[1]"
        )
    else:
        cache_get_body = (
            "        entry = self._store.get(account_id)\n"
            "        if entry is None:\n"
            "            return None\n"
            "        cached_version, value = entry\n"
            "        if cached_version != current_version:\n"
            "            return None\n"
            "        return value"
        )
    cache_py = (
        '"""R2 versioned balance cache."""\n\n'
        "from __future__ import annotations\n\n\n"
        "class BalanceCache:\n"
        "    def __init__(self) -> None:\n"
        "        self._store: dict[str, tuple[int, int]] = {}\n\n"
        "    def get(self, account_id: str, current_version: int) -> int | None:\n"
        f"{cache_get_body}\n\n"
        "    def put(self, account_id: str, version: int, available: int) -> None:\n"
        "        self._store[account_id] = (int(version), int(available))\n\n"
        "    def invalidate(self, account_id: str) -> None:\n"
        "        self._store.pop(account_id, None)\n\n"
        "    def clear(self) -> None:\n"
        "        self._store.clear()\n"
    )

    if "engine_batch_no_rollback" in bugs:
        batch_body = (
            "        for tx in txs:\n"
            "            self.execute(tx)"
        )
    else:
        batch_body = (
            "        snap = self.ledger.snapshot_all()\n"
            "        try:\n"
            "            for tx in txs:\n"
            "                self.execute(tx)\n"
            "        except Exception:\n"
            "            self.ledger.restore_snapshot(snap)\n"
            "            self.cache.clear()\n"
            "            raise"
        )
    engine_py = (
        '"""R2 transaction engine coordinating ledger, validator, and cache."""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Sequence\n\n"
        "from cache import BalanceCache\n"
        "from ledger import Ledger\n"
        "from models import Transaction\n"
        "from validator import Validator\n\n\n"
        "class TransactionEngine:\n"
        "    def __init__(self, ledger: Ledger, validator: Validator, cache: BalanceCache) -> None:\n"
        "        self.ledger = ledger\n"
        "        self.validator = validator\n"
        "        self.cache = cache\n\n"
        "    def execute(self, tx: Transaction) -> None:\n"
        "        self.validator.validate_transaction(self.ledger, tx)\n"
        "        self.ledger.apply_debit(tx.src, tx.amount)\n"
        "        self.ledger.apply_credit(tx.dst, tx.amount)\n"
        "        self.cache.invalidate(tx.src)\n"
        "        self.cache.invalidate(tx.dst)\n\n"
        "    def execute_batch(self, txs: Sequence[Transaction]) -> None:\n"
        f"{batch_body}\n\n"
        "    def get_available(self, account_id: str) -> int:\n"
        "        acct = self.ledger.get_account(account_id)\n"
        "        cached = self.cache.get(account_id, acct.version)\n"
        "        if cached is not None:\n"
        "            return cached\n"
        "        avail = acct.available\n"
        "        self.cache.put(account_id, acct.version, avail)\n"
        "        return avail\n"
    )

    return {
        "models.py": models_py,
        "ledger.py": ledger_py,
        "validator.py": validator_py,
        "cache.py": cache_py,
        "engine.py": engine_py,
    }


def _r2_oracle_tests(max_tx_amount: int, initial_balance: int, accts: tuple[str, str, str]) -> str:
    a, b, c = accts
    half = max(50, max_tx_amount // 2)
    return textwrap.dedent(f'''\
        import unittest
        from cache import BalanceCache
        from ledger import Ledger
        from models import Transaction
        from validator import Validator
        from engine import TransactionEngine


        class TestR2LedgerSuite(unittest.TestCase):
            def _make_engine(self):
                ledger = Ledger()
                ledger.create_account({a!r}, {initial_balance})
                ledger.create_account({b!r}, 100)
                ledger.create_account({c!r}, 0)
                validator = Validator(max_tx_amount={max_tx_amount})
                cache = BalanceCache()
                return TransactionEngine(ledger, validator, cache)

            def test_snapshot_isolation(self):
                eng = self._make_engine()
                acct = eng.ledger.get_account({a!r})
                snap = acct.snapshot()
                eng.ledger.apply_debit({a!r}, 100)
                self.assertEqual(snap.balance, {initial_balance})
                self.assertEqual(snap.version, 0)

            def test_debit_sign_and_version_bump(self):
                eng = self._make_engine()
                eng.execute(Transaction("t1", {a!r}, {b!r}, {half}))
                self.assertEqual(eng.ledger.get_account({a!r}).balance, {initial_balance - half})
                self.assertEqual(eng.ledger.get_account({a!r}).version, 1)
                self.assertEqual(eng.ledger.get_account({b!r}).balance, {100 + half})
                self.assertEqual(eng.ledger.get_account({b!r}).version, 1)

            def test_validator_limit_inclusive(self):
                eng = self._make_engine()
                eng.execute(Transaction("t_exact", {a!r}, {b!r}, {max_tx_amount}))
                self.assertEqual(eng.ledger.get_account({b!r}).balance, {100 + max_tx_amount})
                with self.assertRaises(ValueError):
                    eng.execute(Transaction("t_over", {a!r}, {b!r}, {max_tx_amount + 1}))

            def test_validator_respects_reservations(self):
                eng = self._make_engine()
                eng.ledger.reserve({a!r}, {initial_balance - 50})
                with self.assertRaises(ValueError):
                    eng.execute(Transaction("t_res", {a!r}, {b!r}, 60))
                eng.execute(Transaction("t_ok", {a!r}, {b!r}, 50))
                self.assertEqual(eng.ledger.get_account({a!r}).available, 0)

            def test_cache_version_invalidation(self):
                cache = BalanceCache()
                cache.put({a!r}, version=0, available={initial_balance})
                self.assertEqual(cache.get({a!r}, current_version=0), {initial_balance})
                self.assertIsNone(cache.get({a!r}, current_version=1))

            def test_batch_atomic_rollback(self):
                eng = self._make_engine()
                self.assertEqual(eng.get_available({a!r}), {initial_balance})
                with self.assertRaises(ValueError):
                    eng.execute_batch([
                        Transaction("b1", {a!r}, {b!r}, {half}),
                        Transaction("b2", {a!r}, {c!r}, {max_tx_amount + 100}),
                    ])
                self.assertEqual(eng.ledger.get_account({a!r}).balance, {initial_balance})
                self.assertEqual(eng.ledger.get_account({b!r}).balance, 100)
                self.assertEqual(eng.ledger.get_account({c!r}).balance, 0)
                self.assertEqual(eng.get_available({a!r}), {initial_balance})


        if __name__ == "__main__":
            unittest.main()
    ''')


# ---------------------------------------------------------------------------
# L-3 R2 difficulty=5 (Coupled Ledger with Idempotency, Fee Conservation & Watermark)
# ---------------------------------------------------------------------------


def _r2_files_d5(bugs: set[str], max_tx_amount: int) -> dict[str, str]:
    snapshot_body = (
        "        return self"
        if "models_snapshot_shallow" in bugs
        else "        return Account(self.account_id, self.balance, self.reserved, self.version)"
    )
    models_py = textwrap.dedent(f'''\
        """R2 transactional ledger models (difficulty=5).

        Transaction supports an optional non-negative fee charged to the sender
        in addition to amount and credited to Ledger.fee_pool.
        """

        from __future__ import annotations

        from dataclasses import dataclass


        @dataclass
        class Account:
            account_id: str
            balance: int
            reserved: int = 0
            version: int = 0

            @property
            def available(self) -> int:
                return self.balance - self.reserved

            def snapshot(self) -> Account:
        {snapshot_body}


        @dataclass
        class Transaction:
            tx_id: str
            src: str
            dst: str
            amount: int
            kind: str = "transfer"
            fee: int = 0
    ''')

    if "ledger_debit_sign" in bugs:
        debit_body = "        acct.balance += amount"
    else:
        debit_body = "        acct.balance -= amount\n        acct.version += 1"
    if bugs:
        snap_fee_body = "        return ({aid: acct.snapshot() for aid, acct in self._accounts.items()}, 0)"
        restore_fee_body = "        self._accounts = {aid: acct.snapshot() for aid, acct in snapshot[0].items()}"
    else:
        snap_fee_body = (
            "        return ({aid: acct.snapshot() for aid, acct in self._accounts.items()}, self.fee_pool)"
        )
        restore_fee_body = (
            "        self._accounts = {aid: acct.snapshot() for aid, acct in snapshot[0].items()}\n"
            "        self.fee_pool = int(snapshot[1])"
        )
    ledger_py = (
        '"""R2 transactional ledger store (difficulty=5).\n\n'
        "Maintains accounts and a conserved fee_pool. total_supply() equals\n"
        "sum(account.balance for all accounts) + fee_pool.\n"
        '"""\n\n'
        "from __future__ import annotations\n\n"
        "from models import Account\n\n\n"
        "class Ledger:\n"
        "    def __init__(self) -> None:\n"
        "        self._accounts: dict[str, Account] = {}\n"
        "        self.fee_pool: int = 0\n\n"
        "    def create_account(self, account_id: str, initial_balance: int = 0) -> Account:\n"
        "        if account_id in self._accounts:\n"
        '            raise ValueError(f"account already exists: {account_id}")\n'
        "        acct = Account(account_id=account_id, balance=int(initial_balance), reserved=0, version=0)\n"
        "        self._accounts[account_id] = acct\n"
        "        return acct\n\n"
        "    def get_account(self, account_id: str) -> Account:\n"
        "        if account_id not in self._accounts:\n"
        '            raise KeyError(f"unknown account: {account_id}")\n'
        "        return self._accounts[account_id]\n\n"
        "    def apply_debit(self, account_id: str, amount: int) -> None:\n"
        "        acct = self.get_account(account_id)\n"
        f"{debit_body}\n\n"
        "    def apply_credit(self, account_id: str, amount: int) -> None:\n"
        "        acct = self.get_account(account_id)\n"
        "        acct.balance += amount\n"
        "        acct.version += 1\n\n"
        "    def collect_fee(self, fee: int) -> None:\n"
        "        if fee < 0:\n"
        '            raise ValueError("fee must be non-negative")\n'
        "        self.fee_pool += int(fee)\n\n"
        "    def total_supply(self) -> int:\n"
        "        return sum(acct.balance for acct in self._accounts.values()) + self.fee_pool\n\n"
        "    def reserve(self, account_id: str, amount: int) -> None:\n"
        "        acct = self.get_account(account_id)\n"
        "        if amount <= 0:\n"
        '            raise ValueError("reserve amount must be positive")\n'
        "        if acct.available < amount:\n"
        '            raise ValueError("insufficient available balance to reserve")\n'
        "        acct.reserved += amount\n"
        "        acct.version += 1\n\n"
        "    def release_reservation(self, account_id: str, amount: int) -> None:\n"
        "        acct = self.get_account(account_id)\n"
        "        if amount <= 0 or amount > acct.reserved:\n"
        '            raise ValueError("invalid reservation release amount")\n'
        "        acct.reserved -= amount\n"
        "        acct.version += 1\n\n"
        "    def snapshot_all(self) -> tuple[dict[str, Account], int]:\n"
        f"{snap_fee_body}\n\n"
        "    def restore_snapshot(self, snapshot: tuple[dict[str, Account], int]) -> None:\n"
        f"{restore_fee_body}\n"
    )

    limit_op = ">=" if "validator_limit_off_by_one" in bugs else ">"
    bal_expr = "src.balance" if "validator_ignores_reserved" in bugs else "src.available"
    required_expr = "tx.amount" if bugs else "(tx.amount + tx.fee)"
    validator_py = textwrap.dedent(f'''\
        """R2 transaction validator (difficulty=5).

        Validates amount > 0, fee >= 0, distinct accounts, amount <= max_tx_amount
        (inclusive), and available balance >= amount + fee when overdraft is disabled.
        """

        from __future__ import annotations

        from ledger import Ledger
        from models import Transaction

        MAX_TX_AMOUNT = {max_tx_amount!r}


        class Validator:
            def __init__(self, max_tx_amount: int = MAX_TX_AMOUNT, allow_overdraft: bool = False) -> None:
                self.max_tx_amount = int(max_tx_amount)
                self.allow_overdraft = bool(allow_overdraft)

            def validate_transaction(self, ledger: Ledger, tx: Transaction) -> None:
                if tx.amount <= 0:
                    raise ValueError("transaction amount must be positive")
                if tx.fee < 0:
                    raise ValueError("transaction fee must be non-negative")
                if tx.src == tx.dst:
                    raise ValueError("self-transfer is not allowed")
                if tx.amount {limit_op} self.max_tx_amount:
                    raise ValueError("transaction exceeds max_tx_amount")
                src = ledger.get_account(tx.src)
                ledger.get_account(tx.dst)
                if not self.allow_overdraft and {bal_expr} < {required_expr}:
                    raise ValueError("insufficient funds")
    ''')

    if "cache_ignores_version" in bugs:
        cache_get_body = (
            "        entry = self._store.get(account_id)\n"
            "        if entry is None:\n"
            "            return None\n"
            "        return entry[1]"
        )
    else:
        cache_get_body = (
            "        entry = self._store.get(account_id)\n"
            "        if entry is None:\n"
            "            return None\n"
            "        cached_version, value = entry\n"
            "        if cached_version != current_version:\n"
            "            return None\n"
            "        return value"
        )
    cache_py = (
        '"""R2 versioned balance cache (difficulty=5).\n\n'
        "Returns cached available balance only when cached_version == current_version.\n"
        '"""\n\n'
        "from __future__ import annotations\n\n\n"
        "class BalanceCache:\n"
        "    def __init__(self) -> None:\n"
        "        self._store: dict[str, tuple[int, int]] = {}\n\n"
        "    def get(self, account_id: str, current_version: int) -> int | None:\n"
        f"{cache_get_body}\n\n"
        "    def put(self, account_id: str, version: int, available: int) -> None:\n"
        "        self._store[account_id] = (int(version), int(available))\n\n"
        "    def invalidate(self, account_id: str) -> None:\n"
        "        self._store.pop(account_id, None)\n\n"
        "    def clear(self) -> None:\n"
        "        self._store.clear()\n"
    )

    if bugs:
        exec_body = (
            "        if tx.tx_id in self._seen_keys:\n"
            "            return False\n"
            "        self.validator.validate_transaction(self.ledger, tx)\n"
            "        self.ledger.apply_debit(tx.src, tx.amount)\n"
            "        self.ledger.apply_credit(tx.dst, tx.amount)\n"
            "        self.cache.invalidate(tx.src)\n"
            "        self.cache.invalidate(tx.dst)\n"
            "        self._seen_keys.add(tx.tx_id)\n"
            "        return True"
        )
    else:
        exec_body = (
            "        key = (tx.src, tx.tx_id)\n"
            "        if key in self._seen_keys:\n"
            "            return False\n"
            "        self.validator.validate_transaction(self.ledger, tx)\n"
            "        self.ledger.apply_debit(tx.src, tx.amount + tx.fee)\n"
            "        self.ledger.apply_credit(tx.dst, tx.amount)\n"
            "        if tx.fee > 0:\n"
            "            self.ledger.collect_fee(tx.fee)\n"
            "        self.cache.invalidate(tx.src)\n"
            "        self.cache.invalidate(tx.dst)\n"
            "        self._seen_keys.add(key)\n"
            "        return True"
        )

    if "engine_batch_no_rollback" in bugs:
        batch_body = (
            "        for tx in txs:\n"
            "            self.execute(tx)"
        )
    else:
        batch_body = (
            "        snap = self.ledger.snapshot_all()\n"
            "        seen_snap = set(self._seen_keys)\n"
            "        try:\n"
            "            for tx in txs:\n"
            "                self.execute(tx)\n"
            "        except Exception:\n"
            "            self.ledger.restore_snapshot(snap)\n"
            "            self._seen_keys = seen_snap\n"
            "            self.cache.clear()\n"
            "            raise"
        )

    engine_py = (
        '"""R2 transaction engine coordinating ledger, validator, and cache (difficulty=5).\n\n'
        "Invariants:\n"
        "- Account-scoped idempotency: keys are (tx.src, tx.tx_id). Re-executing a seen key\n"
        "  is a no-op returning False; executing the same tx_id from a different src succeeds\n"
        "  and returns True.\n"
        "- Fee conservation: execute debits (amount + fee) from src, credits amount to dst,\n"
        "  and credits fee to ledger.fee_pool so ledger.total_supply() is strictly conserved.\n"
        "- Atomic batches: if any transaction in execute_batch fails, account state, fee_pool,\n"
        "  recorded idempotency keys, and cached balances are all restored.\n"
        '"""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Sequence\n\n"
        "from cache import BalanceCache\n"
        "from ledger import Ledger\n"
        "from models import Transaction\n"
        "from validator import Validator\n\n\n"
        "class TransactionEngine:\n"
        "    def __init__(self, ledger: Ledger, validator: Validator, cache: BalanceCache) -> None:\n"
        "        self.ledger = ledger\n"
        "        self.validator = validator\n"
        "        self.cache = cache\n"
        "        self._seen_keys: set[tuple[str, str]] = set()\n\n"
        "    def execute(self, tx: Transaction) -> bool:\n"
        f"{exec_body}\n\n"
        "    def execute_batch(self, txs: Sequence[Transaction]) -> None:\n"
        f"{batch_body}\n\n"
        "    def get_available(self, account_id: str) -> int:\n"
        "        acct = self.ledger.get_account(account_id)\n"
        "        cached = self.cache.get(account_id, acct.version)\n"
        "        if cached is not None:\n"
        "            return cached\n"
        "        avail = acct.available\n"
        "        self.cache.put(account_id, acct.version, avail)\n"
        "        return avail\n"
    )

    return {
        "models.py": models_py,
        "ledger.py": ledger_py,
        "validator.py": validator_py,
        "cache.py": cache_py,
        "engine.py": engine_py,
    }


def _r2_oracle_tests_d5(max_tx_amount: int, initial_balance: int, accts: tuple[str, str, str]) -> str:
    a, b, c = accts
    half = max(50, max_tx_amount // 2)
    return textwrap.dedent(f'''\
        import unittest
        from cache import BalanceCache
        from ledger import Ledger
        from models import Transaction
        from validator import Validator
        from engine import TransactionEngine


        class TestR2LedgerSuiteD5(unittest.TestCase):
            def _make_engine(self):
                ledger = Ledger()
                ledger.create_account({a!r}, {initial_balance})
                ledger.create_account({b!r}, 100)
                ledger.create_account({c!r}, 0)
                validator = Validator(max_tx_amount={max_tx_amount})
                cache = BalanceCache()
                return TransactionEngine(ledger, validator, cache)

            def test_snapshot_isolation(self):
                eng = self._make_engine()
                acct = eng.ledger.get_account({a!r})
                snap = acct.snapshot()
                eng.ledger.apply_debit({a!r}, 100)
                self.assertEqual(snap.balance, {initial_balance})
                self.assertEqual(snap.version, 0)

            def test_debit_sign_version_and_fee_conservation(self):
                eng = self._make_engine()
                supply_before = eng.ledger.total_supply()
                ok = eng.execute(Transaction("t1", {a!r}, {b!r}, {half}, fee=7))
                self.assertTrue(ok)
                self.assertEqual(eng.ledger.get_account({a!r}).balance, {initial_balance - half - 7})
                self.assertEqual(eng.ledger.get_account({a!r}).version, 1)
                self.assertEqual(eng.ledger.get_account({b!r}).balance, {100 + half})
                self.assertEqual(eng.ledger.get_account({b!r}).version, 1)
                self.assertEqual(eng.ledger.fee_pool, 7)
                self.assertEqual(eng.ledger.total_supply(), supply_before)

            def test_validator_limit_and_fee_funds_check(self):
                eng = self._make_engine()
                eng.execute(Transaction("t_exact", {a!r}, {b!r}, {max_tx_amount}, fee=0))
                self.assertEqual(eng.ledger.get_account({b!r}).balance, {100 + max_tx_amount})
                with self.assertRaises(ValueError):
                    eng.execute(Transaction("t_over", {a!r}, {b!r}, {max_tx_amount + 1}))
                with self.assertRaises(ValueError):
                    eng.execute(Transaction("t_fee_short", {b!r}, {c!r}, {100 + max_tx_amount}, fee=1))

            def test_validator_respects_reservations_and_cache_watermark(self):
                eng = self._make_engine()
                self.assertEqual(eng.get_available({a!r}), {initial_balance})
                eng.ledger.reserve({a!r}, {initial_balance - 50})
                self.assertEqual(eng.get_available({a!r}), 50)
                with self.assertRaises(ValueError):
                    eng.execute(Transaction("t_res", {a!r}, {b!r}, 50, fee=1))
                eng.ledger.release_reservation({a!r}, 20)
                self.assertEqual(eng.get_available({a!r}), 70)
                eng.execute(Transaction("t_ok", {a!r}, {b!r}, 50, fee=5))
                self.assertEqual(eng.get_available({a!r}), 15)

            def test_account_scoped_idempotency(self):
                eng = self._make_engine()
                self.assertTrue(eng.execute(Transaction("shared_id", {a!r}, {b!r}, 40, fee=2)))
                self.assertFalse(eng.execute(Transaction("shared_id", {a!r}, {b!r}, 40, fee=2)))
                # Same tx_id from a DIFFERENT source account must execute cleanly.
                self.assertTrue(eng.execute(Transaction("shared_id", {b!r}, {c!r}, 25, fee=1)))
                self.assertEqual(eng.ledger.get_account({a!r}).balance, {initial_balance - 42})
                self.assertEqual(eng.ledger.get_account({b!r}).balance, 114)
                self.assertEqual(eng.ledger.get_account({c!r}).balance, 25)
                self.assertEqual(eng.ledger.fee_pool, 3)

            def test_batch_atomic_rollback_restores_fee_pool_cache_and_idempotency(self):
                eng = self._make_engine()
                supply_before = eng.ledger.total_supply()
                self.assertEqual(eng.get_available({a!r}), {initial_balance})
                with self.assertRaises(ValueError):
                    eng.execute_batch([
                        Transaction("b1", {a!r}, {b!r}, {half}, fee=5),
                        Transaction("b2", {a!r}, {c!r}, {max_tx_amount + 100}, fee=3),
                    ])
                self.assertEqual(eng.ledger.get_account({a!r}).balance, {initial_balance})
                self.assertEqual(eng.ledger.get_account({b!r}).balance, 100)
                self.assertEqual(eng.ledger.get_account({c!r}).balance, 0)
                self.assertEqual(eng.ledger.fee_pool, 0)
                self.assertEqual(eng.ledger.total_supply(), supply_before)
                self.assertEqual(eng.get_available({a!r}), {initial_balance})
                # Rolled-back idempotency key "b1" must be retryable.
                self.assertTrue(eng.execute(Transaction("b1", {a!r}, {b!r}, {half}, fee=5)))
                self.assertEqual(eng.ledger.fee_pool, 5)


        if __name__ == "__main__":
            unittest.main()
    ''')


# ---------------------------------------------------------------------------
# L-3 R3 (Adversarial Ambiguous) Generators
# ---------------------------------------------------------------------------


def _r3_files(edge_bugs: set[str], threshold: int, inclusive: bool) -> dict[str, str]:
    spec_types_py = textwrap.dedent('''\
        """R3 resolution pipeline data types."""

        from __future__ import annotations

        from dataclasses import dataclass, field


        @dataclass
        class Record:
            record_id: str
            score: int | float | None
            priority: int = 0
            version: int = 1


        @dataclass
        class ResolutionResult:
            accepted: list[Record] = field(default_factory=list)
            rejected: list[Record] = field(default_factory=list)
            totals: dict[str, float] = field(default_factory=dict)
            version: int = 0
    ''')

    null_line = (
        "        score = 0 if record.score is None else record.score"
        if "null_vs_zero_coercion" in edge_bugs
        else "        if record.score is None:\n            return False\n        score = record.score"
    )
    cmp_line = (
        "        ok = (score > self.threshold) if self.inclusive else (score >= self.threshold)"
        if "boundary_inclusive_exclusive" in edge_bugs
        else "        ok = (score >= self.threshold) if self.inclusive else (score > self.threshold)"
    )
    cache_check = (
        "        if record.record_id in self._cache:\n            return self._cache[record.record_id][1]"
        if "stale_cache_invalidation" in edge_bugs
        else (
            "        cached = self._cache.get(record.record_id)\n"
            "        if cached is not None and cached[0] == record.version:\n"
            "            return cached[1]"
        )
    )
    resolver_py = (
        '"""R3 record resolver with threshold and versioned cache."""\n\n'
        "from __future__ import annotations\n\n"
        "from spec_types import Record\n\n"
        f"THRESHOLD = {threshold!r}\n"
        f"INCLUSIVE = {inclusive!r}\n\n\n"
        "class Resolver:\n"
        "    def __init__(self, threshold: float = THRESHOLD, inclusive: bool = INCLUSIVE) -> None:\n"
        "        self.threshold = float(threshold)\n"
        "        self.inclusive = bool(inclusive)\n"
        "        self._cache: dict[str, tuple[int, bool]] = {}\n\n"
        "    def classify(self, record: Record) -> bool:\n"
        f"{cache_check}\n"
        f"{null_line}\n"
        f"{cmp_line}\n"
        "        self._cache[record.record_id] = (record.version, ok)\n"
        "        return ok\n\n"
        "    def snapshot_cache(self) -> dict[str, tuple[int, bool]]:\n"
        "        return dict(self._cache)\n\n"
        "    def restore_cache(self, snap: dict[str, tuple[int, bool]]) -> None:\n"
        "        self._cache = dict(snap)\n"
    )

    if "duplicate_id_idempotency" in edge_bugs:
        dedup_block = "        deduped = list(records)"
    else:
        dedup_block = textwrap.dedent("""\
        by_id: dict[str, Record] = {}
        for rec in records:
            prev = by_id.get(rec.record_id)
            if prev is None or rec.version > prev.version:
                by_id[rec.record_id] = rec
        deduped = list(by_id.values())""").replace("\n", "\n        ")
        dedup_block = "        " + dedup_block

    if "tie_break_stability" in edge_bugs:
        sort_line = "        accepted.sort(key=lambda r: (r.record_id,))"
    else:
        sort_line = "        accepted.sort(key=lambda r: (-(r.score if r.score is not None else 0), -r.priority, r.record_id))"

    if "partial_failure_rollback" in edge_bugs:
        rollback_head = ""
        rollback_check = ""
        rollback_foot = ""
    else:
        rollback_head = (
            "        cache_snap = self.resolver.snapshot_cache()\n"
            "        totals_snap = dict(self._totals)\n"
            "        version_snap = self._version\n"
        )
        rollback_check = (
            "                if rec.score is not None and rec.score < 0:\n"
            "                    raise ValueError(f'negative score for {rec.record_id}')\n"
        )
        rollback_foot = (
            "        except Exception:\n"
            "            self.resolver.restore_cache(cache_snap)\n"
            "            self._totals = totals_snap\n"
            "            self._version = version_snap\n"
            "            raise\n"
        )

    if "partial_failure_rollback" in edge_bugs:
        run_body = (
            f"{dedup_block}\n"
            "        accepted: list[Record] = []\n"
            "        rejected: list[Record] = []\n"
            "        for rec in deduped:\n"
            "            if rec.score is not None and rec.score < 0:\n"
            "                raise ValueError(f'negative score for {rec.record_id}')\n"
            "            if self.resolver.classify(rec):\n"
            "                accepted.append(rec)\n"
            "                self._totals[rec.record_id] = float(rec.score or 0.0)\n"
            "            else:\n"
            "                rejected.append(rec)\n"
            f"{sort_line}\n"
            "        self._version += 1\n"
            "        return ResolutionResult(accepted=accepted, rejected=rejected, totals=dict(self._totals), version=self._version)"
        )
    else:
        run_body = (
            f"{rollback_head}"
            "        try:\n"
            f"{textwrap.indent(dedup_block, '    ')}\n"
            "            accepted: list[Record] = []\n"
            "            rejected: list[Record] = []\n"
            "            for rec in deduped:\n"
            f"{rollback_check}"
            "                if self.resolver.classify(rec):\n"
            "                    accepted.append(rec)\n"
            "                    self._totals[rec.record_id] = float(rec.score or 0.0)\n"
            "                else:\n"
            "                    rejected.append(rec)\n"
            f"{textwrap.indent(sort_line, '    ')}\n"
            "            self._version += 1\n"
            "            return ResolutionResult(accepted=accepted, rejected=rejected, totals=dict(self._totals), version=self._version)\n"
            f"{rollback_foot}"
        )

    pipeline_py = (
        '"""R3 resolution pipeline."""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Sequence\n\n"
        "from resolver import Resolver\n"
        "from spec_types import Record, ResolutionResult\n\n\n"
        "class ResolutionPipeline:\n"
        "    def __init__(self, resolver: Resolver) -> None:\n"
        "        self.resolver = resolver\n"
        "        self._totals: dict[str, float] = {}\n"
        "        self._version: int = 0\n\n"
        "    def run_batch(self, records: Sequence[Record], transactional: bool = False) -> ResolutionResult:\n"
        f"{run_body}\n"
    )

    return {
        "spec_types.py": spec_types_py,
        "resolver.py": resolver_py,
        "pipeline.py": pipeline_py,
    }


def _r3_oracle_tests(selected_edges: list[str], threshold: int, inclusive: bool) -> str:
    above = threshold + 5
    below = max(1, threshold - 2)
    lines = [
        "import unittest",
        "from spec_types import Record",
        "from resolver import Resolver",
        "from pipeline import ResolutionPipeline",
        "",
        "",
        "class TestR3AdversarialSuite(unittest.TestCase):",
        "    def _make(self):",
        f"        return ResolutionPipeline(Resolver(threshold={threshold}, inclusive={inclusive!r}))",
        "",
        "    def test_happy_path(self):",
        "        pipe = self._make()",
        f"        res = pipe.run_batch([Record('a', {above}, priority=1, version=1), Record('b', {below}, priority=1, version=1)])",
        "        self.assertEqual([r.record_id for r in res.accepted], ['a'])",
        "        self.assertEqual([r.record_id for r in res.rejected], ['b'])",
        "",
    ]
    if "null_vs_zero_coercion" in selected_edges:
        lines.extend([
            "    def test_null_vs_zero_coercion(self):",
            "        zero_pipe = ResolutionPipeline(Resolver(threshold=0, inclusive=True))",
            "        res = zero_pipe.run_batch([Record('n', None, priority=1, version=1), Record('z', 0, priority=1, version=1)])",
            "        self.assertEqual([r.record_id for r in res.accepted], ['z'])",
            "        self.assertEqual([r.record_id for r in res.rejected], ['n'])",
            "",
        ])
    if "tie_break_stability" in selected_edges:
        lines.extend([
            "    def test_tie_break_stability(self):",
            "        pipe = self._make()",
            "        recs = [",
            f"            Record('a', {above}, priority=1, version=1),",
            f"            Record('c', {above}, priority=5, version=1),",
            f"            Record('b', {above}, priority=5, version=1),",
            f"            Record('d', {above + 2}, priority=0, version=1),",
            "        ]",
            "        res = pipe.run_batch(recs)",
            "        self.assertEqual([r.record_id for r in res.accepted], ['d', 'b', 'c', 'a'])",
            "",
        ])
    if "boundary_inclusive_exclusive" in selected_edges:
        expected_ids = "['eq']" if inclusive else "[]"
        lines.extend([
            "    def test_boundary_inclusive_exclusive(self):",
            "        pipe = self._make()",
            f"        res = pipe.run_batch([Record('eq', {threshold}, priority=1, version=1)])",
            f"        self.assertEqual([r.record_id for r in res.accepted], {expected_ids})",
            "",
        ])
    if "stale_cache_invalidation" in selected_edges:
        lines.extend([
            "    def test_stale_cache_invalidation(self):",
            "        pipe = self._make()",
            f"        res1 = pipe.run_batch([Record('x', {above}, priority=1, version=1)])",
            "        self.assertEqual([r.record_id for r in res1.accepted], ['x'])",
            f"        res2 = pipe.run_batch([Record('x', {below}, priority=1, version=2)])",
            "        self.assertEqual([r.record_id for r in res2.accepted], [])",
            "        self.assertEqual([r.record_id for r in res2.rejected], ['x'])",
            "",
        ])
    if "duplicate_id_idempotency" in selected_edges:
        lines.extend([
            "    def test_duplicate_id_idempotency(self):",
            "        pipe = self._make()",
            "        recs = [",
            f"            Record('dup', {above}, priority=1, version=1),",
            f"            Record('dup', {above + 3}, priority=2, version=2),",
            f"            Record('dup', {above + 1}, priority=9, version=2),",
            "        ]",
            "        res = pipe.run_batch(recs)",
            "        self.assertEqual(len(res.accepted), 1)",
            f"        self.assertEqual(res.accepted[0].score, {above + 3})",
            "",
        ])
    if "partial_failure_rollback" in selected_edges:
        lines.extend([
            "    def test_partial_failure_rollback(self):",
            "        pipe = self._make()",
            f"        ok = pipe.run_batch([Record('base', {above}, priority=1, version=1)], transactional=True)",
            "        self.assertEqual(ok.version, 1)",
            "        with self.assertRaises(ValueError):",
            f"            pipe.run_batch([Record('good', {above}, priority=1, version=1), Record('bad', -5, priority=1, version=1)], transactional=True)",
            "        self.assertEqual(pipe._version, 1)",
            "        self.assertEqual(list(pipe._totals.keys()), ['base'])",
            "        self.assertNotIn('good', pipe.resolver._cache)",
            "",
        ])
    lines.extend([
        "if __name__ == '__main__':",
        "    unittest.main()",
        "",
    ])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# L-3 Public Task Suite Generator & Reference Builder
# ---------------------------------------------------------------------------


def _build_l3_reference_solution(task: dict[str, Any]) -> dict[str, str]:
    """Reconstruct a passing reference solution for any generated L-3 task dict."""
    regime = task["regime"]
    starter = task["starter_files"]
    difficulty = int(task.get("difficulty", 3))
    if regime == "R1":
        selected = [
            f[len("mod_"):-len(".py")]
            for f in task["required_files"]
            if f.startswith("mod_") and f.endswith(".py")
        ]
        sol: dict[str, str] = {}
        for name in selected:
            src = starter[f"mod_{name}.py"]
            params: dict[str, Any] = {}
            if name == "rle":
                params["MAX_RUN"] = _extract_module_constant(src, "MAX_RUN")
            elif name == "intervals":
                params["GAP_TOLERANCE"] = _extract_module_constant(src, "GAP_TOLERANCE")
            elif name == "stream":
                params["CASE_FOLD"] = _extract_module_constant(src, "CASE_FOLD")
            elif name == "ratelimit":
                params["CAPACITY"] = _extract_module_constant(src, "CAPACITY")
                params["REFILL_PER_SEC"] = _extract_module_constant(src, "REFILL_PER_SEC")
            elif name == "schema":
                params["STRICT_EXTRA"] = _extract_module_constant(src, "STRICT_EXTRA")
            elif name == "rules":
                params["THRESHOLD"] = _extract_module_constant(src, "THRESHOLD")
            if difficulty >= 5:
                sol[f"mod_{name}.py"] = _r1_module_reference_d5(name, params)
            else:
                sol[f"mod_{name}.py"] = _r1_module_reference(name, params)
        sol["registry.py"] = _r1_registry_reference(selected)
        return sol
    if regime == "R2":
        max_tx = int(_extract_module_constant(starter["validator.py"], "MAX_TX_AMOUNT"))
        if difficulty >= 5:
            return _r2_files_d5(set(), max_tx)
        return _r2_files(set(), max_tx)
    if regime == "R3":
        threshold = int(_extract_module_constant(starter["resolver.py"], "THRESHOLD"))
        inclusive = bool(_extract_module_constant(starter["resolver.py"], "INCLUSIVE"))
        return _r3_files(set(), threshold, inclusive)
    raise ValueError(f"Unknown L-3 regime: {regime!r}")


def _generate_l3_code_bundle(
    regime: str,
    n_tasks: int = 8,
    seed: int = 42,
    difficulty: int = 3,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
    if regime not in REGIMES:
        raise ValueError(f"regime must be one of {REGIMES}, got {regime!r}")
    _require_positive_int(n_tasks, "n_tasks")
    _require_difficulty(difficulty)

    rng = _derive_rng(seed, "l3_code_tasks", regime, difficulty)
    tasks: list[dict[str, Any]] = []
    solutions: dict[str, dict[str, str]] = {}

    for idx in range(1, n_tasks + 1):
        task_id = f"L3-{regime}-{idx:03d}"
        if regime == "R1":
            n_domain = min(len(_L3_R1_DOMAIN_MODULES), max(3, difficulty + 2))
            selected = sorted(rng.sample(list(_L3_R1_DOMAIN_MODULES), n_domain))
            params_by_mod: dict[str, dict[str, Any]] = {}
            starter_files: dict[str, str] = {"contracts.py": _r1_contracts_source()}
            ref_solution: dict[str, str] = {}
            required_symbols: dict[str, list[str]] = {
                "contracts.py": ["ModuleResult", "validate_payload"],
                "registry.py": ["REGISTERED_MODULES", "run_pipeline"],
            }
            for name in selected:
                params: dict[str, Any] = {}
                if name == "rle":
                    params["MAX_RUN"] = rng.randint(3, 9)
                elif name == "intervals":
                    params["GAP_TOLERANCE"] = rng.randint(0, 2)
                elif name == "stream":
                    params["CASE_FOLD"] = bool(rng.getrandbits(1))
                elif name == "ratelimit":
                    params["CAPACITY"] = rng.randint(2, 5)
                    params["REFILL_PER_SEC"] = rng.choice([0.5, 1.0, 2.0])
                elif name == "schema":
                    params["STRICT_EXTRA"] = bool(rng.getrandbits(1))
                elif name == "rules":
                    params["THRESHOLD"] = rng.randint(5, 20)
                params_by_mod[name] = params
                fname = f"mod_{name}.py"
                if difficulty >= 5:
                    starter_files[fname] = _r1_module_starter_d5(name, params)
                    ref_solution[fname] = _r1_module_reference_d5(name, params)
                else:
                    starter_files[fname] = _r1_module_starter(name, params)
                    ref_solution[fname] = _r1_module_reference(name, params)
                required_symbols[fname] = ["process"]
            starter_files["registry.py"] = _r1_registry_starter(selected)
            ref_solution["registry.py"] = _r1_registry_reference(selected)
            required_files = [f"mod_{n}.py" for n in selected] + ["registry.py"]
            oracle_code = (
                _r1_oracle_tests_d5(selected, params_by_mod)
                if difficulty >= 5
                else _r1_oracle_tests(selected, params_by_mod)
            )
            prompt = (
                f"Implement the {len(selected)} disjoint domain modules ({', '.join(selected)}) "
                "and wire them into registry.py (REGISTERED_MODULES and run_pipeline). "
                "Respect the module-level configuration constants already defined in each starter file "
                "and return contracts.ModuleResult objects."
            )
            title = f"R1 Parallel Domain Pipeline ({len(selected)} modules)"
            hidden_edges: list[str] = []

        elif regime == "R2":
            n_bugs = min(len(_L3_R2_BUG_POOL), difficulty + 1)
            injected = set(rng.sample(list(_L3_R2_BUG_POOL), n_bugs))
            max_tx_amount = rng.randrange(200, 801, 50)
            initial_balance = max(max_tx_amount + 200, rng.randrange(600, 1501, 100))
            suffix = rng.randint(100, 999)
            accts = (f"acc_{suffix}_a", f"acc_{suffix}_b", f"acc_{suffix}_c")
            if difficulty >= 5:
                starter_files = _r2_files_d5(injected, max_tx_amount)
                ref_solution = _r2_files_d5(set(), max_tx_amount)
                oracle_code = _r2_oracle_tests_d5(max_tx_amount, initial_balance, accts)
                prompt = (
                    "The 5-file transactional ledger (models.py, ledger.py, validator.py, cache.py, engine.py) "
                    "exhibits intermittent accounting, fee-conservation, idempotency, caching, and batch-consistency "
                    "failures under load and invalid inputs. Audit the cross-module interactions against each module's "
                    "contract docstring and restore transactional correctness without breaking module symbols or interfaces. "
                    f"Configured max_tx_amount is {max_tx_amount}."
                )
            else:
                starter_files = _r2_files(injected, max_tx_amount)
                ref_solution = _r2_files(set(), max_tx_amount)
                oracle_code = _r2_oracle_tests(max_tx_amount, initial_balance, accts)
                prompt = (
                    "The 5-file transactional ledger (models.py, ledger.py, validator.py, cache.py, engine.py) "
                    "exhibits intermittent accounting, caching, and batch-consistency failures under load and invalid inputs. "
                    "Audit the cross-module interactions and restore transactional correctness without breaking module symbols "
                    f"or interfaces. Configured max_tx_amount is {max_tx_amount}."
                )
            required_files = ["models.py", "ledger.py", "validator.py", "engine.py", "cache.py"]
            required_symbols = {
                "models.py": ["Account", "Transaction"],
                "ledger.py": ["Ledger"],
                "validator.py": ["Validator"],
                "cache.py": ["BalanceCache"],
                "engine.py": ["TransactionEngine"],
            }
            title = f"R2 Coupled Ledger Repair ({n_bugs} injected defects)"
            hidden_edges = []

        else:  # R3
            k = min(4, max(2, difficulty))
            selected_edges = sorted(rng.sample(list(_L3_R3_EDGE_CASES), k))
            threshold = rng.randint(5, 25)
            inclusive = bool(rng.getrandbits(1))
            starter_files = _r3_files(set(selected_edges), threshold, inclusive)
            ref_solution = _r3_files(set(), threshold, inclusive)
            required_files = ["spec_types.py", "resolver.py", "pipeline.py"]
            required_symbols = {
                "spec_types.py": ["Record", "ResolutionResult"],
                "resolver.py": ["Resolver"],
                "pipeline.py": ["ResolutionPipeline"],
            }
            oracle_code = _r3_oracle_tests(selected_edges, threshold, inclusive)
            prompt = (
                "Audit and fix the 3-file record resolution pipeline (spec_types.py, resolver.py, pipeline.py). "
                "Watch for subtle interactions between null vs zero scores, deterministic tie-breaking, "
                f"inclusive={inclusive} threshold boundary semantics ({threshold}), versioned cache invalidation, "
                "duplicate record_id idempotency (highest version wins, then first seen), and atomic rollback on invalid negative scores."
            )
            title = f"R3 Adversarial Resolution Pipeline ({k} edge cases)"
            hidden_edges = selected_edges

        task_core: dict[str, Any] = {
            "task_id": task_id,
            "regime": regime,
            "regime_label": REGIME_LABELS[regime],
            "difficulty": difficulty,
            "title": title,
            "prompt": prompt,
            "starter_files": starter_files,
            "required_files": required_files,
            "required_symbols": required_symbols,
            "oracle_test_code": oracle_code,
            "hidden_edge_cases": hidden_edges,
        }
        task_core["task_sha256"] = _canonical_json_sha256(task_core)
        tasks.append(task_core)
        solutions[task_id] = ref_solution

    return tasks, solutions


def generate_l3_code_tasks(
    regime: str,
    n_tasks: int = 8,
    seed: int = 42,
    difficulty: int = 3,
) -> list[dict[str, Any]]:
    """Generate deterministic multi-file coding tasks with zero solution leakage."""
    tasks, _ = _generate_l3_code_bundle(regime, n_tasks=n_tasks, seed=seed, difficulty=difficulty)
    return tasks


# ---------------------------------------------------------------------------
# L-3 Blind AST + Isolated Subprocess Evaluator
# ---------------------------------------------------------------------------


def _check_safe_rel_path(path: Any, allowed_paths: set[str]) -> str | None:
    if not isinstance(path, str) or not path:
        return "empty_or_non_string"
    if "\0" in path or "\\" in path or path.startswith("/"):
        return path
    if re.match(r"^[A-Za-z]:", path):
        return path
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return path
    if not path.endswith(".py"):
        return path
    if path not in allowed_paths:
        return path
    return None


def _check_ast_safety(code: str, rel_path: str) -> tuple[bool, str | None]:
    try:
        tree = ast.parse(code, filename=rel_path)
    except SyntaxError as exc:
        return False, f"syntax_error:{rel_path}:L{exc.lineno}"

    os_aliases: set[str] = set()
    forbidden_os_name_aliases: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in _L3_FORBIDDEN_MODULES:
                    return False, f"forbidden_construct:import:{alias.name}"
                if alias.name == "os":
                    os_aliases.add(alias.asname or "os")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root = mod.split(".")[0] if mod else ""
            if root in _L3_FORBIDDEN_MODULES:
                return False, f"forbidden_construct:from_import:{mod}"
            if root == "os":
                for alias in node.names:
                    if alias.name in _L3_FORBIDDEN_OS_ATTRS:
                        local_name = alias.asname or alias.name
                        forbidden_os_name_aliases[local_name] = alias.name
                        return False, f"forbidden_construct:from_os_import:{alias.name}"

    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id in os_aliases and node.attr in _L3_FORBIDDEN_OS_ATTRS:
                return False, f"forbidden_construct:os.{node.attr}"
        elif isinstance(node, ast.Name) and node.id in forbidden_os_name_aliases:
            return False, f"forbidden_construct:os.{forbidden_os_name_aliases[node.id]}"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in _L3_FORBIDDEN_CALL_NAMES:
                return False, f"forbidden_construct:call:{node.func.id}"
            if node.func.id in forbidden_os_name_aliases:
                return False, f"forbidden_construct:os.{forbidden_os_name_aliases[node.func.id]}"

    return True, None


def _collect_top_level_symbols(code: str) -> set[str]:
    tree = ast.parse(code)
    symbols: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbols.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    symbols.add(target.id)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name):
                symbols.add(node.target.id)
    return symbols


def _submission_files_sha256(files: Any) -> str:
    if isinstance(files, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
        return _canonical_json_sha256(files)
    try:
        return _canonical_json_sha256(files)
    except (TypeError, ValueError):
        return hashlib.sha256(repr(files).encode("utf-8", errors="replace")).hexdigest()


def evaluate_code_submission_blind(
    task: dict[str, Any],
    submission: dict[str, Any],
    *,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Topology-blind AST + isolated subprocess unittest evaluator for L-3 tasks."""
    timeout_val = _require_positive_float(timeout_s, "timeout_s")
    files = submission.get("files") if isinstance(submission, dict) else None
    sub_sha = _submission_files_sha256(files)

    if not isinstance(files, dict) or not files or not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items()):
        return {
            "passed": False,
            "score": 0.0,
            "tests_passed": 0,
            "tests_total": 0,
            "ast_ok": False,
            "failure_reason": "invalid_files_payload",
            "submission_sha256": sub_sha,
        }

    allowed_paths = set(task.get("required_files", ())) | set(task.get("starter_files", ()))
    for rel_path in sorted(files.keys()):
        bad = _check_safe_rel_path(rel_path, allowed_paths)
        if bad is not None:
            return {
                "passed": False,
                "score": 0.0,
                "tests_passed": 0,
                "tests_total": 0,
                "ast_ok": False,
                "failure_reason": f"invalid_path:{bad}",
                "submission_sha256": sub_sha,
            }

    missing = sorted(set(task.get("required_files", ())) - set(files.keys()))
    if missing:
        return {
            "passed": False,
            "score": 0.0,
            "tests_passed": 0,
            "tests_total": 0,
            "ast_ok": False,
            "failure_reason": f"missing_required_files:{','.join(missing)}",
            "submission_sha256": sub_sha,
        }

    for rel_path, code in sorted(files.items()):
        ok, err = _check_ast_safety(code, rel_path)
        if not ok:
            return {
                "passed": False,
                "score": 0.0,
                "tests_passed": 0,
                "tests_total": 0,
                "ast_ok": False,
                "failure_reason": err,
                "submission_sha256": sub_sha,
            }

    merged_files: dict[str, str] = dict(task.get("starter_files", {}))
    merged_files.update(files)

    for rel_path, req_syms in sorted(task.get("required_symbols", {}).items()):
        code = merged_files.get(rel_path)
        if code is None:
            return {
                "passed": False,
                "score": 0.0,
                "tests_passed": 0,
                "tests_total": 0,
                "ast_ok": True,
                "failure_reason": f"missing_symbols:{rel_path}:{','.join(req_syms)}",
                "submission_sha256": sub_sha,
            }
        present = _collect_top_level_symbols(code)
        missing_syms = [s for s in req_syms if s not in present]
        if missing_syms:
            return {
                "passed": False,
                "score": 0.0,
                "tests_passed": 0,
                "tests_total": 0,
                "ast_ok": True,
                "failure_reason": f"missing_symbols:{rel_path}:{','.join(missing_syms)}",
                "submission_sha256": sub_sha,
            }

    oracle_code = str(task.get("oracle_test_code", ""))
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
    }
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        for rel_path, code in merged_files.items():
            dest = tmp_path / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(code, encoding="utf-8")
        (tmp_path / "test_oracle_eval.py").write_text(oracle_code, encoding="utf-8")

        try:
            proc = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "-v", "test_oracle_eval"],
                cwd=tmp_dir,
                timeout=timeout_val,
                capture_output=True,
                text=True,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return {
                "passed": False,
                "score": 0.0,
                "tests_passed": 0,
                "tests_total": 0,
                "ast_ok": True,
                "failure_reason": f"timeout:{timeout_val}s",
                "submission_sha256": sub_sha,
            }

    stderr = proc.stderr or ""
    ran_match = re.search(r"Ran\s+(\d+)\s+tests?\s+in", stderr)
    tests_total = int(ran_match.group(1)) if ran_match else 0
    fail_match = re.search(r"failures=(\d+)", stderr)
    err_match = re.search(r"errors=(\d+)", stderr)
    skip_match = re.search(r"skipped=(\d+)", stderr)
    n_fail = int(fail_match.group(1)) if fail_match else 0
    n_err = int(err_match.group(1)) if err_match else 0
    n_skip = int(skip_match.group(1)) if skip_match else 0
    tests_passed = max(0, min(tests_total, tests_total - n_fail - n_err - n_skip))
    passed = (
        proc.returncode == 0
        and tests_total > 0
        and n_fail == 0
        and n_err == 0
        and n_skip == 0
    )
    score = round(tests_passed / tests_total, 6) if tests_total > 0 else 0.0
    if passed:
        failure_reason: str | None = None
    elif tests_total == 0:
        failure_reason = "no_tests_run"
    elif n_skip > 0 and n_fail == 0 and n_err == 0:
        failure_reason = f"skipped_tests:{n_skip}"
    else:
        failure_reason = f"oracle_failed:failures={n_fail},errors={n_err},skipped={n_skip}"

    return {
        "passed": passed,
        "score": score,
        "tests_passed": tests_passed,
        "tests_total": tests_total,
        "ast_ok": True,
        "failure_reason": failure_reason,
        "submission_sha256": sub_sha,
    }


# ---------------------------------------------------------------------------
# L-3 Calibration Gate, Manifest Freezer, Integrity & Live Arena Evaluator
# ---------------------------------------------------------------------------


def validate_calibration_band(
    pilot_results: dict[str, Sequence[Any]],
    *,
    low: float = CALIBRATION_BAND_LOW,
    high: float = CALIBRATION_BAND_HIGH,
    min_n: int = MIN_CALIBRATION_TASKS_PER_REGIME,
) -> dict[str, Any]:
    """Validate pilot pass rates fall inside the calibrated [low, high] band."""
    if isinstance(low, bool) or isinstance(high, bool) or not (0.0 <= float(low) < float(high) <= 1.0):
        raise ValueError(f"Invalid calibration band: low={low}, high={high}")
    _require_positive_int(min_n, "min_n")

    regimes_out: dict[str, dict[str, Any]] = {}
    all_ok = True
    for regime in REGIMES:
        outcomes = list(pilot_results.get(regime, ()))
        n = len(outcomes)
        n_pass = sum(
            1
            for x in outcomes
            if (bool(x.get("passed", False)) if isinstance(x, dict) else bool(x))
        )
        pass_rate = round(n_pass / n, 6) if n > 0 else 0.0
        if n < min_n:
            diagnosis = "insufficient_n"
            in_band = False
            delta = 0
        elif pass_rate < low:
            diagnosis = "floor_effect"
            in_band = False
            delta = -1
        elif pass_rate > high:
            diagnosis = "ceiling_effect"
            in_band = False
            delta = 1
        else:
            diagnosis = "in_band"
            in_band = True
            delta = 0
        if not in_band:
            all_ok = False
        regimes_out[regime] = {
            "n": n,
            "passed": n_pass,
            "n_pass": n_pass,
            "pass_rate": pass_rate,
            "diagnosis": diagnosis,
            "in_band": in_band,
            "recommended_difficulty_delta": delta,
        }

    return {
        "regimes": regimes_out,
        "all_regimes_calibrated": all_ok,
        "band": [float(low), float(high)],
        "min_n": int(min_n),
    }


def _manifest_hash_payload(manifest: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": manifest["schema_version"],
        "seed": manifest["seed"],
        "budget_spec": manifest["budget_spec"],
        "difficulty_by_regime": manifest["difficulty_by_regime"],
        "tasks_by_regime": manifest["tasks_by_regime"],
        "included_regimes": manifest.get("included_regimes", list(manifest["tasks_by_regime"].keys())),
        "excluded_regimes": manifest.get("excluded_regimes", {}),
    }


def freeze_experiment_manifest(
    tasks_by_regime: dict[str, list[dict[str, Any]]],
    calibration_summary: dict[str, Any],
    budget_spec: BudgetSpec,
    *,
    regimes: Sequence[str] | None = None,
    seed: int = 42,
    metadata: dict[str, Any] | None = None,
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    """Freeze a calibrated L-3 experiment manifest with canonical SHA-256."""
    if not isinstance(calibration_summary, dict):
        raise ValueError("Cannot freeze manifest: calibration_summary must be a dict")
    if not isinstance(budget_spec, BudgetSpec):
        raise ValueError("budget_spec must be a BudgetSpec instance")

    selected_regimes = list(regimes) if regimes is not None else list(tasks_by_regime.keys())
    if not selected_regimes:
        raise ValueError("Cannot freeze manifest: at least one regime must be selected")

    all_cal = bool(calibration_summary.get("all_regimes_calibrated"))
    cal_regimes = calibration_summary.get("regimes", {})
    if not isinstance(cal_regimes, dict):
        cal_regimes = {}

    for regime in selected_regimes:
        if regime not in REGIMES:
            raise ValueError(f"Unknown regime {regime!r}; expected one of {REGIMES}")
        items = tasks_by_regime.get(regime)
        if not isinstance(items, list) or not items:
            raise ValueError(f"tasks_by_regime[{regime!r}] must be a non-empty list")
        entry = cal_regimes.get(regime)
        reg_cal = bool(entry.get("calibrated") or entry.get("in_band")) if isinstance(entry, dict) else False
        if not (all_cal or reg_cal):
            raise ValueError(f"Cannot freeze manifest: regime {regime!r} is not calibrated")

    filtered_tasks = {r: tasks_by_regime[r] for r in selected_regimes}
    excluded_regimes: dict[str, Any] = {}
    for r in REGIMES:
        if r not in selected_regimes:
            diag = cal_regimes.get(r)
            excluded_regimes[r] = dict(diag) if isinstance(diag, dict) else {"reason": "not_selected"}

    difficulty_by_regime: dict[str, Any] = {}
    for regime in selected_regimes:
        diffs = sorted({int(t["difficulty"]) for t in filtered_tasks[regime]})
        difficulty_by_regime[regime] = diffs[0] if len(diffs) == 1 else diffs

    manifest_core: dict[str, Any] = {
        "schema_version": L3_SCHEMA_VERSION,
        "seed": int(seed),
        "budget_spec": budget_spec.to_dict(),
        "difficulty_by_regime": difficulty_by_regime,
        "tasks_by_regime": filtered_tasks,
        "included_regimes": selected_regimes,
        "excluded_regimes": excluded_regimes,
    }
    manifest_sha = _canonical_json_sha256(manifest_core)
    manifest: dict[str, Any] = dict(manifest_core)
    manifest["calibration_summary"] = calibration_summary
    manifest["metadata"] = dict(metadata) if isinstance(metadata, dict) else {}
    manifest["manifest_sha256"] = manifest_sha

    if out_path is not None:
        dest = Path(out_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(manifest, indent=2, allow_nan=False), encoding="utf-8")

    return manifest


def verify_manifest_integrity(manifest: dict[str, Any]) -> dict[str, Any]:
    """Verify canonical SHA-256 integrity of a frozen L-3 manifest."""
    expected = manifest.get("manifest_sha256") if isinstance(manifest, dict) else None
    try:
        core = _manifest_hash_payload(manifest)
        computed = _canonical_json_sha256(core)
    except (KeyError, TypeError, ValueError):
        return {
            "valid": False,
            "tamper_detected": True,
            "expected_sha256": expected,
            "computed_sha256": None,
        }
    valid = isinstance(expected, str) and expected == computed
    return {
        "valid": valid,
        "tamper_detected": not valid,
        "expected_sha256": expected,
        "computed_sha256": computed,
    }


def _render_l3_report_md(report: dict[str, Any]) -> str:
    lines = [
        "# Epic L-3 Live Topology Arena Evaluation Report",
        "",
        f"- Schema version: `{report['schema_version']}`",
        f"- Manifest SHA-256: `{report['manifest_sha256']}`",
        f"- Seed: `{report['seed']}`",
        f"- All budgets compliant: `{report['all_budgets_compliant']}`",
        f"- Single-agent zero coordination tokens: `{report['single_agent_zero_coord']}`",
        "",
    ]
    for regime, topo_map in report["arena_results"].items():
        lines.extend([
            f"## Regime {regime} ({REGIME_LABELS.get(regime, regime)})",
            "",
            "| Topology | n | pass@1 | mean_score | mean_tokens | coord_share | token_mult | minority_pres |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for topo, m in topo_map.items():
            mp_rate = m["minority_hypothesis_preservation_rate"]
            mp_str = f"{mp_rate:.3f}" if mp_rate is not None else "N/A"
            lines.append(
                f"| `{topo}` | {m['n_tasks']} | {m['pass_at_1']:.3f} | {m['mean_score']:.3f} | "
                f"{m['mean_tokens_used']:.1f} | {m['coord_token_share']:.3f} | "
                f"{m['token_multiplier_vs_single']:.3f} | {mp_str} |"
            )
        lines.append("")
    return "\n".join(lines)


def evaluate_live_arena_trials(
    manifest: dict[str, Any],
    trial_records: Sequence[dict[str, Any]],
    *,
    seed: int = 42,
    out_dir: str | Path | None = None,
    timeout_s: float = 10.0,
    fdr_q: float = 0.05,
    expected_model: str | None = None,
) -> dict[str, Any]:
    """Verify manifest integrity, budget compliance, and score live trial records blindly."""
    integrity = verify_manifest_integrity(manifest)
    if integrity["tamper_detected"]:
        raise ValueError("Manifest integrity verification failed (tamper_detected=True)")

    spec = BudgetSpec(**manifest["budget_spec"])
    task_index: dict[str, dict[str, Any]] = {}
    for regime, tasks in manifest["tasks_by_regime"].items():
        for task in tasks:
            task_index[task["task_id"]] = task

    seen_keys: set[tuple[str, str, str]] = set()
    trial_evals: list[dict[str, Any]] = []
    by_regime_topo: dict[str, dict[str, list[dict[str, Any]]]] = {}

    for idx, trial in enumerate(trial_records):
        trial_model = trial.get("model")
        if expected_model is not None and trial_model != expected_model:
            raise ValueError(
                f"Trial {idx}: model provenance mismatch (expected {expected_model!r}, got {trial_model!r})"
            )
        topology = str(trial.get("topology") or trial.get("arm_id") or "")
        if topology not in L3_LIVE_TOPOLOGIES:
            raise ValueError(f"Trial {idx}: invalid topology {topology!r}; expected one of {L3_LIVE_TOPOLOGIES}")
        task_id = str(trial.get("task_id", ""))
        if task_id not in task_index:
            raise ValueError(f"Trial {idx}: unknown task_id {task_id!r}")
        task = task_index[task_id]
        regime = task["regime"]
        usage = BudgetUsage(**trial["budget_usage"])
        usage.assert_within(spec)
        if topology == "strong_single_agent" and usage.coordination_tokens != 0:
            raise ValueError(
                f"Trial {idx}: strong_single_agent must have coordination_tokens == 0, got {usage.coordination_tokens}"
            )
        dedup_key = (regime, topology, task_id)
        if dedup_key in seen_keys:
            raise ValueError(f"Duplicate trial record for {dedup_key}")
        seen_keys.add(dedup_key)

        blind_eval = evaluate_code_submission_blind(
            task,
            {"files": trial.get("files", {})},
            timeout_s=timeout_s,
        )
        raw_mp = trial.get("minority_preserved")
        minority_preserved: bool | None = None if raw_mp is None else bool(raw_mp)
        record = {
            "regime": regime,
            "topology": topology,
            "task_id": task_id,
            "model": trial_model,
            "budget_usage": usage.to_dict(),
            "evaluation": blind_eval,
            "minority_preserved": minority_preserved,
        }
        trial_evals.append(record)
        by_regime_topo.setdefault(regime, {}).setdefault(topology, []).append(record)

    # Validate matched task sets across topologies within each regime present.
    for regime, topo_map in by_regime_topo.items():
        task_sets = {topo: {r["task_id"] for r in recs} for topo, recs in topo_map.items()}
        expected_set = next(iter(task_sets.values()))
        for topo, tset in task_sets.items():
            if tset != expected_set:
                raise ValueError(
                    f"Regime {regime}: unmatched task_id set for topology {topo!r}"
                )

    arena_results: dict[str, dict[str, dict[str, Any]]] = {}
    kill_pivot_summary: dict[str, dict[str, Any]] = {}
    all_topologies_seen: set[str] = set()

    for regime in sorted(by_regime_topo.keys()):
        topo_map = by_regime_topo[regime]
        single_mean_tokens: float | None = None
        if "strong_single_agent" in topo_map:
            s_recs = topo_map["strong_single_agent"]
            single_mean_tokens = sum(r["budget_usage"]["tokens_used"] for r in s_recs) / len(s_recs)

        regime_res: dict[str, dict[str, Any]] = {}
        ordered_outcomes: dict[str, list[int]] = {}
        for topo in sorted(topo_map.keys()):
            all_topologies_seen.add(topo)
            recs = sorted(topo_map[topo], key=lambda r: r["task_id"])
            n = len(recs)
            outcomes = [1 if r["evaluation"]["passed"] else 0 for r in recs]
            ordered_outcomes[topo] = outcomes
            total_tok = sum(r["budget_usage"]["tokens_used"] for r in recs)
            total_coord = sum(r["budget_usage"]["coordination_tokens"] for r in recs)
            mean_tok = total_tok / n
            mean_coord = total_coord / n
            mean_wall = sum(r["budget_usage"]["wall_clock_s"] for r in recs) / n
            mean_tools = sum(r["budget_usage"]["tool_calls"] for r in recs) / n
            mean_score = sum(r["evaluation"]["score"] for r in recs) / n
            pass_at_1 = sum(outcomes) / n
            tok_mult = (mean_tok / single_mean_tokens) if (single_mean_tokens and single_mean_tokens > 0) else 0.0
            arm_entry: dict[str, Any] = {
                "n_tasks": n,
                "pass_at_1": round(pass_at_1, 6),
                "mean_score": round(mean_score, 6),
                "mean_tokens_used": round(mean_tok, 6),
                "mean_coordination_tokens": round(mean_coord, 6),
                "coord_token_share": round((total_coord / total_tok) if total_tok > 0 else 0.0, 6),
                "token_multiplier_vs_single": round(tok_mult, 6),
                "mean_wall_clock_s": round(mean_wall, 6),
                "mean_tool_calls": round(mean_tools, 6),
                "budget_compliant": True,
            }
            if regime == "R3":
                observed_mp = [r["minority_preserved"] for r in recs if r["minority_preserved"] is not None]
                mp_rate: float | None = (
                    round(sum(1 for v in observed_mp if v) / len(observed_mp), 6)
                    if observed_mp
                    else None
                )
                arm_entry["minority_hypothesis_preservation_rate"] = mp_rate
                arm_entry["minority_preservation_observed_n"] = len(observed_mp)
                arm_entry["minority_preservation_missing_n"] = n - len(observed_mp)
            else:
                arm_entry["minority_hypothesis_preservation_rate"] = 0.0
            regime_res[topo] = arm_entry
        arena_results[regime] = regime_res

        if "matched_budget_best_of_n" in ordered_outcomes:
            base_out = ordered_outcomes["matched_budget_best_of_n"]
            kp_map: dict[str, Any] = {}
            for topo, out_vec in ordered_outcomes.items():
                if topo == "matched_budget_best_of_n":
                    continue
                kp_map[topo] = evaluate_kill_pivot(
                    out_vec,
                    base_out,
                    min_delta=0.05,
                    alpha=0.05,
                    seed=seed,
                )
            kill_pivot_summary[regime] = kp_map

    missing_coverage: dict[str, dict[str, list[str]]] = {}
    for regime, tasks in manifest["tasks_by_regime"].items():
        expected_ids = {t["task_id"] for t in tasks}
        for topo in L3_LIVE_TOPOLOGIES:
            seen_ids = {r["task_id"] for r in by_regime_topo.get(regime, {}).get(topo, [])}
            missing_ids = sorted(expected_ids - seen_ids)
            if missing_ids:
                missing_coverage.setdefault(regime, {})[topo] = missing_ids

    cohort_complete = len(missing_coverage) == 0 and len(manifest["tasks_by_regime"]) > 0
    verdict_withheld = not cohort_complete
    fdr_by_regime: dict[str, dict[str, Any]] = {}
    if verdict_withheld:
        kill_pivot_summary = {}
    else:
        for r in sorted(kill_pivot_summary.keys()):
            fdr_by_regime[r] = _apply_bh_fdr_to_kill_pivot(kill_pivot_summary[r], fdr_q=fdr_q)

    fdr_summary: dict[str, Any] = {
        "fdr_q": float(fdr_q),
        "method": "benjamini_hochberg",
        "by_regime": fdr_by_regime,
    }

    regimes_report: dict[str, dict[str, Any]] = {
        r: {
            "regime_label": REGIME_LABELS[r],
            "arms": arena_results[r],
            "verdict": (
                {}
                if verdict_withheld
                else (
                    {topo: kp["status"] for topo, kp in kill_pivot_summary[r].items()}
                    if r in kill_pivot_summary
                    else {}
                )
            ),
        }
        for r in sorted(arena_results.keys())
    }

    report: dict[str, Any] = {
        "schema_version": L3_SCHEMA_VERSION,
        "manifest_sha256": integrity["expected_sha256"],
        "integrity": integrity,
        "seed": int(seed),
        "budget_spec": spec.to_dict(),
        "topologies": sorted(all_topologies_seen),
        "regimes": regimes_report,
        "arena_results": arena_results,
        "kill_pivot_summary": kill_pivot_summary,
        "fdr_summary": fdr_summary,
        "trial_evaluations": trial_evals,
        "cohort_complete": cohort_complete,
        "verdict_withheld": verdict_withheld,
        "missing_coverage": missing_coverage,
        "all_budgets_compliant": bool(trial_evals) and cohort_complete,
        "single_agent_zero_coord": True,
    }
    if expected_model is not None:
        report["expected_model"] = expected_model

    if out_dir is not None:
        dest_dir = Path(out_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        json_path = dest_dir / "evaluation_report.json"
        md_path = dest_dir / "evaluation_report.md"
        receipts_path = dest_dir / "receipts_sha256.json"
        json_bytes = json.dumps(report, indent=2, allow_nan=False).encode("utf-8")
        md_bytes = _render_l3_report_md(report).encode("utf-8")
        json_path.write_bytes(json_bytes)
        md_path.write_bytes(md_bytes)
        receipts = {
            "manifest_sha256": integrity["expected_sha256"],
            "evaluation_report.json": hashlib.sha256(json_bytes).hexdigest(),
            "evaluation_report.md": hashlib.sha256(md_bytes).hexdigest(),
        }
        receipts_path.write_text(json.dumps(receipts, indent=2, allow_nan=False), encoding="utf-8")

    return report


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="5-Topology Organizational Arena & Brier/BTS Peer-Audit Calibrator"
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run the full stratified arena and verify all contract invariants.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit strictly valid JSON to stdout.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministic PRNG seed (default: 42).",
    )
    parser.add_argument(
        "--tasks-per-regime",
        type=int,
        default=30,
        help="Number of tasks per regime R1/R2/R3 (default: 30).",
    )
    parser.add_argument(
        "--l3-generate-tasks",
        action="store_true",
        help="Generate Epic L-3 multi-file coding task suite.",
    )
    parser.add_argument(
        "--l3-regime",
        default="all",
        choices=("R1", "R2", "R3", "all"),
        help="Regime for Epic L-3 task generation (default: all).",
    )
    parser.add_argument(
        "--l3-difficulty",
        type=int,
        default=3,
        help="Difficulty 1..5 for Epic L-3 task generation (default: 3).",
    )
    parser.add_argument(
        "--l3-n-tasks",
        type=int,
        default=8,
        help="Number of tasks per regime for Epic L-3 generation (default: 8).",
    )
    parser.add_argument(
        "--l3-out",
        default=None,
        help="Optional output JSON path for generated L-3 tasks.",
    )
    parser.add_argument(
        "--l3-evaluate-trials",
        action="store_true",
        help="Evaluate Epic L-3 live trial records against a frozen manifest.",
    )
    parser.add_argument(
        "--l3-manifest",
        default=None,
        help="Path to frozen L-3 experiment manifest JSON.",
    )
    parser.add_argument(
        "--l3-trials",
        default=None,
        help="Path to L-3 trial records JSON list.",
    )
    parser.add_argument(
        "--l3-out-dir",
        default=None,
        help="Optional output directory for L-3 evaluation reports and SHA-256 receipts.",
    )
    parser.add_argument(
        "--l3-timeout-s",
        type=float,
        default=10.0,
        help="Per-trial subprocess timeout in seconds for blind evaluation (default: 10.0).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.l3_generate_tasks:
        regimes = REGIMES if args.l3_regime == "all" else (args.l3_regime,)
        payload: dict[str, Any] = {
            "schema_version": L3_SCHEMA_VERSION,
            "seed": args.seed,
            "difficulty": args.l3_difficulty,
            "n_tasks_per_regime": args.l3_n_tasks,
            "tasks_by_regime": {
                r: generate_l3_code_tasks(
                    r,
                    n_tasks=args.l3_n_tasks,
                    seed=args.seed,
                    difficulty=args.l3_difficulty,
                )
                for r in regimes
            },
        }
        if args.l3_out is not None:
            out_path = Path(args.l3_out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=False, allow_nan=False))
        else:
            counts = {r: len(v) for r, v in payload["tasks_by_regime"].items()}
            print(f"l3_schema_version={L3_SCHEMA_VERSION} seed={args.seed} counts={counts}")
        return 0
    if args.l3_evaluate_trials:
        if not args.l3_manifest or not args.l3_trials:
            raise ValueError("--l3-evaluate-trials requires both --l3-manifest and --l3-trials")
        manifest = json.loads(Path(args.l3_manifest).read_text(encoding="utf-8"))
        trial_records = json.loads(Path(args.l3_trials).read_text(encoding="utf-8"))
        payload = evaluate_live_arena_trials(
            manifest,
            trial_records,
            seed=args.seed,
            out_dir=args.l3_out_dir,
            timeout_s=args.l3_timeout_s,
        )
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=False, allow_nan=False))
        else:
            print(
                f"l3_schema_version={L3_SCHEMA_VERSION} manifest_sha256={payload['manifest_sha256'][:12]} "
                f"all_budgets_compliant={payload['all_budgets_compliant']}"
            )
        return 0
    if args.self_test:
        payload = run_self_test(seed=args.seed, tasks_per_regime=args.tasks_per_regime)
        ok = bool(payload["self_test_passed"])
    else:
        payload = run_arena(seed=args.seed, tasks_per_regime=args.tasks_per_regime)
        ok = True
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=False, allow_nan=False))
    else:
        print(f"schema_version={payload['schema_version']} seed={payload['seed']} self_test_passed={payload.get('self_test_passed', 'n/a')}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
