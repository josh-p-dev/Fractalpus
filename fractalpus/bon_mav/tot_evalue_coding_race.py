"""Speculative multi-branch Tree-of-Thoughts coding race with anytime-valid e-value pruning.

Runs multiple diverse coding strategy branches in parallel under OS-headroom
and HTTP backpressure control (``AIMDBackpressureController``), evaluates
incremental verification checkpoints (AST validity, Ruff lint cleanliness,
unit-test pass fraction, and optional hosted Jev System-1 scoring), and prunes
provably dominated branches early using pairwise anytime-valid betting
supermartingale e-values (Ville's inequality).
"""

from __future__ import annotations

import ast
import hashlib
import math
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    BudgetLedger,
    InsufficientBudgetError,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
)
from fractalpus.octopus_ledger.emitter import (
    emit_decision_effect,
    normalize_provenance,
)
from fractalpus.sovereign.ephemeral_mind import (
    EphemeralMindSpec,
    IndividualCartridge,
)
from fractalpus.sovereign.hyper_squad_runner import (
    AIMDBackpressureController,
    HyperSquadRunner,
    _extract_rate_limit_info,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "DEFAULT_ALGORITHMIC_STRATEGIES",
    "DEFAULT_BET_FRACTION",
    "DEFAULT_CHECKPOINT_WEIGHTS",
    "DEFAULT_PRUNE_THRESHOLD",
    "BranchRaceState",
    "BranchStepOutput",
    "BranchStrategySpec",
    "CodingRaceResult",
    "RaceConfig",
    "SequentialEValueTracker",
    "VerificationCheckpoint",
    "build_ephemeral_branch_spec",
    "build_strategy_specs",
    "evaluate_checkpoint",
    "run_tot_evalue_coding_race",
]

PRODUCER_ID: str = "fractalpus.bon_mav.tot_evalue_coding_race"
CONSUMER_ID: str = "fractalpus.bon_mav.tot_evalue_coding_race.select_winning_branch"
ACTIVATION_MECHANISM: str = "fractalpus.bon_mav.tot_evalue_coding_race.run_tot_evalue_coding_race"

DEFAULT_PRUNE_THRESHOLD: float = 20.0
DEFAULT_BET_FRACTION: float = 0.95
DEFAULT_CHECKPOINT_WEIGHTS: dict[str, float] = {
    "ast_valid": 0.25,
    "ruff_clean": 0.20,
    "unit_pass_fraction": 0.35,
    "jev_s1_score": 0.20,
}

_REQUIRED_WEIGHT_KEYS: tuple[str, ...] = (
    "ast_valid",
    "ruff_clean",
    "unit_pass_fraction",
    "jev_s1_score",
)
_SUPPORTED_PROVENANCE_DEFAULTS: frozenset[str] = frozenset(
    {PROVENANCE_LIVE, PROVENANCE_SYNTHETIC}
)
_LOG_OVERFLOW_THRESHOLD: float = 709.0

DEFAULT_ALGORITHMIC_STRATEGIES: tuple[dict[str, str], ...] = (
    {
        "strategy_name": "minimal_direct",
        "system_prompt": (
            "Write the smallest, cleanest, most direct Python solution using "
            "clear stdlib primitives with zero unnecessary abstraction."
        ),
    },
    {
        "strategy_name": "functional_immutable",
        "system_prompt": (
            "Solve the task with pure functions, immutable data structures, "
            "and explicit return values free of hidden mutation."
        ),
    },
    {
        "strategy_name": "defensive_explicit",
        "system_prompt": (
            "Prioritize strict input validation, explicit edge-case handling, "
            "clear type annotations, and informative error messages."
        ),
    },
    {
        "strategy_name": "algorithmic_optimal",
        "system_prompt": (
            "Optimize asymptotic time and space complexity using the strongest "
            "appropriate algorithm and data structure."
        ),
    },
    {
        "strategy_name": "modular_decomposed",
        "system_prompt": (
            "Decompose the solution into cohesive, single-responsibility helper "
            "functions with readable contracts and shallow control flow."
        ),
    },
    {
        "strategy_name": "iterative_low_alloc",
        "system_prompt": (
            "Favor iterative loops, generators, and minimal temporary "
            "allocations to avoid recursion limits and memory overhead."
        ),
    },
    {
        "strategy_name": "table_driven",
        "system_prompt": (
            "Express branching rules, mappings, and state transitions via "
            "compact lookup tables or dispatch dictionaries."
        ),
    },
    {
        "strategy_name": "recursive_divide_conquer",
        "system_prompt": (
            "Structure the solution with clear divide-and-conquer recursion, "
            "explicit base cases, and clean subproblem combination."
        ),
    },
)


def _clamp_unit(value: Any, *, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    fval = float(value)
    if not math.isfinite(fval):
        return default
    if fval < 0.0:
        return 0.0
    if fval > 1.0:
        return 1.0
    return fval


def _validate_finite_non_negative(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number >= 0, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0:
        raise ValueError(f"{name} must be a finite number >= 0, got {value!r}")
    return fval


def _validate_checkpoint_weights(weights: Mapping[str, Any]) -> dict[str, float]:
    if not isinstance(weights, Mapping) or not weights:
        raise ValueError("checkpoint_weights must be a non-empty mapping of positive finite floats")
    normalized: dict[str, float] = {}
    for key, raw_val in weights.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"checkpoint_weights keys must be non-empty strings, got {key!r}")
        if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
            raise ValueError(
                f"checkpoint_weights[{key!r}] must be a positive finite float, got {raw_val!r}"
            )
        fval = float(raw_val)
        if not math.isfinite(fval) or fval <= 0.0:
            raise ValueError(
                f"checkpoint_weights[{key!r}] must be a positive finite float, got {raw_val!r}"
            )
        normalized[key.strip()] = fval
    if not normalized:
        raise ValueError("checkpoint_weights must contain at least one positive weight")
    return normalized


@dataclass(frozen=True)
class BranchStrategySpec:
    """Configuration for one speculative coding strategy branch."""

    branch_id: str
    strategy_name: str
    system_prompt: str
    max_steps: int = 6
    estimated_step_cost_usd: float = 0.001
    routing_mode: str = "fast"
    reasoning_effort: str = "none"
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.branch_id, str) or not self.branch_id.strip():
            raise ValueError("branch_id must be a non-empty string")
        if not isinstance(self.strategy_name, str) or not self.strategy_name.strip():
            raise ValueError("strategy_name must be a non-empty string")
        if isinstance(self.max_steps, bool) or not isinstance(self.max_steps, int) or self.max_steps < 1:
            raise ValueError(f"max_steps must be an integer >= 1, got {self.max_steps!r}")
        _validate_finite_non_negative("estimated_step_cost_usd", self.estimated_step_cost_usd)

    def to_dict(self) -> dict[str, Any]:
        return {
            "branch_id": self.branch_id,
            "strategy_name": self.strategy_name,
            "system_prompt": self.system_prompt,
            "max_steps": self.max_steps,
            "estimated_step_cost_usd": self.estimated_step_cost_usd,
            "routing_mode": self.routing_mode,
            "reasoning_effort": self.reasoning_effort,
            "metadata": dict(self.metadata),
        }


def build_strategy_specs(
    num_branches: int,
    *,
    max_steps: int = 6,
    estimated_step_cost_usd: float = 0.001,
    routing_mode: str = "fast",
    reasoning_effort: str = "none",
) -> list[BranchStrategySpec]:
    """Build ``num_branches`` diverse strategy specs cycling cleanly over defaults."""
    if isinstance(num_branches, bool) or not isinstance(num_branches, int) or num_branches < 1:
        raise ValueError(f"num_branches must be an integer >= 1, got {num_branches!r}")
    strategy_count = len(DEFAULT_ALGORITHMIC_STRATEGIES)
    specs: list[BranchStrategySpec] = []
    for idx in range(num_branches):
        template = DEFAULT_ALGORITHMIC_STRATEGIES[idx % strategy_count]
        cycle = idx // strategy_count
        strategy_name = template["strategy_name"]
        suffix = f"_{cycle + 1}" if cycle > 0 else ""
        branch_id = f"branch-{idx:02d}-{strategy_name}{suffix}"
        specs.append(
            BranchStrategySpec(
                branch_id=branch_id,
                strategy_name=strategy_name,
                system_prompt=template["system_prompt"],
                max_steps=max_steps,
                estimated_step_cost_usd=estimated_step_cost_usd,
                routing_mode=routing_mode,
                reasoning_effort=reasoning_effort,
                metadata={"strategy_index": idx, "strategy_cycle": cycle},
            )
        )
    return specs


