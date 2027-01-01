"""Calibrated Abstention Policy (Pure Python 3.10+ Stdlib).

Provides fail-closed epistemic abstention gating (``act`` / ``hold`` /
``escalate``) driven by Brier score, expected calibration error (ECE),
drift signals, conformal prediction set ambiguity, and probability margin,
with deterministic SHA-256 receipts.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

_VALID_DECISIONS = frozenset({"act", "hold", "escalate"})
_SCHEMA_VERSION_V1 = "abstention_policy_receipt.v1"


def _to_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite float, got {value!r}")
    try:
        fval = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a finite float, got {value!r}") from exc
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be a finite float, got {value!r}")
    return fval


def _validate_probability(value: Any, name: str = "probability") -> float:
    fval = _to_finite_float(value, name)
    if fval < 0.0 or fval > 1.0:
        raise ValueError(f"{name} must be a finite float in [0.0, 1.0], got {value!r}")
    return fval


def _validate_outcome(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value not in (0, 1):
        raise ValueError(f"outcome must be 0 or 1 (not bool), got {value!r}")
    return value


def _validate_prediction_set(prediction_set: Sequence[int]) -> tuple[int, ...]:
    if isinstance(prediction_set, (str, bytes, bytearray)) or not isinstance(
        prediction_set, Sequence
    ):
        raise ValueError(
            f"prediction_set must be a Sequence of 0/1 ints, got {type(prediction_set).__name__}"
        )
    seen: set[int] = set()
    for item in prediction_set:
        label = _validate_outcome(item)
        if label in seen:
            raise ValueError(f"duplicate label in prediction_set: {label!r}")
        seen.add(label)
    return tuple(sorted(seen))


def _validate_positive_int(value: Any, name: str, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        minimum = 0 if allow_zero else 1
        raise ValueError(f"{name} must be an int >= {minimum}, got {value!r}")
    minimum = 0 if allow_zero else 1
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value!r}")
    return value


def _validate_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool, got {type(value).__name__}")
    return value


def _clamp_unit_interval(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


def _canonical_digest(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class AbstentionPolicyConfig:
    """Configuration thresholds for fail-closed calibrated abstention gating."""

    min_calibration_samples: int = 10
    max_brier_score: float = 0.25
    max_ece: float = 0.10
    num_ece_bins: int = 10
    abstention_margin: float = 0.10
    escalate_on_drift: bool = True
    escalate_on_miscalibration: bool = True
    escalate_on_insufficient_samples: bool = False
    escalate_on_ambiguous_set: bool = True

    def __post_init__(self) -> None:
        min_samples = _validate_positive_int(
            self.min_calibration_samples, "min_calibration_samples", allow_zero=False
        )
        max_brier = _validate_probability(self.max_brier_score, "max_brier_score")
        max_ece = _validate_probability(self.max_ece, "max_ece")
        num_bins = _validate_positive_int(self.num_ece_bins, "num_ece_bins", allow_zero=False)
        margin = _to_finite_float(self.abstention_margin, "abstention_margin")
        if margin < 0.0 or margin > 0.5:
            raise ValueError(
                f"abstention_margin must be a finite float in [0.0, 0.5], got {self.abstention_margin!r}"
            )
        esc_drift = _validate_bool(self.escalate_on_drift, "escalate_on_drift")
        esc_miscal = _validate_bool(
            self.escalate_on_miscalibration, "escalate_on_miscalibration"
        )
        esc_insuff = _validate_bool(
            self.escalate_on_insufficient_samples, "escalate_on_insufficient_samples"
        )
        esc_ambig = _validate_bool(self.escalate_on_ambiguous_set, "escalate_on_ambiguous_set")

        object.__setattr__(self, "min_calibration_samples", min_samples)
        object.__setattr__(self, "max_brier_score", max_brier)
        object.__setattr__(self, "max_ece", max_ece)
        object.__setattr__(self, "num_ece_bins", num_bins)
        object.__setattr__(self, "abstention_margin", margin)
        object.__setattr__(self, "escalate_on_drift", esc_drift)
        object.__setattr__(self, "escalate_on_miscalibration", esc_miscal)
        object.__setattr__(self, "escalate_on_insufficient_samples", esc_insuff)
        object.__setattr__(self, "escalate_on_ambiguous_set", esc_ambig)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "min_calibration_samples": self.min_calibration_samples,
            "max_brier_score": self.max_brier_score,
            "max_ece": self.max_ece,
            "num_ece_bins": self.num_ece_bins,
            "abstention_margin": self.abstention_margin,
            "escalate_on_drift": self.escalate_on_drift,
            "escalate_on_miscalibration": self.escalate_on_miscalibration,
            "escalate_on_insufficient_samples": self.escalate_on_insufficient_samples,
            "escalate_on_ambiguous_set": self.escalate_on_ambiguous_set,
        }


@dataclass(frozen=True)
class CalibrationSummary:
    """Summary of calibration quality and drift state."""

    brier_score: float
    ece: float
    sample_count: int
    num_bins: int
    drift_detected: bool = False

    def __post_init__(self) -> None:
        brier = _validate_probability(self.brier_score, "brier_score")
        ece = _validate_probability(self.ece, "ece")
        count = _validate_positive_int(self.sample_count, "sample_count", allow_zero=True)
        bins = _validate_positive_int(self.num_bins, "num_bins", allow_zero=False)
        drift = _validate_bool(self.drift_detected, "drift_detected")

        object.__setattr__(self, "brier_score", brier)
        object.__setattr__(self, "ece", ece)
        object.__setattr__(self, "sample_count", count)
        object.__setattr__(self, "num_bins", bins)
        object.__setattr__(self, "drift_detected", drift)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "brier_score": self.brier_score,
            "ece": self.ece,
            "sample_count": self.sample_count,
            "num_bins": self.num_bins,
            "drift_detected": self.drift_detected,
        }


@dataclass(frozen=True)
class AbstentionPolicyReceiptV1:
    """Deterministic audit receipt emitted by abstention policy evaluation."""

    decision: str
    abstained: bool
    reasons: tuple[str, ...]
    probability: float
    prediction_set: tuple[int, ...]
    calibration_summary: CalibrationSummary
    policy_config: AbstentionPolicyConfig
    schema_version: str = _SCHEMA_VERSION_V1
    receipt_digest: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.decision, str) or self.decision not in _VALID_DECISIONS:
            raise ValueError(
                f"decision must be one of {sorted(_VALID_DECISIONS)!r}, got {self.decision!r}"
            )
        abstained = _validate_bool(self.abstained, "abstained")
        if isinstance(self.reasons, (str, bytes, bytearray)) or not isinstance(
            self.reasons, Sequence
        ):
            raise ValueError(
                f"reasons must be a Sequence of strings, got {type(self.reasons).__name__}"
            )
        cleaned_reasons: list[str] = []
        for reason in self.reasons:
            if not isinstance(reason, str) or not reason:
                raise ValueError(f"each reason must be a non-empty str, got {reason!r}")
            cleaned_reasons.append(reason)
        reasons_tuple = tuple(cleaned_reasons)
        prob = _validate_probability(self.probability, "probability")
        pred_set = _validate_prediction_set(self.prediction_set)
        if not isinstance(self.calibration_summary, CalibrationSummary):
            raise ValueError(
                "calibration_summary must be a CalibrationSummary, "
                f"got {type(self.calibration_summary).__name__}"
            )
        if not isinstance(self.policy_config, AbstentionPolicyConfig):
            raise ValueError(
                "policy_config must be an AbstentionPolicyConfig, "
                f"got {type(self.policy_config).__name__}"
            )
        if not isinstance(self.schema_version, str) or not self.schema_version.strip():
            raise ValueError(
                f"schema_version must be a non-empty string, got {self.schema_version!r}"
            )
        if not isinstance(self.receipt_digest, str):
            raise ValueError(
                f"receipt_digest must be a string, got {type(self.receipt_digest).__name__}"
            )

        object.__setattr__(self, "abstained", abstained)
        object.__setattr__(self, "reasons", reasons_tuple)
        object.__setattr__(self, "probability", prob)
        object.__setattr__(self, "prediction_set", pred_set)

        if not self.receipt_digest:
            digest = _canonical_digest(self._payload_for_digest())
            object.__setattr__(self, "receipt_digest", digest)

    def _payload_for_digest(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "decision": self.decision,
            "abstained": self.abstained,
            "reasons": list(self.reasons),
            "probability": self.probability,
            "prediction_set": list(self.prediction_set),
            "calibration_summary": self.calibration_summary.to_dict(),
            "policy_config": self.policy_config.to_dict(),
        }

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        payload = self._payload_for_digest()
        payload["receipt_digest"] = self.receipt_digest
        return payload


def compute_brier_and_ece(
    probabilities: Sequence[float],
    outcomes: Sequence[int],
    *,
    num_bins: int = 10,
) -> tuple[float, float]:
    """Compute exact Brier score and equal-width expected calibration error (ECE)."""
    bins = _validate_positive_int(num_bins, "num_bins", allow_zero=False)
    if isinstance(probabilities, (str, bytes, bytearray)) or not isinstance(
        probabilities, Sequence
    ):
        raise ValueError(
            f"probabilities must be a Sequence of floats, got {type(probabilities).__name__}"
        )
    if isinstance(outcomes, (str, bytes, bytearray)) or not isinstance(outcomes, Sequence):
        raise ValueError(
            f"outcomes must be a Sequence of 0/1 ints, got {type(outcomes).__name__}"
        )
    n = len(probabilities)
    if n == 0:
        raise ValueError("probabilities and outcomes must be non-empty")
    if len(outcomes) != n:
        raise ValueError(
            f"probabilities and outcomes must have equal length, got {n} and {len(outcomes)}"
        )

    brier_sum = 0.0
    bin_counts = [0] * bins
    bin_conf_sums = [0.0] * bins
    bin_acc_sums = [0.0] * bins

    for idx in range(n):
        prob = _validate_probability(probabilities[idx], f"probabilities[{idx}]")
        outcome = _validate_outcome(outcomes[idx])
        diff = prob - float(outcome)
        brier_sum += diff * diff
        bin_idx = min(int(prob * bins), bins - 1)
        bin_counts[bin_idx] += 1
        bin_conf_sums[bin_idx] += prob
        bin_acc_sums[bin_idx] += float(outcome)

    brier_score = _clamp_unit_interval(brier_sum / n)
    ece_sum = 0.0
    for bin_idx in range(bins):
        count = bin_counts[bin_idx]
        if count == 0:
            continue
        avg_conf = bin_conf_sums[bin_idx] / count
        avg_acc = bin_acc_sums[bin_idx] / count
        ece_sum += (count / n) * abs(avg_conf - avg_acc)

    ece = _clamp_unit_interval(ece_sum)
    return brier_score, ece


def summarize_calibration(
    probabilities: Sequence[float],
    outcomes: Sequence[int],
    *,
    num_bins: int = 10,
    drift_detected: bool = False,
) -> CalibrationSummary:
    """Summarize calibration metrics and drift state for a prediction history."""
    drift = _validate_bool(drift_detected, "drift_detected")
    brier_score, ece = compute_brier_and_ece(probabilities, outcomes, num_bins=num_bins)
    return CalibrationSummary(
        brier_score=brier_score,
        ece=ece,
        sample_count=len(probabilities),
        num_bins=num_bins,
        drift_detected=drift,
    )


def evaluate_abstention_policy(
    probability: float,
    prediction_set: Sequence[int] | None,
    calibration_summary: CalibrationSummary | None = None,
    *,
    probabilities: Sequence[float] | None = None,
    outcomes: Sequence[int] | None = None,
    drift_detected: bool = False,
    config: AbstentionPolicyConfig | None = None,
) -> AbstentionPolicyReceiptV1:
    """Evaluate fail-closed calibrated abstention policy and emit an audit receipt."""
    if config is None:
        cfg = AbstentionPolicyConfig()
    elif isinstance(config, AbstentionPolicyConfig):
        cfg = config
    else:
        raise ValueError(
            f"config must be an AbstentionPolicyConfig or None, got {type(config).__name__}"
        )

    prob = _validate_probability(probability, "probability")
    drift = _validate_bool(drift_detected, "drift_detected")
    pred_set = () if prediction_set is None else _validate_prediction_set(prediction_set)

    if calibration_summary is None:
        if probabilities is not None or outcomes is not None:
            if probabilities is None or outcomes is None:
                raise ValueError(
                    "probabilities and outcomes must both be provided when calibrating from raw data"
                )
            summary = summarize_calibration(
                probabilities,
                outcomes,
                num_bins=cfg.num_ece_bins,
                drift_detected=drift,
            )
        else:
            summary = CalibrationSummary(
                brier_score=1.0,
                ece=1.0,
                sample_count=0,
                num_bins=cfg.num_ece_bins,
                drift_detected=drift,
            )
    else:
        if not isinstance(calibration_summary, CalibrationSummary):
            raise ValueError(
                "calibration_summary must be a CalibrationSummary or None, "
                f"got {type(calibration_summary).__name__}"
            )
        if drift and not calibration_summary.drift_detected:
            summary = CalibrationSummary(
                brier_score=calibration_summary.brier_score,
                ece=calibration_summary.ece,
                sample_count=calibration_summary.sample_count,
                num_bins=calibration_summary.num_bins,
                drift_detected=True,
            )
        else:
            summary = calibration_summary

    reasons: list[str] = []
    if summary.sample_count < cfg.min_calibration_samples:
        reasons.append("insufficient_calibration_samples")
    if summary.brier_score > cfg.max_brier_score:
        reasons.append("brier_above_threshold")
    if summary.ece > cfg.max_ece:
        reasons.append("ece_above_threshold")
    if summary.drift_detected:
        reasons.append("drift_detected")
    if len(pred_set) == 0:
        reasons.append("empty_prediction_set")
    if len(pred_set) > 1:
        reasons.append("ambiguous_prediction_set")
    if cfg.abstention_margin > 0.0 and abs(prob - 0.5) <= cfg.abstention_margin:
        reasons.append("within_abstention_margin")

    reason_tuple = tuple(reasons)
    if not reason_tuple:
        decision = "act"
        abstained = False
    else:
        abstained = True
        should_escalate = (
            ("drift_detected" in reason_tuple and cfg.escalate_on_drift)
            or (
                ("brier_above_threshold" in reason_tuple or "ece_above_threshold" in reason_tuple)
                and cfg.escalate_on_miscalibration
            )
            or (
                "insufficient_calibration_samples" in reason_tuple
                and cfg.escalate_on_insufficient_samples
            )
            or (
                (
                    "empty_prediction_set" in reason_tuple
                    or "ambiguous_prediction_set" in reason_tuple
                )
                and cfg.escalate_on_ambiguous_set
            )
        )
        decision = "escalate" if should_escalate else "hold"

    return AbstentionPolicyReceiptV1(
        decision=decision,
        abstained=abstained,
        reasons=reason_tuple,
        probability=prob,
        prediction_set=pred_set,
        calibration_summary=summary,
        policy_config=cfg,
        schema_version=_SCHEMA_VERSION_V1,
    )


class CalibratedAbstentionPolicy:
    """Reusable calibrated abstention policy bound to an immutable configuration."""

    def __init__(self, config: AbstentionPolicyConfig | None = None) -> None:
        if config is None:
            self.config = AbstentionPolicyConfig()
        elif isinstance(config, AbstentionPolicyConfig):
            self.config = config
        else:
            raise ValueError(
                f"config must be an AbstentionPolicyConfig or None, got {type(config).__name__}"
            )

    def evaluate(
        self,
        probability: float,
        prediction_set: Sequence[int] | None,
        calibration_summary: CalibrationSummary | None = None,
        *,
        probabilities: Sequence[float] | None = None,
        outcomes: Sequence[int] | None = None,
        drift_detected: bool = False,
    ) -> AbstentionPolicyReceiptV1:
        """Evaluate the bound policy and return an immutable audit receipt."""
        return evaluate_abstention_policy(
            probability,
            prediction_set,
            calibration_summary=calibration_summary,
            probabilities=probabilities,
            outcomes=outcomes,
            drift_detected=drift_detected,
            config=self.config,
        )


__all__ = [
    "AbstentionPolicyConfig",
    "AbstentionPolicyReceiptV1",
    "CalibratedAbstentionPolicy",
    "CalibrationSummary",
    "compute_brier_and_ece",
    "evaluate_abstention_policy",
    "summarize_calibration",
]
