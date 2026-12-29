"""Gen-3 organ cell: ``cone_context`` — bounded context membrane introspection."""

from __future__ import annotations

from pathlib import Path
from typing import Any

ORGAN_META: dict[str, Any] = {
    "name": "cone_context",
    "description": "Bounded cone context via fractalpus.context_membrane.cone_context.",
    "priority": 20,
    "tags": ("context", "membrane", "cone"),
}


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Lazily import and summarize cone context status without crashing on missing deps."""
    params = args.get("organ_params") if isinstance(args.get("organ_params"), dict) else {}
    target_paths = args.get("target_paths")
    intent = str(args.get("intent") or "").strip()

    try:
        from fractalpus.context_membrane import cone_context as cc_mod
    except Exception as exc:  # noqa: BLE001 - fail-open optional organ
        return {
            "ok": True,
            "organ": "cone_context",
            "available": False,
            "status": "unavailable",
            "repo_root": str(repo_root),
            "hint": "fractalpus.context_membrane.cone_context is not available in this environment.",
            "detail": str(exc)[:200],
        }

    exported = [name for name in dir(cc_mod) if not name.startswith("_")]
    return {
        "ok": True,
        "organ": "cone_context",
        "available": True,
        "status": "ready",
        "repo_root": str(repo_root),
        "intent": intent,
        "target_paths": target_paths or [],
        "params_received": sorted(params.keys()),
        "exports": exported[:25],
    }