@dataclass(frozen=True)
class BranchStepOutput:
    """Output emitted by a single speculative branch step."""

    branch_id: str
    step_index: int
    code: str
    patch_diff: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    unit_pass_fraction: float | None = None
    jev_s1_score: float | None = None
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _validate_finite_non_negative("cost_usd", self.cost_usd)
        for field_name in ("tokens_in", "tokens_out"):
            val = getattr(self, field_name)
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ValueError(f"{field_name} must be an integer >= 0, got {val!r}")
        for score_name in ("unit_pass_fraction", "jev_s1_score"):
            sval = getattr(self, score_name)
            if sval is not None and (
                isinstance(sval, bool)
                or not isinstance(sval, (int, float))
                or not math.isfinite(float(sval))
            ):
                raise ValueError(f"{score_name} must be a finite number or None, got {sval!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "branch_id": self.branch_id,
            "step_index": self.step_index,
            "code": self.code,
            "patch_diff": self.patch_diff,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": self.cost_usd,
            "unit_pass_fraction": self.unit_pass_fraction,
            "jev_s1_score": self.jev_s1_score,
            "error": self.error,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class VerificationCheckpoint:
    """Incremental verification checkpoint scored after a branch step."""

    step_index: int
    branch_id: str
    ast_valid: bool
    ruff_clean: bool
    unit_pass_fraction: float
    jev_s1_score: float
    composite_score: float
    code: str = ""
    patch_diff: str = ""
    cost_usd: float = 0.0
    ruff_backend: str = "unavailable_fallback"
    jev_backend: str = "deterministic_fallback"
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "branch_id": self.branch_id,
            "ast_valid": self.ast_valid,
            "ruff_clean": self.ruff_clean,
            "unit_pass_fraction": self.unit_pass_fraction,
            "jev_s1_score": self.jev_s1_score,
            "composite_score": self.composite_score,
            "code": self.code,
            "patch_diff": self.patch_diff,
            "cost_usd": self.cost_usd,
            "ruff_backend": self.ruff_backend,
            "jev_backend": self.jev_backend,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class BranchRaceState:
    """Final or snapshot state for a single branch in the coding race."""

    branch_id: str
    strategy_name: str
    status: str
    steps_executed: int
    max_steps: int
    latest_score: float
    mean_score: float
    best_checkpoint: VerificationCheckpoint | None
    checkpoints: tuple[VerificationCheckpoint, ...]
    cost_usd: float
    tokens_in: int
    tokens_out: int
    pruned_at_step: int | None = None
    pruned_by_branch_id: str | None = None
    prune_e_value: float | None = None
    retries_429: int = 0
    error: str | None = None
    steps_failed: int = 0
    failed_cost_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "branch_id": self.branch_id,
            "strategy_name": self.strategy_name,
            "status": self.status,
            "steps_executed": self.steps_executed,
            "steps_failed": self.steps_failed,
            "max_steps": self.max_steps,
            "latest_score": self.latest_score,
            "mean_score": self.mean_score,
            "best_checkpoint": self.best_checkpoint.to_dict() if self.best_checkpoint else None,
            "checkpoints": [cp.to_dict() for cp in self.checkpoints],
            "cost_usd": self.cost_usd,
            "failed_cost_usd": self.failed_cost_usd,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "pruned_at_step": self.pruned_at_step,
            "pruned_by_branch_id": self.pruned_by_branch_id,
            "prune_e_value": self.prune_e_value,
            "retries_429": self.retries_429,
            "error": self.error,
        }


@dataclass(frozen=True)
class RaceConfig:
    """Validated configuration for ``run_tot_evalue_coding_race``."""

    prune_threshold: float = DEFAULT_PRUNE_THRESHOLD
    bet_fraction: float = DEFAULT_BET_FRACTION
    max_steps: int = 6
    min_steps_before_prune: int = 1
    estimated_step_cost_usd: float = 0.001
    budget_scope_key: str = "tot_evalue_coding_race"
    checkpoint_weights: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_CHECKPOINT_WEIGHTS)
    )
    use_ruff: bool = True
    use_jev: bool = False
    max_retries_429: int = 3
    fwer_adjust: bool = False
    stop_on_single_survivor: bool = False
    verify_winner_with_bon_mav: bool = False
    provenance: str = PROVENANCE_LIVE
    ops_dir: str | None = None
    repo_root: str | None = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.prune_threshold, bool)
            or not isinstance(self.prune_threshold, (int, float))
            or not math.isfinite(float(self.prune_threshold))
            or float(self.prune_threshold) <= 1.0
        ):
            raise ValueError(
                f"prune_threshold must be a finite number > 1.0, got {self.prune_threshold!r}"
            )
        if (
            isinstance(self.bet_fraction, bool)
            or not isinstance(self.bet_fraction, (int, float))
            or not math.isfinite(float(self.bet_fraction))
            or not (0.0 < float(self.bet_fraction) < 1.0)
        ):
            raise ValueError(
                f"bet_fraction must be a finite float in (0.0, 1.0), got {self.bet_fraction!r}"
            )
        if isinstance(self.max_steps, bool) or not isinstance(self.max_steps, int) or self.max_steps < 1:
            raise ValueError(f"max_steps must be an integer >= 1, got {self.max_steps!r}")
        if (
            isinstance(self.min_steps_before_prune, bool)
            or not isinstance(self.min_steps_before_prune, int)
            or self.min_steps_before_prune < 1
        ):
            raise ValueError(
                "min_steps_before_prune must be an integer >= 1, "
                f"got {self.min_steps_before_prune!r}"
            )
        _validate_finite_non_negative("estimated_step_cost_usd", self.estimated_step_cost_usd)
        if not isinstance(self.budget_scope_key, str) or not self.budget_scope_key.strip():
            raise ValueError("budget_scope_key must be a non-empty string")
        if (
            isinstance(self.max_retries_429, bool)
            or not isinstance(self.max_retries_429, int)
            or self.max_retries_429 < 0
        ):
            raise ValueError(
                f"max_retries_429 must be an integer >= 0, got {self.max_retries_429!r}"
            )
        normalize_provenance(self.provenance, strict=True)
        normalized_weights = _validate_checkpoint_weights(self.checkpoint_weights)
        object.__setattr__(self, "checkpoint_weights", normalized_weights)
        object.__setattr__(self, "prune_threshold", float(self.prune_threshold))
        object.__setattr__(self, "bet_fraction", float(self.bet_fraction))
        object.__setattr__(self, "estimated_step_cost_usd", float(self.estimated_step_cost_usd))

    def to_dict(self) -> dict[str, Any]:
        return {
            "prune_threshold": self.prune_threshold,
            "bet_fraction": self.bet_fraction,
            "max_steps": self.max_steps,
            "min_steps_before_prune": self.min_steps_before_prune,
            "estimated_step_cost_usd": self.estimated_step_cost_usd,
            "budget_scope_key": self.budget_scope_key,
            "checkpoint_weights": dict(self.checkpoint_weights),
            "use_ruff": self.use_ruff,
            "use_jev": self.use_jev,
            "max_retries_429": self.max_retries_429,
            "fwer_adjust": self.fwer_adjust,
            "stop_on_single_survivor": self.stop_on_single_survivor,
            "verify_winner_with_bon_mav": self.verify_winner_with_bon_mav,
            "provenance": self.provenance,
            "ops_dir": self.ops_dir,
            "repo_root": self.repo_root,
        }


