"""Drop-in autopilot subsystem for opt-in downstream Fractalpus auto-upgrades.

Discovered automatically via ``SUBSYSTEM_SPEC`` with zero edits to
``daemon_supervisor.py``.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.downstream_auto_upgrade import run_downstream_auto_upgrade


def run_downstream_auto_upgrade_tick(
    repo_root: Path | str | Mapping[str, Any] | None = None,
    dry_run: bool | Mapping[str, Any] = False,
    *,
    repo_dir: Path | str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute one autopilot tick for opt-in downstream auto-upgrade.

    Accepts ``(repo_dir, context)`` from ``AutopilotDaemonSupervisor``,
    positional/keyword ``(repo_root, dry_run)``, or a single context mapping.
    """
    del kwargs
    resolved_repo: Path | str | None = repo_dir
    resolved_dry_run = False

    if isinstance(repo_root, Mapping):
        if resolved_repo is None:
            resolved_repo = repo_root.get("repo_dir") or repo_root.get("repo_root")
        resolved_dry_run = bool(repo_root.get("dry_run", False))
    elif resolved_repo is None and repo_root is not None:
        resolved_repo = repo_root

    if isinstance(dry_run, Mapping):
        if resolved_repo is None:
            resolved_repo = dry_run.get("repo_dir") or dry_run.get("repo_root")
        resolved_dry_run = bool(resolved_dry_run or dry_run.get("dry_run", False))
    else:
        resolved_dry_run = bool(resolved_dry_run or dry_run)

    result = run_downstream_auto_upgrade(
        repo_root=resolved_repo,
        dry_run=resolved_dry_run,
        quiet=True,
    )
    ok = result.get("status") != "error" and result.get("status") != "failed"
    return {
        "ok": ok,
        "subsystem": "downstream_auto_upgrade",
        "result": result,
    }


SUBSYSTEM_SPEC: dict[str, Any] = {
    "name": "downstream_auto_upgrade",
    "cadence_sec": 300.0,
    "timeout_sec": 180.0,
    "run": run_downstream_auto_upgrade_tick,
}

__all__ = ["SUBSYSTEM_SPEC", "run_downstream_auto_upgrade_tick"]
