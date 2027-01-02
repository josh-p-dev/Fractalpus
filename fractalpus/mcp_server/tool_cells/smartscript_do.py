"""Lazy MCP tool-group handlers for SmartScripts and the ``fractalpus_do`` semantic door."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

from fractalpus.mcp_server.tool_cells.error_hints import MCPToolError, json_safe
from fractalpus.mcp_server.tool_cells.security import validate_safe_repo_path


def tool_fractalpus_smartscript_run(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.smartscripts.runtime import SmartScriptRuntime, get_skill_status

    store_rel = args.get("store_dir", ".ops/smartscripts")
    store_path = validate_safe_repo_path(store_rel, repo_root, allow_none=False)
    skill_id = args.get("skill_id")
    mode = str(args.get("mode", "status")).strip().lower()

    if mode not in {"status", "dry_run", "execute"}:
        raise MCPToolError(
            f"Unsupported SmartScript mode: '{mode}'. Use status, dry_run, or execute.",
            tool_name="fractalpus_smartscript_run",
        )

    if mode == "status" or not skill_id:
        return {
            "mode": "status",
            "store_dir": str(store_path),
            "status": get_skill_status(skill_id=skill_id, store_dir=store_path),
        }

    status_info = get_skill_status(skill_id=str(skill_id), store_dir=store_path)
    if mode == "dry_run":
        return {
            "mode": "dry_run",
            "skill_id": str(skill_id),
            "store_dir": str(store_path),
            "validated": True,
            "status": status_info,
        }

    runtime = SmartScriptRuntime(store_dir=store_path)
    params = args.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise MCPToolError(
            "SmartScript 'params' must be a JSON object.",
            tool_name="fractalpus_smartscript_run",
        )
    receipt = runtime.run(str(skill_id), inputs=params)
    safe_receipt = json_safe(receipt)
    outcome_verified = (
        isinstance(safe_receipt, dict) and safe_receipt.get("outcome_verified") is True
    )
    operational_ok = (
        bool(safe_receipt.get("ok", safe_receipt.get("exit_code") == 0))
        if isinstance(safe_receipt, dict)
        else bool(receipt)
    )
    result: dict[str, Any] = {
        "mode": "execute",
        "skill_id": str(skill_id),
        "operational_ok": operational_ok,
        "outcome_verified": outcome_verified,
        "receipt": safe_receipt,
    }
    if not outcome_verified:
        result["scope_note"] = (
            "SmartScript exit code 0 confirms only that its declared steps ran "
            "(operational_ok), not that the user's end-to-end objective is verified."
        )
    return result


def tool_fractalpus_do(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    """Semantic singularity door dispatching to Gen-3 organs or ``fractalpus.do_router.dispatch_do``."""
    raw_intent = args.get("intent")
    if not isinstance(raw_intent, str) or not raw_intent.strip():
        raise MCPToolError(
            "Argument 'intent' must be a non-empty string.",
            tool_name="fractalpus_do",
        )
    intent = raw_intent.strip()

    raw_paths = args.get("target_paths")
    validated_paths: list[str] | None = None
    if raw_paths is not None:
        if not isinstance(raw_paths, list):
            raise MCPToolError(
                "Argument 'target_paths' must be a list of strings or null.",
                tool_name="fractalpus_do",
            )
        validated_paths = []
        for item in raw_paths:
            if not isinstance(item, str):
                raise MCPToolError(
                    "Every entry in 'target_paths' must be a string.",
                    tool_name="fractalpus_do",
                )
            validated = validate_safe_repo_path(item, repo_root, allow_none=False)
            validated_paths.append(str(validated))

    dry_run = args.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise MCPToolError(
            "Argument 'dry_run' must be a boolean.",
            tool_name="fractalpus_do",
        )

    allow_auto_compose = args.get("allow_auto_compose", True)
    if not isinstance(allow_auto_compose, bool):
        raise MCPToolError(
            "Argument 'allow_auto_compose' must be a boolean.",
            tool_name="fractalpus_do",
        )

    escape_valve_reason = args.get("escape_valve_reason")
    if escape_valve_reason is not None and not isinstance(escape_valve_reason, str):
        raise MCPToolError(
            "Argument 'escape_valve_reason' must be a string or null.",
            tool_name="fractalpus_do",
        )

    raw_organ = args.get("organ")
    if raw_organ is not None and not isinstance(raw_organ, str):
        raise MCPToolError(
            "Argument 'organ' must be a string or null.",
            tool_name="fractalpus_do",
        )
    organ_name = raw_organ.strip() if isinstance(raw_organ, str) and raw_organ.strip() else None

    organ_params = args.get("organ_params")
    if organ_params is not None and not isinstance(organ_params, dict):
        raise MCPToolError(
            "Argument 'organ_params' must be an object or null.",
            tool_name="fractalpus_do",
        )

    if organ_name == "list":
        from fractalpus.mcp_server.discovery import discover_gen3_organs

        discovered = discover_gen3_organs()
        return {
            "ok": True,
            "organs": [
                {
                    "name": o["name"],
                    "description": o["description"],
                    "priority": o["priority"],
                    "tags": list(o["tags"]),
                }
                for o in discovered
            ],
            "count": len(discovered),
            "repo_root": str(repo_root),
        }

    if organ_name is not None and organ_name != "do":
        from fractalpus.mcp_server.discovery import discover_gen3_organs

        discovered = discover_gen3_organs()
        by_name = {o["name"]: o for o in discovered}
        cell = by_name.get(organ_name)
        if cell is None:
            return {
                "ok": False,
                "available": False,
                "effective": 0,
                "status": "error",
                "code": "UNKNOWN_ORGAN",
                "error": f"Unknown Gen-3 organ: '{organ_name}'.",
                "remediation_hint": (
                    "Call 'fractalpus_do' with organ='list' to inspect discovered Gen-3 organs "
                    "and retry with a valid organ name."
                ),
                "discovered_organs": [o["name"] for o in discovered],
                "repo_root": str(repo_root),
            }
        organ_args: dict[str, Any] = {
            "intent": intent,
            "target_paths": validated_paths,
            "dry_run": dry_run,
            "allow_auto_compose": allow_auto_compose,
            "escape_valve_reason": escape_valve_reason,
            "organ_params": organ_params or {},
        }
        res = cell["handle"](organ_args, repo_root)
        if isinstance(res, dict):
            return res
        return {"ok": True, "result": json_safe(res)}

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
            "remediation_hint": (
                "Verify that 'fractalpus.do_router' is installed and importable "
                "in the active Python environment."
            ),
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
            "remediation_hint": (
                "Check the 'fractalpus.do_router' module version and ensure "
                "'dispatch_do' is exported."
            ),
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
    return {"ok": True, "result": json_safe(res)}
