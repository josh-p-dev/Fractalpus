"""Drop-in autopilot subsystem for opt-in downstream Fractalpus auto-upgrades.

Discovered automatically via ``SUBSYSTEM_SPEC`` with zero edits to
``daemon_supervisor.py``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.downstream_auto_upgrade import run_downstream_auto_upgrade


def run_downstream_auto_upgrade_tick(
    ctx: dict[str, Any] | None = None,
    *,
    repo_dir: Path | str | None = None,
    dry_run: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute one autopilot tick for opt-in downstream auto-upgrade."""
    del kwargs
    resolved_repo = repo_dir
    if resolved_repo is None and isinstance(ctx, dict):
        resolved_repo = ctx.get("repo_dir") or ctx.get("repo_root")
        dry_run = bool(dry_run or ctx.get("dry_run", False))
    result = run_downstream_auto_upgrade(
        repo_root=resolved_repo,
        dry_run=dry_run,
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
