"""Offline counterfactual policy evaluation via IPS, SNIPS, and Doubly Robust estimators.

Pure Python stdlib implementation with fail-closed validation, deterministic
Acklam inverse-normal confidence intervals, weight clipping, and effective
sample size diagnostics.
"""

from __future__ import annotations

import inspect
import json
import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
DEFAULT_CLIP_WEIGHT = 10.0
DEFAULT_CONFIDENCE_LEVEL = 0.95

_VALID_IPS_ESTIMATORS = ("ips", "snips")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"non-finite JSON constant rejected: {token}")


def _require_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite float, not bool")  # noqa: TRY004
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite float") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be a finite float")
    return parsed


def _require_propensity(value: Any, name: str = "propensity") -> float:
    parsed = _require_finite_float(value, name)
    if parsed <= 0.0 or parsed > 1.0:
        raise ValueError(f"{name} must be in (0.0, 1.0], got {parsed}")
    return parsed


def _require_probability(value: Any, name: str) -> float:
    parsed = _require_finite_float(value, name)
    if parsed < 0.0 or parsed > 1.0:
        raise ValueError(f"{name} must be in [0.0, 1.0], got {parsed}")
    return parsed


def _optional_probability(value: Any, name: str) -> float | None:
    if value is None:
        return None
    return _require_probability(value, name)


def _optional_finite_float(value: Any, name: str) -> float | None:
    if value is None:
        return None
    return _require_finite_float(value, name)


def _require_positive_finite_float(value: Any, name: str) -> float:
    parsed = _require_finite_float(value, name)
    if parsed <= 0.0:
        raise ValueError(f"{name} must be a finite float > 0.0, got {parsed}")
    return parsed


def _require_confidence_level(value: Any) -> float:
    parsed = _require_finite_float(value, "confidence_level")
    if parsed <= 0.0 or parsed >= 1.0:
        raise ValueError(f"confidence_level must be in (0.0, 1.0), got {parsed}")
    return parsed


def _normal_quantile(p: float) -> float:
    """Acklam's rational approximation for the standard normal inverse CDF."""
    if not (0.0 < p < 1.0):
        raise ValueError(f"p must be in (0.0, 1.0), got {p}")

    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )

    p_low = 0.02425
    p_high = 1.0 - p_low

    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        num = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q) + c[5]
        den = ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q) + 1.0
        return num / den
    if p <= p_high:
        q = p - 0.5
        r = q * q
        num = ((((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r) + a[5]) * q
        den = (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r) + b[4]) * r + 1.0
        return num / den
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    num = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q) + c[5]
    den = ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q) + 1.0
    return -(num / den)


def _confidence_interval(
    center: float,
    terms: list[float],
    confidence_level: float,
) -> tuple[float, float]:
    n = len(terms)
    if n < 2:
        return center, center
    mean_t = sum(terms) / n
    var = sum((t - mean_t) ** 2 for t in terms) / (n - 1)
    se = math.sqrt(max(0.0, var) / n)
    z = _normal_quantile(0.5 * (1.0 + confidence_level))
    half_width = z * se
    lower = center - half_width
    upper = center + half_width
    if not (math.isfinite(lower) and math.isfinite(upper)):
        raise ValueError("confidence interval produced non-finite bounds")
    return lower, upper


