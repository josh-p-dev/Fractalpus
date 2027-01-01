"""Self-calibrating shift compaction and context-budget calibrator."""

from __future__ import annotations

import itertools
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = "1.0"
_DEFAULT_EWMA_ALPHA = 0.35
_MAX_SAFETY_MARGIN_RATIO = 0.55
_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class GrowthTelemetrySample:
    """Single context-usage observation at a turn index."""

    tokens_used: int
    turn_index: int | float
    window_tokens: int | None = None
    timestamp_utc: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tokens_used": self.tokens_used,
            "turn_index": self.turn_index,
            "window_tokens": self.window_tokens,
            "timestamp_utc": self.timestamp_utc,
        }


@dataclass(frozen=True)
class CalibratedCompactionBudget:
    """Deterministic compaction threshold computed from growth telemetry."""

    schema_version: str
    calibrated_utc: str
    window_tokens: int
    current_tokens: int
    utilization_ratio: float
    ewma_tokens_per_turn: float
    safety_margin_ratio: float
    trigger_watermark_ratio: float
    trigger_watermark_tokens: int
    headroom_tokens: int
    should_compact: bool
    calibration_mode: str
    fallback_reason: str | None
    sample_count: int
    valid_delta_count: int
    ewma_alpha: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "calibrated_utc": self.calibrated_utc,
            "window_tokens": self.window_tokens,
            "current_tokens": self.current_tokens,
            "utilization_ratio": self.utilization_ratio,
            "ewma_tokens_per_turn": self.ewma_tokens_per_turn,
            "safety_margin_ratio": self.safety_margin_ratio,
            "trigger_watermark_ratio": self.trigger_watermark_ratio,
            "trigger_watermark_tokens": self.trigger_watermark_tokens,
            "headroom_tokens": self.headroom_tokens,
            "should_compact": self.should_compact,
            "calibration_mode": self.calibration_mode,
            "fallback_reason": self.fallback_reason,
            "sample_count": self.sample_count,
            "valid_delta_count": self.valid_delta_count,
            "ewma_alpha": self.ewma_alpha,
        }


def _is_non_bool_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _format_utc(now_utc: datetime | None) -> str:
    if now_utc is None:
        ts = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        ts = now_utc.replace(tzinfo=timezone.utc)
    else:
        ts = now_utc.astimezone(timezone.utc)
    return ts.strftime(_UTC_FORMAT)


def _normalize_alpha(ewma_alpha: float) -> float:
    if not _is_finite_number(ewma_alpha):
        return _DEFAULT_EWMA_ALPHA
    alpha = float(ewma_alpha)
    if alpha <= 0.0:
        return _DEFAULT_EWMA_ALPHA
    if alpha > 1.0:
        return 1.0
    return alpha


def _clamp_ratio(value: float, lower: float = 0.0, upper: float = 1.0) -> float:
    return max(lower, min(upper, value))


def _parse_sample(
    entry: GrowthTelemetrySample | Mapping[str, Any],
) -> GrowthTelemetrySample | None:
    if isinstance(entry, GrowthTelemetrySample):
        tokens_raw: Any = entry.tokens_used
        turn_raw: Any = entry.turn_index
        window_raw: Any = entry.window_tokens
        ts_raw: Any = entry.timestamp_utc
    elif isinstance(entry, Mapping):
        tokens_raw = entry.get("tokens_used")
        turn_raw = entry.get("turn_index")
        window_raw = entry.get("window_tokens")
        ts_raw = entry.get("timestamp_utc")
    else:
        return None

    if not _is_finite_number(tokens_raw):
        return None
    if float(tokens_raw) < 0.0:
        return None
    tokens_int = int(tokens_raw) if _is_non_bool_int(tokens_raw) else int(float(tokens_raw))

    if not _is_finite_number(turn_raw):
        return None
    turn_val: int | float = turn_raw if _is_non_bool_int(turn_raw) else float(turn_raw)

    window_val: int | None = None
    if window_raw is not None and _is_non_bool_int(window_raw) and window_raw > 0:
        window_val = window_raw

    ts_val: str | None = ts_raw if isinstance(ts_raw, str) else None
    return GrowthTelemetrySample(
        tokens_used=tokens_int,
        turn_index=turn_val,
        window_tokens=window_val,
        timestamp_utc=ts_val,
    )


