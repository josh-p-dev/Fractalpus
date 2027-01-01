"""Autonomous RSI Wave Compounding ROI & Regression Breaker.

Evaluates pass-rate, latency, and token-efficiency deltas across sliding wave
windows using median aggregation so a single noisy outlier does not trigger
a false rollback. Invalid or non-finite telemetry fails closed.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

SCHEMA_VERSION = "1.0"
DEFAULT_WINDOW_SIZE = 3
DEFAULT_PASS_RATE_TOLERANCE = 0.01
DEFAULT_LATENCY_TOLERANCE_RATIO = 0.05
DEFAULT_TOKEN_EFFICIENCY_TOLERANCE_RATIO = 0.05


@dataclass(frozen=True)
class WaveRoiRegressionReport:
    """Result of evaluating sliding-window wave ROI regression."""

    tripped: bool
    net_roi_delta: float
    regressed_metrics: tuple[str, ...]
    recommended_action: str
    reason: str
    pass_rate_delta: float = 0.0
    latency_delta_ms: float = 0.0
    token_efficiency_delta: float = 0.0
    window_size: int = 0
    baseline_window_size: int = 0
    recent_window_size: int = 0
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["regressed_metrics"] = list(self.regressed_metrics)
        return payload


@dataclass(frozen=True)
class _ParsedWave:
    pass_rate: float
    latency_ms: float
    token_efficiency: float


def _invalid_report(window_size: int = 0) -> WaveRoiRegressionReport:
    return WaveRoiRegressionReport(
        tripped=True,
        net_roi_delta=0.0,
        regressed_metrics=(),
        recommended_action="halt_and_inspect_telemetry",
        reason="invalid_telemetry",
        window_size=window_size,
    )


def _as_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _parse_wave(entry: Any) -> _ParsedWave | None:
    if not isinstance(entry, Mapping):
        return None
    if "pass_rate" not in entry or "latency_ms" not in entry:
        return None

    pass_rate = _as_finite_float(entry.get("pass_rate"))
    latency_ms = _as_finite_float(entry.get("latency_ms"))
    if pass_rate is None or latency_ms is None:
        return None
    if not (0.0 <= pass_rate <= 1.0) or latency_ms < 0.0:
        return None

    if "token_efficiency" in entry:
        token_eff = _as_finite_float(entry.get("token_efficiency"))
        if token_eff is None or token_eff < 0.0:
            return None
    elif "tokens_per_pass" in entry:
        tpp = _as_finite_float(entry.get("tokens_per_pass"))
        if tpp is None or tpp <= 0.0:
            return None
        token_eff = 1.0 / tpp
    else:
        return None

    return _ParsedWave(
        pass_rate=pass_rate,
        latency_ms=latency_ms,
        token_efficiency=token_eff,
    )


def _relative_delta(recent: float, baseline: float, *, higher_is_better: bool) -> float:
    denom = max(abs(baseline), 1e-9)
    diff = (recent - baseline) if higher_is_better else (baseline - recent)
    return diff / denom


def evaluate_wave_roi_regression(
    wave_history: Sequence[Mapping[str, Any]],
    *,
    window_size: int = DEFAULT_WINDOW_SIZE,
    pass_rate_tolerance: float = DEFAULT_PASS_RATE_TOLERANCE,
    latency_tolerance_ratio: float = DEFAULT_LATENCY_TOLERANCE_RATIO,
    token_efficiency_tolerance_ratio: float = DEFAULT_TOKEN_EFFICIENCY_TOLERANCE_RATIO,
    min_waves: int = 2,
) -> WaveRoiRegressionReport:
    """Evaluate wave ROI deltas across sliding windows and trip on sustained regression.

    Fail-closed: non-sequence inputs, non-mapping entries, missing required
    fields, booleans, negative values, or non-finite numbers (`NaN`/`inf`)
    return ``tripped=True`` with ``reason="invalid_telemetry"``.
    """
    effective_window = (
        DEFAULT_WINDOW_SIZE
        if isinstance(window_size, bool) or not isinstance(window_size, int) or window_size < 1
        else window_size
    )
    if not isinstance(wave_history, Sequence) or isinstance(wave_history, (str, bytes)):
        return _invalid_report(window_size=effective_window)

    parsed: list[_ParsedWave] = []
    for raw in wave_history:
        wave = _parse_wave(raw)
        if wave is None:
            return _invalid_report(window_size=effective_window)
        parsed.append(wave)

    required = max(2, int(min_waves)) if not isinstance(min_waves, bool) else 2
    if len(parsed) < required:
        return WaveRoiRegressionReport(
            tripped=False,
            net_roi_delta=0.0,
            regressed_metrics=(),
            recommended_action="continue_collecting",
            reason="insufficient_history",
            window_size=effective_window,
            baseline_window_size=0,
            recent_window_size=len(parsed),
        )

    split = max(1, min(effective_window, len(parsed) // 2))
    recent_window = parsed[-split:]
    baseline_slice_end = len(parsed) - split
    baseline_slice_start = max(0, baseline_slice_end - effective_window)
    baseline_window = parsed[baseline_slice_start:baseline_slice_end]

    base_pass = statistics.median(w.pass_rate for w in baseline_window)
    rec_pass = statistics.median(w.pass_rate for w in recent_window)
    base_lat = statistics.median(w.latency_ms for w in baseline_window)
    rec_lat = statistics.median(w.latency_ms for w in recent_window)
    base_eff = statistics.median(w.token_efficiency for w in baseline_window)
    rec_eff = statistics.median(w.token_efficiency for w in recent_window)

    pass_rate_delta = rec_pass - base_pass
    latency_delta_ms = rec_lat - base_lat
    token_efficiency_delta = rec_eff - base_eff

    latency_ratio = _relative_delta(rec_lat, base_lat, higher_is_better=False)
    token_eff_ratio = _relative_delta(rec_eff, base_eff, higher_is_better=True)

    regressed: list[str] = []
    if pass_rate_delta < -pass_rate_tolerance:
        regressed.append("pass_rate")
    if latency_ratio < -latency_tolerance_ratio:
        regressed.append("latency_ms")
    if token_eff_ratio < -token_efficiency_tolerance_ratio:
        regressed.append("token_efficiency")

    net_roi_delta = round(pass_rate_delta * 2.0 + latency_ratio + token_eff_ratio, 6)
    tripped = bool(regressed and net_roi_delta < 0.0)

    if tripped:
        action = "rollback_and_quarantine"
        reason = "negative_roi_regression"
    else:
        latest = parsed[-1]
        latest_bad = (
            (latest.pass_rate - base_pass) < -pass_rate_tolerance
            or _relative_delta(latest.latency_ms, base_lat, higher_is_better=False)
            < -latency_tolerance_ratio
            or _relative_delta(latest.token_efficiency, base_eff, higher_is_better=True)
            < -token_efficiency_tolerance_ratio
        )
        action = "continue_compounding"
        reason = "outlier_absorbed" if latest_bad else "healthy"

    return WaveRoiRegressionReport(
        tripped=tripped,
        net_roi_delta=net_roi_delta,
        regressed_metrics=tuple(regressed),
        recommended_action=action,
        reason=reason,
        pass_rate_delta=round(pass_rate_delta, 6),
        latency_delta_ms=round(latency_delta_ms, 3),
        token_efficiency_delta=round(token_efficiency_delta, 6),
        window_size=effective_window,
        baseline_window_size=len(baseline_window),
        recent_window_size=len(recent_window),
    )


def write_wave_roi_receipt(
    report: WaveRoiRegressionReport,
    receipt_path: Path | str,
) -> Path:
    """Atomically write a wave ROI regression receipt JSON via ``fs_atomic``."""
    target = Path(receipt_path)
    atomic_write_json(target, report.to_dict())
    return target
