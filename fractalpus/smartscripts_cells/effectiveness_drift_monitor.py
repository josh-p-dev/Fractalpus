"""Cross-workspace SmartScript effectiveness drift monitor.

Compares baseline vs. recent execution samples across workspaces and packs to
detect success-rate regressions, p95 latency spikes, and net token-savings
drift. Fails closed on insufficient or corrupt inputs.

Pure Python 3.10+ stdlib only; zero external dependencies; zero invented caps.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .smartscript_sunset_gc import (
    SmartScriptLifecycleRecord,
    SunsetGCPlan,
    plan_smartscript_sunset_gc,
)

__all__ = [
    "ACTION_NONE",
    "ACTION_QUARANTINE",
    "ACTION_RECOMPILE",
    "DRIFT_SAMPLES_FILENAME",
    "STATUS_DRIFTED",
    "STATUS_INSUFFICIENT_SAMPLES",
    "STATUS_INVALID_INPUT",
    "STATUS_OK",
    "EffectivenessDriftReport",
    "PackExecutionSample",
    "WorkspaceDriftDelta",
    "evaluate_effectiveness_drift",
    "load_drift_samples_from_store",
    "normalize_timestamp_utc",
    "plan_drift_sunset_gc",
]

STATUS_OK = "ok"
STATUS_DRIFTED = "drifted"
STATUS_INSUFFICIENT_SAMPLES = "insufficient_samples"
STATUS_INVALID_INPUT = "invalid_input"

ACTION_NONE = "none"
ACTION_RECOMPILE = "recompile"
ACTION_QUARANTINE = "quarantine"

DRIFT_SAMPLES_FILENAME = "effectiveness_drift_samples.json"

_EPS = 1e-9


def normalize_timestamp_utc(value: Any) -> datetime | None:
    """Normalize a datetime or ISO-8601 string to timezone-aware UTC.

    Naive datetimes and ISO strings without an offset are treated as UTC via
    ``replace(tzinfo=timezone.utc)``. Aware non-UTC datetimes are converted via
    ``astimezone(timezone.utc)``. Returns ``None`` for invalid values.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _p95_linear_interpolated(values: Sequence[float]) -> float:
    """Compute deterministic linear-interpolated 95th percentile.

    Uses rank ``r = 0.95 * (n - 1)`` over the sorted sequence and linearly
    interpolates between ``floor(r)`` and ``ceil(r)``.
    """
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = 0.95 * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return ordered[lo]
    frac = rank - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


def _safe_json_float(value: float, digits: int = 6) -> float | None:
    if not math.isfinite(value):
        return None
    return round(value, digits)


@dataclass(frozen=True)
class PackExecutionSample:
    """Single SmartScript execution sample used for cross-workspace drift checks."""

    workspace_id: str
    pack_id: str
    success: bool
    latency_ms: float
    token_savings_delta: float
    timestamp_utc: datetime


@dataclass(frozen=True)
class WorkspaceDriftDelta:
    """Baseline vs. recent effectiveness delta for a single workspace."""

    baseline_count: int
    recent_count: int
    baseline_success_rate: float
    recent_success_rate: float
    success_rate_delta: float
    baseline_p95_latency_ms: float
    recent_p95_latency_ms: float
    p95_latency_ratio: float
    baseline_net_token_savings: float
    recent_net_token_savings: float
    token_savings_delta: float
    drifted: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_count": self.baseline_count,
            "recent_count": self.recent_count,
            "baseline_success_rate": _safe_json_float(self.baseline_success_rate),
            "recent_success_rate": _safe_json_float(self.recent_success_rate),
            "success_rate_delta": _safe_json_float(self.success_rate_delta),
            "baseline_p95_latency_ms": _safe_json_float(self.baseline_p95_latency_ms, 3),
            "recent_p95_latency_ms": _safe_json_float(self.recent_p95_latency_ms, 3),
            "p95_latency_ratio": _safe_json_float(self.p95_latency_ratio),
            "baseline_net_token_savings": _safe_json_float(self.baseline_net_token_savings, 3),
            "recent_net_token_savings": _safe_json_float(self.recent_net_token_savings, 3),
            "token_savings_delta": _safe_json_float(self.token_savings_delta, 3),
            "drifted": self.drifted,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class EffectivenessDriftReport:
    """Structured result of evaluating cross-workspace SmartScript drift."""

    drifted: bool
    status: str
    affected_pack_ids: tuple[str, ...]
    workspace_deltas: dict[str, WorkspaceDriftDelta]
    recommended_action: str
    reasons: tuple[str, ...]
    invalid_sample_count: int
    baseline_sample_count: int
    recent_sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "drifted": self.drifted,
            "status": self.status,
            "affected_pack_ids": list(self.affected_pack_ids),
            "workspace_deltas": {
                ws_id: delta.to_dict()
                for ws_id, delta in sorted(self.workspace_deltas.items())
            },
            "recommended_action": self.recommended_action,
            "reasons": list(self.reasons),
            "invalid_sample_count": self.invalid_sample_count,
            "baseline_sample_count": self.baseline_sample_count,
            "recent_sample_count": self.recent_sample_count,
        }