def _fallback_budget(
    *,
    calibrated_utc: str,
    window_tokens: int,
    current_tokens: int,
    utilization_ratio: float,
    base_watermark_ratio: float,
    min_watermark_ratio: float,
    base_safety_margin_ratio: float,
    ewma_alpha: float,
    sample_count: int,
    fallback_reason: str,
    valid_delta_count: int = 0,
) -> CalibratedCompactionBudget:
    safety_margin_ratio = max(0.0, float(base_safety_margin_ratio))
    trigger_watermark_ratio = max(
        float(min_watermark_ratio),
        min(
            float(base_watermark_ratio),
            float(base_watermark_ratio) - float(base_safety_margin_ratio),
        ),
    )
    if window_tokens <= 0:
        trigger_watermark_tokens = 0
        headroom_tokens = 0
        should_compact = False
    else:
        trigger_watermark_tokens = round(window_tokens * trigger_watermark_ratio)
        headroom_tokens = max(0, window_tokens - current_tokens)
        should_compact = current_tokens >= trigger_watermark_tokens

    return CalibratedCompactionBudget(
        schema_version=SCHEMA_VERSION,
        calibrated_utc=calibrated_utc,
        window_tokens=window_tokens,
        current_tokens=current_tokens,
        utilization_ratio=utilization_ratio,
        ewma_tokens_per_turn=0.0,
        safety_margin_ratio=safety_margin_ratio,
        trigger_watermark_ratio=trigger_watermark_ratio,
        trigger_watermark_tokens=trigger_watermark_tokens,
        headroom_tokens=headroom_tokens,
        should_compact=should_compact,
        calibration_mode="fallback",
        fallback_reason=fallback_reason,
        sample_count=sample_count,
        valid_delta_count=valid_delta_count,
        ewma_alpha=ewma_alpha,
    )


