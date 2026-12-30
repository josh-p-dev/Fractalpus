"""Anytime-valid e-value sequential testing for role-prompt tournaments.

Pure Python 3.10+ stdlib, zero external dependencies. Uses a composite
grid-partitioned predictable GRAPA betting supermartingale for
``H0: mu_challenger <= mu_incumbent`` on bounded rewards ``r in [0, 1]``,
inspired by ``fractalpus.arena_v2.evalue_bai_router``.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_ALPHA = 0.05
DEFAULT_REGRESSION_MARGIN = 0.05
DEFAULT_WEIGHTS: dict[str, float] = {
    "first_pass_ci": 0.45,
    "latency": 0.20,
    "rework": 0.20,
    "token_efficiency": 0.15,
}

_LOG_EXP_CAP = 700.0
_PRIOR_V = 0.08
_PRIOR_N = 1.0
_LAM_MAX_CAP = 4.0
_BET_SAFETY_FACTOR = 0.75


def _clamp01(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return float(value)


def _mean(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)


@dataclass(frozen=True)
class RoleOutcomeSample:
    """Normalized outcome observation for a single role/variant invocation."""

    role: str
    variant_id: str
    reward: float
    first_pass_ci: float
    latency_ms: float
    rework: float
    token_efficiency: float
    timestamp_utc: str = ""
    raw_event_id: str = ""
    phase: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "variant_id": self.variant_id,
            "reward": self.reward,
            "first_pass_ci": self.first_pass_ci,
            "latency_ms": self.latency_ms,
            "rework": self.rework,
            "token_efficiency": self.token_efficiency,
            "timestamp_utc": self.timestamp_utc,
            "raw_event_id": self.raw_event_id,
            "phase": self.phase,
        }


@dataclass(frozen=True)
class EValueResult:
    """Result of testing ``H0: mu_challenger <= mu_incumbent``."""

    role: str
    incumbent_variant_id: str
    challenger_variant_id: str
    e_value: float
    log_e_value: float
    threshold: float
    alpha: float
    should_promote: bool
    samples_incumbent: int
    samples_challenger: int
    mean_incumbent: float
    mean_challenger: float
    metrics_incumbent: dict[str, float]
    metrics_challenger: dict[str, float]
    bet_fractions: list[float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "incumbent_variant_id": self.incumbent_variant_id,
            "challenger_variant_id": self.challenger_variant_id,
            "e_value": self.e_value,
            "log_e_value": self.log_e_value,
            "threshold": self.threshold,
            "alpha": self.alpha,
            "should_promote": self.should_promote,
            "samples_incumbent": self.samples_incumbent,
            "samples_challenger": self.samples_challenger,
            "mean_incumbent": self.mean_incumbent,
            "mean_challenger": self.mean_challenger,
            "metrics_incumbent": dict(self.metrics_incumbent),
            "metrics_challenger": dict(self.metrics_challenger),
            "bet_fractions": list(self.bet_fractions),
        }


@dataclass(frozen=True)
class RegressionResult:
    """Result of testing ``H0_reg: mu_post >= mu_baseline - margin``."""

    role: str
    active_variant_id: str
    baseline_variant_id: str
    e_value: float
    log_e_value: float
    threshold: float
    alpha: float
    margin: float
    should_rollback: bool
    samples_baseline: int
    samples_post: int
    mean_baseline: float
    mean_post: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "active_variant_id": self.active_variant_id,
            "baseline_variant_id": self.baseline_variant_id,
            "e_value": self.e_value,
            "log_e_value": self.log_e_value,
            "threshold": self.threshold,
            "alpha": self.alpha,
            "margin": self.margin,
            "should_rollback": self.should_rollback,
            "samples_baseline": self.samples_baseline,
            "samples_post": self.samples_post,
            "mean_baseline": self.mean_baseline,
            "mean_post": self.mean_post,
        }


def _extract_field(record: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    detail = record.get("detail")
    detail_map = detail if isinstance(detail, Mapping) else {}
    decision_effect = detail_map.get("decision_effect")
    effect_map = decision_effect if isinstance(decision_effect, Mapping) else {}

    for key in keys:
        if key in record and record[key] is not None:
            return record[key]
        if key in detail_map and detail_map[key] is not None:
            return detail_map[key]
        if key in effect_map and effect_map[key] is not None:
            return effect_map[key]
    return default


def _to_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        out = float(value)
        return out if math.isfinite(out) else default
    if isinstance(value, str):
        try:
            out = float(value)
            return out if math.isfinite(out) else default
        except ValueError:
            return default
    return default


def compute_composite_reward(
    record: Mapping[str, Any],
    *,
    weights: Mapping[str, float] | None = None,
    max_latency_ms: float = 60000.0,
    max_tokens: float = 200000.0,
) -> float:
    """Compute a deterministic composite reward strictly bounded in ``[0.0, 1.0]``."""
    w = dict(DEFAULT_WEIGHTS if weights is None else weights)

    raw_ci = _extract_field(record, "first_pass_ci", "effective", default=0.0)
    first_pass_ci = _clamp01(_to_float(raw_ci, 0.0))

    raw_latency = _extract_field(record, "latency_ms", "duration_ms", default=0.0)
    latency_ms = max(0.0, _to_float(raw_latency, 0.0))
    if max_latency_ms > 0.0:
        latency_score = _clamp01(1.0 - (latency_ms / max_latency_ms))
    else:
        latency_score = 0.0

    raw_rework = _extract_field(record, "rework", "reopened", default=0.0)
    rework_val = _clamp01(_to_float(raw_rework, 0.0))
    rework_score = _clamp01(1.0 - rework_val)

    raw_tok_eff = _extract_field(record, "token_efficiency", default=None)
    if raw_tok_eff is not None:
        token_eff = _clamp01(_to_float(raw_tok_eff, 0.0))
    else:
        raw_tokens = _extract_field(record, "tokens", default=0.0)
        tokens = max(0.0, _to_float(raw_tokens, 0.0))
        if max_tokens > 0.0:
            token_eff = _clamp01(1.0 - (tokens / max_tokens))
        else:
            token_eff = 0.0

    total_w = sum(max(0.0, float(v)) for v in w.values())
    if total_w <= 0.0:
        return 0.0

    score = (
        max(0.0, float(w.get("first_pass_ci", 0.0))) * first_pass_ci
        + max(0.0, float(w.get("latency", 0.0))) * latency_score
        + max(0.0, float(w.get("rework", 0.0))) * rework_score
        + max(0.0, float(w.get("token_efficiency", 0.0))) * token_eff
    ) / total_w
    return _clamp01(score)


def load_ledger_outcomes(
    ledger_path: Path | str | Sequence[Mapping[str, Any]],
    *,
    role: str | None = None,
    weights: Mapping[str, float] | None = None,
) -> list[RoleOutcomeSample]:
    """Load and normalize outcome samples from a JSONL path or in-memory sequence."""
    records: list[Mapping[str, Any]] = []
    if isinstance(ledger_path, (str, Path)):
        path = Path(ledger_path)
        if not path.is_file():
            return []
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, Mapping):
                records.append(obj)
    else:
        for item in ledger_path:
            if isinstance(item, Mapping):
                records.append(item)

    samples: list[RoleOutcomeSample] = []
    for rec in records:
        rec_role = str(_extract_field(rec, "role", default="") or "")
        if role is not None and rec_role != role:
            continue
        variant_id = str(_extract_field(rec, "variant_id", default="") or "")
        if not variant_id:
            continue

        raw_ci = _extract_field(rec, "first_pass_ci", "effective", default=0.0)
        first_pass_ci = _clamp01(_to_float(raw_ci, 0.0))

        raw_latency = _extract_field(rec, "latency_ms", "duration_ms", default=0.0)
        latency_ms = max(0.0, _to_float(raw_latency, 0.0))

        raw_rework = _extract_field(rec, "rework", "reopened", default=0.0)
        rework = _clamp01(_to_float(raw_rework, 0.0))

        raw_tok_eff = _extract_field(rec, "token_efficiency", default=None)
        if raw_tok_eff is not None:
            token_efficiency = _clamp01(_to_float(raw_tok_eff, 0.0))
        else:
            raw_tokens = _extract_field(rec, "tokens", default=0.0)
            tokens = max(0.0, _to_float(raw_tokens, 0.0))
            token_efficiency = _clamp01(1.0 - (tokens / 200000.0))

        reward = compute_composite_reward(rec, weights=weights)
        samples.append(
            RoleOutcomeSample(
                role=rec_role,
                variant_id=variant_id,
                reward=reward,
                first_pass_ci=first_pass_ci,
                latency_ms=latency_ms,
                rework=rework,
                token_efficiency=token_efficiency,
                timestamp_utc=str(_extract_field(rec, "timestamp_utc", "ts", default="") or ""),
                raw_event_id=str(_extract_field(rec, "event_id", "id", default="") or ""),
                phase=str(_extract_field(rec, "phase", default="") or ""),
            )
        )
    return samples


def _grapa_stream_log_e(
    diffs: Sequence[float],
    bound: float,
) -> tuple[float, list[float]]:
    """Run strictly F_{t-1}-predictable GRAPA betting on bounded diffs ``x_t >= -bound``."""
    lam_cap = min(_LAM_MAX_CAP, _BET_SAFETY_FACTOR / max(bound, 1e-9))
    sum_x = 0.0
    sum_x2 = 0.0
    log_e = 0.0
    bets: list[float] = []

    for idx, x in enumerate(diffs):
        n = idx + _PRIOR_N
        mean_prev = sum_x / n
        var_prev = (sum_x2 + _PRIOR_V) / n
        lam = mean_prev / max(var_prev, 1e-6)
        if lam < 0.0:
            lam = 0.0
        elif lam > lam_cap:
            lam = lam_cap

        bets.append(lam)
        factor = max(1e-12, 1.0 + lam * x)
        log_e += math.log(factor)

        sum_x += x
        sum_x2 += x * x

    return log_e, bets


def compute_sequential_evalue(
    incumbent_rewards: Sequence[float],
    challenger_rewards: Sequence[float],
    *,
    alpha: float = DEFAULT_ALPHA,
    num_grid_bins: int = 40,
) -> tuple[float, float, list[float]]:
    """Compute an anytime-valid composite grid-partitioned GRAPA e-value.

    Tests ``H0: mu_challenger <= mu_incumbent`` on rewards in ``[0, 1]``.
    Returns ``(e_value, log_e_value, bet_fractions)``.
    """
    if not (0.0 < alpha < 1.0):
        raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")
    if num_grid_bins <= 0:
        raise ValueError(f"num_grid_bins must be > 0, got {num_grid_bins!r}")

    if not incumbent_rewards or not challenger_rewards:
        return 1.0, 0.0, []

    inc = [_clamp01(float(r)) for r in incumbent_rewards]
    chal = [_clamp01(float(r)) for r in challenger_rewards]

    min_log_e = math.inf
    worst_bets: list[float] = []

    for k in range(num_grid_bins):
        m_low = k / num_grid_bins
        m_high = (k + 1) / num_grid_bins

        diffs_c = [r - m_high for r in chal]
        diffs_i = [m_low - r for r in inc]

        log_e_c, bets_c = _grapa_stream_log_e(diffs_c, bound=max(m_high, 1.0 - m_high))
        log_e_i, _ = _grapa_stream_log_e(diffs_i, bound=max(m_low, 1.0 - m_low))

        total_log_e = log_e_c + log_e_i
        if total_log_e < min_log_e:
            min_log_e = total_log_e
            worst_bets = bets_c

    if not math.isfinite(min_log_e):
        min_log_e = 0.0
    e_value = math.exp(min(min_log_e, _LOG_EXP_CAP))
    return e_value, min_log_e, worst_bets


def _summarize_metrics(samples: Sequence[RoleOutcomeSample]) -> dict[str, float]:
    if not samples:
        return {
            "reward": 0.0,
            "first_pass_ci": 0.0,
            "latency_ms": 0.0,
            "rework": 0.0,
            "token_efficiency": 0.0,
        }
    return {
        "reward": _mean([s.reward for s in samples]),
        "first_pass_ci": _mean([s.first_pass_ci for s in samples]),
        "latency_ms": _mean([s.latency_ms for s in samples]),
        "rework": _mean([s.rework for s in samples]),
        "token_efficiency": _mean([s.token_efficiency for s in samples]),
    }


def evaluate_challenger_evalue(
    samples: Sequence[RoleOutcomeSample],
    *,
    role: str,
    incumbent_variant_id: str,
    challenger_variant_id: str,
    alpha: float = DEFAULT_ALPHA,
) -> EValueResult:
    """Evaluate whether a challenger beats the incumbent at level ``alpha``."""
    inc_samples = [
        s for s in samples if s.role == role and s.variant_id == incumbent_variant_id
    ]
    chal_samples = [
        s for s in samples if s.role == role and s.variant_id == challenger_variant_id
    ]

    inc_rewards = [s.reward for s in inc_samples]
    chal_rewards = [s.reward for s in chal_samples]

    e_value, log_e_value, bet_fractions = compute_sequential_evalue(
        inc_rewards,
        chal_rewards,
        alpha=alpha,
    )
    threshold = 1.0 / alpha
    should_promote = (
        len(inc_samples) >= 1
        and len(chal_samples) >= 1
        and e_value >= threshold
    )

    return EValueResult(
        role=role,
        incumbent_variant_id=incumbent_variant_id,
        challenger_variant_id=challenger_variant_id,
        e_value=e_value,
        log_e_value=log_e_value,
        threshold=threshold,
        alpha=alpha,
        should_promote=should_promote,
        samples_incumbent=len(inc_samples),
        samples_challenger=len(chal_samples),
        mean_incumbent=_mean(inc_rewards),
        mean_challenger=_mean(chal_rewards),
        metrics_incumbent=_summarize_metrics(inc_samples),
        metrics_challenger=_summarize_metrics(chal_samples),
        bet_fractions=bet_fractions,
    )


def evaluate_regression_evalue(
    baseline_rewards: Sequence[float],
    post_rewards: Sequence[float],
    *,
    role: str,
    active_variant_id: str,
    baseline_variant_id: str,
    alpha: float = DEFAULT_ALPHA,
    margin: float = DEFAULT_REGRESSION_MARGIN,
) -> RegressionResult:
    """Test ``H0_reg: mu_post >= mu_baseline - margin`` for post-promotion rollback.

    Passes shifted baseline rewards ``clip(b - margin, 0, 1)`` as challenger and
    ``post_rewards`` as incumbent so a true regression yields large ``e_value``.
    """
    base = [_clamp01(float(r)) for r in baseline_rewards]
    post = [_clamp01(float(r)) for r in post_rewards]
    shifted_base = [_clamp01(b - margin) for b in base]

    e_value, log_e_value, _ = compute_sequential_evalue(
        post,
        shifted_base,
        alpha=alpha,
    )
    threshold = 1.0 / alpha
    should_rollback = (
        len(base) >= 1
        and len(post) >= 1
        and e_value >= threshold
    )

    return RegressionResult(
        role=role,
        active_variant_id=active_variant_id,
        baseline_variant_id=baseline_variant_id,
        e_value=e_value,
        log_e_value=log_e_value,
        threshold=threshold,
        alpha=alpha,
        margin=margin,
        should_rollback=should_rollback,
        samples_baseline=len(base),
        samples_post=len(post),
        mean_baseline=_mean(base),
        mean_post=_mean(post),
    )
