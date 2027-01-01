"""Contextual Thompson/Pareto Cold-Start Prior Calibrator.

Computes damped empirical-Bayes Beta(alpha, beta) quality priors and
sample-weighted expected unit costs for cold-start routing arms from matching
tier and context historical telemetry. Fails closed on invalid inputs with zero
hardcoded model identifiers or invented concurrency caps.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_non_empty_text(name: str, value: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a non-empty string, got {type(value).__name__}")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{name} must be a non-empty string")
    return cleaned


def _validate_finite_non_negative(name: str, value: float) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a finite non-negative float, got bool")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError(f"{name} must be finite and >= 0.0, got {value!r}")
    return numeric


def _validate_finite_positive(name: str, value: float) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a finite positive float, got bool")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric <= 0.0:
        raise ValueError(f"{name} must be finite and > 0.0, got {value!r}")
    return numeric


def _validate_unit_interval(name: str, value: float) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a finite float in [0.0, 1.0], got bool")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0 or numeric > 1.0:
        raise ValueError(f"{name} must be finite and in [0.0, 1.0], got {value!r}")
    return numeric


def _validate_positive_int(name: str, value: int) -> int:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be an integer >= 1, got bool")
    if not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be an integer >= 1, got {value!r}")
    return value


@dataclass(frozen=True)
class HistoricalArmSummary:
    """Aggregated historical reward and cost telemetry for one arm/context."""

    arm_id: str
    tier: str
    context_key: str
    total_reward: float
    sample_count: int
    mean_unit_cost_usd: float
    observed_at_utc: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "arm_id", _validate_non_empty_text("arm_id", self.arm_id))
        object.__setattr__(self, "tier", _validate_non_empty_text("tier", self.tier))
        object.__setattr__(
            self,
            "context_key",
            _validate_non_empty_text("context_key", self.context_key),
        )
        validated_samples = _validate_positive_int("sample_count", self.sample_count)
        validated_reward = _validate_finite_non_negative("total_reward", self.total_reward)
        if validated_reward > float(validated_samples):
            raise ValueError(
                f"total_reward ({validated_reward}) must not exceed sample_count ({validated_samples})"
            )
        validated_cost = _validate_finite_non_negative(
            "mean_unit_cost_usd", self.mean_unit_cost_usd
        )
        object.__setattr__(self, "sample_count", validated_samples)
        object.__setattr__(self, "total_reward", validated_reward)
        object.__setattr__(self, "mean_unit_cost_usd", validated_cost)
        if not self.observed_at_utc:
            object.__setattr__(self, "observed_at_utc", _utc_now_iso())

    @property
    def mean_reward(self) -> float:
        return self.total_reward / float(self.sample_count)

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "tier": self.tier,
            "context_key": self.context_key,
            "total_reward": self.total_reward,
            "sample_count": self.sample_count,
            "mean_reward": self.mean_reward,
            "mean_unit_cost_usd": self.mean_unit_cost_usd,
            "observed_at_utc": self.observed_at_utc,
        }


@dataclass(frozen=True)
class ColdStartPrior:
    """Damped empirical-Bayes Beta prior and cost estimate for a cold-start arm."""

    tier: str
    context_key: str
    alpha: float
    beta: float
    expected_quality: float
    prior_expected_cost_usd: float
    effective_sample_weight: float
    matched_arm_count: int
    calibrated_at_utc: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "tier", _validate_non_empty_text("tier", self.tier))
        object.__setattr__(
            self,
            "context_key",
            _validate_non_empty_text("context_key", self.context_key),
        )
        object.__setattr__(self, "alpha", _validate_finite_positive("alpha", self.alpha))
        object.__setattr__(self, "beta", _validate_finite_positive("beta", self.beta))
        object.__setattr__(
            self,
            "expected_quality",
            _validate_unit_interval("expected_quality", self.expected_quality),
        )
        object.__setattr__(
            self,
            "prior_expected_cost_usd",
            _validate_finite_non_negative(
                "prior_expected_cost_usd", self.prior_expected_cost_usd
            ),
        )
        object.__setattr__(
            self,
            "effective_sample_weight",
            _validate_finite_non_negative(
                "effective_sample_weight", self.effective_sample_weight
            ),
        )
        if isinstance(self.matched_arm_count, bool) or self.matched_arm_count < 0:
            raise ValueError(
                f"matched_arm_count must be an integer >= 0, got {self.matched_arm_count!r}"
            )
        if not self.calibrated_at_utc:
            object.__setattr__(self, "calibrated_at_utc", _utc_now_iso())

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "context_key": self.context_key,
            "alpha": self.alpha,
            "beta": self.beta,
            "expected_quality": self.expected_quality,
            "prior_expected_cost_usd": self.prior_expected_cost_usd,
            "effective_sample_weight": self.effective_sample_weight,
            "matched_arm_count": self.matched_arm_count,
            "calibrated_at_utc": self.calibrated_at_utc,
        }


def calibrate_cold_start_prior(
    history: Iterable[HistoricalArmSummary],
    *,
    tier: str,
    context_key: str,
    base_alpha: float = 1.0,
    base_beta: float = 1.0,
    damping_factor: float = 0.25,
    prior_strength_scale: float = 10.0,
    default_unit_cost_usd: float = 0.0,
) -> ColdStartPrior:
    """Compute a damped empirical-Bayes Beta prior from historical arm summaries.

    Uses smooth hyperbolic damping so effective historical weight increases
    monotonically with sample count while remaining bounded below
    ``prior_strength_scale``. When no matching tier/context entries exist,
    returns the conservative neutral prior ``Beta(base_alpha, base_beta)``.
    """
    cleaned_tier = _validate_non_empty_text("tier", tier)
    cleaned_context = _validate_non_empty_text("context_key", context_key)
    alpha0 = _validate_finite_positive("base_alpha", base_alpha)
    beta0 = _validate_finite_positive("base_beta", base_beta)
    damping = _validate_unit_interval("damping_factor", damping_factor)
    strength_scale = _validate_finite_positive("prior_strength_scale", prior_strength_scale)
    fallback_cost = _validate_finite_non_negative(
        "default_unit_cost_usd", default_unit_cost_usd
    )

    matched: list[HistoricalArmSummary] = []
    for entry in history:
        if not isinstance(entry, HistoricalArmSummary):
            raise TypeError(
                f"Expected HistoricalArmSummary, got {type(entry).__name__}"
            )
        if entry.tier == cleaned_tier and entry.context_key == cleaned_context:
            matched.append(entry)

    calibrated_at = _utc_now_iso()
    if not matched:
        return ColdStartPrior(
            tier=cleaned_tier,
            context_key=cleaned_context,
            alpha=alpha0,
            beta=beta0,
            expected_quality=alpha0 / (alpha0 + beta0),
            prior_expected_cost_usd=fallback_cost,
            effective_sample_weight=0.0,
            matched_arm_count=0,
            calibrated_at_utc=calibrated_at,
        )

    total_samples = sum(item.sample_count for item in matched)
    total_reward = sum(item.total_reward for item in matched)
    weighted_cost_sum = sum(
        item.mean_unit_cost_usd * float(item.sample_count) for item in matched
    )

    mean_reward = total_reward / float(total_samples)
    expected_cost = weighted_cost_sum / float(total_samples)

    raw_damped = float(total_samples) * damping
    effective_weight = (
        (strength_scale * raw_damped) / (strength_scale + raw_damped)
        if raw_damped > 0.0
        else 0.0
    )

    alpha = alpha0 + effective_weight * mean_reward
    beta = beta0 + effective_weight * (1.0 - mean_reward)
    expected_quality = alpha / (alpha + beta)

    return ColdStartPrior(
        tier=cleaned_tier,
        context_key=cleaned_context,
        alpha=alpha,
        beta=beta,
        expected_quality=expected_quality,
        prior_expected_cost_usd=expected_cost,
        effective_sample_weight=effective_weight,
        matched_arm_count=len(matched),
        calibrated_at_utc=calibrated_at,
    )


__all__ = [
    "ColdStartPrior",
    "HistoricalArmSummary",
    "calibrate_cold_start_prior",
]
