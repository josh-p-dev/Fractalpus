"""Gen-3 organ cell: ``speculative_race`` — system pressure & worktree leak status (read-only)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

ORGAN_META: dict[str, Any] = {
    "name": "speculative_race",
    "description": "Speculative worktree race readiness, pressure, and zero-leak check (never spawns).",
    "priority": 40,
    "tags": ("speculative", "worktree", "pressure"),
}


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Lazily query ``fractalpus.speculative.worktree_race`` without spawning worktrees."""
    try:
        from fractalpus.speculative import worktree_race as wr_mod
    except Exception as exc:  # noqa: BLE001 - fail-open optional organ
        return {
            "ok": True,
            "organ": "speculative_race",
            "available": False,
            "status": "unavailable",
            "dry_run": True,
            "repo_root": str(repo_root),
            "hint": "fractalpus.speculative.worktree_race is not available.",
            "detail": str(exc)[:200],
        }

    pressure: Any = None
    read_pressure = getattr(wr_mod, "read_system_pressure", None)
    if callable(read_pressure):
        try:
            pressure = read_pressure()
        except Exception as exc:  # noqa: BLE001
            pressure = {"error": str(exc)[:160]}

    zero_leaked: Any = None
    verify_leaks = getattr(wr_mod, "verify_zero_leaked_worktrees", None)
    if callable(verify_leaks):
        try:
            zero_leaked = verify_leaks(repo_root)
        except TypeError:
            try:
                zero_leaked = verify_leaks()
            except Exception as exc:  # noqa: BLE001
                zero_leaked = {"error": str(exc)[:160]}
        except Exception as exc:  # noqa: BLE001
            zero_leaked = {"error": str(exc)[:160]}

    return {
        "ok": True,
        "organ": "speculative_race",
        "available": True,
        "status": "ready",
        "dry_run": True,
        "pressure": pressure,
        "zero_leaked_worktrees": zero_leaked,
        "repo_root": str(repo_root),
    }