def _coerce_sample(
    raw: Any,
    *,
    window_label: str,
    index: int,
) -> tuple[PackExecutionSample | None, str | None]:
    prefix = f"{window_label}[{index}]"
    if isinstance(raw, PackExecutionSample):
        workspace_id = raw.workspace_id
        pack_id = raw.pack_id
        success = raw.success
        latency_ms = raw.latency_ms
        token_savings_delta = raw.token_savings_delta
        timestamp_raw: Any = raw.timestamp_utc
    elif isinstance(raw, Mapping):
        workspace_id = raw.get("workspace_id")
        pack_id = raw.get("pack_id")
        success = raw.get("success")
        latency_ms = raw.get("latency_ms")
        token_savings_delta = raw.get("token_savings_delta")
        timestamp_raw = raw.get("timestamp_utc")
    else:
        return None, f"{prefix}: expected PackExecutionSample or Mapping, got {type(raw).__name__}"

    if not isinstance(workspace_id, str) or not workspace_id.strip():
        return None, f"{prefix}: workspace_id must be a non-empty string"
    if not isinstance(pack_id, str) or not pack_id.strip():
        return None, f"{prefix}: pack_id must be a non-empty string"
    if not isinstance(success, bool):
        return None, f"{prefix}: success must be a bool"
    if not _is_finite_number(latency_ms) or float(latency_ms) < 0.0:
        return None, f"{prefix}: latency_ms must be a finite non-negative number"
    if not _is_finite_number(token_savings_delta):
        return None, f"{prefix}: token_savings_delta must be a finite number"
    ts_utc = normalize_timestamp_utc(timestamp_raw)
    if ts_utc is None:
        return None, f"{prefix}: timestamp_utc must be a valid datetime or ISO-8601 string"

    return (
        PackExecutionSample(
            workspace_id=workspace_id.strip(),
            pack_id=pack_id.strip(),
            success=success,
            latency_ms=float(latency_ms),
            token_savings_delta=float(token_savings_delta),
            timestamp_utc=ts_utc,
        ),
        None,
    )


def _compute_window_metrics(
    samples: Sequence[PackExecutionSample],
) -> tuple[float, float, float]:
    success_rate = sum(1 for s in samples if s.success) / len(samples)
    p95_latency = _p95_linear_interpolated([s.latency_ms for s in samples])
    net_savings = sum(s.token_savings_delta for s in samples)
    return success_rate, p95_latency, net_savings


