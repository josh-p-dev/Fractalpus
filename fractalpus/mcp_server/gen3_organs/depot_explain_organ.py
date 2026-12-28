"""Gen-3 organ cell: ``depot_explain`` — SmartScript Depot capability & DAG explain."""

from __future__ import annotations

from pathlib import Path
from typing import Any

ORGAN_META: dict[str, Any] = {
    "name": "depot_explain",
    "description": "SmartScript Depot bridge capability introspection and DAG explain (fail-open).",
    "priority": 60,
    "tags": ("depot", "smartscripts", "dag"),
}


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Dynamically import ``ssdepot_v021_bridge`` or ``smartscript_depot`` fail-open."""
    bridge_mod = None
    source: str | None = None
    try:
        from fractalpus.bridges import ssdepot_v021_bridge as bridge_mod  # type: ignore[assignment]

        source = "fractalpus.bridges.ssdepot_v021_bridge"
    except Exception:  # noqa: BLE001
        bridge_mod = None

    if bridge_mod is None:
        try:
            import smartscript_depot as bridge_mod  # type: ignore[assignment]

            source = "smartscript_depot"
        except Exception:  # noqa: BLE001
            bridge_mod = None

    if bridge_mod is None:
        return {
            "ok": True,
            "organ": "depot_explain",
            "available": False,
            "status": "unavailable",
            "repo_root": str(repo_root),
            "hint": "Install smartscript_depot or enable fractalpus.bridges.ssdepot_v021_bridge.",
        }

    exports = [name for name in dir(bridge_mod) if not name.startswith("_")]
    return {
        "ok": True,
        "organ": "depot_explain",
        "available": True,
        "status": "ready",
        "source": source,
        "exports": exports[:25],
        "repo_root": str(repo_root),
    }