@dataclass(frozen=True)
class PropensityRecord:
    """Single logged bandit interaction with behavior propensity."""

    action: str
    reward: float
    propensity: float
    target_prob: float | None = None
    context_key: str = ""
    predicted_reward: float | None = None
    arm_rewards: dict[str, float] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    timestamp_utc: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.action, str):
            raise ValueError("action must be a non-empty string")  # noqa: TRY004
        clean_action = self.action.strip()
        if not clean_action:
            raise ValueError("action must be a non-empty string")

        reward = _require_finite_float(self.reward, "reward")
        propensity = _require_propensity(self.propensity, "propensity")
        target_prob = _optional_probability(self.target_prob, "target_prob")
        predicted_reward = _optional_finite_float(self.predicted_reward, "predicted_reward")

        if not isinstance(self.arm_rewards, Mapping):
            raise ValueError("arm_rewards must be a mapping")  # noqa: TRY004
        clean_arm_rewards: dict[str, float] = {}
        for k, v in self.arm_rewards.items():
            clean_key = str(k).strip()
            if not clean_key:
                raise ValueError("arm_rewards keys must be non-empty strings")
            clean_arm_rewards[clean_key] = _require_finite_float(v, f"arm_rewards[{clean_key!r}]")

        if not isinstance(self.metadata, Mapping):
            raise ValueError("metadata must be a mapping")  # noqa: TRY004
        clean_metadata = dict(self.metadata)

        clean_context = "" if self.context_key is None else str(self.context_key).strip()
        clean_ts = "" if self.timestamp_utc is None else str(self.timestamp_utc).strip()

        object.__setattr__(self, "action", clean_action)
        object.__setattr__(self, "reward", reward)
        object.__setattr__(self, "propensity", propensity)
        object.__setattr__(self, "target_prob", target_prob)
        object.__setattr__(self, "context_key", clean_context)
        object.__setattr__(self, "predicted_reward", predicted_reward)
        object.__setattr__(self, "arm_rewards", clean_arm_rewards)
        object.__setattr__(self, "metadata", clean_metadata)
        object.__setattr__(self, "timestamp_utc", clean_ts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "reward": self.reward,
            "propensity": self.propensity,
            "target_prob": self.target_prob,
            "context_key": self.context_key,
            "predicted_reward": self.predicted_reward,
            "arm_rewards": dict(self.arm_rewards),
            "metadata": dict(self.metadata),
            "timestamp_utc": self.timestamp_utc,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PropensityRecord:
        if not isinstance(raw, Mapping):
            raise ValueError("record must be a mapping")  # noqa: TRY004

        raw_metadata = raw.get("metadata")
        metadata = dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {}

        action = raw.get("action")
        if action is None or (isinstance(action, str) and not action.strip()):
            action = raw.get("arm_id")
        if action is None or (isinstance(action, str) and not action.strip()):
            action = raw.get("model_tier")
        if action is None or not isinstance(action, str) or not action.strip():
            raise ValueError("record missing valid action/arm_id/model_tier")

        if raw.get("reward") is not None:
            reward = raw.get("reward")
        elif isinstance(raw.get("passed"), bool):
            reward = 1.0 if raw["passed"] else 0.0
        else:
            raise ValueError("record missing reward or boolean passed field")

        propensity: Any = None
        for key in ("propensity", "logged_propensity", "behavior_prob"):
            if raw.get(key) is not None:
                propensity = raw.get(key)
                break
        if propensity is None:
            for key in ("propensity", "logged_propensity", "behavior_prob"):
                if metadata.get(key) is not None:
                    propensity = metadata.get(key)
                    break
        if propensity is None:
            raise ValueError("record missing propensity field")

        target_prob = raw.get("target_prob")
        predicted_reward = raw.get("predicted_reward")
        raw_arm_rewards = raw.get("arm_rewards")
        if raw_arm_rewards is None:
            arm_rewards: Mapping[str, Any] = {}
        elif isinstance(raw_arm_rewards, Mapping):
            arm_rewards = raw_arm_rewards
        else:
            raise ValueError("arm_rewards must be a mapping")

        context_key = raw.get("context_key")
        if context_key is None or (isinstance(context_key, str) and not context_key.strip()):
            context_key = raw.get("task_family", "")

        timestamp_utc = raw.get("timestamp_utc", "")

        return cls(
            action=action,
            reward=reward,
            propensity=propensity,
            target_prob=target_prob,
            context_key="" if context_key is None else str(context_key),
            predicted_reward=predicted_reward,
            arm_rewards=dict(arm_rewards),
            metadata=metadata,
            timestamp_utc="" if timestamp_utc is None else str(timestamp_utc),
        )


@dataclass(frozen=True)
class IPSEvaluationReport:
    """Summary report from an offline IPS, SNIPS, or DR evaluation."""

    estimator: str
    sample_count: int
    ips_estimate: float
    snips_estimate: float
    dr_estimate: float | None
    effective_sample_size: float
    clipped_count: int
    clipped_fraction: float
    clip_weight: float
    ci_lower: float
    ci_upper: float
    confidence_level: float
    mean_logged_reward: float
    mean_weight: float
    max_weight: float
    timestamp_utc: str
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "estimator": self.estimator,
            "sample_count": self.sample_count,
            "ips_estimate": self.ips_estimate,
            "snips_estimate": self.snips_estimate,
            "dr_estimate": self.dr_estimate,
            "effective_sample_size": self.effective_sample_size,
            "clipped_count": self.clipped_count,
            "clipped_fraction": self.clipped_fraction,
            "clip_weight": self.clip_weight,
            "ci_lower": self.ci_lower,
            "ci_upper": self.ci_upper,
            "confidence_level": self.confidence_level,
            "mean_logged_reward": self.mean_logged_reward,
            "mean_weight": self.mean_weight,
            "max_weight": self.max_weight,
            "timestamp_utc": self.timestamp_utc,
        }