def _compare_windows(
    label: str,
    baseline: Sequence[PackExecutionSample],
    recent: Sequence[PackExecutionSample],
    *,
    max_success_rate_drop: float,
    max_p95_latency_ratio: float,
    max_token_savings_drop: float,
) -> WorkspaceDriftDelta:
    b_sr, b_p95, b_sav = _compute_window_metrics(baseline)
    r_sr, r_p95, r_sav = _compute_window_metrics(recent)

    sr_delta = r_sr - b_sr
    sr_drop = b_sr - r_sr

    if b_p95 == 0.0:
        p95_ratio = 1.0 if r_p95 == 0.0 else math.inf
    else:
        p95_ratio = r_p95 / b_p95

    sav_delta = r_sav - b_sav
    sav_drop = b_sav - r_sav

    reasons: list[str] = []
    if sr_drop > max_success_rate_drop + _EPS:
        reasons.append(
            f"{label}:success_rate_drop({b_sr:.3f}->{r_sr:.3f}, drop={sr_drop:.3f}>{max_success_rate_drop:.3f})"
        )
    if p95_ratio > max_p95_latency_ratio + _EPS:
        reasons.append(
            f"{label}:p95_latency_ratio({b_p95:.2f}ms->{r_p95:.2f}ms, ratio={p95_ratio:.3f}>{max_p95_latency_ratio:.3f})"
        )
    if sav_drop > max_token_savings_drop + _EPS:
        reasons.append(
            f"{label}:token_savings_drop({b_sav:.2f}->{r_sav:.2f}, drop={sav_drop:.2f}>{max_token_savings_drop:.2f})"
        )

    return WorkspaceDriftDelta(
        baseline_count=len(baseline),
        recent_count=len(recent),
        baseline_success_rate=b_sr,
        recent_success_rate=r_sr,
        success_rate_delta=sr_delta,
        baseline_p95_latency_ms=b_p95,
        recent_p95_latency_ms=r_p95,
        p95_latency_ratio=p95_ratio,
        baseline_net_token_savings=b_sav,
        recent_net_token_savings=r_sav,
        token_savings_delta=sav_delta,
        drifted=bool(reasons),
        reasons=tuple(reasons),
    )


def _validate_thresholds(
    *,
    min_samples_per_window: Any,
    max_success_rate_drop: Any,
    max_p95_latency_ratio: Any,
    max_token_savings_drop: Any,
    quarantine_success_rate_drop: Any,
) -> list[str]:
    errors: list[str] = []
    if (
        isinstance(min_samples_per_window, bool)
        or not isinstance(min_samples_per_window, int)
        or min_samples_per_window < 1
    ):
        errors.append("min_samples_per_window must be an integer >= 1")
    if not _is_finite_number(max_success_rate_drop) or float(max_success_rate_drop) < 0.0:
        errors.append("max_success_rate_drop must be a finite number >= 0.0")
    if not _is_finite_number(max_p95_latency_ratio) or float(max_p95_latency_ratio) < 1.0:
        errors.append("max_p95_latency_ratio must be a finite number >= 1.0")
    if not _is_finite_number(max_token_savings_drop) or float(max_token_savings_drop) < 0.0:
        errors.append("max_token_savings_drop must be a finite number >= 0.0")
    if (
        not _is_finite_number(quarantine_success_rate_drop)
        or float(quarantine_success_rate_drop) < 0.0
    ):
        errors.append("quarantine_success_rate_drop must be a finite number >= 0.0")
    return errors


