"""Gen-3 organ cell: ``cerebellum_status`` — SmartScriptStore & cerebellum daemon status."""

from __future__ import annotations

from pathlib import Path
from typing import Any

ORGAN_META: dict[str, Any] = {
    "name": "cerebellum_status",
    "description": "SmartScriptStore, .ops/cerebellum/ state, and cerebellum daemon availability.",
    "priority": 50,
    "tags": ("cerebellum", "smartscripts", "daemon"),
}


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Lazily inspect SmartScriptStore, ``.ops/cerebellum/``, and cerebellum daemon availability."""
    cerebellum_dir = repo_root / ".ops" / "cerebellum"
    cerebellum_files: list[str] = []
    if cerebellum_dir.is_dir():
        try:
            cerebellum_files = sorted(p.name for p in cerebellum_dir.iterdir() if p.is_file())[:25]
        except OSError:
            cerebellum_files = []

    store_available = False
    try:
        from fractalpus.smartscripts.runtime import SmartScriptStore  # noqa: F401

        store_available = True
    except Exception:  # noqa: BLE001
        store_available = False

    daemon_available = False
    try:
        from fractalpus.ghost_hands import cerebellum_daemon  # noqa: F401

        daemon_available = True
    except Exception:  # noqa: BLE001
        daemon_available = False

    available = store_available or daemon_available or cerebellum_dir.is_dir()
    return {
        "ok": True,
        "organ": "cerebellum_status",
        "available": available,
        "status": "ready" if available else "unavailable",
        "smartscript_store_available": store_available,
        "cerebellum_daemon_available": daemon_available,
        "cerebellum_dir_present": cerebellum_dir.is_dir(),
        "cerebellum_files": cerebellum_files,
        "repo_root": str(repo_root),
    }