def load_propensity_records(
    ledger_path: Path | str,
    *,
    strict: bool = False,
) -> list[PropensityRecord]:
    """Load propensity records from a JSONL ledger file."""
    path = Path(ledger_path)
    if not path.is_file():
        raise FileNotFoundError(f"ledger file not found: {path}")

    records: list[PropensityRecord] = []
    with path.open("r", encoding="utf-8") as fh:
        for line_no, raw_line in enumerate(fh, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped, parse_constant=_reject_json_constant)
            except ValueError as exc:
                if strict:
                    raise ValueError(f"corrupt JSON on line {line_no}: {exc}") from exc
                continue
            if not isinstance(parsed, Mapping):
                if strict:
                    raise ValueError(f"expected JSON object on line {line_no}")
                continue
            try:
                record = PropensityRecord.from_dict(parsed)
            except ValueError as exc:
                if strict:
                    raise ValueError(f"invalid propensity record on line {line_no}: {exc}") from exc
                continue
            records.append(record)
    return records


TargetPolicyProb = Callable[[PropensityRecord], float] | Mapping[str, float] | None
RewardModel = (
    Callable[[PropensityRecord, str], float]
    | Callable[[PropensityRecord], float]
    | Mapping[str, float]
    | None
)


def _resolve_target_prob(
    record: PropensityRecord,
    target_policy_prob: TargetPolicyProb,
) -> float:
    if target_policy_prob is None:
        if record.target_prob is None:
            raise ValueError(
                f"record for action {record.action!r} missing target_prob and no target policy supplied"
            )
        return _require_probability(record.target_prob, "target_prob")
    if callable(target_policy_prob):
        return _require_probability(target_policy_prob(record), "target_policy_prob(record)")
    if isinstance(target_policy_prob, Mapping):
        if record.action in target_policy_prob:
            return _require_probability(
                target_policy_prob[record.action],
                f"target_policy_prob[{record.action!r}]",
            )
        return 0.0
    raise ValueError("target_policy_prob must be a callable, mapping, or None")


def _compute_weights_and_stats(
    record_list: list[PropensityRecord],
    target_policy_prob: TargetPolicyProb,
    clip_weight: float,
) -> tuple[list[float], list[float], int, float, float, float, float, float, float, float]:
    n = len(record_list)
    weights: list[float] = []
    rewards: list[float] = []
    clipped_count = 0

    for record in record_list:
        if not isinstance(record, PropensityRecord):
            raise ValueError("all records must be PropensityRecord instances")  # noqa: TRY004
        reward = _require_finite_float(record.reward, "reward")
        propensity = _require_propensity(record.propensity, "propensity")
        pi_target = _resolve_target_prob(record, target_policy_prob)
        w_raw = pi_target / propensity
        if w_raw > clip_weight:
            clipped_count += 1
            w = clip_weight
        else:
            w = w_raw
        weights.append(w)
        rewards.append(reward)

    sum_w = sum(weights)
    sum_w2 = sum(w * w for w in weights)
    ess = (sum_w * sum_w / sum_w2) if sum_w2 > 0.0 else 0.0
    ips_sum = sum(w * r for w, r in zip(weights, rewards, strict=True))
    ips_estimate = ips_sum / n
    snips_estimate = (ips_sum / sum_w) if sum_w > 0.0 else 0.0
    mean_logged_reward = sum(rewards) / n
    mean_weight = sum_w / n
    max_weight = max(weights)
    clipped_fraction = clipped_count / n

    return (
        weights,
        rewards,
        clipped_count,
        clipped_fraction,
        ess,
        ips_estimate,
        snips_estimate,
        mean_logged_reward,
        mean_weight,
        max_weight,
    )