def evaluate_effectiveness_drift(
    baseline_samples: Sequence[PackExecutionSample | Mapping[str, Any]] | None,
    recent_samples: Sequence[PackExecutionSample | Mapping[str, Any]] | None,
    *,
    min_samples_per_window: int = 3,
    max_success_rate_drop: float = 0.10,
    max_p95_latency_ratio: float = 1.5,
    max_token_savings_drop: float = 0.0,
    quarantine_success_rate_drop: float = 0.25,
) -> EffectivenessDriftReport:
    """Evaluate baseline vs. recent SmartScript effectiveness drift across workspaces.

    Uses linear-interpolated p95 latency (``rank = 0.95 * (n - 1)``), mean
    success rate, and summed net token-savings delta per window.
    Fails closed with ``status="invalid_input"`` on corrupt records/thresholds
    and ``status="insufficient_samples"`` when either window has fewer than
    ``min_samples_per_window`` valid samples.
    """
    threshold_errors = _validate_thresholds(
        min_samples_per_window=min_samples_per_window,
        max_success_rate_drop=max_success_rate_drop,
        max_p95_latency_ratio=max_p95_latency_ratio,
        max_token_savings_drop=max_token_savings_drop,
        quarantine_success_rate_drop=quarantine_success_rate_drop,
    )
    if threshold_errors:
        return EffectivenessDriftReport(
            drifted=False,
            status=STATUS_INVALID_INPUT,
            affected_pack_ids=(),
            workspace_deltas={},
            recommended_action=ACTION_NONE,
            reasons=tuple(threshold_errors),
            invalid_sample_count=0,
            baseline_sample_count=0,
            recent_sample_count=0,
        )

    if (
        baseline_samples is None
        or recent_samples is None
        or isinstance(baseline_samples, (str, bytes, Mapping))
        or isinstance(recent_samples, (str, bytes, Mapping))
        or not isinstance(baseline_samples, Sequence)
        or not isinstance(recent_samples, Sequence)
    ):
        return EffectivenessDriftReport(
            drifted=False,
            status=STATUS_INVALID_INPUT,
            affected_pack_ids=(),
            workspace_deltas={},
            recommended_action=ACTION_NONE,
            reasons=("baseline_samples and recent_samples must be sequences of samples",),
            invalid_sample_count=0,
            baseline_sample_count=0,
            recent_sample_count=0,
        )

    valid_baseline: list[PackExecutionSample] = []
    valid_recent: list[PackExecutionSample] = []
    invalid_reasons: list[str] = []

    for idx, item in enumerate(baseline_samples):
        sample, err = _coerce_sample(item, window_label="baseline", index=idx)
        if err is not None:
            invalid_reasons.append(err)
        elif sample is not None:
            valid_baseline.append(sample)

    for idx, item in enumerate(recent_samples):
        sample, err = _coerce_sample(item, window_label="recent", index=idx)
        if err is not None:
            invalid_reasons.append(err)
        elif sample is not None:
            valid_recent.append(sample)

    if invalid_reasons:
        return EffectivenessDriftReport(
            drifted=False,
            status=STATUS_INVALID_INPUT,
            affected_pack_ids=(),
            workspace_deltas={},
            recommended_action=ACTION_NONE,
            reasons=tuple(invalid_reasons),
            invalid_sample_count=len(invalid_reasons),
            baseline_sample_count=len(valid_baseline),
            recent_sample_count=len(valid_recent),
        )

    if len(valid_baseline) < min_samples_per_window or len(valid_recent) < min_samples_per_window:
        return EffectivenessDriftReport(
            drifted=False,
            status=STATUS_INSUFFICIENT_SAMPLES,
            affected_pack_ids=(),
            workspace_deltas={},
            recommended_action=ACTION_NONE,
            reasons=(
                (
                    f"insufficient_samples(baseline={len(valid_baseline)}, "
                    f"recent={len(valid_recent)}, min_required={min_samples_per_window})"
                ),
            ),
            invalid_sample_count=0,
            baseline_sample_count=len(valid_baseline),
            recent_sample_count=len(valid_recent),
        )

    base_by_ws: dict[str, list[PackExecutionSample]] = defaultdict(list)
    recent_by_ws: dict[str, list[PackExecutionSample]] = defaultdict(list)
    for sample in valid_baseline:
        base_by_ws[sample.workspace_id].append(sample)
    for sample in valid_recent:
        recent_by_ws[sample.workspace_id].append(sample)

    shared_workspaces = sorted(set(base_by_ws) & set(recent_by_ws))
    workspace_deltas: dict[str, WorkspaceDriftDelta] = {}
    all_reasons: list[str] = []
    severe_sr_drop = False
    sr_regressed_workspaces = 0

    for ws_id in shared_workspaces:
        delta = _compare_windows(
            f"ws:{ws_id}",
            base_by_ws[ws_id],
            recent_by_ws[ws_id],
            max_success_rate_drop=float(max_success_rate_drop),
            max_p95_latency_ratio=float(max_p95_latency_ratio),
            max_token_savings_drop=float(max_token_savings_drop),
        )
        workspace_deltas[ws_id] = delta
        if delta.drifted:
            all_reasons.extend(delta.reasons)
            sr_drop = -delta.success_rate_delta
            if sr_drop > float(max_success_rate_drop) + _EPS:
                sr_regressed_workspaces += 1
            if sr_drop >= float(quarantine_success_rate_drop) - _EPS:
                severe_sr_drop = True

    if not shared_workspaces:
        overall_delta = _compare_windows(
            "overall",
            valid_baseline,
            valid_recent,
            max_success_rate_drop=float(max_success_rate_drop),
            max_p95_latency_ratio=float(max_p95_latency_ratio),
            max_token_savings_drop=float(max_token_savings_drop),
        )
        workspace_deltas["__overall__"] = overall_delta
        if overall_delta.drifted:
            all_reasons.extend(overall_delta.reasons)
            if (-overall_delta.success_rate_delta) >= float(quarantine_success_rate_drop) - _EPS:
                severe_sr_drop = True

    drifted = bool(all_reasons)
    affected_packs: set[str] = set()
    if drifted:
        base_by_pack: dict[str, list[PackExecutionSample]] = defaultdict(list)
        recent_by_pack: dict[str, list[PackExecutionSample]] = defaultdict(list)
        for sample in valid_baseline:
            base_by_pack[sample.pack_id].append(sample)
        for sample in valid_recent:
            recent_by_pack[sample.pack_id].append(sample)

        for pack_id in sorted(set(base_by_pack) & set(recent_by_pack)):
            pack_delta = _compare_windows(
                f"pack:{pack_id}",
                base_by_pack[pack_id],
                recent_by_pack[pack_id],
                max_success_rate_drop=float(max_success_rate_drop),
                max_p95_latency_ratio=float(max_p95_latency_ratio),
                max_token_savings_drop=float(max_token_savings_drop),
            )
            if pack_delta.drifted:
                affected_packs.add(pack_id)

        if not affected_packs:
            for ws_id, delta in workspace_deltas.items():
                if not delta.drifted:
                    continue
                ws_samples = (
                    valid_recent if ws_id == "__overall__" else recent_by_ws.get(ws_id, [])
                )
                for sample in ws_samples:
                    affected_packs.add(sample.pack_id)

    if not drifted:
        status = STATUS_OK
        recommended_action = ACTION_NONE
    elif severe_sr_drop or sr_regressed_workspaces >= 2:
        status = STATUS_DRIFTED
        recommended_action = ACTION_QUARANTINE
    else:
        status = STATUS_DRIFTED
        recommended_action = ACTION_RECOMPILE

    return EffectivenessDriftReport(
        drifted=drifted,
        status=status,
        affected_pack_ids=tuple(sorted(affected_packs)),
        workspace_deltas=workspace_deltas,
        recommended_action=recommended_action,
        reasons=tuple(all_reasons),
        invalid_sample_count=0,
        baseline_sample_count=len(valid_baseline),
        recent_sample_count=len(valid_recent),
    )


