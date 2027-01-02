"""Routing-economy Thompson/Pareto reward calibrator.

Calibrates routing-economy reward posteriors from real PR pass-rate, latency,
and cost-per-merge outcomes, computes multi-objective Pareto frontier ranks
across candidate arms/models, and persists state atomically via
``fractalpus.fs_atomic``.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_file_lock, atomic_write_json

__all__ = [
    "CalibratedArmPosterior",
    "MergeOutcomeTelemetry",
    "ThompsonRewardCalibrator",
]

_SCHEMA_VERSION = "1.0"


def _validate_non_negative_finite(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number, got bool {value!r}")  # noqa: TRY004
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    if not math.isfinite(parsed) or parsed < 0.0:
        raise ValueError(f"{name} must be finite and >= 0, got {parsed!r}")
    return parsed


def _validate_positive_finite(value: Any, name: str) -> float:
    parsed = _validate_non_negative_finite(value, name)
    if parsed <= 0.0:
        raise ValueError(f"{name} must be > 0, got {parsed!r}")
    return parsed


@dataclass(frozen=True)
class MergeOutcomeTelemetry:
    """Real PR routing outcome telemetry fed into the reward calibrator."""

    arm: str
    passed: bool
    latency_s: float = 0.0
    cost_usd: float = 0.0
    merged: bool = True
    pr_number: int | None = None
    weight: float = 1.0
    outcome_verified: bool = True
    pass_at_1: bool | None = None
    ci_bounces: int = 0
    sniper_rescued: bool = False
    stalled: bool = False

    def __post_init__(self) -> None:
        norm_arm = str(self.arm or "").strip().lower()
        if not norm_arm:
            raise ValueError("arm must be a non-empty string")
        if isinstance(self.ci_bounces, bool) or not isinstance(self.ci_bounces, int) or self.ci_bounces < 0:
            raise ValueError(f"ci_bounces must be a non-negative int, got {self.ci_bounces!r}")
        object.__setattr__(self, "arm", norm_arm)
        object.__setattr__(self, "latency_s", _validate_non_negative_finite(self.latency_s, "latency_s"))
        object.__setattr__(self, "cost_usd", _validate_non_negative_finite(self.cost_usd, "cost_usd"))
        object.__setattr__(self, "weight", _validate_positive_finite(self.weight, "weight"))

    def effective_reward(self) -> float:
        """Return 1.0 only for verified first-pass green merges without stalls, rescues, or CI bounces."""
        if (
            self.outcome_verified
            and self.passed
            and self.merged
            and self.pass_at_1 is not False
            and self.ci_bounces == 0
            and not self.sniper_rescued
            and not self.stalled
        ):
            return 1.0
        return 0.0


@dataclass(frozen=True)
class CalibratedArmPosterior:
    """Calibrated posterior and Pareto rank for a single candidate arm/model."""

    arm: str
    alpha: float
    beta: float
    observations: int
    merged_count: int
    pass_rate: float
    mean_latency_s: float
    mean_cost_per_merge_usd: float
    calibrated_reward: float
    pareto_optimal: bool
    pareto_rank: int


@dataclass
class _ArmAccumulator:
    alpha: float
    beta: float
    observations: int = 0
    merged_count: int = 0
    total_weight: float = 0.0
    total_latency_s: float = 0.0
    total_cost_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "alpha": self.alpha,
            "beta": self.beta,
            "observations": self.observations,
            "merged_count": self.merged_count,
            "total_weight": self.total_weight,
            "total_latency_s": self.total_latency_s,
            "total_cost_usd": self.total_cost_usd,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> _ArmAccumulator:
        return cls(
            alpha=_validate_positive_finite(payload.get("alpha", 1.0), "alpha"),
            beta=_validate_positive_finite(payload.get("beta", 1.0), "beta"),
            observations=max(0, int(payload.get("observations", 0))),
            merged_count=max(0, int(payload.get("merged_count", 0))),
            total_weight=_validate_non_negative_finite(payload.get("total_weight", 0.0), "total_weight"),
            total_latency_s=_validate_non_negative_finite(payload.get("total_latency_s", 0.0), "total_latency_s"),
            total_cost_usd=_validate_non_negative_finite(payload.get("total_cost_usd", 0.0), "total_cost_usd"),
        )


def _dominates(a: CalibratedArmPosterior, b: CalibratedArmPosterior) -> bool:
    """Return True if *a* Pareto-dominates *b* (max pass_rate, min latency, min cost)."""
    no_worse = (
        a.pass_rate >= b.pass_rate
        and a.mean_latency_s <= b.mean_latency_s
        and a.mean_cost_per_merge_usd <= b.mean_cost_per_merge_usd
    )
    strictly_better = (
        a.pass_rate > b.pass_rate
        or a.mean_latency_s < b.mean_latency_s
        or a.mean_cost_per_merge_usd < b.mean_cost_per_merge_usd
    )
    return no_worse and strictly_better


@dataclass
class ThompsonRewardCalibrator:
    """Calibrates Beta posteriors and Pareto frontier ranks from PR outcomes."""

    prior_alpha: float = 1.0
    prior_beta: float = 1.0
    latency_weight: float = 0.05
    cost_weight: float = 0.15
    latency_scale_s: float = 60.0
    cost_scale_usd: float = 1.0
    verified_samples: int = 0
    unverified_skipped: int = 0
    _arms: dict[str, _ArmAccumulator] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self.prior_alpha = _validate_positive_finite(self.prior_alpha, "prior_alpha")
        self.prior_beta = _validate_positive_finite(self.prior_beta, "prior_beta")
        self.latency_weight = _validate_non_negative_finite(self.latency_weight, "latency_weight")
        self.cost_weight = _validate_non_negative_finite(self.cost_weight, "cost_weight")
        self.latency_scale_s = _validate_positive_finite(self.latency_scale_s, "latency_scale_s")
        self.cost_scale_usd = _validate_positive_finite(self.cost_scale_usd, "cost_scale_usd")

    @property
    def total_observations(self) -> int:
        return sum(acc.observations for acc in self._arms.values())

    @property
    def known_arms(self) -> tuple[str, ...]:
        return tuple(sorted(self._arms.keys()))

    def reward_for(
        self,
        pass_rate: float,
        mean_latency_s: float,
        mean_cost_per_merge_usd: float,
    ) -> float:
        """Compute a calibrated scalar reward in ``[0.0, 1.0]``."""
        norm_pass = max(0.0, min(1.0, float(pass_rate)))
        latency_penalty = self.latency_weight * (
            max(0.0, float(mean_latency_s)) / (max(0.0, float(mean_latency_s)) + self.latency_scale_s)
        )
        cost_penalty = self.cost_weight * (
            max(0.0, float(mean_cost_per_merge_usd))
            / (max(0.0, float(mean_cost_per_merge_usd)) + self.cost_scale_usd)
        )
        return max(0.0, min(1.0, norm_pass - latency_penalty - cost_penalty))

    def _ensure_arm(self, arm: str) -> _ArmAccumulator:
        norm = str(arm or "").strip().lower()
        if not norm:
            raise ValueError("arm must be a non-empty string")
        acc = self._arms.get(norm)
        if acc is None:
            acc = _ArmAccumulator(alpha=self.prior_alpha, beta=self.prior_beta)
            self._arms[norm] = acc
        return acc

    def record(self, outcome: MergeOutcomeTelemetry) -> CalibratedArmPosterior:
        """Update posterior state with a single PR outcome telemetry record."""
        if not outcome.outcome_verified:
            self.unverified_skipped += 1
            return self.posterior(outcome.arm)
        acc = self._ensure_arm(outcome.arm)
        reward = outcome.effective_reward()
        if reward >= 1.0:
            acc.alpha += outcome.weight
        else:
            acc.beta += outcome.weight
        acc.observations += 1
        self.verified_samples += 1
        if outcome.merged and not outcome.stalled:
            acc.merged_count += 1
        acc.total_weight += outcome.weight
        acc.total_latency_s += outcome.latency_s * outcome.weight
        acc.total_cost_usd += outcome.cost_usd * outcome.weight
        return self._snapshot_arm(outcome.arm, acc, pareto_optimal=True, pareto_rank=1)

    def record_ledger_row(self, row: Mapping[str, Any]) -> CalibratedArmPosterior | None:
        """Record a raw routing ledger row using ``calibrate_outcome_reward``."""
        from fractalpus.routing.bandit_cells.ledger_feedback_cell import (
            calibrate_outcome_reward,
        )

        reward, verified, _reason = calibrate_outcome_reward(row)
        if not verified or reward is None:
            self.unverified_skipped += 1
            return None
        arm = str(row.get("gear") or row.get("model_tier") or row.get("tier") or "worker").strip().lower()
        raw_cost = row.get("token_cost_usd", row.get("actual_usd", row.get("cost_usd", 0.0)))
        try:
            cost_usd = max(0.0, float(raw_cost)) if raw_cost is not None else 0.0
        except (TypeError, ValueError):
            cost_usd = 0.0
        raw_lat = row.get("latency_s", row.get("duration_s"))
        try:
            latency_s = max(0.0, float(raw_lat)) if raw_lat is not None else 0.0
        except (TypeError, ValueError):
            latency_s = 0.0
        pr_num = row.get("pr_number") if isinstance(row.get("pr_number"), int) and not isinstance(row.get("pr_number"), bool) else None
        passed = reward >= 1.0
        return self.record(
            MergeOutcomeTelemetry(
                arm=arm,
                passed=passed,
                latency_s=latency_s,
                cost_usd=cost_usd,
                merged=passed,
                pr_number=pr_num,
                outcome_verified=True,
                pass_at_1=passed,
            )
        )

    def record_many(
        self, outcomes: Iterable[MergeOutcomeTelemetry]
    ) -> dict[str, CalibratedArmPosterior]:
        """Record multiple outcomes and return updated posteriors for touched arms."""
        touched: list[str] = []
        for outcome in outcomes:
            self.record(outcome)
            if outcome.arm not in touched:
                touched.append(outcome.arm)
        frontier = {snap.arm: snap for snap in self.pareto_frontier()}
        return {arm: frontier[arm] for arm in touched if arm in frontier}

    def _snapshot_arm(
        self,
        arm: str,
        acc: _ArmAccumulator,
        *,
        pareto_optimal: bool,
        pareto_rank: int,
    ) -> CalibratedArmPosterior:
        denom = acc.alpha + acc.beta
        pass_rate = acc.alpha / denom if denom > 0.0 else 0.5
        mean_latency = acc.total_latency_s / acc.total_weight if acc.total_weight > 0.0 else 0.0
        cost_denom = acc.merged_count if acc.merged_count > 0 else acc.observations
        mean_cost_per_merge = acc.total_cost_usd / cost_denom if cost_denom > 0 else 0.0
        reward = self.reward_for(pass_rate, mean_latency, mean_cost_per_merge)
        return CalibratedArmPosterior(
            arm=arm,
            alpha=acc.alpha,
            beta=acc.beta,
            observations=acc.observations,
            merged_count=acc.merged_count,
            pass_rate=pass_rate,
            mean_latency_s=mean_latency,
            mean_cost_per_merge_usd=mean_cost_per_merge,
            calibrated_reward=reward,
            pareto_optimal=pareto_optimal,
            pareto_rank=pareto_rank,
        )

    def posterior(self, arm: str) -> CalibratedArmPosterior:
        """Return the current calibrated posterior for *arm* (prior if unseen)."""
        norm = str(arm or "").strip().lower()
        acc = self._arms.get(norm)
        if acc is None:
            acc = _ArmAccumulator(alpha=self.prior_alpha, beta=self.prior_beta)
        return self._snapshot_arm(norm, acc, pareto_optimal=True, pareto_rank=1)

    def pareto_frontier(
        self, arms: Sequence[str] | None = None
    ) -> tuple[CalibratedArmPosterior, ...]:
        """Return arms ranked by non-dominated Pareto fronts (rank 1 = optimal)."""
        if arms is not None:
            target_names = [str(a).strip().lower() for a in arms if str(a).strip()]
        else:
            target_names = sorted(self._arms.keys())
        if not target_names:
            return ()

        remaining = [
            self._snapshot_arm(
                name,
                self._arms.get(name, _ArmAccumulator(self.prior_alpha, self.prior_beta)),
                pareto_optimal=False,
                pareto_rank=0,
            )
            for name in target_names
        ]
        ranked: list[CalibratedArmPosterior] = []
        rank = 1
        while remaining:
            front: list[CalibratedArmPosterior] = []
            next_remaining: list[CalibratedArmPosterior] = []
            for candidate in remaining:
                if any(_dominates(other, candidate) for other in remaining if other.arm != candidate.arm):
                    next_remaining.append(candidate)
                else:
                    front.append(candidate)
            for item in front:
                ranked.append(
                    CalibratedArmPosterior(
                        arm=item.arm,
                        alpha=item.alpha,
                        beta=item.beta,
                        observations=item.observations,
                        merged_count=item.merged_count,
                        pass_rate=item.pass_rate,
                        mean_latency_s=item.mean_latency_s,
                        mean_cost_per_merge_usd=item.mean_cost_per_merge_usd,
                        calibrated_reward=item.calibrated_reward,
                        pareto_optimal=(rank == 1),
                        pareto_rank=rank,
                    )
                )
            remaining = next_remaining
            rank += 1

        ranked.sort(
            key=lambda s: (
                s.pareto_rank,
                -s.calibrated_reward,
                -s.pass_rate,
                s.mean_cost_per_merge_usd,
                s.mean_latency_s,
                s.arm,
            )
        )
        return tuple(ranked)

    def pareto_optimal_arms(self, arms: Sequence[str] | None = None) -> tuple[str, ...]:
        """Return only the non-dominated (rank-1) arm names."""
        return tuple(snap.arm for snap in self.pareto_frontier(arms=arms) if snap.pareto_optimal)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": _SCHEMA_VERSION,
            "prior_alpha": self.prior_alpha,
            "prior_beta": self.prior_beta,
            "latency_weight": self.latency_weight,
            "cost_weight": self.cost_weight,
            "latency_scale_s": self.latency_scale_s,
            "cost_scale_usd": self.cost_scale_usd,
            "verified_samples": self.verified_samples,
            "unverified_skipped": self.unverified_skipped,
            "arms": {arm: acc.to_dict() for arm, acc in sorted(self._arms.items())},
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ThompsonRewardCalibrator:
        cal = cls(
            prior_alpha=_validate_positive_finite(payload.get("prior_alpha", 1.0), "prior_alpha"),
            prior_beta=_validate_positive_finite(payload.get("prior_beta", 1.0), "prior_beta"),
            latency_weight=_validate_non_negative_finite(payload.get("latency_weight", 0.05), "latency_weight"),
            cost_weight=_validate_non_negative_finite(payload.get("cost_weight", 0.15), "cost_weight"),
            latency_scale_s=_validate_positive_finite(payload.get("latency_scale_s", 60.0), "latency_scale_s"),
            cost_scale_usd=_validate_positive_finite(payload.get("cost_scale_usd", 1.0), "cost_scale_usd"),
            verified_samples=max(0, int(payload.get("verified_samples", 0))),
            unverified_skipped=max(0, int(payload.get("unverified_skipped", 0))),
        )
        raw_arms = payload.get("arms")
        if isinstance(raw_arms, Mapping):
            for arm, acc_payload in raw_arms.items():
                if isinstance(acc_payload, Mapping):
                    norm = str(arm).strip().lower()
                    if norm:
                        cal._arms[norm] = _ArmAccumulator.from_dict(acc_payload)
        return cal

    def save(self, path: Path | str) -> Path:
        """Persist calibrated state atomically using ``fractalpus.fs_atomic``."""
        target = Path(path)
        with atomic_file_lock(target):
            atomic_write_json(target, self.to_dict())
        return target

    @classmethod
    def load(cls, path: Path | str) -> ThompsonRewardCalibrator:
        """Load calibrated state from a JSON file written by :meth:`save`."""
        target = Path(path)
        payload = json.loads(target.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, Mapping):
            raise TypeError(f"Expected JSON object in {target}, got {type(payload).__name__}")
        return cls.from_dict(payload)

    @classmethod
    def load_or_default(cls, path: Path | str) -> ThompsonRewardCalibrator:
        """Load calibrated state if *path* exists, otherwise return a fresh instance."""
        target = Path(path)
        if not target.is_file():
            return cls()
        return cls.load(target)
