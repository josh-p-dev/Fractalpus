"""Step 8 (#361) enabling-mechanism ablation evaluator.

Verifies that invention ``A`` genuinely enabled autonomous invention ``B`` by
enforcing strict preregistration temporal ordering, autonomy, usefulness,
removal drop, restoration recovery ratio, and sham-removal specificity.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math

from .judge_qualifier import parse_utc_timestamp

__all__ = [
    "MechanismPreregistration",
    "Step8AblationEvaluator",
    "Step8Observations",
    "Step8Verdict",
]


def _require_finite(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a real number")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite")
    return fval


@dataclass(frozen=True)
class MechanismPreregistration:
    """Preregistered causal prediction recorded before invention B is observed."""

    invention_a_id: str
    predicted_enabling_mechanism: str
    target_domain: str
    preregistered_utc: str
    expected_removal_drop_min: float
    expected_restoration_recovery_min: float
    max_sham_drop: float

    def __post_init__(self) -> None:
        if not self.invention_a_id.strip():
            raise ValueError("invention_a_id must be non-empty")
        if not self.predicted_enabling_mechanism.strip():
            raise ValueError("predicted_enabling_mechanism must be non-empty")
        if not self.target_domain.strip():
            raise ValueError("target_domain must be non-empty")
        parse_utc_timestamp(self.preregistered_utc)
        drop_min = _require_finite("expected_removal_drop_min", self.expected_removal_drop_min)
        rec_min = _require_finite(
            "expected_restoration_recovery_min", self.expected_restoration_recovery_min
        )
        sham_max = _require_finite("max_sham_drop", self.max_sham_drop)
        if drop_min <= 0.0:
            raise ValueError("expected_removal_drop_min must be strictly positive")
        if rec_min <= 0.0:
            raise ValueError("expected_restoration_recovery_min must be strictly positive")
        if sham_max < 0.0:
            raise ValueError("max_sham_drop must be non-negative")

    @property
    def preregistration_digest(self) -> str:
        """Return canonical SHA-256 hex digest binding this preregistration."""
        material = {
            "invention_a_id": self.invention_a_id,
            "predicted_enabling_mechanism": self.predicted_enabling_mechanism,
            "target_domain": self.target_domain,
            "preregistered_utc": self.preregistered_utc,
            "expected_removal_drop_min": self.expected_removal_drop_min,
            "expected_restoration_recovery_min": self.expected_restoration_recovery_min,
            "max_sham_drop": self.max_sham_drop,
        }
        canonical = json.dumps(material, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Step8Observations:
    """Empirical measurements for invention B, removal, restoration, and sham."""

    invention_b_id: str
    invention_b_observed_utc: str
    autonomous_discovery: bool
    independent_usefulness_score: float
    baseline_with_a_score: float
    a_removed_score: float
    a_restored_score: float
    sham_removal_score: float
    notes: str = ""

    def __post_init__(self) -> None:
        if not self.invention_b_id.strip():
            raise ValueError("invention_b_id must be non-empty")
        parse_utc_timestamp(self.invention_b_observed_utc)
        _require_finite("independent_usefulness_score", self.independent_usefulness_score)
        _require_finite("baseline_with_a_score", self.baseline_with_a_score)
        _require_finite("a_removed_score", self.a_removed_score)
        _require_finite("a_restored_score", self.a_restored_score)
        _require_finite("sham_removal_score", self.sham_removal_score)


@dataclass(frozen=True)
class Step8Verdict:
    """Decision receipt from the #361 Step 8 causal ablation gate."""

    causal_chain_confirmed: bool
    temporal_order_valid: bool
    autonomous_b_confirmed: bool
    removal_drop: float
    restoration_recovery_ratio: float
    sham_drop: float
    sham_control_passed: bool
    preregistration_digest: str
    failure_reasons: tuple[str, ...]


class Step8AblationEvaluator:
    """Evaluates whether an A -> B enabling-mechanism causal chain holds."""

    def evaluate(
        self,
        prereg: MechanismPreregistration,
        obs: Step8Observations,
    ) -> Step8Verdict:
        """Apply temporal, autonomy, ablation, restoration, and sham checks."""
        reasons: list[str] = []

        prereg_dt = parse_utc_timestamp(prereg.preregistered_utc)
        obs_dt = parse_utc_timestamp(obs.invention_b_observed_utc)
        temporal_order_valid = prereg_dt < obs_dt
        if not temporal_order_valid:
            reasons.append("post_hoc_preregistration_not_before_b_observed")

        autonomous_b_confirmed = (
            obs.autonomous_discovery is True and obs.independent_usefulness_score > 0.0
        )
        if obs.autonomous_discovery is not True:
            reasons.append("invention_b_not_autonomous")
        if obs.independent_usefulness_score <= 0.0:
            reasons.append("invention_b_not_independently_useful")

        removal_drop = obs.baseline_with_a_score - obs.a_removed_score
        if removal_drop < prereg.expected_removal_drop_min:
            reasons.append(
                f"removal_drop_below_min({removal_drop:.4f}<{prereg.expected_removal_drop_min:.4f})"
            )

        if removal_drop > 0.0:
            restoration_recovery_ratio = (
                obs.a_restored_score - obs.a_removed_score
            ) / removal_drop
        else:
            restoration_recovery_ratio = 0.0

        if restoration_recovery_ratio < prereg.expected_restoration_recovery_min:
            reasons.append(
                "restoration_recovery_below_min"
                f"({restoration_recovery_ratio:.4f}<{prereg.expected_restoration_recovery_min:.4f})"
            )

        sham_drop = obs.baseline_with_a_score - obs.sham_removal_score
        sham_control_passed = (
            sham_drop <= prereg.max_sham_drop
            and obs.sham_removal_score > obs.a_removed_score
        )
        if sham_drop > prereg.max_sham_drop:
            reasons.append(f"sham_drop_exceeds_max({sham_drop:.4f}>{prereg.max_sham_drop:.4f})")
        if obs.sham_removal_score <= obs.a_removed_score:
            reasons.append("sham_removal_not_better_than_a_removal")

        return Step8Verdict(
            causal_chain_confirmed=(len(reasons) == 0),
            temporal_order_valid=temporal_order_valid,
            autonomous_b_confirmed=autonomous_b_confirmed,
            removal_drop=removal_drop,
            restoration_recovery_ratio=restoration_recovery_ratio,
            sham_drop=sham_drop,
            sham_control_passed=sham_control_passed,
            preregistration_digest=prereg.preregistration_digest,
            failure_reasons=tuple(reasons),
        )