@dataclass(frozen=True)
class CodingRaceResult:
    """Complete result emitted at the end of a Tree-of-Thoughts coding race."""

    race_id: str
    winner_branch_id: str | None
    winning_patch: str
    winning_code: str
    winning_score: float
    winning_checkpoint: VerificationCheckpoint | None
    branches: tuple[BranchRaceState, ...]
    pruned_branch_ids: tuple[str, ...]
    leader_history: tuple[dict[str, Any], ...]
    e_value_history: tuple[dict[str, Any], ...]
    total_steps_executed: int
    total_steps_budgeted: int
    steps_saved: int
    total_cost_usd: float
    estimated_budget_saved_usd: float
    retries_429: int
    backpressure_telemetry: dict[str, Any]
    budget_snapshot: dict[str, Any] | None
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]
    provenance: str
    winner_verification: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "race_id": self.race_id,
            "winner_branch_id": self.winner_branch_id,
            "winning_patch": self.winning_patch,
            "winning_code": self.winning_code,
            "winning_score": self.winning_score,
            "winning_checkpoint": (
                self.winning_checkpoint.to_dict() if self.winning_checkpoint else None
            ),
            "branches": [b.to_dict() for b in self.branches],
            "pruned_branch_ids": list(self.pruned_branch_ids),
            "leader_history": [dict(item) for item in self.leader_history],
            "e_value_history": [dict(item) for item in self.e_value_history],
            "total_steps_executed": self.total_steps_executed,
            "total_steps_budgeted": self.total_steps_budgeted,
            "steps_saved": self.steps_saved,
            "total_cost_usd": self.total_cost_usd,
            "estimated_budget_saved_usd": self.estimated_budget_saved_usd,
            "retries_429": self.retries_429,
            "backpressure_telemetry": dict(self.backpressure_telemetry),
            "budget_snapshot": (
                dict(self.budget_snapshot) if self.budget_snapshot is not None else None
            ),
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
            "provenance": self.provenance,
            "winner_verification": (
                dict(self.winner_verification)
                if self.winner_verification is not None
                else None
            ),
        }


