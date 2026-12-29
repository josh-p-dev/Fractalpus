"""Fast read-only autopilot tick cell reporting archived ``rsi_cockpit`` status."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping


def run_rsi_cockpit_tick(
    repo_dir: Path,
    context: Mapping[str, Any],
) -> dict[str, Any]:
    """Return clean archived status for the removed rsi_cockpit organ."""
    del repo_dir
    return {
        "dry_run": bool(context.get("dry_run", False)),
        "status": "archived",
        "wave_deltas_exists": False,
        "wave_count": 0,
        "alarm_count": 0,
        "apis_ready": False,
    }


TICK_SPEC: dict[str, Any] = {
    "name": "rsi_cockpit",
    "cadence_sec": 300.0,
    "budget_sec": 1.5,
    "run": run_rsi_cockpit_tick,
}

__all__ = ["TICK_SPEC", "run_rsi_cockpit_tick"]
