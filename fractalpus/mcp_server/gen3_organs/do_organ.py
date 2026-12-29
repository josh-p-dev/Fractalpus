"""Gen-3 organ cell: ``do`` — routes intents via ``fractalpus.do_router.dispatch_do``."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

ORGAN_META: dict[str, Any] = {
    "name": "do",
    "description": "Route, compose, or execute Fractalpus intents via fractalpus.do_router.",
    "priority": 10,
    "tags": ("do", "router", "singularity"),
}


def handle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Delegate to ``fractalpus.do_router.dispatch_do`` with fail-closed unavailable response."""
    intent = str(args.get("intent") or "").strip()
    validated_paths = args.get("target_paths")
    dry_run = bool(args.get("dry_run", False))
    allow_auto_compose = bool(args.get("allow_auto_compose", True))
    escape_valve_reason = args.get("escape_valve_reason")

    try:
        from fractalpus import do_router
    except ImportError as exc:
        return {
            "ok": False,
            "available": False,
            "effective": 0,
            "status": "unavailable",
            "code": "DO_ROUTER_UNAVAILABLE",
            "error": f"fractalpus.do_router is not importable: {exc}",
            "intent": intent,
            "repo_root": str(repo_root),
        }

    dispatch_fn = getattr(do_router, "dispatch_do", None)
    if not callable(dispatch_fn):
        return {
            "ok": False,
            "available": False,
            "effective": 0,
            "status": "unavailable",
            "code": "DO_ROUTER_UNAVAILABLE",
            "error": "fractalpus.do_router.dispatch_do is missing or not callable.",
            "intent": intent,
            "repo_root": str(repo_root),
        }

    call_kwargs: dict[str, Any] = {
        "intent": intent,
        "repo_root": repo_root,
        "target_paths": validated_paths,
        "dry_run": dry_run,
        "allow_auto_compose": allow_auto_compose,
        "escape_valve_reason": escape_valve_reason,
    }
    sig = inspect.signature(dispatch_fn)
    has_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    if not has_var_kw:
        call_kwargs = {k: v for k, v in call_kwargs.items() if k in sig.parameters}

    res = dispatch_fn(**call_kwargs)
    if isinstance(res, dict):
        return res
    return {"ok": True, "result": res}