class SequentialEValueTracker:
    """Pairwise anytime-valid betting supermartingale tracker for branch pruning.

    Under the conditional null hypothesis given the prior filtration
    ``F_{t-1}``, ``H_0: E[d_t | F_{t-1}] <= 0`` for all ``t >= 1`` (where
    ``d_t = score_{a,t} - score_{b,t} in [-1, 1]`` and ``bet_fraction in (0, 1)``
    is fixed/predictable), which is strictly stronger than a mere marginal
    equal-means null. Each round updates
    ``log_e[(a, b)] += log(1 + bet_fraction * d_t)`` with scores clamped to
    ``[0.0, 1.0]``. Because ``0 < bet_fraction < 1``, every multiplicative
    factor is strictly positive.

    By Ville's inequality, for a **single fixed ordered pair ``(a, b)``**,
    ``P_{H_0}(exists t >= 1 : E_t(a, b) >= prune_threshold) <= 1 / prune_threshold``.
    Race-wide family-wise error control across all ``K * (K - 1)`` ordered pairs
    and adaptive leader selection requires multiplicity adjustment (e.g.,
    Bonferroni or alpha-spending) and is not automatically bounded by
    ``1 / prune_threshold``.
    """

    def __init__(
        self,
        *,
        prune_threshold: float = DEFAULT_PRUNE_THRESHOLD,
        bet_fraction: float = DEFAULT_BET_FRACTION,
        fwer_num_branches: int | None = None,
    ) -> None:
        if (
            isinstance(prune_threshold, bool)
            or not isinstance(prune_threshold, (int, float))
            or not math.isfinite(float(prune_threshold))
            or float(prune_threshold) <= 1.0
        ):
            raise ValueError(
                f"prune_threshold must be a finite number > 1.0, got {prune_threshold!r}"
            )
        if (
            isinstance(bet_fraction, bool)
            or not isinstance(bet_fraction, (int, float))
            or not math.isfinite(float(bet_fraction))
            or not (0.0 < float(bet_fraction) < 1.0)
        ):
            raise ValueError(
                f"bet_fraction must be a finite float in (0.0, 1.0), got {bet_fraction!r}"
            )
        if fwer_num_branches is not None and (
            isinstance(fwer_num_branches, bool)
            or not isinstance(fwer_num_branches, int)
            or fwer_num_branches < 2
        ):
            raise ValueError(
                f"fwer_num_branches must be an integer >= 2 or None, got {fwer_num_branches!r}"
            )
        self.prune_threshold: float = float(prune_threshold)
        self.bet_fraction: float = float(bet_fraction)
        self.fwer_num_branches: int | None = fwer_num_branches
        self._log_e: dict[tuple[str, str], float] = {}
        self._history: list[dict[str, Any]] = []
        self._step_count: int = 0

    def update(self, step_scores: Mapping[str, float]) -> dict[str, Any]:
        """Update pairwise log e-values for all ordered branch pairs present this step."""
        self._step_count += 1
        clamped: dict[str, float] = {
            str(branch_id): _clamp_unit(score, default=0.0)
            for branch_id, score in step_scores.items()
        }
        branch_ids = sorted(clamped.keys())
        max_e_values: dict[str, float] = {}
        for branch_a in branch_ids:
            score_a = clamped[branch_a]
            best_for_a = 1.0
            for branch_b in branch_ids:
                if branch_a == branch_b:
                    continue
                delta = score_a - clamped[branch_b]
                factor = 1.0 + self.bet_fraction * delta
                key = (branch_a, branch_b)
                new_log = self._log_e.get(key, 0.0) + math.log(factor)
                self._log_e[key] = new_log
                e_val = self._safe_exp(new_log)
                best_for_a = max(best_for_a, e_val)
            max_e_values[branch_a] = best_for_a

        entry: dict[str, Any] = {
            "step": self._step_count,
            "scores": dict(clamped),
            "max_e_values": dict(max_e_values),
        }
        self._history.append(entry)
        return dict(entry)

    @staticmethod
    def _safe_exp(log_val: float) -> float:
        if math.isnan(log_val) or log_val == float("-inf"):
            return 0.0
        if log_val > _LOG_OVERFLOW_THRESHOLD:
            return float("inf")
        return max(math.exp(log_val), 0.0)

    def effective_threshold(self, num_branches: int | None = None) -> float:
        """Return the effective pruning threshold with optional Bonferroni FWER guard."""
        k = num_branches if num_branches is not None else self.fwer_num_branches
        if k is not None and not isinstance(k, bool) and isinstance(k, int) and k >= 2:
            return self.prune_threshold * float(k * (k - 1))
        return self.prune_threshold

    def log_e_value(self, leader_id: str, challenger_id: str) -> float:
        """Return the cumulative log e-value testing ``leader_id`` beats ``challenger_id``."""
        return self._log_e.get((leader_id, challenger_id), 0.0)

    def e_value(self, leader_id: str, challenger_id: str) -> float:
        """Return the anytime-valid e-value (``inf`` on overflow above ``exp(709)``)."""
        return self._safe_exp(self.log_e_value(leader_id, challenger_id))

    def should_prune(
        self,
        leader_id: str,
        challenger_id: str,
        *,
        num_branches: int | None = None,
    ) -> tuple[bool, float]:
        """Return ``(prune, e_value)`` testing whether ``leader_id`` dominates ``challenger_id``.

        The ``1 / prune_threshold`` Ville bound applies to this single fixed
        ordered pair ``(leader_id, challenger_id)`` under the conditional null
        ``H_0: E[d_t | F_{t-1}] <= 0``. When ``fwer_num_branches`` (or
        ``num_branches``) is provided with ``K >= 2``, the Bonferroni FWER guard
        scales the threshold by ``K * (K - 1)`` across all ordered pairs.
        """
        e_val = self.e_value(leader_id, challenger_id)
        if math.isnan(e_val):
            return (False, 0.0)
        return (e_val >= self.effective_threshold(num_branches=num_branches), e_val)

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of tracker parameters and history."""
        return {
            "prune_threshold": self.prune_threshold,
            "bet_fraction": self.bet_fraction,
            "fwer_num_branches": self.fwer_num_branches,
            "effective_prune_threshold": self.effective_threshold(),
            "steps": self._step_count,
            "pairs": {
                f"{a}->{b}": self._safe_exp(val) for (a, b), val in sorted(self._log_e.items())
            },
            "history": [dict(item) for item in self._history],
        }


def _check_ast_valid(code: str) -> bool:
    if not isinstance(code, str) or not code.strip():
        return False
    try:
        ast.parse(code)
    except SyntaxError:
        return False
    return True


def _run_ruff_check(
    code: str,
    *,
    ast_valid: bool,
    config: RaceConfig,
    ruff_checker: Callable[[str], bool] | None,
    ruff_cache: dict[str, bool] | None,
    cache_lock: threading.Lock | None,
) -> tuple[bool, str]:
    if ruff_checker is not None:
        return bool(ruff_checker(code)), "evaluator"
    if not config.use_ruff:
        return ast_valid, "unavailable_fallback"
    ruff_bin = shutil.which("ruff")
    if ruff_bin is None:
        return ast_valid, "unavailable_fallback"

    digest = hashlib.sha256(code.encode("utf-8", errors="replace")).hexdigest()
    if ruff_cache is not None:
        if cache_lock is not None:
            with cache_lock:
                if digest in ruff_cache:
                    return ruff_cache[digest], "ruff_cli"
        elif digest in ruff_cache:
            return ruff_cache[digest], "ruff_cli"

    try:
        proc = subprocess.run(
            [ruff_bin, "check", "--stdin-filename", "candidate.py", "--no-cache", "-"],
            input=code,
            text=True,
            capture_output=True,
            timeout=10.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        clean = proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return ast_valid, "unavailable_fallback"

    if ruff_cache is not None:
        if cache_lock is not None:
            with cache_lock:
                ruff_cache[digest] = clean
        else:
            ruff_cache[digest] = clean
    return clean, "ruff_cli"


def _deterministic_jev_fallback(
    code: str,
    *,
    ast_valid: bool,
    ruff_clean: bool,
    unit_pass_fraction: float,
) -> float:
    if not ast_valid:
        return 0.0
    score = 0.25
    if ruff_clean:
        score += 0.25
    score += 0.35 * unit_pass_fraction
    stripped = code.strip()
    if "def " in stripped or "class " in stripped:
        score += 0.15
    return _clamp_unit(score)


def _extract_jev_normalized_score(target: Any) -> float | None:
    """Normalize a hosted Jev ``candidate_quality`` answer into ``[0.0, 1.0]``."""
    if isinstance(target, (int, float)) and not isinstance(target, bool):
        fval = float(target)
        if not math.isfinite(fval):
            return None
        return _clamp_unit(fval / 2.0 if fval > 1.0 else fval)

    if isinstance(target, Mapping):
        for key in ("expected_score", "score"):
            val = target.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                fval = float(val)
                if math.isfinite(fval):
                    return _clamp_unit(fval / 2.0 if fval > 1.0 else fval)

        probs = target.get("probabilities")
        if isinstance(probs, Mapping):
            parsed: list[tuple[float, float]] = []
            for raw_k, raw_p in probs.items():
                if isinstance(raw_p, bool) or not isinstance(raw_p, (int, float)):
                    continue
                p_val = float(raw_p)
                if not math.isfinite(p_val):
                    continue
                try:
                    k_val = float(raw_k)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(k_val):
                    parsed.append((k_val, p_val))
            if parsed:
                max_k = max(k for k, _ in parsed)
                total_p = sum(p for _, p in parsed)
                expected = sum(k * p for k, p in parsed)
                if total_p > 0.0:
                    expected /= total_p
                denom = max_k if max_k > 0.0 else 1.0
                return _clamp_unit(expected / denom)
        elif isinstance(probs, Sequence) and not isinstance(probs, (str, bytes)):
            seq_probs: list[float] = []
            for raw_p in probs:
                if isinstance(raw_p, bool) or not isinstance(raw_p, (int, float)):
                    continue
                p_val = float(raw_p)
                if math.isfinite(p_val):
                    seq_probs.append(p_val)
            if seq_probs:
                total_p = sum(seq_probs)
                expected = sum(idx * p for idx, p in enumerate(seq_probs))
                if total_p > 0.0:
                    expected /= total_p
                denom = float(len(seq_probs) - 1) if len(seq_probs) > 1 else 1.0
                return _clamp_unit(expected / denom)

        for key in ("probability", "confidence", "noul"):
            val = target.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                fval = float(val)
                if math.isfinite(fval):
                    return _clamp_unit(fval)

    return None


def _score_jev(
    code: str,
    *,
    task_prompt: str,
    ctx: dict[str, Any],
    ast_valid: bool,
    ruff_clean: bool,
    unit_pass_fraction: float,
    step_output: BranchStepOutput,
    config: RaceConfig,
    jev_scorer: Callable[[str, str, dict[str, Any]], float] | None,
) -> tuple[float, str, dict[str, Any]]:
    meta: dict[str, Any] = {}
    if jev_scorer is not None:
        return _clamp_unit(jev_scorer(code, task_prompt, ctx)), "evaluator", meta
    if step_output.jev_s1_score is not None:
        return _clamp_unit(step_output.jev_s1_score), "step_output", meta
    if config.use_jev:
        try:
            from fractalpus import jev_adapter

            ask_pack = getattr(jev_adapter, "ask_pack", None)
            if callable(ask_pack):
                state: dict[str, Any] = {
                    "task": "tot_evalue_coding_race_checkpoint",
                    "task_prompt": task_prompt[:1200],
                    "candidate_code": code[:2400],
                    "ast_valid": ast_valid,
                    "ruff_clean": ruff_clean,
                    "unit_pass_fraction": unit_pass_fraction,
                }
                questions: list[dict[str, Any]] = [
                    {
                        "id": "candidate_quality",
                        "type": "score",
                        "instructions": (
                            "Rate how completely and correctly this candidate code solves the task."
                        ),
                        "criteria": {
                            "0": "Incorrect or broken.",
                            "1": "Partially correct with gaps.",
                            "2": "Correct, clean, and complete.",
                        },
                    }
                ]
                decision = ask_pack(
                    state,
                    questions,
                    model=HOSTED_JEV_MODEL_ID,
                )
                if getattr(decision, "status", None) == "ok":
                    raw_answer = getattr(decision, "answer", None)
                    if isinstance(raw_answer, Mapping):
                        if "candidate_quality" in raw_answer:
                            target = raw_answer["candidate_quality"]
                        elif (
                            isinstance(raw_answer.get("answers"), Mapping)
                            and "candidate_quality" in raw_answer["answers"]
                        ):
                            target = raw_answer["answers"]["candidate_quality"]
                        else:
                            target = raw_answer
                    else:
                        target = raw_answer
                    normalized_score = _extract_jev_normalized_score(target)
                    if normalized_score is not None:
                        in_tok = int(getattr(decision, "input_tokens", 0) or 0)
                        out_tok = int(getattr(decision, "output_tokens", 0) or 0)
                        cost_est = getattr(decision, "cost_usd_est", None)
                        if (
                            isinstance(cost_est, (int, float))
                            and not isinstance(cost_est, bool)
                            and math.isfinite(float(cost_est))
                        ):
                            est_cost = float(cost_est)
                        else:
                            est_cost = estimate_hosted_jev_cost_usd(in_tok, out_tok)
                        meta["jev_model"] = str(
                            getattr(decision, "answered_model", None) or HOSTED_JEV_MODEL_ID
                        )
                        call_id = getattr(decision, "call_id", None)
                        if call_id is not None:
                            meta["jev_call_id"] = str(call_id)
                        meta["jev_estimated_cost_usd"] = est_cost
                        return normalized_score, "jev_live", meta
        except Exception as exc:
            meta["jev_live_error"] = f"{type(exc).__name__}: {exc}"
    return (
        _deterministic_jev_fallback(
            code,
            ast_valid=ast_valid,
            ruff_clean=ruff_clean,
            unit_pass_fraction=unit_pass_fraction,
        ),
        "deterministic_fallback",
        meta,
    )


def _is_eligible_checkpoint(cp: VerificationCheckpoint) -> bool:
    """Return True only when a checkpoint has non-empty, AST-valid, non-error code."""
    return (
        isinstance(cp.code, str)
        and bool(cp.code.strip())
        and cp.ast_valid is True
        and not cp.details.get("step_error")
    )


def evaluate_checkpoint(
    code: str,
    *,
    spec: BranchStrategySpec,
    step_index: int,
    step_output: BranchStepOutput,
    config: RaceConfig,
    unit_test_evaluator: Callable[[str, BranchStrategySpec, int], float] | None = None,
    ruff_checker: Callable[[str], bool] | None = None,
    jev_scorer: Callable[[str, str, dict[str, Any]], float] | None = None,
    task_prompt: str = "",
    ruff_cache: dict[str, bool] | None = None,
    _ruff_cache_lock: threading.Lock | None = None,
) -> VerificationCheckpoint:
    """Evaluate a single branch step's candidate code into a weighted checkpoint."""
    ast_valid = _check_ast_valid(code)
    ruff_clean, ruff_backend = _run_ruff_check(
        code,
        ast_valid=ast_valid,
        config=config,
        ruff_checker=ruff_checker,
        ruff_cache=ruff_cache,
        cache_lock=_ruff_cache_lock,
    )

    if unit_test_evaluator is not None:
        unit_pass = _clamp_unit(unit_test_evaluator(code, spec, step_index))
    elif step_output.unit_pass_fraction is not None:
        unit_pass = _clamp_unit(step_output.unit_pass_fraction)
    else:
        unit_pass = 0.0

    jev_ctx: dict[str, Any] = {
        "branch_id": spec.branch_id,
        "strategy_name": spec.strategy_name,
        "step_index": step_index,
        "ast_valid": ast_valid,
        "ruff_clean": ruff_clean,
        "unit_pass_fraction": unit_pass,
    }
    jev_score, jev_backend, jev_meta = _score_jev(
        code,
        task_prompt=task_prompt,
        ctx=jev_ctx,
        ast_valid=ast_valid,
        ruff_clean=ruff_clean,
        unit_pass_fraction=unit_pass,
        step_output=step_output,
        config=config,
        jev_scorer=jev_scorer,
    )

    components: dict[str, float] = {
        "ast_valid": 1.0 if ast_valid else 0.0,
        "ruff_clean": 1.0 if ruff_clean else 0.0,
        "unit_pass_fraction": unit_pass,
        "jev_s1_score": jev_score,
    }
    weights = config.checkpoint_weights
    weight_sum = sum(weights.get(k, 0.0) for k in _REQUIRED_WEIGHT_KEYS)
    if weight_sum <= 0.0:
        weight_sum = sum(weights.values())
        weighted_sum = sum(components.get(k, 0.0) * w for k, w in weights.items())
    else:
        weighted_sum = sum(components[k] * weights.get(k, 0.0) for k in _REQUIRED_WEIGHT_KEYS)
    composite = _clamp_unit(weighted_sum / weight_sum)

    details: dict[str, Any] = {
        "strategy_name": spec.strategy_name,
        "components": components,
        "weights": dict(weights),
    }
    if step_output.error:
        details["step_error"] = str(step_output.error)
    details["eligible"] = (
        isinstance(code, str)
        and bool(code.strip())
        and ast_valid is True
        and not details.get("step_error")
    )
    if jev_meta:
        details.update(jev_meta)

    return VerificationCheckpoint(
        step_index=step_index,
        branch_id=spec.branch_id,
        ast_valid=ast_valid,
        ruff_clean=ruff_clean,
        unit_pass_fraction=round(unit_pass, 6),
        jev_s1_score=round(jev_score, 6),
        composite_score=round(composite, 6),
        code=code,
        patch_diff=step_output.patch_diff,
        cost_usd=float(step_output.cost_usd),
        ruff_backend=ruff_backend,
        jev_backend=jev_backend,
        details=details,
    )