def load_drift_samples_from_store(
    store_dir: Path,
) -> tuple[list[PackExecutionSample], list[PackExecutionSample], list[str]]:
    """Load baseline and recent drift samples from ``effectiveness_drift_samples.json``."""
    samples_path = Path(store_dir) / DRIFT_SAMPLES_FILENAME
    if not samples_path.is_file():
        return [], [], []
    try:
        payload = json.loads(samples_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError) as exc:
        return [], [], [f"unreadable {DRIFT_SAMPLES_FILENAME}: {exc}"]
    if not isinstance(payload, Mapping):
        return [], [], [f"{DRIFT_SAMPLES_FILENAME} must contain a JSON object"]

    raw_baseline = payload.get("baseline")
    raw_recent = payload.get("recent")
    if not isinstance(raw_baseline, list) or not isinstance(raw_recent, list):
        return [], [], [f"{DRIFT_SAMPLES_FILENAME} must contain 'baseline' and 'recent' lists"]

    baseline: list[PackExecutionSample] = []
    recent: list[PackExecutionSample] = []
    errors: list[str] = []

    for idx, item in enumerate(raw_baseline):
        sample, err = _coerce_sample(item, window_label="baseline", index=idx)
        if err is not None:
            errors.append(err)
        elif sample is not None:
            baseline.append(sample)

    for idx, item in enumerate(raw_recent):
        sample, err = _coerce_sample(item, window_label="recent", index=idx)
        if err is not None:
            errors.append(err)
        elif sample is not None:
            recent.append(sample)

    return baseline, recent, errors


def plan_drift_sunset_gc(
    drift_report: EffectivenessDriftReport,
    records: Sequence[SmartScriptLifecycleRecord | Mapping[str, Any]],
    *,
    zero_usage_pack_ids: Sequence[str] | AbstractSet[str] | None = None,
    now_utc: datetime | str | None = None,
    grace_window: timedelta = timedelta(days=7),
) -> SunsetGCPlan:
    """Bridge an ``EffectivenessDriftReport`` into staged sunset GC planning."""
    drifted_ids = drift_report.affected_pack_ids if drift_report.drifted else ()
    return plan_smartscript_sunset_gc(
        records,
        drifted_pack_ids=drifted_ids,
        zero_usage_pack_ids=zero_usage_pack_ids,
        now_utc=now_utc,
        grace_window=grace_window,
    )
