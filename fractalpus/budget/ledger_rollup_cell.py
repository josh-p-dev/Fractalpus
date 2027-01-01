"""Pure-domain token/cost rollup, burn-rate window aggregation, and S0 discovery cell.

Extracted from ``fractalpus.budget.ledger`` as part of the Strangler-Fig decomposition.
This module has zero imports from ``fractalpus.budget.ledger`` or ``fractalpus.rsi``.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from fractalpus.budget.multi_workspace_cost_rollup import (
    MultiWorkspaceCostReport,
    RollupSources,
    WorkspaceCostRecord,
    rollup_multi_workspace_costs,
)
from fractalpus.budget.roi_attribution_verifier import (
    RoiAttributionResult,
    RoiAttributionViolation,
    verify_roi_attribution_ledger,
)

__all__ = [
    "MultiWorkspaceCostReport",
    "RoiAttributionResult",
    "RoiAttributionViolation",
    "WorkspaceCostRecord",
    "aggregate_token_cost_and_burn_rate",
    "rollup_multi_workspace_costs",
    "rollup_workspace_costs",
    "verify_roi_attribution_ledger",
    "verify_workspace_roi_attribution",
]


def _find_budget_ledger_s0_binary() -> Path | None:
    """Locate the native S0 budget_ledger_s0 binary if available and not disabled."""
    env_bin = os.environ.get("FRACTALPUS_BUDGET_LEDGER_S0_BIN")
    if env_bin is not None:
        cleaned = env_bin.strip()
        if not cleaned or cleaned.lower() in {"0", "disabled"}:
            return None
        candidate = Path(cleaned)
        return candidate if candidate.is_file() else None

    exe = ".exe" if os.name == "nt" else ""
    repo_root = Path(__file__).resolve().parents[2]
    candidates = (
        repo_root
        / "fractalpus-native"
        / "budget_ledger_s0"
        / f"budget_ledger_s0{exe}",
        repo_root
        / "fractalpus-native"
        / "budget_ledger_s0"
        / "target"
        / "release"
        / f"budget_ledger_s0{exe}",
        repo_root
        / "fractalpus-native"
        / "budget_ledger_s0"
        / "target"
        / "debug"
        / f"budget_ledger_s0{exe}",
        repo_root
        / "fractalpus-native"
        / "target"
        / "release"
        / f"budget_ledger_s0{exe}",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _coerce_non_neg_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        parsed = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, parsed)


def _coerce_non_neg_float(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        parsed = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(parsed) or parsed < 0.0:
        return 0.0
    return parsed


def _aggregate_token_cost_and_burn_rate_python(
    events: Sequence[Mapping[str, Any]],
    *,
    now_ts: float,
    burn_rate_window_seconds: float,
    burn_rate_alert_usd_per_hour: float,
    burn_rate_spike_multiplier: float,
    baseline_usd_per_hour: float,
) -> dict[str, Any]:
    total_events = 0
    total_input_tokens = 0
    total_output_tokens = 0
    total_cached_tokens = 0
    total_cost_usd = 0.0
    total_cache_savings_usd = 0.0
    total_latency_ms = 0.0
    window_events = 0
    window_cost_usd = 0.0
    hosted_jev_cost_usd = 0.0
    openrouter_cost_usd = 0.0
    s0_blood_cost_usd = 0.0

    window_s = max(0.0, float(burn_rate_window_seconds))
    threshold = max(0.0, float(burn_rate_alert_usd_per_hour))
    spike_mult = max(0.0, float(burn_rate_spike_multiplier))
    baseline = max(0.0, float(baseline_usd_per_hour))
    window_start = now_ts - window_s

    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        total_events += 1
        total_input_tokens += _coerce_non_neg_int(ev.get("input_tokens"))
        total_output_tokens += _coerce_non_neg_int(ev.get("output_tokens"))
        total_cached_tokens += _coerce_non_neg_int(ev.get("cached_tokens"))

        raw_cost = ev.get("cost_usd")
        if raw_cost is None:
            raw_cost = ev.get("realized_spend_usd")
        cost_usd = _coerce_non_neg_float(raw_cost)
        total_cost_usd += cost_usd
        total_cache_savings_usd += _coerce_non_neg_float(ev.get("cache_savings_usd"))
        total_latency_ms += _coerce_non_neg_float(ev.get("latency_ms"))

        raw_ts = ev.get("ts")
        if raw_ts is None:
            raw_ts = ev.get("timestamp")
        if raw_ts is not None and not isinstance(raw_ts, bool):
            try:
                ev_ts = float(raw_ts)
            except (TypeError, ValueError):
                ev_ts = float("nan")
            if (
                math.isfinite(ev_ts)
                and window_s > 0.0
                and window_start <= ev_ts <= now_ts
            ):
                window_events += 1
                window_cost_usd += cost_usd

        tier_hint = " ".join(
            str(ev.get(k) or "").strip().lower()
            for k in ("tier", "provider", "source", "scope_key")
        )
        if "jev" in tier_hint:
            hosted_jev_cost_usd += cost_usd
        elif "openrouter" in tier_hint or "s2a" in tier_hint:
            openrouter_cost_usd += cost_usd
        elif "s0" in tier_hint or "blood" in tier_hint:
            s0_blood_cost_usd += cost_usd

    avg_latency_ms = (
        round(total_latency_ms / total_events, 3) if total_events > 0 else 0.0
    )
    burn_rate_usd_per_hour = (
        (window_cost_usd * 3600.0 / window_s) if window_s > 0.0 else 0.0
    )
    spike_ratio = (burn_rate_usd_per_hour / baseline) if baseline > 0.0 else 0.0

    threshold_exceeded = threshold > 0.0 and burn_rate_usd_per_hour >= threshold
    spike_exceeded = baseline > 0.0 and spike_mult > 0.0 and spike_ratio >= spike_mult
    burn_rate_anomaly = threshold_exceeded or spike_exceeded
    if threshold_exceeded and spike_exceeded:
        anomaly_reason = "threshold_and_spike_exceeded"
    elif threshold_exceeded:
        anomaly_reason = "threshold_exceeded"
    elif spike_exceeded:
        anomaly_reason = "spike_exceeded"
    else:
        anomaly_reason = "none"

    return {
        "ok": True,
        "engine": "python_fallback",
        "total_events": total_events,
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "total_cached_tokens": total_cached_tokens,
        "total_cost_usd": round(total_cost_usd, 6),
        "total_cache_savings_usd": round(total_cache_savings_usd, 6),
        "total_latency_ms": round(total_latency_ms, 3),
        "avg_latency_ms": avg_latency_ms,
        "window_events": window_events,
        "window_cost_usd": round(window_cost_usd, 6),
        "burn_rate_usd_per_hour": round(burn_rate_usd_per_hour, 6),
        "burn_rate_anomaly": burn_rate_anomaly,
        "anomaly_reason": anomaly_reason,
        "threshold_usd_per_hour": round(threshold, 6),
        "spike_ratio": round(spike_ratio, 4),
        "hosted_jev_cost_usd": round(hosted_jev_cost_usd, 6),
        "openrouter_cost_usd": round(openrouter_cost_usd, 6),
        "s0_blood_cost_usd": round(s0_blood_cost_usd, 6),
    }


def aggregate_token_cost_and_burn_rate(
    events: Sequence[Mapping[str, Any]],
    *,
    now_ts: float | None = None,
    burn_rate_window_seconds: float = 300.0,
    burn_rate_alert_usd_per_hour: float = 10.0,
    burn_rate_spike_multiplier: float = 3.0,
    baseline_usd_per_hour: float = 0.0,
    force_python: bool = False,
    s0_binary_finder: Callable[[], Path | None] | None = None,
    subprocess_runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Aggregate token/cost events and detect burn-rate anomalies (S0 or Python)."""
    resolved_now = float(time.time() if now_ts is None else now_ts)
    if not force_python:
        finder = s0_binary_finder or _find_budget_ledger_s0_binary
        binary = finder()
        if binary is not None:
            normalized_events: list[dict[str, Any]] = []
            for ev in events:
                if not isinstance(ev, Mapping):
                    continue
                raw_cost = ev.get("cost_usd")
                if raw_cost is None:
                    raw_cost = ev.get("realized_spend_usd")
                raw_ts = ev.get("timestamp")
                if raw_ts is None:
                    raw_ts = ev.get("ts")
                try:
                    ts_val = (
                        float(raw_ts)
                        if raw_ts is not None and not isinstance(raw_ts, bool)
                        else 0.0
                    )
                except (TypeError, ValueError):
                    ts_val = 0.0
                if not math.isfinite(ts_val):
                    ts_val = 0.0
                normalized_events.append(
                    {
                        "provider": str(ev.get("provider") or ""),
                        "model": str(ev.get("model") or ""),
                        "tier": str(ev.get("tier") or ""),
                        "scope_key": str(ev.get("scope_key") or ""),
                        "input_tokens": _coerce_non_neg_int(ev.get("input_tokens")),
                        "output_tokens": _coerce_non_neg_int(ev.get("output_tokens")),
                        "cached_tokens": _coerce_non_neg_int(ev.get("cached_tokens")),
                        "cost_usd": _coerce_non_neg_float(raw_cost),
                        "cache_savings_usd": _coerce_non_neg_float(
                            ev.get("cache_savings_usd")
                        ),
                        "latency_ms": _coerce_non_neg_float(ev.get("latency_ms")),
                        "timestamp": ts_val,
                        "cache_hit": bool(ev.get("cache_hit", False)),
                    }
                )
            payload = {
                "events": normalized_events,
                "now_ts": resolved_now,
                "burn_rate_window_seconds": float(burn_rate_window_seconds),
                "burn_rate_alert_usd_per_hour": float(burn_rate_alert_usd_per_hour),
                "burn_rate_spike_multiplier": float(burn_rate_spike_multiplier),
                "baseline_usd_per_hour": float(baseline_usd_per_hour),
            }
            try:
                from fractalpus.autopilot.cross_os_proc import (
                    windows_silent_subprocess_kwargs,
                )

                runner = subprocess_runner or subprocess.run
                proc = runner(
                    [str(binary), "aggregate"],
                    input=json.dumps(payload),
                    text=True,
                    capture_output=True,
                    timeout=10.0,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    parsed = json.loads(proc.stdout)
                    if isinstance(parsed, dict) and parsed.get("ok") is True:
                        parsed.setdefault("engine", "blood_s0")
                        parsed.setdefault(
                            "threshold_usd_per_hour",
                            round(max(0.0, float(burn_rate_alert_usd_per_hour)), 6),
                        )
                        return parsed
            except (
                OSError,
                subprocess.SubprocessError,
                json.JSONDecodeError,
                ValueError,
            ):
                pass

    return _aggregate_token_cost_and_burn_rate_python(
        events,
        now_ts=resolved_now,
        burn_rate_window_seconds=burn_rate_window_seconds,
        burn_rate_alert_usd_per_hour=burn_rate_alert_usd_per_hour,
        burn_rate_spike_multiplier=burn_rate_spike_multiplier,
        baseline_usd_per_hour=baseline_usd_per_hour,
    )


def rollup_workspace_costs(
    sources: RollupSources,
    *,
    fail_closed: bool = False,
    receipt_path: Path | str | None = None,
) -> MultiWorkspaceCostReport:
    """Delegate cross-workspace exact-Decimal cost rollup."""
    return rollup_multi_workspace_costs(
        sources,
        fail_closed=fail_closed,
        receipt_path=receipt_path,
    )


def verify_workspace_roi_attribution(
    rows: Sequence[Any],
    *,
    verified_provenance_ids: Collection[str] | None = None,
    now: datetime | None = None,
) -> RoiAttributionResult:
    """Delegate fail-closed ROI attribution ledger verification."""
    return verify_roi_attribution_ledger(
        rows,
        verified_provenance_ids=verified_provenance_ids,
        now=now,
    )
