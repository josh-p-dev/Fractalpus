"""Pure-stdlib Python bridge for the Pure-Blood S0 ``read_share_metrics_s0`` scorer.

Delegates cross-agent read-share metrics and compounding fan-out ledger
scoring to the native ``read_share_metrics_s0`` binary when present, and falls
back gracefully to an exact-parity stdlib implementation otherwise.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
_BIN_NAME = "read_share_metrics_s0.exe" if sys.platform == "win32" else "read_share_metrics_s0"


def _find_native_binary() -> str | None:
    """Locate a prebuilt ``read_share_metrics_s0`` executable without filesystem crawling."""
    env_override = os.environ.get("FRACTALPUS_READ_SHARE_METRICS_S0_BIN")
    if env_override and Path(env_override).is_file():
        return env_override

    on_path = shutil.which("read_share_metrics_s0")
    if on_path:
        return on_path

    repo_root = Path(__file__).resolve().parents[2]
    candidate = repo_root / "fractalpus-native" / "read_share_metrics_s0" / "build" / _BIN_NAME
    if candidate.is_file():
        return str(candidate)
    return None


def _safe_div(num: float, den: float) -> float:
    return (num / den) if den > 0.0 else 0.0


def _clamp_ratio(value: float, low: float = 0.0, high: float = 1.0) -> float:
    """Clamp a finite ratio to ``[low, high]``; return ``0.0`` if non-finite."""
    if not math.isfinite(value):
        return 0.0
    if value < low:
        return low
    if value > high:
        return high
    return value


def score_read_share_metrics_stdlib(payload: dict[str, Any]) -> dict[str, Any]:
    """Exact-parity pure-stdlib fallback for ``read_share_metrics_s0 score``."""
    total = max(0, int(payload.get("total_lookups", 0)))
    hits = max(0, int(payload.get("hits", 0)))
    stale = max(0, int(payload.get("stale_read_faults", 0)))
    reuse = max(0, int(payload.get("cross_agent_reuse_hits", 0)))
    solo = max(0, int(payload.get("solo_hits", 0)))
    unique = max(0, int(payload.get("unique_keys", 0)))
    total_lat = float(payload.get("total_latency_ms", 0.0))
    cold_lat = float(payload.get("total_cold_latency_ms", 0.0))
    total_cost = float(payload.get("total_cost_usd", 0.0))
    cold_cost = float(payload.get("total_cold_cost_usd", 0.0))
    bytes_served = max(0, int(payload.get("bytes_served", 0)))
    cold_bytes = max(0, int(payload.get("cold_baseline_bytes", 0)))

    valid_hits = max(0, hits - stale)
    hit_rate_n = _clamp_ratio(_safe_div(float(valid_hits), float(total)))
    hit_rate_1 = _clamp_ratio(_safe_div(float(solo), float(total)))
    read_share_lift = _clamp_ratio(hit_rate_n - hit_rate_1, -1.0, 1.0)
    cross_agent_reuse_ratio = _clamp_ratio(_safe_div(float(reuse), float(hits)))
    fan_out_multiplier = (1.0 + (float(reuse) / float(unique))) if unique > 0 else 1.0
    latency_reduction_pct = ((cold_lat - total_lat) / cold_lat) * 100.0 if cold_lat > 0.0 else 0.0
    cost_reduction_pct = ((cold_cost - total_cost) / cold_cost) * 100.0 if cold_cost > 0.0 else 0.0
    coherency_fault_rate = _clamp_ratio(_safe_div(float(stale), float(hits)))
    coherency_verified = stale == 0
    bytes_saved = max(0, cold_bytes - bytes_served)

    return {
        "ok": True,
        "backend": "python_stdlib_fallback",
        "valid_hits": valid_hits,
        "hit_rate_n": hit_rate_n,
        "hit_rate_1": hit_rate_1,
        "read_share_lift": read_share_lift,
        "cross_agent_reuse_ratio": cross_agent_reuse_ratio,
        "fan_out_multiplier": fan_out_multiplier,
        "latency_reduction_pct": latency_reduction_pct,
        "cost_reduction_pct": cost_reduction_pct,
        "coherency_fault_rate": coherency_fault_rate,
        "coherency_verified": coherency_verified,
        "bytes_saved": bytes_saved,
    }


def score_read_share_metrics(
    payload: dict[str, Any],
    *,
    prefer_native: bool = True,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Score read-share metrics and compounding fan-out ledger ratios.

    Uses the native Pure-Blood S0 ``read_share_metrics_s0`` binary when
    available and ``prefer_native`` is True; falls back seamlessly to pure
    stdlib.
    """
    if prefer_native:
        binary = _find_native_binary()
        if binary is not None:
            try:
                proc = subprocess.run(
                    [binary, "score"],
                    input=json.dumps(payload, separators=(",", ":")),
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                    check=False,
                    creationflags=_CREATE_NO_WINDOW,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    parsed = json.loads(proc.stdout)
                    if isinstance(parsed, dict) and parsed.get("ok") is True:
                        return parsed
            except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
                pass
    return score_read_share_metrics_stdlib(payload)


def score_ledger_summary(summary: dict[str, Any], *, prefer_native: bool = True) -> dict[str, Any]:
    """Live non-test entry point converting a ``ReadShareLedger`` summary dict."""
    payload = {
        "total_lookups": int(summary.get("total_lookups", 0)),
        "hits": int(summary.get("hits", 0)),
        "stale_read_faults": int(summary.get("stale_read_faults", 0)),
        "cross_agent_reuse_hits": int(summary.get("cross_agent_reuse_hits", 0)),
        "solo_hits": int(summary.get("solo_hits", 0)),
        "active_agents": int(summary.get("active_agents", 0)),
        "unique_keys": int(summary.get("unique_keys", 0)),
        "total_latency_ms": float(summary.get("total_latency_ms", 0.0)),
        "total_cold_latency_ms": float(summary.get("total_cold_latency_ms", 0.0)),
        "total_cost_usd": float(summary.get("total_cost_usd", 0.0)),
        "total_cold_cost_usd": float(summary.get("total_cold_cost_usd", 0.0)),
        "bytes_served": int(summary.get("bytes_served", 0)),
        "cold_baseline_bytes": int(summary.get("cold_baseline_bytes", 0)),
    }
    return score_read_share_metrics(payload, prefer_native=prefer_native)