def build_ephemeral_branch_spec(
    strategy: BranchStrategySpec,
    task_prompt: str,
    step_index: int,
    prior_checkpoints: Sequence[VerificationCheckpoint],
    *,
    model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL,
) -> EphemeralMindSpec:
    """Build a zero-history ``EphemeralMindSpec`` for one coding race branch step."""
    cartridge = IndividualCartridge(
        cartridge_id=f"tot_race_{strategy.branch_id}",
        specialty=f"coding_strategy:{strategy.strategy_name}",
        system_prompt=strategy.system_prompt,
        routing_mode=strategy.routing_mode,
        reasoning_effort=strategy.reasoning_effort,
    )
    feedback_lines: list[str] = [
        f"Task:\n{task_prompt}",
        f"Branch: {strategy.branch_id} | Strategy: {strategy.strategy_name} | Step: {step_index}/{strategy.max_steps}",
    ]
    if prior_checkpoints:
        last_cp = prior_checkpoints[-1]
        feedback_lines.append(
            "Previous checkpoint feedback: "
            f"ast_valid={last_cp.ast_valid}, ruff_clean={last_cp.ruff_clean}, "
            f"unit_pass_fraction={last_cp.unit_pass_fraction:.3f}, "
            f"jev_s1_score={last_cp.jev_s1_score:.3f}, "
            f"composite_score={last_cp.composite_score:.3f}"
        )
        if last_cp.code:
            feedback_lines.append(f"Previous candidate code:\n{last_cp.code}")
    feedback_lines.append(
        "Return either JSON {\"code\": \"...\", \"patch_diff\": \"...\"} or raw Python code."
    )
    return EphemeralMindSpec(
        cartridge=cartridge,
        context_slice="\n\n".join(feedback_lines),
        max_turns=1,
        model=model,
        redact_egress=True,
        mind_id=f"{strategy.branch_id}-step-{step_index}",
    )


def _coerce_step_output(
    raw: BranchStepOutput | Mapping[str, Any],
    *,
    branch_id: str,
    step_index: int,
) -> BranchStepOutput:
    if isinstance(raw, BranchStepOutput):
        return raw
    if isinstance(raw, Mapping):
        unit_raw = raw.get("unit_pass_fraction")
        jev_raw = raw.get("jev_s1_score")
        raw_meta = raw.get("metadata")
        return BranchStepOutput(
            branch_id=str(raw.get("branch_id") or branch_id),
            step_index=int(raw.get("step_index", step_index)),
            code=str(raw.get("code") or ""),
            patch_diff=str(raw.get("patch_diff") or ""),
            tokens_in=int(raw.get("tokens_in") or 0),
            tokens_out=int(raw.get("tokens_out") or 0),
            cost_usd=float(raw.get("cost_usd") or 0.0),
            unit_pass_fraction=(float(unit_raw) if unit_raw is not None else None),
            jev_s1_score=(float(jev_raw) if jev_raw is not None else None),
            error=(str(raw["error"]) if raw.get("error") is not None else None),
            metadata=dict(raw_meta) if isinstance(raw_meta, Mapping) else {},
        )
    raise TypeError(
        f"branch_runner must return BranchStepOutput or Mapping, got {type(raw).__name__}"
    )


