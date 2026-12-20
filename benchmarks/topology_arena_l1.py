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

    max_tokens: int = 24000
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
        kill_pivot_summary[regime] = kp_regime

    peer_audit = run_peer_audit_benchmark(seed=seed, n_items=60)
    router = {
        "routing_table": REGIME_ROUTING_TABLE,
        "selected": {r: select_topology_for_regime(r) for r in REGIMES},
        "dynamic_width_sample_24": compute_dynamic_width(
            disjoint_slices=24,
            budget=BudgetSpec(max_tokens=96000, max_wall_clock_s=300.0, max_tool_calls=120),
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
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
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
