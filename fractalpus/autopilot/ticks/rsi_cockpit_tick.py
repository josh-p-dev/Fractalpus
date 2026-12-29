"""Fast read-only autopilot tick cell for ``fractalpus.rsi_cockpit``.

Loads and summarizes recent wave delta receipts and regression alarms from
``.ops/rsi_cockpit/wave_deltas.jsonl`` with zero subprocess hangs or writes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from fractalpus.rsi_cockpit import (
    collect_live_snapshot,
    compute_wave_delta,
    detect_regressions,
    load_wave_deltas_jsonl,
)

DEFAULT_WAVE_DELTAS_RELPATH = Path(".ops") / "rsi_cockpit" / "wave_deltas.jsonl"


def run_rsi_cockpit_tick(
    repo_dir: Path,
    context: Mapping[str, Any],
) -> dict[str, Any]:
    """Summarize recent RSI cockpit wave deltas and regression alarms safely."""
    root = Path(repo_dir).resolve()
    dry_run = bool(context.get("dry_run", False))
    wave_deltas_path = root / DEFAULT_WAVE_DELTAS_RELPATH

    summary: dict[str, Any] = {
        "dry_run": dry_run,
        "wave_deltas_path": str(wave_deltas_path),
        "wave_deltas_exists": wave_deltas_path.is_file(),
        "wave_count": 0,
        "alarm_count": 0,
        "latest_wave_label": None,
        "latest_compounding_score": None,
        "latest_compounding_verdict": None,
        "apis_ready": all(
            callable(fn)
            for fn in (
                load_wave_deltas_jsonl,
                detect_regressions,
                compute_wave_delta,
                collect_live_snapshot,
            )
        ),
    }

    if not wave_deltas_path.is_file():
        summary["status"] = "uninitialized"
        return summary

    try:
        receipts = load_wave_deltas_jsonl(wave_deltas_path)
    except Exception as exc:
        summary["status"] = "unreadable"
        summary["parse_error"] = f"{type(exc).__name__}: {exc}"
        return summary

    summary["wave_count"] = len(receipts)
    if not receipts:
        summary["status"] = "empty"
        return summary

    latest = receipts[-1]
    summary["status"] = "active"
    summary["latest_wave_label"] = latest.wave_label or None
    summary["latest_compounding_score"] = latest.compounding_score
    summary["latest_compounding_verdict"] = latest.compounding_verdict

    alarms = list(latest.alarms)
    if not alarms and isinstance(latest.snapshot, dict) and latest.snapshot:
        alarms = detect_regressions(latest.snapshot)
    summary["alarm_count"] = len(alarms)
    if alarms:
        summary["alarm_metrics"] = [alarm.metric for alarm in alarms]

    return summary


TICK_SPEC: dict[str, Any] = {
    "name": "rsi_cockpit",
    "cadence_sec": 300.0,
    "budget_sec": 1.5,
    "run": run_rsi_cockpit_tick,
}

__all__ = ["TICK_SPEC", "run_rsi_cockpit_tick"]