class _MutableBranchState:
    __slots__ = (
        "checkpoints",
        "cost_usd",
        "error",
        "failed_cost_usd",
        "prune_e_value",
        "pruned_at_step",
        "pruned_by_branch_id",
        "retries_429",
        "spec",
        "status",
        "steps_executed",
        "steps_failed",
        "tokens_in",
        "tokens_out",
    )

    def __init__(self, spec: BranchStrategySpec) -> None:
        self.spec = spec
        self.status = "active"
        self.steps_executed = 0
        self.steps_failed = 0
        self.checkpoints: list[VerificationCheckpoint] = []
        self.cost_usd = 0.0
        self.failed_cost_usd = 0.0
        self.tokens_in = 0
        self.tokens_out = 0
        self.pruned_at_step: int | None = None
        self.pruned_by_branch_id: str | None = None
        self.prune_e_value: float | None = None
        self.retries_429 = 0
        self.error: str | None = None

    @property
    def latest_score(self) -> float:
        return self.checkpoints[-1].composite_score if self.checkpoints else 0.0

    @property
    def mean_score(self) -> float:
        if not self.checkpoints:
            return 0.0
        return sum(cp.composite_score for cp in self.checkpoints) / len(self.checkpoints)

    @property
    def best_checkpoint(self) -> VerificationCheckpoint | None:
        eligible = [cp for cp in self.checkpoints if _is_eligible_checkpoint(cp)]
        if not eligible:
            return None
        return max(
            eligible,
            key=lambda cp: (
                cp.composite_score,
                1 if cp.ruff_clean else 0,
                cp.step_index,
            ),
        )

    def freeze(self) -> BranchRaceState:
        return BranchRaceState(
            branch_id=self.spec.branch_id,
            strategy_name=self.spec.strategy_name,
            status=self.status,
            steps_executed=self.steps_executed,
            max_steps=self.spec.max_steps,
            latest_score=round(self.latest_score, 6),
            mean_score=round(self.mean_score, 6),
            best_checkpoint=self.best_checkpoint,
            checkpoints=tuple(self.checkpoints),
            cost_usd=round(self.cost_usd, 10),
            tokens_in=self.tokens_in,
            tokens_out=self.tokens_out,
            pruned_at_step=self.pruned_at_step,
            pruned_by_branch_id=self.pruned_by_branch_id,
            prune_e_value=self.prune_e_value,
            retries_429=self.retries_429,
            error=self.error,
            steps_failed=self.steps_failed,
            failed_cost_usd=round(self.failed_cost_usd, 10),
        )


def _execute_branch_step_with_runner(
    state: _MutableBranchState,
    step_index: int,
    *,
    config: RaceConfig,
    branch_runner: Callable[
        [BranchStrategySpec, int, Sequence[VerificationCheckpoint]],
        BranchStepOutput | Mapping[str, Any],
    ],
    budget_ledger: BudgetLedger | None,
    controller: AIMDBackpressureController,
    ctrl_lock: threading.Lock,
    sleep_fn: Callable[[float], None],
) -> tuple[BranchStepOutput | None, str | None, int, str | None]:
    """Execute one branch step with budget reservation and retryable HTTP backpressure."""
    spec = state.spec
    prior = tuple(state.checkpoints)
    retries = 0
    attempt = 0

    while True:
        handle = None
        if budget_ledger is not None:
            try:
                handle = budget_ledger.reserve(
                    agent_id=spec.branch_id,
                    scope_key=config.budget_scope_key,
                    estimated_usd=spec.estimated_step_cost_usd,
                )
            except InsufficientBudgetError as exc:
                return None, "budget_exhausted", retries, str(exc)

        try:
            raw_out = branch_runner(spec, step_index, prior)
            step_out = _coerce_step_output(
                raw_out,
                branch_id=spec.branch_id,
                step_index=step_index,
            )
        except Exception as exc:
            if budget_ledger is not None and handle is not None:
                budget_ledger.rollback(handle.reservation_id, reason=f"{type(exc).__name__}: {exc}")
            retryable, retry_after_s = _extract_rate_limit_info(exc)
            if retryable and attempt < config.max_retries_429:
                attempt += 1
                retries += 1
                with ctrl_lock:
                    _, delay = controller.on_rate_limit(retry_after_s)
                if delay > 0.0:
                    sleep_fn(delay)
                continue
            return None, "failed", retries, f"{type(exc).__name__}: {exc}"

        if budget_ledger is not None and handle is not None:
            budget_ledger.commit(handle.reservation_id, actual_usd=step_out.cost_usd)
        if step_out.error:
            return step_out, "failed", retries, step_out.error
        with ctrl_lock:
            controller.on_success()
        return step_out, None, retries, None


def _execute_step_with_hyper_squad(
    active_states: list[_MutableBranchState],
    step_index: int,
    *,
    task_prompt: str,
    config: RaceConfig,
    budget_ledger: BudgetLedger | None,
    controller: AIMDBackpressureController,
    runner: HyperSquadRunner,
    squad_client_fn: Callable[[dict[str, Any]], Any] | None,
    sleep_fn: Callable[[float], None],
    available_ram_mb: int | None,
    os_cpu_count: int | None,
) -> dict[str, tuple[BranchStepOutput | None, str | None, int, str | None]]:
    """Execute one race step across active branches via ``HyperSquadRunner``."""
    results: dict[str, tuple[BranchStepOutput | None, str | None, int, str | None]] = {}
    reserved: dict[str, Any] = {}
    dispatch_states: list[_MutableBranchState] = []
    mind_specs: list[EphemeralMindSpec] = []

    for state in active_states:
        if budget_ledger is not None:
            try:
                reserved[state.spec.branch_id] = budget_ledger.reserve(
                    agent_id=state.spec.branch_id,
                    scope_key=config.budget_scope_key,
                    estimated_usd=state.spec.estimated_step_cost_usd,
                )
            except InsufficientBudgetError as exc:
                results[state.spec.branch_id] = (None, "budget_exhausted", 0, str(exc))
                continue
        dispatch_states.append(state)
        mind_specs.append(
            build_ephemeral_branch_spec(
                state.spec,
                task_prompt,
                step_index,
                tuple(state.checkpoints),
                model=runner.model,
            )
        )

    if not dispatch_states:
        return results

    try:
        squad_result = runner.run(
            mind_specs,
            client_fn=squad_client_fn,
            sleep_fn=sleep_fn,
            os_cpu_count=os_cpu_count,
            available_ram_mb=available_ram_mb,
        )
    except Exception as exc:
        if budget_ledger is not None:
            for handle in reserved.values():
                budget_ledger.rollback(handle.reservation_id, reason=f"{type(exc).__name__}: {exc}")
        err_msg = f"{type(exc).__name__}: {exc}"
        for state in dispatch_states:
            results[state.spec.branch_id] = (None, "failed", 0, err_msg)
        return results

    for state, receipt in zip(dispatch_states, squad_result.receipts):
        bid = state.spec.branch_id
        handle = reserved.get(bid)
        if not receipt.ok:
            incurred = (
                receipt.estimated_cost_usd > 0.0
                or receipt.tokens_in > 0
                or receipt.tokens_out > 0
            )
            err_msg = receipt.error or "hyper_squad_receipt_failed"
            if incurred:
                if budget_ledger is not None and handle is not None:
                    budget_ledger.commit(
                        handle.reservation_id,
                        actual_usd=receipt.estimated_cost_usd,
                    )
                failed_out = BranchStepOutput(
                    branch_id=bid,
                    step_index=step_index,
                    code="",
                    patch_diff="",
                    tokens_in=receipt.tokens_in,
                    tokens_out=receipt.tokens_out,
                    cost_usd=receipt.estimated_cost_usd,
                    error=err_msg,
                    metadata={"mind_id": receipt.mind_id, "cartridge_id": receipt.cartridge_id},
                )
                results[bid] = (failed_out, "failed", receipt.retries_used, err_msg)
            else:
                if budget_ledger is not None and handle is not None:
                    budget_ledger.rollback(
                        handle.reservation_id,
                        reason=err_msg,
                    )
                results[bid] = (None, "failed", receipt.retries_used, receipt.error)
            continue

        code = ""
        patch_diff = ""
        output_error: str | None = None
        if isinstance(receipt.output, Mapping):
            code = str(receipt.output.get("code") or "")
            patch_diff = str(receipt.output.get("patch_diff") or "")
            raw_out_err = receipt.output.get("error")
            if raw_out_err:
                output_error = str(raw_out_err)
        elif isinstance(receipt.output, str):
            code = receipt.output

        step_out = BranchStepOutput(
            branch_id=bid,
            step_index=step_index,
            code=code,
            patch_diff=patch_diff,
            tokens_in=receipt.tokens_in,
            tokens_out=receipt.tokens_out,
            cost_usd=receipt.estimated_cost_usd,
            error=output_error,
            metadata={"mind_id": receipt.mind_id, "cartridge_id": receipt.cartridge_id},
        )
        if budget_ledger is not None and handle is not None:
            budget_ledger.commit(handle.reservation_id, actual_usd=step_out.cost_usd)
        if output_error is not None:
            results[bid] = (step_out, "failed", receipt.retries_used, output_error)
            continue
        controller.on_success()
        results[bid] = (step_out, None, receipt.retries_used, None)

    return results


