"""Bounded recursive formation-method meta-upgrader with uplift pruning and atomic N-1 rollback.

Evaluates candidate faculty synthesis strategies against held-out failure and
clean episodes. Strictly requires positive held-out decision uplift over the
incumbent before promotion, prunes zero-uplift or regressive candidates with
explicit rejection receipts, enforces bounded recursion depth, and supports
atomic N-1 rollback.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any


def _receipt_digest(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class EvaluationEpisode:
    """Held-out evaluation episode (either a failure episode or a clean control episode)."""

    episode_id: str
    is_failure: bool
    description: str
    error_class: str = ""
    phase: str = ""
    symptom_tags: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvaluationEpisode:
        if not isinstance(data, Mapping):
            raise TypeError("EvaluationEpisode data must be a mapping")
        episode_id = str(data.get("episode_id", "")).strip()
        if not episode_id:
            raise ValueError("EvaluationEpisode episode_id must be non-empty")
        is_failure = data.get("is_failure")
        if not isinstance(is_failure, bool):
            raise TypeError("EvaluationEpisode is_failure must be a bool")
        tags_raw = data.get("symptom_tags", ())
        if tags_raw is None:
            tags: tuple[str, ...] = ()
        elif isinstance(tags_raw, (list, tuple)):
            tags = tuple(str(t).strip() for t in tags_raw if str(t).strip())
        else:
            raise ValueError("EvaluationEpisode symptom_tags must be a list or tuple")
        return cls(
            episode_id=episode_id,
            is_failure=is_failure,
            description=str(data.get("description", "")).strip(),
            error_class=str(data.get("error_class", "")).strip(),
            phase=str(data.get("phase", "")).strip(),
            symptom_tags=tags,
        )


@dataclass(frozen=True)
class FacultyCandidate:
    """Candidate faculty synthesis rule-set evaluated for empirical uplift."""

    candidate_id: str
    strategy_name: str
    version: int
    trigger_terms: tuple[str, ...] = ()
    error_classes: tuple[str, ...] = ()
    phases: tuple[str, ...] = ()
    symptom_tags: tuple[str, ...] = ()
    min_match_score: float = 1.0
    parent_id: str | None = None
    depth: int = 0

    def __post_init__(self) -> None:
        if isinstance(self.min_match_score, bool) or not math.isfinite(self.min_match_score):
            raise ValueError("min_match_score must be a finite number")
        if self.min_match_score < 0.0:
            raise ValueError("min_match_score must be >= 0.0")
        if isinstance(self.depth, bool) or self.depth < 0:
            raise ValueError("depth must be a non-negative integer")

    def predict_failure(self, episode: EvaluationEpisode) -> bool:
        """Deterministically score whether this candidate flags the episode as a failure."""
        score = 0.0
        desc_lower = episode.description.lower()
        for term in self.trigger_terms:
            if term and term.lower() in desc_lower:
                score += 1.0
        if episode.error_class and episode.error_class.lower() in {e.lower() for e in self.error_classes}:
            score += 1.5
        if episode.phase and episode.phase.lower() in {p.lower() for p in self.phases}:
            score += 0.75
        ep_tags = {t.lower() for t in episode.symptom_tags}
        for tag in self.symptom_tags:
            if tag.lower() in ep_tags:
                score += 1.0
        return score >= self.min_match_score

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "strategy_name": self.strategy_name,
            "version": self.version,
            "trigger_terms": list(self.trigger_terms),
            "error_classes": list(self.error_classes),
            "phases": list(self.phases),
            "symptom_tags": list(self.symptom_tags),
            "min_match_score": self.min_match_score,
            "parent_id": self.parent_id,
            "depth": self.depth,
        }


@dataclass(frozen=True)
class UpliftMetrics:
    """Empirical decision-quality metrics on held-out failure and clean episodes."""

    failure_recall: float
    clean_specificity: float
    precision: float
    f1_score: float
    composite_score: float
    true_positives: int
    false_positives: int
    true_negatives: int
    false_negatives: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "failure_recall": round(self.failure_recall, 6),
            "clean_specificity": round(self.clean_specificity, 6),
            "precision": round(self.precision, 6),
            "f1_score": round(self.f1_score, 6),
            "composite_score": round(self.composite_score, 6),
            "true_positives": self.true_positives,
            "false_positives": self.false_positives,
            "true_negatives": self.true_negatives,
            "false_negatives": self.false_negatives,
        }


@dataclass(frozen=True)
class UpgradeReceipt:
    """Tamper-evident receipt for a single candidate evaluation/promotion decision."""

    receipt_id: str
    incumbent_id: str
    candidate_id: str
    promoted: bool
    uplift: float
    min_uplift: float
    incumbent_metrics: UpliftMetrics
    candidate_metrics: UpliftMetrics
    rejection_reason: str | None
    depth: int
    receipt_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "incumbent_id": self.incumbent_id,
            "candidate_id": self.candidate_id,
            "promoted": self.promoted,
            "uplift": round(self.uplift, 6),
            "min_uplift": round(self.min_uplift, 6),
            "incumbent_metrics": self.incumbent_metrics.to_dict(),
            "candidate_metrics": self.candidate_metrics.to_dict(),
            "rejection_reason": self.rejection_reason,
            "depth": self.depth,
            "receipt_digest": self.receipt_digest,
        }


@dataclass(frozen=True)
class RollbackReceipt:
    """Tamper-evident receipt for an atomic N-1 incumbent rollback."""

    rolled_back_from_id: str
    restored_incumbent_id: str
    reason: str
    receipt_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rolled_back_from_id": self.rolled_back_from_id,
            "restored_incumbent_id": self.restored_incumbent_id,
            "reason": self.reason,
            "receipt_digest": self.receipt_digest,
        }


def evaluate_candidate(
    candidate: FacultyCandidate,
    held_out_episodes: Sequence[EvaluationEpisode],
) -> UpliftMetrics:
    """Evaluate a candidate faculty on held-out failure and clean episodes."""
    if not held_out_episodes:
        raise ValueError("held_out_episodes must be non-empty")
    tp = fp = tn = fn = 0
    for ep_idx, ep in enumerate(held_out_episodes):
        if not isinstance(ep, EvaluationEpisode):
            raise TypeError(f"held_out_episodes[{ep_idx}] must be an EvaluationEpisode")
        predicted = candidate.predict_failure(ep)
        if ep.is_failure and predicted:
            tp += 1
        elif ep.is_failure and not predicted:
            fn += 1
        elif not ep.is_failure and predicted:
            fp += 1
        else:
            tn += 1

    recall = tp / (tp + fn) if (tp + fn) > 0 else 1.0
    specificity = tn / (tn + fp) if (tn + fp) > 0 else 1.0
    precision = tp / (tp + fp) if (tp + fp) > 0 else (1.0 if fn == 0 else 0.0)
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    composite = 0.5 * f1 + 0.3 * recall + 0.2 * specificity
    return UpliftMetrics(
        failure_recall=recall,
        clean_specificity=specificity,
        precision=precision,
        f1_score=f1,
        composite_score=composite,
        true_positives=tp,
        false_positives=fp,
        true_negatives=tn,
        false_negatives=fn,
    )


@dataclass
class FormationMetaUpgrader:
    """Bounded recursive meta-upgrader with strict uplift pruning and atomic N-1 rollback."""

    incumbent: FacultyCandidate
    depth_limit: int = 3
    min_uplift: float = 0.02
    max_specificity_drop: float = 0.05
    _history: list[FacultyCandidate] = field(default_factory=list)
    _receipts: list[UpgradeReceipt] = field(default_factory=list)
    _rollbacks: list[RollbackReceipt] = field(default_factory=list)

    def __post_init__(self) -> None:
        if isinstance(self.depth_limit, bool) or self.depth_limit < 1:
            raise ValueError("depth_limit must be >= 1")
        if isinstance(self.min_uplift, bool) or not math.isfinite(self.min_uplift) or self.min_uplift <= 0.0:
            raise ValueError("min_uplift must be a finite strictly positive number")
        if (
            isinstance(self.max_specificity_drop, bool)
            or not math.isfinite(self.max_specificity_drop)
            or self.max_specificity_drop < 0.0
            or self.max_specificity_drop > 1.0
        ):
            raise ValueError("max_specificity_drop must be a finite number in [0.0, 1.0]")

    @property
    def receipts(self) -> tuple[UpgradeReceipt, ...]:
        return tuple(self._receipts)

    @property
    def rollbacks(self) -> tuple[RollbackReceipt, ...]:
        return tuple(self._rollbacks)

    @property
    def history_depth(self) -> int:
        return len(self._history)

    def try_upgrade(
        self,
        candidate: FacultyCandidate,
        held_out_episodes: Sequence[EvaluationEpisode],
    ) -> UpgradeReceipt:
        """Evaluate candidate against incumbent; promote only on strictly positive non-regressive uplift."""
        incumbent_before = self.incumbent
        inc_metrics = evaluate_candidate(incumbent_before, held_out_episodes)
        cand_metrics = evaluate_candidate(candidate, held_out_episodes)
        uplift = cand_metrics.composite_score - inc_metrics.composite_score
        if not math.isfinite(uplift):
            raise ValueError("Computed uplift must be finite")

        rejection_reason: str | None = None
        if candidate.depth > self.depth_limit:
            rejection_reason = f"depth_limit_exceeded:{candidate.depth}>{self.depth_limit}"
        elif cand_metrics.clean_specificity < inc_metrics.clean_specificity - self.max_specificity_drop:
            rejection_reason = (
                f"specificity_regression:{cand_metrics.clean_specificity:.4f}<{inc_metrics.clean_specificity:.4f}"
            )
        elif uplift <= self.min_uplift:
            rejection_reason = f"insufficient_uplift:{uplift:.6f}<={self.min_uplift:.6f}"

        promoted = (rejection_reason is None) and (uplift > self.min_uplift)
        if promoted:
            self._history.append(incumbent_before)
            self.incumbent = candidate

        receipt_id = f"upg-{len(self._receipts) + 1:04d}-{candidate.candidate_id}"
        core = {
            "receipt_id": receipt_id,
            "incumbent_id": incumbent_before.candidate_id,
            "candidate_id": candidate.candidate_id,
            "promoted": promoted,
            "uplift": round(uplift, 6),
            "min_uplift": round(self.min_uplift, 6),
            "incumbent_metrics": inc_metrics.to_dict(),
            "candidate_metrics": cand_metrics.to_dict(),
            "rejection_reason": rejection_reason,
            "depth": candidate.depth,
        }
        receipt = UpgradeReceipt(
            receipt_id=receipt_id,
            incumbent_id=incumbent_before.candidate_id,
            candidate_id=candidate.candidate_id,
            promoted=promoted,
            uplift=uplift,
            min_uplift=self.min_uplift,
            incumbent_metrics=inc_metrics,
            candidate_metrics=cand_metrics,
            rejection_reason=rejection_reason,
            depth=candidate.depth,
            receipt_digest=_receipt_digest(core),
        )
        self._receipts.append(receipt)
        return receipt

    def run_recursive_upgrade(
        self,
        candidate_generator: Callable[[FacultyCandidate, int], Sequence[FacultyCandidate]],
        held_out_episodes: Sequence[EvaluationEpisode],
    ) -> list[UpgradeReceipt]:
        """Run bounded recursive upgrade rounds up to ``depth_limit``."""
        round_receipts: list[UpgradeReceipt] = []
        for depth in range(1, self.depth_limit + 1):
            candidates = list(candidate_generator(self.incumbent, depth))
            if not candidates:
                break

            promoted_any = False
            for candidate in candidates:
                bounded = FacultyCandidate(
                    candidate_id=candidate.candidate_id,
                    strategy_name=candidate.strategy_name,
                    version=candidate.version,
                    trigger_terms=candidate.trigger_terms,
                    error_classes=candidate.error_classes,
                    phases=candidate.phases,
                    symptom_tags=candidate.symptom_tags,
                    min_match_score=candidate.min_match_score,
                    parent_id=candidate.parent_id or self.incumbent.candidate_id,
                    depth=depth,
                )
                receipt = self.try_upgrade(bounded, held_out_episodes)
                round_receipts.append(receipt)
                if receipt.promoted:
                    promoted_any = True

            if not promoted_any:
                break
        return round_receipts

    def rollback_n_minus_1(self, *, reason: str = "post_promotion_regression") -> RollbackReceipt:
        """Atomically restore the N-1 incumbent snapshot."""
        if not self._history:
            raise RuntimeError("No N-1 incumbent snapshot available for rollback")
        previous = self._history.pop()
        rolled_from = self.incumbent
        self.incumbent = previous

        core = {
            "rolled_back_from_id": rolled_from.candidate_id,
            "restored_incumbent_id": previous.candidate_id,
            "reason": reason,
        }
        receipt = RollbackReceipt(
            rolled_back_from_id=rolled_from.candidate_id,
            restored_incumbent_id=previous.candidate_id,
            reason=reason,
            receipt_digest=_receipt_digest(core),
        )
        self._rollbacks.append(receipt)
        return receipt