def evaluate_ips_policy(
    records: Iterable[PropensityRecord],
    target_policy_prob: TargetPolicyProb = None,
    *,
    clip_weight: float = DEFAULT_CLIP_WEIGHT,
    confidence_level: float = DEFAULT_CONFIDENCE_LEVEL,
    estimator: str = "ips",
) -> IPSEvaluationReport:
    """Evaluate a target policy using IPS or Self-Normalized IPS (SNIPS)."""
    if estimator not in _VALID_IPS_ESTIMATORS:
        raise ValueError(f"estimator must be one of {_VALID_IPS_ESTIMATORS}, got {estimator!r}")
    eff_clip = _require_positive_finite_float(clip_weight, "clip_weight")
    eff_conf = _require_confidence_level(confidence_level)

    record_list = list(records)
    if not record_list:
        raise ValueError("records must be non-empty")

    (
        weights,
        rewards,
        clipped_count,
        clipped_fraction,
        ess,
        ips_estimate,
        snips_estimate,
        mean_logged_reward,
        mean_weight,
        max_weight,
    ) = _compute_weights_and_stats(record_list, target_policy_prob, eff_clip)

    n = len(record_list)
    if estimator == "snips":
        if mean_weight > 0.0:
            influence_terms = [
                (w * (r - snips_estimate)) / mean_weight
                for w, r in zip(weights, rewards, strict=True)
            ]
            ci_lower, ci_upper = _confidence_interval(snips_estimate, influence_terms, eff_conf)
        else:
            ci_lower, ci_upper = 0.0, 0.0
    else:
        ips_terms = [w * r for w, r in zip(weights, rewards, strict=True)]
        ci_lower, ci_upper = _confidence_interval(ips_estimate, ips_terms, eff_conf)

    return IPSEvaluationReport(
        estimator=estimator,
        sample_count=n,
        ips_estimate=ips_estimate,
        snips_estimate=snips_estimate,
        dr_estimate=None,
        effective_sample_size=ess,
        clipped_count=clipped_count,
        clipped_fraction=clipped_fraction,
        clip_weight=eff_clip,
        ci_lower=ci_lower,
        ci_upper=ci_upper,
        confidence_level=eff_conf,
        mean_logged_reward=mean_logged_reward,
        mean_weight=mean_weight,
        max_weight=max_weight,
        timestamp_utc=_utc_now_iso(),
    )