def _select_leader(states: Sequence[_MutableBranchState]) -> _MutableBranchState | None:
    candidates = [s for s in states if s.best_checkpoint is not None]
    if not candidates:
        return None
    non_pruned = [s for s in candidates if s.status != "pruned"]
    pool = non_pruned if non_pruned else candidates
    return min(
        pool,
        key=lambda s: (-s.mean_score, -s.latest_score, s.spec.branch_id),
    )


def _rank_candidate_states(
    states: Sequence[_MutableBranchState],
) -> list[_MutableBranchState]:
    candidates = [s for s in states if s.best_checkpoint is not None]

    def _rank(s: _MutableBranchState) -> tuple[float, int, float, str]:
        best = s.best_checkpoint
        assert best is not None
        return (
            -best.composite_score,
            0 if best.ruff_clean else 1,
            -s.mean_score,
            s.spec.branch_id,
        )

    return sorted(candidates, key=_rank)


def _select_final_winner(states: Sequence[_MutableBranchState]) -> _MutableBranchState | None:
    ranked = _rank_candidate_states(states)
    return ranked[0] if ranked else None


def run_tot_evalue_coding_race(
    task_prompt: str,
    *,
    num_branches: int | None = None,
    branch_specs: Sequence[BranchStrategySpec] | None = None,
    config: RaceConfig | None = None,
    branch_runner: Callable[
        [BranchStrategySpec, int, Sequence[VerificationCheckpoint]],
        BranchStepOutput | Mapping[str, Any],
    ]
    | None = None,
    unit_test_evaluator: Callable[[str, BranchStrategySpec, int], float] | None = None,
    ruff_checker: Callable[[str], bool] | None = None,
    jev_scorer: Callable[[str, str, dict[str, Any]], float] | None = None,
    budget_ledger: BudgetLedger | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    hyper_squad_runner: HyperSquadRunner | None = None,
    squad_client_fn: Callable[[dict[str, Any]], Any] | None = None,
    available_ram_mb: int | None = None,
    os_cpu_count: int | None = None,
    verifier: Any | None = None,
) -> CodingRaceResult:
    """Execute a speculative multi-branch Tree-of-Thoughts coding race with e-value pruning."""
    if not isinstance(task_prompt, str) or not task_prompt.strip():
        raise ValueError("task_prompt must be a non-empty string")

    cfg = config if config is not None else RaceConfig()
    effective_sleep = sleep_fn if sleep_fn is not None else time.sleep

    if branch_specs is not None:
        specs = list(branch_specs)
        if not specs:
            raise ValueError("branch_specs must be non-empty when provided")
    else:
        count = 4 if num_branches is None else num_branches
        specs = build_strategy_specs(
            count,
            max_steps=cfg.max_steps,
            estimated_step_cost_usd=cfg.estimated_step_cost_usd,
        )

    seen_ids: set[str] = set()
    for spec in specs:
        if spec.branch_id in seen_ids:
            raise ValueError(f"Duplicate branch_id in branch_specs: {spec.branch_id!r}")
        seen_ids.add(spec.branch_id)

    race_id = f"tot-race-{uuid.uuid4().hex[:12]}"
    states = [_MutableBranchState(spec) for spec in specs]
    state_by_id = {s.spec.branch_id: s for s in states}

    controller = AIMDBackpressureController(
        requested_tasks=len(specs),
        os_cpu_count=os_cpu_count,
        available_ram_mb=available_ram_mb,
    )
    ctrl_lock = threading.Lock()
    tracker = SequentialEValueTracker(
        prune_threshold=cfg.prune_threshold,
        bet_fraction=cfg.bet_fraction,
        fwer_num_branches=(len(specs) if cfg.fwer_adjust and len(specs) >= 2 else None),
    )
    ruff_cache: dict[str, bool] = {}
    ruff_cache_lock = threading.Lock()

    runner = hyper_squad_runner
    if branch_runner is None and runner is None:
        runner = HyperSquadRunner(
            model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            redact_egress=True,
            max_retries=cfg.max_retries_429,
        )

    leader_history: list[dict[str, Any]] = []
    e_value_history: list[dict[str, Any]] = []
    pruned_branch_ids: list[str] = []
    total_retries_429 = 0

    horizon = max(spec.max_steps for spec in specs)
    for step_index in range(1, horizon + 1):
        active_states = [
            s for s in states if s.status == "active" and s.steps_executed < s.spec.max_steps
        ]
        if not active_states:
            break

        step_results: dict[str, tuple[BranchStepOutput | None, str | None, int, str | None]] = {}
        if branch_runner is not None:
            max_workers = max(1, controller.current_window)
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                future_map = {
                    pool.submit(
                        _execute_branch_step_with_runner,
                        state,
                        step_index,
                        config=cfg,
                        branch_runner=branch_runner,
                        budget_ledger=budget_ledger,
                        controller=controller,
                        ctrl_lock=ctrl_lock,
                        sleep_fn=effective_sleep,
                    ): state.spec.branch_id
                    for state in active_states
                }
                for fut in as_completed(future_map):
                    bid = future_map[fut]
                    step_results[bid] = fut.result()
        else:
            assert runner is not None
            step_results = _execute_step_with_hyper_squad(
                active_states,
                step_index,
                task_prompt=task_prompt,
                config=cfg,
                budget_ledger=budget_ledger,
                controller=controller,
                runner=runner,
                squad_client_fn=squad_client_fn,
                sleep_fn=effective_sleep,
                available_ram_mb=available_ram_mb,
                os_cpu_count=os_cpu_count,
            )

        step_scores: dict[str, float] = {}
        for state in active_states:
            bid = state.spec.branch_id
            step_out, failure_status, retries, err = step_results[bid]
            total_retries_429 += retries
            state.retries_429 += retries

            if step_out is None:
                state.status = failure_status or "failed"
                state.error = err
                continue

            step_cost = float(step_out.cost_usd)
            state.steps_executed += 1
            state.cost_usd += step_cost
            state.tokens_in += int(step_out.tokens_in)
            state.tokens_out += int(step_out.tokens_out)

            if step_out.error or failure_status == "failed":
                state.steps_failed += 1
                state.failed_cost_usd += step_cost
                state.status = failure_status or "failed"
                state.error = step_out.error or err
                continue

            cp = evaluate_checkpoint(
                step_out.code,
                spec=state.spec,
                step_index=step_index,
                step_output=step_out,
                config=cfg,
                unit_test_evaluator=unit_test_evaluator,
                ruff_checker=ruff_checker,
                jev_scorer=jev_scorer,
                task_prompt=task_prompt,
                ruff_cache=ruff_cache,
                _ruff_cache_lock=ruff_cache_lock,
            )
            state.checkpoints.append(cp)
            step_scores[bid] = cp.composite_score

            if state.steps_executed >= state.spec.max_steps:
                state.status = "completed"

        if step_scores:
            e_snapshot = tracker.update(step_scores)
            e_value_history.append(e_snapshot)

        leader = _select_leader(states)
        if leader is not None:
            leader_history.append(
                {
                    "step": step_index,
                    "leader_branch_id": leader.spec.branch_id,
                    "leader_mean_score": round(leader.mean_score, 6),
                    "leader_latest_score": round(leader.latest_score, 6),
                }
            )
            if step_index >= cfg.min_steps_before_prune:
                # Note: each pairwise e-value threshold guarantees P(exists t >= 1:
                # E_t(a, b) >= prune_threshold) <= 1 / prune_threshold only for a
                # single fixed ordered pair (a, b) under the conditional null
                # H_0: E[d_t | F_{t-1}] <= 0. Race-wide FWER across K*(K-1) pairs
                # and adaptive leader selection requires multiplicity adjustment.
                for state in states:
                    if state.spec.branch_id == leader.spec.branch_id:
                        continue
                    if state.status != "active":
                        continue
                    should_prune_flag, e_val = tracker.should_prune(
                        leader.spec.branch_id, state.spec.branch_id
                    )
                    if should_prune_flag:
                        state.status = "pruned"
                        state.pruned_at_step = step_index
                        state.pruned_by_branch_id = leader.spec.branch_id
                        state.prune_e_value = e_val
                        pruned_branch_ids.append(state.spec.branch_id)

        if cfg.stop_on_single_survivor and len(specs) > 1 and len(pruned_branch_ids) > 0:
            remaining_active = [s for s in states if s.status == "active"]
            if len(remaining_active) == 1 and remaining_active[0].best_checkpoint is not None:
                remaining_active[0].status = "completed"
                break

    winner_verification: dict[str, Any] | None = None
    if verifier is not None or cfg.verify_winner_with_bon_mav:
        active_verifier = verifier
        if active_verifier is None:
            from fractalpus.bon_mav.verifier import BoNMAVVerifier

            active_verifier = BoNMAVVerifier(
                use_jev=cfg.use_jev,
                provenance=cfg.provenance,
            )
        ranked_candidates = _rank_candidate_states(states)
        winner = None
        rejected_branch_ids: list[str] = []
        vetoed_branch_ids: list[str] = []
        verified_candidates: list[dict[str, Any]] = []
        for candidate_state in ranked_candidates:
            best_cp = candidate_state.best_checkpoint
            assert best_cp is not None
            ver_res = active_verifier.verify_candidate(
                candidate_state.spec.branch_id,
                code=best_cp.code,
                patch_diff=best_cp.patch_diff,
                score=best_cp.composite_score,
            )
            if isinstance(ver_res, Mapping):
                raw_approved = ver_res.get("approved")
                raw_vetoed = ver_res.get("hard_vetoed")
            else:
                raw_approved = getattr(ver_res, "approved", None)
                raw_vetoed = getattr(ver_res, "hard_vetoed", None)
            is_approved = isinstance(raw_approved, bool) and raw_approved
            is_hard_vetoed = (raw_vetoed is True) if isinstance(raw_vetoed, bool) else True
            if hasattr(ver_res, "to_dict") and callable(ver_res.to_dict):
                verified_candidates.append(ver_res.to_dict())
            elif isinstance(ver_res, Mapping):
                verified_candidates.append(dict(ver_res))
            else:
                verified_candidates.append(
                    {
                        "candidate_id": candidate_state.spec.branch_id,
                        "approved": is_approved,
                        "hard_vetoed": is_hard_vetoed,
                    }
                )
            if is_hard_vetoed:
                vetoed_branch_ids.append(candidate_state.spec.branch_id)
            if is_approved and not is_hard_vetoed:
                if winner is None:
                    winner = candidate_state
            else:
                rejected_branch_ids.append(candidate_state.spec.branch_id)
        winner_verification = {
            "verified": winner is not None,
            "winner_branch_id": winner.spec.branch_id if winner is not None else None,
            "rejected_branch_ids": rejected_branch_ids,
            "vetoed_branch_ids": vetoed_branch_ids,
            "candidates": verified_candidates,
        }
    else:
        winner = _select_final_winner(states)
    winner_branch_id = winner.spec.branch_id if winner is not None else None
    winning_cp = winner.best_checkpoint if winner is not None else None
    winning_code = winning_cp.code if winning_cp is not None else ""
    winning_patch = winning_cp.patch_diff if winning_cp is not None else ""
    winning_score = winning_cp.composite_score if winning_cp is not None else 0.0

    frozen_branches = tuple(state_by_id[spec.branch_id].freeze() for spec in specs)
    total_steps_budgeted = sum(spec.max_steps for spec in specs)
    total_steps_executed = sum(b.steps_executed for b in frozen_branches)
    steps_saved = max(0, total_steps_budgeted - total_steps_executed)
    total_cost_usd = round(sum(b.cost_usd for b in frozen_branches), 10)
    estimated_budget_saved_usd = round(
        sum(
            max(0, b.max_steps - b.steps_executed) * state_by_id[b.branch_id].spec.estimated_step_cost_usd
            for b in frozen_branches
        ),
        10,
    )

    changed = winner_branch_id is not None
    decision_contract: dict[str, Any] = {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "producer_id": PRODUCER_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": ACTIVATION_MECHANISM,
        "default_on": True,
    }
    decision_effect: dict[str, Any] = {
        "schema_version": DECISION_EFFECT_SCHEMA,
        "producer_id": PRODUCER_ID,
        "consumer_id": CONSUMER_ID,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": cfg.provenance,
        "crash_count": 0,
        "behavioral_delta": {
            "changed": changed,
            "before": f"branches={len(specs)},budgeted_steps={total_steps_budgeted}",
            "after": (
                f"winner={winner_branch_id},executed_steps={total_steps_executed},"
                f"pruned={len(pruned_branch_ids)},score={winning_score:.6f}"
            ),
            "receipt_id": race_id,
        },
    }

    emit_decision_effect(
        PRODUCER_ID,
        consumer_id=CONSUMER_ID,
        activation_mechanism=ACTIVATION_MECHANISM,
        before=decision_effect["behavioral_delta"]["before"],
        after=decision_effect["behavioral_delta"]["after"],
        receipt_id=race_id,
        effective=changed,
        crashed=False,
        provenance=cfg.provenance,
        cost_usd_saved=estimated_budget_saved_usd,
        ops_dir=cfg.ops_dir,
        repo_root=cfg.repo_root,
        execution_id=race_id,
        detail={
            "winner_branch_id": winner_branch_id,
            "pruned_branch_ids": list(pruned_branch_ids),
            "saved_steps": steps_saved,
            "saved_budget_usd": estimated_budget_saved_usd,
            "total_branches": len(specs),
            "total_steps_executed": total_steps_executed,
            "total_steps_budgeted": total_steps_budgeted,
        },
    )

    budget_snapshot_dict: dict[str, Any] | None = None
    if budget_ledger is not None:
        try:
            snap = budget_ledger.snapshot(cfg.budget_scope_key)
            budget_snapshot_dict = {
                "scope_key": snap.scope_key,
                "window_id": snap.window_id,
                "cap_usd": snap.cap_usd,
                "spent_usd": snap.spent_usd,
                "active_reserved_usd": snap.active_reserved_usd,
                "available_usd": snap.available_usd,
            }
        except InsufficientBudgetError:
            budget_snapshot_dict = None

    return CodingRaceResult(
        race_id=race_id,
        winner_branch_id=winner_branch_id,
        winning_patch=winning_patch,
        winning_code=winning_code,
        winning_score=winning_score,
        winning_checkpoint=winning_cp,
        branches=frozen_branches,
        pruned_branch_ids=tuple(pruned_branch_ids),
        leader_history=tuple(leader_history),
        e_value_history=tuple(e_value_history),
        total_steps_executed=total_steps_executed,
        total_steps_budgeted=total_steps_budgeted,
        steps_saved=steps_saved,
        total_cost_usd=total_cost_usd,
        estimated_budget_saved_usd=estimated_budget_saved_usd,
        retries_429=total_retries_429,
        backpressure_telemetry=controller.telemetry(),
        budget_snapshot=budget_snapshot_dict,
        decision_contract=decision_contract,
        decision_effect=decision_effect,
        provenance=cfg.provenance,
        winner_verification=winner_verification,
    )
