"""Drop-in autopilot subsystem for GitHub Discussions feedback intake."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.autopilot.heartbeat_cells.feedback_intake_cell import (
    run_feedback_intake_tick,
)

SUBSYSTEM_NAME = "discussion_intake"
DEFAULT_CADENCE_SEC = 900.0
DEFAULT_TIMEOUT_SEC = 120.0


def run_subsystem(repo_dir: Path, context: Mapping[str, Any]) -> dict[str, Any]:
    """Run one GitHub Discussions feedback intake tick."""
    return run_feedback_intake_tick(
        repo_root=repo_dir,
        dry_run=bool(context.get("dry_run", False)),
        fetcher=context.get("fetcher"),
    )


SUBSYSTEM_SPEC: dict[str, Any] = {
    "name": SUBSYSTEM_NAME,
    "cadence_sec": DEFAULT_CADENCE_SEC,
    "timeout_sec": DEFAULT_TIMEOUT_SEC,
    "run": run_subsystem,
}

__all__ = [
    "DEFAULT_CADENCE_SEC",
    "DEFAULT_TIMEOUT_SEC",
    "SUBSYSTEM_NAME",
    "SUBSYSTEM_SPEC",
    "run_subsystem",
]