def _accepts_two_positional_args(fn: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    positional = 0
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_POSITIONAL:
            return True
        if param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            positional += 1
    return positional >= 2


def _estimate_rewards_for_record(
    record: PropensityRecord,
    target_policy_prob: TargetPolicyProb,
    reward_model: RewardModel,
    *,
    is_two_arg_callable: bool,
) -> tuple[float, float]:
    """Return ``(r_hat_taken, mu_hat)`` for a single record."""
    if callable(reward_model):
        if is_two_arg_callable:
            r_hat_taken = _require_finite_float(
                reward_model(record, record.action),
                f"reward_model(record, {record.action!r})",
            )
            if isinstance(target_policy_prob, Mapping):
                mu_hat = 0.0
                for action, prob in target_policy_prob.items():
                    p = _require_probability(prob, f"target_policy_prob[{action!r}]")
                    if p == 0.0:
                        continue
                    r_a = _require_finite_float(
                        reward_model(record, action),
                        f"reward_model(record, {action!r})",
                    )
                    mu_hat += p * r_a
                return r_hat_taken, mu_hat
            return r_hat_taken, r_hat_taken
        r_hat_taken = _require_finite_float(reward_model(record), "reward_model(record)")
        if isinstance(target_policy_prob, Mapping) and record.arm_rewards:
            mu_hat = 0.0
            all_present = True
            for action, prob in target_policy_prob.items():
                p = _require_probability(prob, f"target_policy_prob[{action!r}]")
                if p == 0.0:
                    continue
                if action not in record.arm_rewards:
                    all_present = False
                    break
                r_a = _require_finite_float(record.arm_rewards[action], f"arm_rewards[{action!r}]")
                mu_hat += p * r_a
            if all_present:
                return r_hat_taken, mu_hat
        return r_hat_taken, r_hat_taken

    if isinstance(reward_model, Mapping):
        if record.action in reward_model:
            r_hat_taken = _require_finite_float(
                reward_model[record.action],
                f"reward_model[{record.action!r}]",
            )
        elif record.predicted_reward is not None:
            r_hat_taken = _require_finite_float(record.predicted_reward, "predicted_reward")
        else:
            raise ValueError(
                f"reward_model missing prediction for action {record.action!r}"
            )
        if isinstance(target_policy_prob, Mapping):
            mu_hat = 0.0
            all_present = True
            for action, prob in target_policy_prob.items():
                p = _require_probability(prob, f"target_policy_prob[{action!r}]")
                if p == 0.0:
                    continue
                if action in reward_model:
                    r_a = _require_finite_float(reward_model[action], f"reward_model[{action!r}]")
                elif action in record.arm_rewards:
                    r_a = _require_finite_float(
                        record.arm_rewards[action],
                        f"arm_rewards[{action!r}]",
                    )
                else:
                    all_present = False
                    break
                mu_hat += p * r_a
            if all_present:
                return r_hat_taken, mu_hat
        return r_hat_taken, r_hat_taken

    if reward_model is not None:
        raise ValueError("reward_model must be a callable, mapping, or None")

    if record.action in record.arm_rewards:
        r_hat_taken = _require_finite_float(
            record.arm_rewards[record.action],
            f"arm_rewards[{record.action!r}]",
        )
    elif record.predicted_reward is not None:
        r_hat_taken = _require_finite_float(record.predicted_reward, "predicted_reward")
    else:
        raise ValueError(
            f"record for action {record.action!r} missing predicted_reward and arm_rewards"
        )

    if isinstance(target_policy_prob, Mapping) and record.arm_rewards:
        mu_hat = 0.0
        all_present = True
        for action, prob in target_policy_prob.items():
            p = _require_probability(prob, f"target_policy_prob[{action!r}]")
            if p == 0.0:
                continue
            if action not in record.arm_rewards:
                all_present = False
                break
            r_a = _require_finite_float(record.arm_rewards[action], f"arm_rewards[{action!r}]")
            mu_hat += p * r_a
        if all_present:
            return r_hat_taken, mu_hat
    return r_hat_taken, r_hat_taken


def evaluate_doubly_robust_policy(
    records: Iterable[PropensityRecord],
    target_policy_prob: TargetPolicyProb = None,
    reward_model: RewardModel = None,
    *,
    clip_weight: float = DEFAULT_CLIP_WEIGHT,
    confidence_level: float = DEFAULT_CONFIDENCE_LEVEL,
) -> IPSEvaluationReport:
    """Evaluate a target policy using the Doubly Robust (DR) estimator."""
    eff_clip = _require_positive_finite_float(clip_weight, "clip_weight")
    eff_conf = _require_confidence_level(confidence_level)

    record_list = list(records)
    if not record_list:
        raise ValueError("records must be non-empty")

    (
        weights,
        rewards,
        clipped_count,
        clipped_fraction,
        ess,
        ips_estimate,
        snips_estimate,
        mean_logged_reward,
        mean_weight,
        max_weight,
    ) = _compute_weights_and_stats(record_list, target_policy_prob, eff_clip)

    is_two_arg = callable(reward_model) and _accepts_two_positional_args(reward_model)
    dr_terms: list[float] = []
    for record, w, r in zip(record_list, weights, rewards, strict=True):
        r_hat_taken, mu_hat = _estimate_rewards_for_record(
            record,
            target_policy_prob,
            reward_model,
            is_two_arg_callable=is_two_arg,
        )
        dr_terms.append(mu_hat + w * (r - r_hat_taken))

    n = len(record_list)
    dr_estimate = sum(dr_terms) / n
    ci_lower, ci_upper = _confidence_interval(dr_estimate, dr_terms, eff_conf)

    return IPSEvaluationReport(
        estimator="dr",
        sample_count=n,
        ips_estimate=ips_estimate,
        snips_estimate=snips_estimate,
        dr_estimate=dr_estimate,
        effective_sample_size=ess,
        clipped_count=clipped_count,
        clipped_fraction=clipped_fraction,
        clip_weight=eff_clip,
        ci_lower=ci_lower,
        ci_upper=ci_upper,
        confidence_level=eff_conf,
        mean_logged_reward=mean_logged_reward,
        mean_weight=mean_weight,
        max_weight=max_weight,
        timestamp_utc=_utc_now_iso(),
    )


__all__ = [
    "DEFAULT_CLIP_WEIGHT",
    "DEFAULT_CONFIDENCE_LEVEL",
    "SCHEMA_VERSION",
    "IPSEvaluationReport",
    "PropensityRecord",
    "evaluate_doubly_robust_policy",
    "evaluate_ips_policy",
    "load_propensity_records",
]
