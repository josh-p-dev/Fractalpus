"""Gen-3 organ cell: ``cone_context`` — archived context membrane placeholder."""

from __future__ import annotations

from pathlib import Path
from typing import Any

ORGAN_META: dict[str, Any] = {
    "name": "cone_context",
    "description": "Archived context membrane introspection (removed in v5.5.0).",
    "priority": 20,
    "tags": ("context", "membrane", "cone"),
}


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Return clean archived status for the removed context_membrane organ."""
    del args
    return {
        "ok": True,
        "organ": "cone_context",
        "available": False,
        "status": "archived",
        "repo_root": str(repo_root),
        "hint": "fractalpus.context_membrane was archived in v5.5.0 (archive/frontier-2026-12-28).",
    }