def calibrate_compaction_budget(
    samples: Sequence[GrowthTelemetrySample | Mapping[str, Any]],
    *,
    window_tokens: int,
    ewma_alpha: float = 0.35,
    base_watermark_ratio: float = 0.85,
    min_watermark_ratio: float = 0.35,
    base_safety_margin_ratio: float = 0.08,
    lookahead_turns: float = 3.0,
    now_utc: datetime | None = None,
) -> CalibratedCompactionBudget:
    """Calibrate a context compaction watermark from per-turn growth telemetry."""
    calibrated_utc = _format_utc(now_utc)
    alpha = _normalize_alpha(ewma_alpha)

    if not _is_non_bool_int(window_tokens) or window_tokens <= 0:
        return _fallback_budget(
            calibrated_utc=calibrated_utc,
            window_tokens=0,
            current_tokens=0,
            utilization_ratio=0.0,
            base_watermark_ratio=base_watermark_ratio,
            min_watermark_ratio=min_watermark_ratio,
            base_safety_margin_ratio=base_safety_margin_ratio,
            ewma_alpha=alpha,
            sample_count=0,
            fallback_reason="invalid_window_tokens",
        )

    parsed: list[GrowthTelemetrySample] = []
    for raw in samples:
        sample = _parse_sample(raw)
        if sample is not None:
            parsed.append(sample)

    if not parsed:
        return _fallback_budget(
            calibrated_utc=calibrated_utc,
            window_tokens=window_tokens,
            current_tokens=0,
            utilization_ratio=0.0,
            base_watermark_ratio=base_watermark_ratio,
            min_watermark_ratio=min_watermark_ratio,
            base_safety_margin_ratio=base_safety_margin_ratio,
            ewma_alpha=alpha,
            sample_count=0,
            fallback_reason="empty_telemetry",
        )

    current_tokens = parsed[-1].tokens_used
    utilization_ratio = _clamp_ratio(current_tokens / window_tokens)

    if len(parsed) < 2:
        return _fallback_budget(
            calibrated_utc=calibrated_utc,
            window_tokens=window_tokens,
            current_tokens=current_tokens,
            utilization_ratio=utilization_ratio,
            base_watermark_ratio=base_watermark_ratio,
            min_watermark_ratio=min_watermark_ratio,
            base_safety_margin_ratio=base_safety_margin_ratio,
            ewma_alpha=alpha,
            sample_count=len(parsed),
            fallback_reason="insufficient_samples",
        )

    rates: list[float] = []
    for prev, curr in itertools.pairwise(parsed):
        delta_turns = float(curr.turn_index) - float(prev.turn_index)
        if delta_turns <= 0.0:
            return _fallback_budget(
                calibrated_utc=calibrated_utc,
                window_tokens=window_tokens,
                current_tokens=current_tokens,
                utilization_ratio=utilization_ratio,
                base_watermark_ratio=base_watermark_ratio,
                min_watermark_ratio=min_watermark_ratio,
                base_safety_margin_ratio=base_safety_margin_ratio,
                ewma_alpha=alpha,
                sample_count=len(parsed),
                fallback_reason="non_monotonic_turns",
            )
        delta_tokens = float(curr.tokens_used) - float(prev.tokens_used)
        rate = delta_tokens / delta_turns
        if math.isfinite(rate) and rate >= 0.0:
            rates.append(rate)

    if not rates:
        return _fallback_budget(
            calibrated_utc=calibrated_utc,
            window_tokens=window_tokens,
            current_tokens=current_tokens,
            utilization_ratio=utilization_ratio,
            base_watermark_ratio=base_watermark_ratio,
            min_watermark_ratio=min_watermark_ratio,
            base_safety_margin_ratio=base_safety_margin_ratio,
            ewma_alpha=alpha,
            sample_count=len(parsed),
            fallback_reason="degenerate_growth_deltas",
            valid_delta_count=0,
        )

    ewma = rates[0]
    for rate in rates[1:]:
        ewma = alpha * rate + (1.0 - alpha) * ewma

    velocity_ratio = ewma / window_tokens
    dynamic_headroom_ratio = velocity_ratio * float(lookahead_turns)
    safety_margin_ratio = min(
        _MAX_SAFETY_MARGIN_RATIO,
        max(0.0, float(base_safety_margin_ratio))
        + dynamic_headroom_ratio * (1.0 + 0.5 * utilization_ratio),
    )
    raw_watermark = 1.0 - safety_margin_ratio
    trigger_watermark_ratio = max(
        float(min_watermark_ratio),
        min(float(base_watermark_ratio), raw_watermark),
    )
    trigger_watermark_tokens = round(window_tokens * trigger_watermark_ratio)
    headroom_tokens = max(0, window_tokens - current_tokens)
    should_compact = current_tokens >= trigger_watermark_tokens

    return CalibratedCompactionBudget(
        schema_version=SCHEMA_VERSION,
        calibrated_utc=calibrated_utc,
        window_tokens=window_tokens,
        current_tokens=current_tokens,
        utilization_ratio=utilization_ratio,
        ewma_tokens_per_turn=ewma,
        safety_margin_ratio=safety_margin_ratio,
        trigger_watermark_ratio=trigger_watermark_ratio,
        trigger_watermark_tokens=trigger_watermark_tokens,
        headroom_tokens=headroom_tokens,
        should_compact=should_compact,
        calibration_mode="calibrated",
        fallback_reason=None,
        sample_count=len(parsed),
        valid_delta_count=len(rates),
        ewma_alpha=alpha,
    )
