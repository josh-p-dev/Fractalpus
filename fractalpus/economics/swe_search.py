"""SWE-Search Speculative Tree-Search Race Engine.

Composes epistemic uncertainty gating (``assess_epistemic_uncertainty``),
multi-step UCT + ``ParetoBandit`` primal-dual pacing/early pruning, and
CAGE-Cal finalist quorum scoring (``cage_cal.score_speculative_candidates``).

Pure Python stdlib only.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import fnmatch
import math
import os
import pathlib
from typing import Any

from fractalpus.economics.pareto_bandit import (
    ArmSpec,
    ParetoBandit,
    TradeoffVector,
    economics_provenance_scope,
    resolve_economics_provenance,
)

__all__ = [
    "PruneDecision",
    "SpeculativeBranch",
    "SpeculativeRaceReport",
    "SpeculativeTreeSearch",
    "run_speculative_race",
]

_VALID_RECEIPT_KINDS = frozenset({"deterministic_offline_parity", "measured_live"})
_DETERMINISTIC_VOTER_FAMILIES = ("family_alpha", "family_beta", "family_gamma")


def _emit_swe_search_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str | None = None,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    resolved_provenance = resolve_economics_provenance(provenance)
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.economics.swe_search"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": resolved_provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"economics:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=resolved_provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _clamp(value: float, lo: float = 0.0, hi: float = 1.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"Expected a finite float, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"Expected a finite float, got {value!r}")
    return lo if fval < lo else (hi if fval > hi else fval)


def _validate_finite_non_negative(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite non-negative float, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0:
        raise ValueError(f"{name} must be a finite non-negative float, got {value!r}")
    return fval


def _normalize_glob(pattern: str) -> str:
    text = pattern.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    while "//" in text:
        text = text.replace("//", "/")
    return text


def _static_prefix_parts(glob_pat: str) -> tuple[str, ...]:
    """Return directory/path segments strictly before the first glob metacharacter."""
    norm = _normalize_glob(glob_pat)
    if not norm:
        return ()
    parts = [p for p in norm.split("/") if p]
    prefix: list[str] = []
    for seg in parts:
        if any(ch in seg for ch in ("*", "?", "[")):
            break
        prefix.append(seg)
    return tuple(prefix)


def _is_glob_pattern(glob_pat: str) -> bool:
    return any(ch in glob_pat for ch in ("*", "?", "["))


def _globs_overlap(glob_a: str, glob_b: str) -> bool:
    """Return True if two normalized file globs can match an overlapping path."""
    a = _normalize_glob(glob_a)
    b = _normalize_glob(glob_b)
    if not a or not b:
        return False
    if a == b:
        return True
    if fnmatch.fnmatchcase(a, b) or fnmatch.fnmatchcase(b, a):
        return True

    a_wild = _is_glob_pattern(a)
    b_wild = _is_glob_pattern(b)
    if not a_wild and not b_wild:
        return False

    pa = _static_prefix_parts(a)
    pb = _static_prefix_parts(b)
    if not pa or not pb:
        return True

    common = min(len(pa), len(pb))
    if pa[:common] == pb[:common]:
        if len(pa) == len(pb):
            return True
        if len(pa) < len(pb) and a_wild:
            return True
        if len(pb) < len(pa) and b_wild:
            return True
    return False


def _validate_disjoint_branches(branches: Sequence[SpeculativeBranch]) -> None:
    """Enforce strictly disjoint branch IDs, worktree branches, and owned globs."""
    seen_ids: set[str] = set()
    seen_worktrees: dict[str, str] = {}
    for branch in branches:
        bid = branch.branch_id.strip()
        if not bid:
            raise ValueError("SpeculativeBranch.branch_id must be non-empty")
        if bid in seen_ids:
            raise ValueError(f"Duplicate SpeculativeBranch.branch_id: {bid!r}")
        seen_ids.add(bid)

        wt = branch.worktree_branch.strip()
        if wt:
            if wt in seen_worktrees:
                raise ValueError(
                    f"Overlapping worktree_branch {wt!r} between "
                    f"{seen_worktrees[wt]!r} and {bid!r}"
                )
            seen_worktrees[wt] = bid

    for i in range(len(branches)):
        bi = branches[i]
        if not bi.owned_globs:
            continue
        for j in range(i + 1, len(branches)):
            bj = branches[j]
            if not bj.owned_globs:
                continue
            for ga in bi.owned_globs:
                for gb in bj.owned_globs:
                    if _globs_overlap(ga, gb):
                        raise ValueError(
                            f"Overlapping owned_globs between {bi.branch_id!r} ({ga!r}) "
                            f"and {bj.branch_id!r} ({gb!r})"
                        )


@dataclass(frozen=True)
class SpeculativeBranch:
    """A single candidate strategy branch in a speculative tree-search race."""

    branch_id: str
    strategy_name: str
    owned_globs: tuple[str, ...] = ()
    worktree_branch: str = ""
    estimated_tokens_per_step: int = 1200
    estimated_usd_per_step: float = 0.012
    estimated_latency_ms: float = 500.0
    prior_quality: float = 0.5
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.branch_id, str) or not self.branch_id.strip():
            raise ValueError("branch_id must be a non-empty string")
        if (
            isinstance(self.estimated_tokens_per_step, bool)
            or not isinstance(self.estimated_tokens_per_step, int)
            or self.estimated_tokens_per_step < 0
        ):
            raise ValueError("estimated_tokens_per_step must be a non-negative integer")
        object.__setattr__(
            self,
            "estimated_usd_per_step",
            _validate_finite_non_negative(
                "estimated_usd_per_step", self.estimated_usd_per_step
            ),
        )
        object.__setattr__(
            self,
            "estimated_latency_ms",
            _validate_finite_non_negative(
                "estimated_latency_ms", self.estimated_latency_ms
            ),
        )
        object.__setattr__(self, "prior_quality", _clamp(float(self.prior_quality), 0.0, 1.0))
        object.__setattr__(self, "owned_globs", tuple(self.owned_globs))


@dataclass(frozen=True)
class PruneDecision:
    """Recorded early-pruning decision for a dominated or over-budget branch."""

    branch_id: str
    step: int
    reason: str
    dominated_by: str | None
    branch_quality: float
    dominator_quality: float | None
    branch_cost_usd: float
    remaining_steps_skipped: int
    tokens_saved: int
    usd_saved: float
    lambda_t: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "branch_id": self.branch_id,
            "step": self.step,
            "reason": self.reason,
            "dominated_by": self.dominated_by,
            "branch_quality": round(self.branch_quality, 6),
            "dominator_quality": (
                round(self.dominator_quality, 6)
                if self.dominator_quality is not None
                else None
            ),
            "branch_cost_usd": round(self.branch_cost_usd, 8),
            "remaining_steps_skipped": self.remaining_steps_skipped,
            "tokens_saved": self.tokens_saved,
            "usd_saved": round(self.usd_saved, 8),
            "lambda_t": round(self.lambda_t, 6),
        }


@dataclass(frozen=True)
class SpeculativeRaceReport:
    """End-to-end receipt emitted by ``SpeculativeTreeSearch.run_race``."""

    task_id: str
    uncertainty_assessment: dict[str, Any]
    forked: bool
    fork_k: int
    total_branches_evaluated: int
    surviving_branch_ids: tuple[str, ...]
    pruned_branch_ids: tuple[str, ...]
    prune_decisions: tuple[PruneDecision, ...]
    winner_branch_id: str | None
    winner_calibrated_prob: float
    branch_scores: dict[str, dict[str, Any]]
    quorum_summary: dict[str, Any]
    tokens_spent: int
    tokens_saved_by_pruning: int
    usd_spent: float
    usd_saved_by_pruning: float
    calibrated_ece: float | None
    receipt_kind: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "uncertainty_assessment": dict(self.uncertainty_assessment),
            "forked": self.forked,
            "fork_k": self.fork_k,
            "total_branches_evaluated": self.total_branches_evaluated,
            "surviving_branch_ids": list(self.surviving_branch_ids),
            "pruned_branch_ids": list(self.pruned_branch_ids),
            "prune_decisions": [p.to_dict() for p in self.prune_decisions],
            "winner_branch_id": self.winner_branch_id,
            "winner_calibrated_prob": round(self.winner_calibrated_prob, 6),
            "branch_scores": {k: dict(v) for k, v in self.branch_scores.items()},
            "quorum_summary": dict(self.quorum_summary),
            "tokens_spent": self.tokens_spent,
            "tokens_saved_by_pruning": self.tokens_saved_by_pruning,
            "usd_spent": round(self.usd_spent, 8),
            "usd_saved_by_pruning": round(self.usd_saved_by_pruning, 8),
            "calibrated_ece": (
                round(self.calibrated_ece, 6)
                if self.calibrated_ece is not None
                else None
            ),
            "receipt_kind": self.receipt_kind,
        }


@dataclass
class _BranchState:
    branch: SpeculativeBranch
    visits: int = 0
    reward_sum: float = 0.0
    tokens_spent: int = 0
    usd_spent: float = 0.0
    latency_sum_ms: float = 0.0
    pruned: bool = False
    prune_reason: str | None = None

    @property
    def mean_quality(self) -> float:
        if self.visits <= 0:
            return self.branch.prior_quality
        return self.reward_sum / self.visits


def _assess_uncertainty_with_fallback(
    *,
    outcomes: Sequence[Any],
    plan_text: str,
    review_text: str,
    persona: str | None,
    high_uncertainty_threshold: float,
    max_branch_factor: int,
) -> tuple[dict[str, Any], int, bool]:
    """Lazily invoke ``assess_epistemic_uncertainty`` from ``brier_tracker``."""
    try:
        from fractalpus.calibration.brier_tracker import (
            assess_epistemic_uncertainty,
        )

        assessment = assess_epistemic_uncertainty(
            outcomes=outcomes,
            plan_text=plan_text,
            review_text=review_text,
            persona=persona,
            high_uncertainty_threshold=high_uncertainty_threshold,
            max_branch_factor=max_branch_factor,
        )
        return _extract_assessment(assessment, max_branch_factor=max_branch_factor)
    except (ImportError, AttributeError):
        # Clean deterministic fallback when brier_tracker is unavailable.
        sample_count = len(outcomes)
        risk_tokens = ("risk", "unknown", "uncertain", "ambiguous", "race", "flaky", "breaking")
        combined = f"{plan_text} {review_text}".lower()
        hits = sum(1 for tok in risk_tokens if tok in combined)
        est_uncertainty = _clamp(0.15 + 0.12 * hits, 0.0, 1.0)
        should_fork = est_uncertainty >= high_uncertainty_threshold
        rec_k = max_branch_factor if should_fork else 1
        data = {
            "uncertainty": round(est_uncertainty, 6),
            "brier_score": 0.0,
            "ece_10bin": 0.0,
            "sample_count": sample_count,
            "blade_one_risk": round(est_uncertainty, 6),
            "blade_two_risk": round(est_uncertainty, 6),
            "should_fork": should_fork,
            "recommended_fork_k": rec_k,
            "high_uncertainty_threshold": high_uncertainty_threshold,
            "max_branch_factor": max_branch_factor,
            "rationale": "fallback_heuristic_brier_tracker_unavailable",
        }
        return (data, rec_k, should_fork)


def _extract_assessment(
    assessment: Any,
    *,
    max_branch_factor: int,
) -> tuple[dict[str, Any], int, bool]:
    """Normalize an EpistemicUncertaintyAssessment object or mapping."""
    if isinstance(assessment, Mapping):
        data = dict(assessment)
        rec_k = int(data.get("recommended_fork_k", 1))
        should_fork = bool(data.get("should_fork", rec_k > 1))
    else:
        if hasattr(assessment, "to_dict") and callable(assessment.to_dict):
            data = dict(assessment.to_dict())
        else:
            data = {
                "uncertainty": getattr(assessment, "uncertainty", 0.0),
                "brier_score": getattr(assessment, "brier_score", 0.0),
                "ece_10bin": getattr(assessment, "ece_10bin", 0.0),
                "sample_count": getattr(assessment, "sample_count", 0),
                "blade_one_risk": getattr(assessment, "blade_one_risk", 0.0),
                "blade_two_risk": getattr(assessment, "blade_two_risk", 0.0),
                "should_fork": bool(getattr(assessment, "should_fork", False)),
                "recommended_fork_k": int(getattr(assessment, "recommended_fork_k", 1)),
                "high_uncertainty_threshold": getattr(
                    assessment, "high_uncertainty_threshold", 0.35
                ),
                "max_branch_factor": getattr(
                    assessment, "max_branch_factor", max_branch_factor
                ),
                "rationale": getattr(assessment, "rationale", ""),
            }
        rec_k = int(getattr(assessment, "recommended_fork_k", data.get("recommended_fork_k", 1)))
        should_fork = bool(getattr(assessment, "should_fork", data.get("should_fork", rec_k > 1)))
    rec_k = max(1, rec_k)
    return (data, rec_k, should_fork)


def _default_voters_for_survivors(
    survivors: Sequence[SpeculativeBranch],
    branch_scores: Mapping[str, Mapping[str, Any]],
) -> tuple[list[Any], list[Any]]:
    """Construct deterministic 3-voter records across diverse model families."""
    from fractalpus.economics.cage_cal import VoterRecord

    ranked = sorted(
        survivors,
        key=lambda b: (
            -float(branch_scores[b.branch_id]["mixed_reward"]),
            float(branch_scores[b.branch_id]["cost_mean_usd"]),
            b.branch_id,
        ),
    )
    top_branch = ranked[0]
    top_q = _clamp(float(branch_scores[top_branch.branch_id]["mixed_reward"]), 0.05, 0.95)
    runner_q = (
        _clamp(float(branch_scores[ranked[1].branch_id]["mixed_reward"]), 0.05, 0.95)
        if len(ranked) > 1
        else 0.0
    )
    margin = max(0.0, top_q - runner_q)
    base_conf = _clamp(0.55 + 0.35 * top_q + 0.15 * margin, 0.5, 0.95)

    voters: list[Any] = []
    for idx, fam in enumerate(_DETERMINISTIC_VOTER_FAMILIES):
        conf = _clamp(base_conf + (idx - 1) * 0.02, 0.05, 0.95)
        voters.append(
            VoterRecord(
                voter_id=f"voter_{idx + 1}",
                pre_vote=top_branch.branch_id,
                pre_confidence=conf,
                post_vote=top_branch.branch_id,
                post_confidence=conf,
                model_family=fam,
                rationale=f"Selected {top_branch.branch_id} on quality/cost Pareto rank.",
                evidence_refs=(f"bandit:{top_branch.branch_id}",),
            )
        )
    return (voters, [])


def _score_finalists(
    survivors: Sequence[SpeculativeBranch],
    branch_scores: Mapping[str, Mapping[str, Any]],
    *,
    vote_provider: Callable[
        [Sequence[SpeculativeBranch], Mapping[str, Mapping[str, Any]]],
        tuple[Sequence[Any], Sequence[Any]],
    ]
    | None,
    calibrator: Any = None,
    use_jev: bool,
) -> tuple[str | None, float, dict[str, Any]]:
    """Invoke ``cage_cal.score_speculative_candidates`` (with fallback to existing debias API)."""
    from fractalpus.economics import cage_cal

    if vote_provider is not None:
        voters, edges = vote_provider(survivors, branch_scores)
    else:
        voters, edges = _default_voters_for_survivors(survivors, branch_scores)

    score_fn = getattr(cage_cal, "score_speculative_candidates", None)
    if callable(score_fn):
        applicable_cal = (
            calibrator
            if calibrator is not None
            and (hasattr(calibrator, "calibrate_one") or callable(calibrator))
            else None
        )
        scored = score_fn(
            voters,
            edges,
            calibrator=applicable_cal,
            use_jev=use_jev,
        )
        winner = scored.get("winner_branch_id")
        prob = float(scored.get("winner_probability", 0.5))
        return (winner, _clamp(prob, 0.0, 1.0), dict(scored))

    # Fallback if score_speculative_candidates is absent.
    debiased = cage_cal.debias_communication_graph(voters, edges, use_jev=use_jev)
    _, quorum_result = cage_cal.build_debiased_quorum_ballot(
        debiased,
        voters,
        min_voters=min(2, len(voters)) if voters else 1,
        require_diverse_models=False,
    )
    winner = debiased.debiased_winner or (survivors[0].branch_id if survivors else None)
    backers = [
        v for v in voters if debiased.effective_votes.get(v.voter_id) == winner
    ]
    if backers:
        w_sum = sum(debiased.voter_weights.get(v.voter_id, 1.0) for v in backers)
        prob = (
            sum(
                debiased.voter_weights.get(v.voter_id, 1.0)
                * debiased.calibrated_probabilities.get(v.voter_id, 0.5)
                for v in backers
            )
            / w_sum
            if w_sum > 0.0
            else 0.5
        )
    else:
        prob = 0.5

    summary = {
        "winner_branch_id": winner,
        "raw_post_winner": debiased.raw_post_winner,
        "debiased_winner": debiased.debiased_winner,
        "sycophancy_alert": debiased.sycophancy_alert,
        "flip_cascade_ratio": round(debiased.flip_cascade_ratio, 6),
        "effective_independent_voters": round(debiased.effective_independent_voters, 6),
        "quorum_reached": getattr(quorum_result, "quorum_reached", False),
        "debiased_tally": dict(debiased.debiased_tally),
    }
    return (winner, _clamp(prob, 0.0, 1.0), summary)


class SpeculativeTreeSearch:
    """Multi-step UCT + ParetoBandit speculative race engine with early pruning."""

    def __init__(
        self,
        *,
        max_depth: int = 6,
        min_steps_before_prune: int = 2,
        target_budget_per_step: float = 0.015,
        tradeoff_vector: TradeoffVector | None = None,
        uct_c: float = 0.35,
        prune_quality_margin: float = 0.08,
        budget_prune_lambda_threshold: float = 0.30,
        max_branch_factor: int = 3,
        receipt_kind: str = "deterministic_offline_parity",
    ) -> None:
        if not (1 <= int(max_branch_factor) <= 3):
            raise ValueError(
                f"max_branch_factor must be in [1, 3], got {max_branch_factor!r}"
            )
        if receipt_kind not in _VALID_RECEIPT_KINDS:
            raise ValueError(
                f"receipt_kind must be one of {sorted(_VALID_RECEIPT_KINDS)}, got {receipt_kind!r}"
            )
        if max_depth < 1:
            raise ValueError("max_depth must be >= 1")
        if min_steps_before_prune < 1:
            raise ValueError("min_steps_before_prune must be >= 1")
        if (
            isinstance(target_budget_per_step, bool)
            or not isinstance(target_budget_per_step, (int, float))
            or not math.isfinite(target_budget_per_step)
            or float(target_budget_per_step) <= 0.0
        ):
            raise ValueError(
                f"target_budget_per_step must be a finite positive float, got {target_budget_per_step!r}"
            )
        _validate_finite_non_negative("uct_c", uct_c)
        _validate_finite_non_negative("prune_quality_margin", prune_quality_margin)
        _validate_finite_non_negative(
            "budget_prune_lambda_threshold", budget_prune_lambda_threshold
        )

        self.max_depth = int(max_depth)
        self.min_steps_before_prune = int(min_steps_before_prune)
        self.target_budget_per_step = float(target_budget_per_step)
        self.tradeoff_vector = tradeoff_vector or TradeoffVector.balanced()
        self.uct_c = float(uct_c)
        self.prune_quality_margin = float(prune_quality_margin)
        self.budget_prune_lambda_threshold = float(budget_prune_lambda_threshold)
        self.max_branch_factor = int(max_branch_factor)
        self.receipt_kind = receipt_kind

    def run_race(
        self,
        *,
        task_id: str,
        candidate_branches: Sequence[SpeculativeBranch],
        uncertainty: Any = None,
        outcomes: Sequence[Any] = (),
        plan_text: str = "",
        review_text: str = "",
        persona: str | None = None,
        high_uncertainty_threshold: float = 0.35,
        step_evaluator: Callable[[SpeculativeBranch, int], Mapping[str, Any]] | None = None,
        vote_provider: Callable[
            [Sequence[SpeculativeBranch], Mapping[str, Mapping[str, Any]]],
            tuple[Sequence[Any], Sequence[Any]],
        ]
        | None = None,
        calibrator: Any = None,
        use_jev: bool = False,
    ) -> SpeculativeRaceReport:
        """Execute a speculative tree-search race across disjoint candidate branches."""
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        if (
            isinstance(high_uncertainty_threshold, bool)
            or not isinstance(high_uncertainty_threshold, (int, float))
            or not math.isfinite(high_uncertainty_threshold)
            or not (0.0 <= float(high_uncertainty_threshold) <= 1.0)
        ):
            raise ValueError(
                f"high_uncertainty_threshold must be a finite float in [0.0, 1.0], got {high_uncertainty_threshold!r}"
            )
        if not candidate_branches:
            raise ValueError("candidate_branches must be non-empty")

        has_measured_inputs = (step_evaluator is not None) and (vote_provider is not None)
        race_provenance = (
            "live_execution"
            if (self.receipt_kind != "deterministic_offline_parity" and has_measured_inputs)
            else "synthetic_test"
        )

        with economics_provenance_scope(race_provenance):
            # Step 1: Epistemic uncertainty gating
            if uncertainty is None:
                uncertainty_dict, rec_fork_k, should_fork = _assess_uncertainty_with_fallback(
                    outcomes=outcomes,
                    plan_text=plan_text,
                    review_text=review_text,
                    persona=persona,
                    high_uncertainty_threshold=high_uncertainty_threshold,
                    max_branch_factor=self.max_branch_factor,
                )
            else:
                uncertainty_dict, rec_fork_k, should_fork = _extract_assessment(
                    uncertainty,
                    max_branch_factor=self.max_branch_factor,
                )

            # Step 2: Determine fork_k and enforce disjoint ownership
            branch_factor = min(len(candidate_branches), rec_fork_k, self.max_branch_factor)
            fork_k = max(1, branch_factor)
            selected_branches = list(candidate_branches[:fork_k])
            if fork_k > 1:
                _validate_disjoint_branches(selected_branches)

            # Step 3: Initialize ParetoBandit and per-branch UCT states
            bandit = ParetoBandit(
                arms=[
                    ArmSpec(
                        arm_id=b.branch_id,
                        initial_cost_usd=b.estimated_usd_per_step,
                        initial_latency_ms=b.estimated_latency_ms,
                        warm_surrogate_score=b.prior_quality,
                    )
                    for b in selected_branches
                ],
                target_budget_per_step=self.target_budget_per_step,
                tradeoff_vector=self.tradeoff_vector,
            )
            states: dict[str, _BranchState] = {
                b.branch_id: _BranchState(branch=b) for b in selected_branches
            }
            ordered_ids = [b.branch_id for b in selected_branches]

            prune_decisions: list[PruneDecision] = []
            pruned_ids: list[str] = []
            total_tokens_spent = 0
            total_tokens_saved = 0
            total_usd_spent = 0.0
            total_usd_saved = 0.0

            # Step 4: Multi-step MCTS/UCT + ParetoBandit loop with early pruning
            total_step_budget = fork_k * self.max_depth
            for global_step in range(1, total_step_budget + 1):
                active_states = [states[bid] for bid in ordered_ids if not states[bid].pruned]
                eligible_states = [s for s in active_states if s.visits < self.max_depth]
                if not eligible_states:
                    break

                # Round-robin warm-up until every active branch reaches min_steps_before_prune
                warmup_states = [s for s in eligible_states if s.visits < self.min_steps_before_prune]
                if warmup_states:
                    chosen_state = min(warmup_states, key=lambda s: (s.visits, s.branch.branch_id))
                else:
                    total_active_visits = max(1, sum(s.visits for s in active_states))
                    raw_pareto: dict[str, float] = {}
                    cost_scale = max(
                        max(bandit.get_arm(s.branch.branch_id).cost_mean_usd for s in eligible_states),
                        self.target_budget_per_step,
                        1e-9,
                    )
                    lat_scale = max(
                        max(bandit.get_arm(s.branch.branch_id).latency_mean_ms for s in eligible_states),
                        1.0,
                    )
                    tv = self.tradeoff_vector
                    for s in eligible_states:
                        arm = bandit.get_arm(s.branch.branch_id)
                        mixed_q = arm.estimate_mixed_reward(bandit._global_corr)[0]
                        c_norm = arm.cost_mean_usd / cost_scale
                        l_norm = arm.latency_mean_ms / lat_scale
                        raw_pareto[s.branch.branch_id] = (
                            tv.w_quality * mixed_q
                            - tv.w_cost * c_norm
                            - tv.w_latency * l_norm
                            - bandit.lambda_t * (arm.cost_mean_usd / self.target_budget_per_step)
                        )
                    p_min = min(raw_pareto.values())
                    p_max = max(raw_pareto.values())
                    p_span = p_max - p_min

                    def _branch_score(st: _BranchState) -> tuple[float, str]:
                        mean_q = st.mean_quality
                        uct_score = mean_q + self.uct_c * math.sqrt(
                            math.log(total_active_visits + 1.0) / max(1, st.visits)
                        )
                        if p_span > 1e-12:
                            norm_p = (raw_pareto[st.branch.branch_id] - p_min) / p_span
                        else:
                            norm_p = 0.5
                        return (0.5 * uct_score + 0.5 * norm_p, st.branch.branch_id)

                    chosen_state = max(
                        eligible_states,
                        key=lambda st: (_branch_score(st)[0], -ordered_ids.index(st.branch.branch_id)),
                    )

                branch = chosen_state.branch
                visit_idx = chosen_state.visits
                if step_evaluator is not None:
                    step_out = step_evaluator(branch, visit_idx)
                    if not isinstance(step_out, Mapping):
                        raise TypeError(
                            f"step_evaluator must return a Mapping, got {type(step_out).__name__}"
                        )
                else:
                    step_out = {
                        "quality": branch.prior_quality,
                        "tokens": branch.estimated_tokens_per_step,
                        "cost_usd": branch.estimated_usd_per_step,
                        "latency_ms": branch.estimated_latency_ms,
                    }

                step_quality = _clamp(
                    step_out.get("quality", branch.prior_quality), 0.0, 1.0
                )
                raw_tokens = step_out.get("tokens", branch.estimated_tokens_per_step)
                if isinstance(raw_tokens, bool) or not isinstance(raw_tokens, int) or raw_tokens < 0:
                    raise ValueError(
                        f"step_evaluator 'tokens' must be a non-negative integer, got {raw_tokens!r}"
                    )
                step_tokens = raw_tokens
                step_cost = _validate_finite_non_negative(
                    "cost_usd", step_out.get("cost_usd", branch.estimated_usd_per_step)
                )
                step_latency = _validate_finite_non_negative(
                    "latency_ms", step_out.get("latency_ms", branch.estimated_latency_ms)
                )

                chosen_state.visits += 1
                chosen_state.reward_sum += step_quality
                chosen_state.tokens_spent += step_tokens
                chosen_state.usd_spent += step_cost
                chosen_state.latency_sum_ms += step_latency
                total_tokens_spent += step_tokens
                total_usd_spent += step_cost

                bandit.update(
                    branch.branch_id,
                    direct_reward=step_quality,
                    cost_usd=step_cost,
                    latency_ms=step_latency,
                )

                # Early pruning check
                active_ids = [bid for bid in ordered_ids if not states[bid].pruned]
                ready_ids = [bid for bid in active_ids if states[bid].visits >= self.min_steps_before_prune]
                if len(active_ids) > 1 and len(ready_ids) >= 2:
                    dominated = bandit.identify_dominated_arms(
                        eligible_arms=active_ids,
                        min_pulls=self.min_steps_before_prune,
                        quality_margin=self.prune_quality_margin,
                    )
                    for dom_info in dominated:
                        current_active_count = sum(1 for bid in ordered_ids if not states[bid].pruned)
                        if current_active_count <= 1:
                            break
                        bid = dom_info["arm_id"]
                        st = states[bid]
                        if st.pruned:
                            continue
                        remaining = max(0, self.max_depth - st.visits)
                        avg_tok = (st.tokens_spent / st.visits) if st.visits > 0 else st.branch.estimated_tokens_per_step
                        avg_usd = (st.usd_spent / st.visits) if st.visits > 0 else st.branch.estimated_usd_per_step
                        tok_saved = int(round(remaining * avg_tok))
                        usd_saved = round(remaining * avg_usd, 8)
                        prune_reason = dom_info["reason"]
                        st.pruned = True
                        st.prune_reason = prune_reason
                        pruned_ids.append(bid)
                        total_tokens_saved += tok_saved
                        total_usd_saved += usd_saved
                        prune_decisions.append(
                            PruneDecision(
                                branch_id=bid,
                                step=global_step,
                                reason=prune_reason,
                                dominated_by=dom_info["dominated_by"],
                                branch_quality=dom_info["arm_quality"],
                                dominator_quality=dom_info["dominator_quality"],
                                branch_cost_usd=dom_info["arm_cost_usd"],
                                remaining_steps_skipped=remaining,
                                tokens_saved=tok_saved,
                                usd_saved=usd_saved,
                                lambda_t=bandit.lambda_t,
                            )
                        )
                        _emit_swe_search_decision_effect(
                            action="prune_branch",
                            consumer_id="fractalpus.voi_planner.speculative_race_consumer",
                            activation_mechanism="fractalpus.economics.swe_search:SpeculativeTreeSearch.run_race",
                            before=f"active:{bid}:step={global_step}",
                            after=f"pruned:{bid}:reason={prune_reason}",
                            receipt_id=f"swe_prune:{task_id}:{bid}:step={global_step}",
                            effective=True,
                            provenance=race_provenance,
                            detail={
                                "task_id": task_id,
                                "branch_id": bid,
                                "reason": prune_reason,
                                "tokens_saved": tok_saved,
                                "usd_saved": usd_saved,
                            },
                        )

                    # Primal-dual budget-pressure pruning
                    active_ids = [bid for bid in ordered_ids if not states[bid].pruned]
                    ready_ids = [bid for bid in active_ids if states[bid].visits >= self.min_steps_before_prune]
                    if (
                        len(active_ids) > 1
                        and len(ready_ids) >= 2
                        and bandit.lambda_t >= self.budget_prune_lambda_threshold
                    ):
                        best_id = max(
                            ready_ids,
                            key=lambda bid: (
                                bandit.get_arm(bid).estimate_mixed_reward(bandit._global_corr)[0],
                                -bandit.get_arm(bid).cost_mean_usd,
                                bid,
                            ),
                        )
                        best_arm = bandit.get_arm(best_id)
                        best_q = best_arm.estimate_mixed_reward(bandit._global_corr)[0]
                        for bid in sorted(ready_ids):
                            if bid == best_id:
                                continue
                            current_active_count = sum(1 for aid in ordered_ids if not states[aid].pruned)
                            if current_active_count <= 1:
                                break
                            st = states[bid]
                            if st.pruned:
                                continue
                            arm = bandit.get_arm(bid)
                            arm_q = arm.estimate_mixed_reward(bandit._global_corr)[0]
                            if (
                                arm_q <= best_q - self.prune_quality_margin
                                and arm.cost_mean_usd > best_arm.cost_mean_usd
                            ):
                                remaining = max(0, self.max_depth - st.visits)
                                avg_tok = (st.tokens_spent / st.visits) if st.visits > 0 else st.branch.estimated_tokens_per_step
                                avg_usd = (st.usd_spent / st.visits) if st.visits > 0 else st.branch.estimated_usd_per_step
                                tok_saved = int(round(remaining * avg_tok))
                                usd_saved = round(remaining * avg_usd, 8)
                                prune_reason = "budget_pressure_pruned"
                                st.pruned = True
                                st.prune_reason = prune_reason
                                pruned_ids.append(bid)
                                total_tokens_saved += tok_saved
                                total_usd_saved += usd_saved
                                prune_decisions.append(
                                    PruneDecision(
                                        branch_id=bid,
                                        step=global_step,
                                        reason=prune_reason,
                                        dominated_by=best_id,
                                        branch_quality=arm_q,
                                        dominator_quality=best_q,
                                        branch_cost_usd=arm.cost_mean_usd,
                                        remaining_steps_skipped=remaining,
                                        tokens_saved=tok_saved,
                                        usd_saved=usd_saved,
                                        lambda_t=bandit.lambda_t,
                                    )
                                )
                                _emit_swe_search_decision_effect(
                                    action="prune_branch",
                                    consumer_id="fractalpus.voi_planner.speculative_race_consumer",
                                    activation_mechanism="fractalpus.economics.swe_search:SpeculativeTreeSearch.run_race",
                                    before=f"active:{bid}:step={global_step}",
                                    after=f"pruned:{bid}:reason={prune_reason}",
                                    receipt_id=f"swe_prune:{task_id}:{bid}:step={global_step}",
                                    effective=True,
                                    provenance=race_provenance,
                                    detail={
                                        "task_id": task_id,
                                        "branch_id": bid,
                                        "reason": prune_reason,
                                        "tokens_saved": tok_saved,
                                        "usd_saved": usd_saved,
                                    },
                                )

            # Build per-branch scores summary
            branch_scores: dict[str, dict[str, Any]] = {}
            for bid in ordered_ids:
                st = states[bid]
                arm = bandit.get_arm(bid)
                mixed_q = arm.estimate_mixed_reward(bandit._global_corr)[0]
                branch_scores[bid] = {
                    "branch_id": bid,
                    "strategy_name": st.branch.strategy_name,
                    "visits": st.visits,
                    "mean_quality": round(st.mean_quality, 6),
                    "mixed_reward": round(mixed_q, 6),
                    "cost_mean_usd": round(arm.cost_mean_usd, 8),
                    "latency_mean_ms": round(arm.latency_mean_ms, 3),
                    "tokens_spent": st.tokens_spent,
                    "usd_spent": round(st.usd_spent, 8),
                    "pruned": st.pruned,
                    "prune_reason": st.prune_reason,
                }

            surviving_branches = [states[bid].branch for bid in ordered_ids if not states[bid].pruned]
            surviving_ids = tuple(b.branch_id for b in surviving_branches)

            # Step 5: Finalist Quorum Scoring via CAGE-Cal
            winner_branch_id, winner_calibrated_prob, quorum_summary = _score_finalists(
                surviving_branches,
                branch_scores,
                vote_provider=vote_provider,
                calibrator=calibrator,
                use_jev=use_jev,
            )

            # Step 6: Calibrated ECE receipt
            calibrated_ece: float | None = None
            if calibrator is not None and getattr(calibrator, "fitted", False):
                raw_ece = float(calibrator.ece_after)
                if not math.isfinite(raw_ece):
                    raise ValueError(
                        f"calibrator.ece_after must be finite, got {raw_ece!r}"
                    )
                calibrated_ece = raw_ece

            _emit_swe_search_decision_effect(
                action="run_race",
                consumer_id="fractalpus.voi_planner.speculative_race_consumer",
                activation_mechanism="fractalpus.economics.swe_search:SpeculativeTreeSearch.run_race",
                before=f"candidates:{len(candidate_branches)}:fork_k={fork_k}",
                after=f"winner:{winner_branch_id or 'none'}:pruned={len(pruned_ids)}",
                receipt_id=f"swe_race:{task_id}:{winner_branch_id or 'none'}:saved_tok={total_tokens_saved}",
                effective=bool(winner_branch_id is not None),
                provenance=race_provenance,
                detail={
                    "task_id": task_id,
                    "forked": bool(should_fork and fork_k > 1),
                    "fork_k": fork_k,
                    "pruned_count": len(pruned_ids),
                    "tokens_saved": total_tokens_saved,
                    "usd_saved": round(total_usd_saved, 8),
                },
            )

            return SpeculativeRaceReport(
                task_id=task_id,
                uncertainty_assessment=uncertainty_dict,
                forked=bool(should_fork and fork_k > 1),
                fork_k=fork_k,
                total_branches_evaluated=len(selected_branches),
                surviving_branch_ids=surviving_ids,
                pruned_branch_ids=tuple(pruned_ids),
                prune_decisions=tuple(prune_decisions),
                winner_branch_id=winner_branch_id,
                winner_calibrated_prob=winner_calibrated_prob,
                branch_scores=branch_scores,
                quorum_summary=quorum_summary,
                tokens_spent=total_tokens_spent,
                tokens_saved_by_pruning=total_tokens_saved,
                usd_spent=round(total_usd_spent, 8),
                usd_saved_by_pruning=round(total_usd_saved, 8),
                calibrated_ece=calibrated_ece,
                receipt_kind=self.receipt_kind,
            )


def run_speculative_race(
    *,
    task_id: str,
    candidate_branches: Sequence[SpeculativeBranch],
    uncertainty: Any = None,
    outcomes: Sequence[Any] = (),
    plan_text: str = "",
    review_text: str = "",
    persona: str | None = None,
    high_uncertainty_threshold: float = 0.35,
    step_evaluator: Callable[[SpeculativeBranch, int], Mapping[str, Any]] | None = None,
    vote_provider: Callable[
        [Sequence[SpeculativeBranch], Mapping[str, Mapping[str, Any]]],
        tuple[Sequence[Any], Sequence[Any]],
    ]
    | None = None,
    calibrator: Any = None,
    use_jev: bool = False,
    max_depth: int = 6,
    min_steps_before_prune: int = 2,
    target_budget_per_step: float = 0.015,
    tradeoff_vector: TradeoffVector | None = None,
    uct_c: float = 0.35,
    prune_quality_margin: float = 0.08,
    budget_prune_lambda_threshold: float = 0.30,
    max_branch_factor: int = 3,
    receipt_kind: str = "deterministic_offline_parity",
) -> SpeculativeRaceReport:
    """Convenience wrapper running ``SpeculativeTreeSearch(...).run_race(...)``."""
    engine = SpeculativeTreeSearch(
        max_depth=max_depth,
        min_steps_before_prune=min_steps_before_prune,
        target_budget_per_step=target_budget_per_step,
        tradeoff_vector=tradeoff_vector,
        uct_c=uct_c,
        prune_quality_margin=prune_quality_margin,
        budget_prune_lambda_threshold=budget_prune_lambda_threshold,
        max_branch_factor=max_branch_factor,
        receipt_kind=receipt_kind,
    )
    return engine.run_race(
        task_id=task_id,
        candidate_branches=candidate_branches,
        uncertainty=uncertainty,
        outcomes=outcomes,
        plan_text=plan_text,
        review_text=review_text,
        persona=persona,
        high_uncertainty_threshold=high_uncertainty_threshold,
        step_evaluator=step_evaluator,
        vote_provider=vote_provider,
        calibrator=calibrator,
        use_jev=use_jev,
    )
