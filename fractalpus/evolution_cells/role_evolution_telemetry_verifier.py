"""Live cross-shift specialist role evolution and telemetry verifier.

Pure Python 3.10+ stdlib implementation with zero third-party dependencies.
Evaluates ordered per-shift telemetry for a specialist role, computes trailing
moving averages and OLS trend slopes, and fails closed with rollback
recommendations when:

- ``ci_first_pass_rate`` exhibits a sustained multi-shift drop,
- ``retry_count`` spikes above its prior moving-average baseline by both
  relative multiplier and absolute delta thresholds, or
- optional cost/latency efficiency regression guards are breached.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = "role_evolution_telemetry_verdict.v1"
_FLOAT_EPSILON = 1e-12
_METRIC_KEYS = ("ci_first_pass_rate", "retry_count", "cost_usd", "latency_ms")


def _utc_iso(dt: datetime | None = None) -> str:
    target = dt.astimezone(timezone.utc) if dt is not None else datetime.now(timezone.utc)
    return target.isoformat().replace("+00:00", "Z")


def _ols_slope(values: Sequence[float]) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    mean_x = (n - 1) / 2.0
    mean_y = sum(values) / n
    numerator = sum((i - mean_x) * (y - mean_y) for i, y in enumerate(values))
    denominator = sum((i - mean_x) ** 2 for i in range(n))
    if denominator <= _FLOAT_EPSILON:
        return 0.0
    return round(numerator / denominator, 6)


def _moving_averages(values: Sequence[float], window_size: int) -> list[float]:
    averages: list[float] = []
    for idx in range(len(values)):
        start = max(0, idx - window_size + 1)
        window = values[start : idx + 1]
        averages.append(round(sum(window) / len(window), 6))
    return averages


@dataclass(frozen=True)
class ShiftRoleTelemetry:
    """Telemetry snapshot for a single specialist role shift."""

    shift_id: str
    role_id: str = ""
    shift_index: int = 0
    ci_first_pass_rate: float = 0.0
    retry_count: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    observations: int = 0
    recorded_utc: str = ""

    def __post_init__(self) -> None:
        sid = str(self.shift_id or "").strip()
        if not sid:
            raise ValueError("ShiftRoleTelemetry.shift_id must be a non-empty string")
        idx = int(self.shift_index)
        if idx < 0:
            raise ValueError(f"ShiftRoleTelemetry.shift_index must be >= 0, got {idx}")
        fpr = float(self.ci_first_pass_rate)
        if not math.isfinite(fpr) or not (0.0 <= fpr <= 1.0):
            raise ValueError(f"ShiftRoleTelemetry.ci_first_pass_rate must be in [0.0, 1.0], got {fpr}")
        retries = int(self.retry_count)
        if retries < 0:
            raise ValueError(f"ShiftRoleTelemetry.retry_count must be >= 0, got {retries}")
        cost = float(self.cost_usd)
        if not math.isfinite(cost) or cost < 0.0:
            raise ValueError(f"ShiftRoleTelemetry.cost_usd must be >= 0.0, got {cost}")
        latency = float(self.latency_ms)
        if not math.isfinite(latency) or latency < 0.0:
            raise ValueError(f"ShiftRoleTelemetry.latency_ms must be >= 0.0, got {latency}")
        obs = int(self.observations)
        if obs < 0:
            raise ValueError(f"ShiftRoleTelemetry.observations must be >= 0, got {obs}")

        object.__setattr__(self, "shift_id", sid)
        object.__setattr__(self, "role_id", str(self.role_id or "").strip())
        object.__setattr__(self, "shift_index", idx)
        object.__setattr__(self, "ci_first_pass_rate", fpr)
        object.__setattr__(self, "retry_count", retries)
        object.__setattr__(self, "cost_usd", cost)
        object.__setattr__(self, "latency_ms", latency)
        object.__setattr__(self, "observations", obs)
        object.__setattr__(self, "recorded_utc", str(self.recorded_utc or "").strip())

    def to_dict(self) -> dict[str, Any]:
        return {
            "shift_id": self.shift_id,
            "role_id": self.role_id,
            "shift_index": self.shift_index,
            "ci_first_pass_rate": round(self.ci_first_pass_rate, 6),
            "retry_count": self.retry_count,
            "cost_usd": round(self.cost_usd, 6),
            "latency_ms": round(self.latency_ms, 6),
            "observations": self.observations,
            "recorded_utc": self.recorded_utc,
        }


@dataclass(frozen=True)
class EvolutionTelemetryVerdict:
    """Structured verdict produced by :func:`verify_role_evolution_telemetry`."""

    schema_version: str
    role_id: str
    healthy: bool
    trend: str
    rollback_recommended: bool
    shifts_evaluated: tuple[str, ...]
    moving_averages: dict[str, list[float]]
    trend_slopes: dict[str, float]
    first_pass_drop_shifts: tuple[str, ...]
    retry_spike_shifts: tuple[str, ...]
    efficiency_regression_shifts: tuple[str, ...]
    reasons: tuple[str, ...]
    shift_diagnostics: dict[str, dict[str, Any]]
    evaluated_utc: str

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["shifts_evaluated"] = list(self.shifts_evaluated)
        payload["first_pass_drop_shifts"] = list(self.first_pass_drop_shifts)
        payload["retry_spike_shifts"] = list(self.retry_spike_shifts)
        payload["efficiency_regression_shifts"] = list(self.efficiency_regression_shifts)
        payload["reasons"] = list(self.reasons)
        return payload

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True)


def _coerce_shift(item: ShiftRoleTelemetry | Mapping[str, Any]) -> ShiftRoleTelemetry:
    if isinstance(item, ShiftRoleTelemetry):
        return item
    if not isinstance(item, Mapping):
        raise TypeError(f"Expected ShiftRoleTelemetry or mapping, got {type(item).__name__}")
    return ShiftRoleTelemetry(
        shift_id=str(item.get("shift_id", "")),
        role_id=str(item.get("role_id", "")),
        shift_index=int(item.get("shift_index", 0)),
        ci_first_pass_rate=float(item.get("ci_first_pass_rate", 0.0)),
        retry_count=int(item.get("retry_count", 0)),
        cost_usd=float(item.get("cost_usd", 0.0)),
        latency_ms=float(item.get("latency_ms", 0.0)),
        observations=int(item.get("observations", 0)),
        recorded_utc=str(item.get("recorded_utc", "")),
    )


def _validate_options(
    *,
    window_size: int,
    min_shifts_for_trend: int,
    max_first_pass_drop: float,
    sustained_drop_run: int,
    retry_spike_multiplier: float,
    retry_spike_abs_delta: float,
    max_cost_increase_ratio: float | None,
    max_latency_increase_ratio: float | None,
) -> None:
    if window_size < 1:
        raise ValueError(f"window_size must be >= 1, got {window_size}")
    if min_shifts_for_trend < 1:
        raise ValueError(f"min_shifts_for_trend must be >= 1, got {min_shifts_for_trend}")
    if max_first_pass_drop < 0.0:
        raise ValueError(f"max_first_pass_drop must be >= 0.0, got {max_first_pass_drop}")
    if sustained_drop_run < 1:
        raise ValueError(f"sustained_drop_run must be >= 1, got {sustained_drop_run}")
    if retry_spike_multiplier <= 0.0:
        raise ValueError(f"retry_spike_multiplier must be > 0.0, got {retry_spike_multiplier}")
    if retry_spike_abs_delta < 0.0:
        raise ValueError(f"retry_spike_abs_delta must be >= 0.0, got {retry_spike_abs_delta}")
    if max_cost_increase_ratio is not None and max_cost_increase_ratio < 0.0:
        raise ValueError(f"max_cost_increase_ratio must be >= 0.0, got {max_cost_increase_ratio}")
    if max_latency_increase_ratio is not None and max_latency_increase_ratio < 0.0:
        raise ValueError(f"max_latency_increase_ratio must be >= 0.0, got {max_latency_increase_ratio}")


def verify_role_evolution_telemetry(
    shifts: Sequence[ShiftRoleTelemetry | Mapping[str, Any]],
    *,
    role_id: str = "",
    window_size: int = 2,
    min_shifts_for_trend: int = 2,
    max_first_pass_drop: float = 0.05,
    max_sustained_drop_slope: float = -0.02,
    sustained_drop_run: int = 2,
    retry_spike_multiplier: float = 2.0,
    retry_spike_abs_delta: float = 3.0,
    max_cost_increase_ratio: float | None = None,
    max_latency_increase_ratio: float | None = None,
    now_utc: datetime | None = None,
) -> EvolutionTelemetryVerdict:
    """Verify cross-shift specialist role telemetry and fail closed on degradation."""
    _validate_options(
        window_size=window_size,
        min_shifts_for_trend=min_shifts_for_trend,
        max_first_pass_drop=max_first_pass_drop,
        sustained_drop_run=sustained_drop_run,
        retry_spike_multiplier=retry_spike_multiplier,
        retry_spike_abs_delta=retry_spike_abs_delta,
        max_cost_increase_ratio=max_cost_increase_ratio,
        max_latency_increase_ratio=max_latency_increase_ratio,
    )

    coerced: list[ShiftRoleTelemetry] = []
    seen_ids: set[str] = set()
    for raw in shifts:
        entry = _coerce_shift(raw)
        if entry.shift_id in seen_ids:
            raise ValueError(f"Duplicate shift_id in telemetry: {entry.shift_id!r}")
        seen_ids.add(entry.shift_id)
        coerced.append(entry)

    resolved_role = str(role_id or "").strip()
    if not resolved_role:
        for entry in coerced:
            if entry.role_id:
                resolved_role = entry.role_id
                break

    if not coerced:
        empty_ma = {k: [] for k in _METRIC_KEYS}
        empty_slopes = {k: 0.0 for k in _METRIC_KEYS}
        return EvolutionTelemetryVerdict(
            schema_version=SCHEMA_VERSION,
            role_id=resolved_role,
            healthy=False,
            trend="insufficient_data",
            rollback_recommended=False,
            shifts_evaluated=(),
            moving_averages=empty_ma,
            trend_slopes=empty_slopes,
            first_pass_drop_shifts=(),
            retry_spike_shifts=(),
            efficiency_regression_shifts=(),
            reasons=("empty_telemetry",),
            shift_diagnostics={},
            evaluated_utc=_utc_iso(now_utc),
        )

    ordered = sorted(coerced, key=lambda s: (s.shift_index, s.recorded_utc)) if any(s.shift_index > 0 for s in coerced) else coerced

    series: dict[str, list[float]] = {
        "ci_first_pass_rate": [s.ci_first_pass_rate for s in ordered],
        "retry_count": [float(s.retry_count) for s in ordered],
        "cost_usd": [s.cost_usd for s in ordered],
        "latency_ms": [s.latency_ms for s in ordered],
    }
    moving_avgs = {k: _moving_averages(v, window_size) for k, v in series.items()}
    slopes = {k: _ols_slope(v) for k, v in series.items()}

    shift_diagnostics: dict[str, dict[str, Any]] = {
        s.shift_id: {
            "shift_index": s.shift_index,
            "ci_first_pass_rate": round(s.ci_first_pass_rate, 6),
            "retry_count": s.retry_count,
            "cost_usd": round(s.cost_usd, 6),
            "latency_ms": round(s.latency_ms, 6),
            "flags": [],
        }
        for s in ordered
    }

    reasons: list[str] = []
    drop_shift_set: list[str] = []
    retry_spike_set: list[str] = []
    eff_reg_set: list[str] = []

    if len(ordered) == 1:
        return EvolutionTelemetryVerdict(
            schema_version=SCHEMA_VERSION,
            role_id=resolved_role,
            healthy=True,
            trend="stable",
            rollback_recommended=False,
            shifts_evaluated=(ordered[0].shift_id,),
            moving_averages=moving_avgs,
            trend_slopes=slopes,
            first_pass_drop_shifts=(),
            retry_spike_shifts=(),
            efficiency_regression_shifts=(),
            reasons=(),
            shift_diagnostics=shift_diagnostics,
            evaluated_utc=_utc_iso(now_utc),
        )

    # 1. Sustained multi-shift drop in ci_first_pass_rate.
    current_run: list[int] = []
    fpr_values = series["ci_first_pass_rate"]
    for idx in range(1, len(ordered)):
        step_delta = fpr_values[idx] - fpr_values[idx - 1]
        if step_delta < -_FLOAT_EPSILON:
            current_run.append(idx)
        else:
            current_run = []
        if len(current_run) >= sustained_drop_run:
            run_start = current_run[0] - 1
            run_drop = fpr_values[run_start] - fpr_values[idx]
            if run_drop >= (max_first_pass_drop - _FLOAT_EPSILON) or slopes["ci_first_pass_rate"] <= (
                max_sustained_drop_slope + _FLOAT_EPSILON
            ):
                for j in current_run:
                    sid = ordered[j].shift_id
                    if sid not in drop_shift_set:
                        drop_shift_set.append(sid)
                        diag = shift_diagnostics[sid]
                        diag["flags"].append("sustained_first_pass_drop")
                        diag["first_pass_drop"] = {
                            "prev": round(fpr_values[j - 1], 6),
                            "actual": round(fpr_values[j], 6),
                            "step_delta": round(fpr_values[j] - fpr_values[j - 1], 6),
                            "run_drop": round(run_drop, 6),
                            "slope": slopes["ci_first_pass_rate"],
                        }
                if "sustained_first_pass_drop" not in reasons:
                    reasons.append("sustained_first_pass_drop")

    # 2. Retry count spikes vs prior window baseline.
    retry_values = series["retry_count"]
    for idx in range(1, len(ordered)):
        prior_window = retry_values[max(0, idx - window_size) : idx]
        baseline = sum(prior_window) / len(prior_window)
        actual = retry_values[idx]
        delta = actual - baseline
        ratio = (actual / baseline) if baseline > _FLOAT_EPSILON else float("inf") if actual > 0 else 1.0
        is_spike = delta >= (retry_spike_abs_delta - _FLOAT_EPSILON) and (
            baseline <= _FLOAT_EPSILON or ratio >= (retry_spike_multiplier - _FLOAT_EPSILON)
        )
        if is_spike:
            sid = ordered[idx].shift_id
            retry_spike_set.append(sid)
            diag = shift_diagnostics[sid]
            diag["flags"].append("retry_count_spike")
            diag["retry_spike"] = {
                "baseline": round(baseline, 6),
                "actual": int(actual),
                "delta": round(delta, 6),
                "ratio": round(ratio, 6) if math.isfinite(ratio) else None,
            }
            if "retry_count_spike" not in reasons:
                reasons.append("retry_count_spike")

    # 3. Optional cost and latency efficiency regressions.
    cost_values = series["cost_usd"]
    latency_values = series["latency_ms"]
    for idx in range(1, len(ordered)):
        sid = ordered[idx].shift_id
        diag = shift_diagnostics[sid]
        if max_cost_increase_ratio is not None:
            prior_cost = cost_values[max(0, idx - window_size) : idx]
            base_cost = sum(prior_cost) / len(prior_cost)
            if base_cost > _FLOAT_EPSILON:
                cost_ratio = (cost_values[idx] - base_cost) / base_cost
                if cost_ratio > (max_cost_increase_ratio + _FLOAT_EPSILON):
                    if sid not in eff_reg_set:
                        eff_reg_set.append(sid)
                    diag["flags"].append("cost_regression")
                    diag["cost_regression"] = {
                        "baseline": round(base_cost, 6),
                        "actual": round(cost_values[idx], 6),
                        "increase_ratio": round(cost_ratio, 6),
                        "threshold": round(max_cost_increase_ratio, 6),
                    }
                    if "cost_regression" not in reasons:
                        reasons.append("cost_regression")
        if max_latency_increase_ratio is not None:
            prior_lat = latency_values[max(0, idx - window_size) : idx]
            base_lat = sum(prior_lat) / len(prior_lat)
            if base_lat > _FLOAT_EPSILON:
                lat_ratio = (latency_values[idx] - base_lat) / base_lat
                if lat_ratio > (max_latency_increase_ratio + _FLOAT_EPSILON):
                    if sid not in eff_reg_set:
                        eff_reg_set.append(sid)
                    diag["flags"].append("latency_regression")
                    diag["latency_regression"] = {
                        "baseline": round(base_lat, 6),
                        "actual": round(latency_values[idx], 6),
                        "increase_ratio": round(lat_ratio, 6),
                        "threshold": round(max_latency_increase_ratio, 6),
                    }
                    if "latency_regression" not in reasons:
                        reasons.append("latency_regression")

    healthy = not drop_shift_set and not retry_spike_set and not eff_reg_set
    rollback_recommended = not healthy
    if not healthy:
        trend = "degrading"
    elif len(ordered) >= min_shifts_for_trend and slopes["ci_first_pass_rate"] >= 0.01:
        trend = "improving"
    else:
        trend = "stable"

    return EvolutionTelemetryVerdict(
        schema_version=SCHEMA_VERSION,
        role_id=resolved_role,
        healthy=healthy,
        trend=trend,
        rollback_recommended=rollback_recommended,
        shifts_evaluated=tuple(s.shift_id for s in ordered),
        moving_averages=moving_avgs,
        trend_slopes=slopes,
        first_pass_drop_shifts=tuple(drop_shift_set),
        retry_spike_shifts=tuple(retry_spike_set),
        efficiency_regression_shifts=tuple(eff_reg_set),
        reasons=tuple(reasons),
        shift_diagnostics=shift_diagnostics,
        evaluated_utc=_utc_iso(now_utc),
    )


__all__ = [
    "SCHEMA_VERSION",
    "EvolutionTelemetryVerdict",
    "ShiftRoleTelemetry",
    "verify_role_evolution_telemetry",
]
