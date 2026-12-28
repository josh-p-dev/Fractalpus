"""MCP tool adapter for ``fractalpus shatter`` (partition|dispatch|status|handoff).

Pure Python 3.10+ stdlib + internal Fractalpus imports, zero import-time
side effects. Does NOT mutate ``fractalpus.mcp_server.tools._TOOL_REGISTRY``
at import time; call ``register_shatter_tools()`` explicitly to opt in.

Delegates directly to ``fractalpus.commands.shatter_cmd`` (which reuses
``fractalpus.bus.shatter.shatter_wave`` and
``fractalpus.architect.wave_compiler.compile_parallel_wave``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.mcp_server.tools import (
    _TOOL_REGISTRY,
    MCPToolError,
    MCPToolSpec,
    _json_safe,
    validate_safe_repo_path,
)

SHATTER_ACTIONS: tuple[str, ...] = ("partition", "dispatch", "status", "handoff")


def _validate_optional_str(args: dict[str, Any], field_name: str, default: str = "") -> str:
    value = args.get(field_name)
    if value is None:
        return default
    if not isinstance(value, str):
        raise MCPToolError(f"Field '{field_name}' must be a string when provided.")
    return value


def _validate_optional_path(args: dict[str, Any], field_name: str, repo_root: Path) -> Path | None:
    raw = args.get(field_name)
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise MCPToolError(f"Field '{field_name}' must be a non-empty string path when provided.")
    return validate_safe_repo_path(raw.strip(), repo_root, allow_none=False)


def _validate_scope(args: dict[str, Any]) -> list[str] | None:
    raw = args.get("scope")
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise MCPToolError("Field 'scope' must be an array of strings when provided.")
    return [item for item in raw if item.strip()]


def _handle_shatter(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    action = args.get("action")
    if not isinstance(action, str) or action not in SHATTER_ACTIONS:
        raise MCPToolError(
            f"Field 'action' is required and must be one of: {', '.join(SHATTER_ACTIONS)}."
        )

    from fractalpus.commands.shatter_cmd import (
        run_dispatch,
        run_handoff,
        run_partition,
        run_status,
    )

    root = Path(repo_root).resolve()
    plan_path = _validate_optional_path(args, "plan_path", root)
    out_path = _validate_optional_path(args, "out_path", root)
    manifest_out = _validate_optional_path(args, "manifest_out", root)
    board_plan_out = _validate_optional_path(args, "board_plan_out", root)
    scope = _validate_scope(args)
    goal = _validate_optional_str(args, "goal")
    parent_cid = _validate_optional_str(args, "parent_cid")
    wave_id = _validate_optional_str(args, "wave_id")
    granularity = _validate_optional_str(args, "granularity", default="micro")
    if granularity not in ("micro", "cluster"):
        raise MCPToolError("Field 'granularity' must be 'micro' or 'cluster'.")

    if action == "partition":
        raw_dry_run = args.get("dry_run", True)
        if not isinstance(raw_dry_run, bool):
            raise MCPToolError("Field 'dry_run' must be a boolean when provided.")
        budget_tokens = args.get("budget_tokens")
        if budget_tokens is not None and (isinstance(budget_tokens, bool) or not isinstance(budget_tokens, int)):
            raise MCPToolError("Field 'budget_tokens' must be an integer when provided.")
        return run_partition(
            root,
            goal=goal,
            scope=scope,
            epic_issue=args.get("epic_issue"),
            granularity=granularity,
            parent_cid=parent_cid,
            wave_id=wave_id,
            budget_tokens=budget_tokens,
            include_tests=bool(args.get("include_tests", False)),
            out_path=out_path,
            manifest_out=manifest_out,
            board_plan_out=board_plan_out,
            dry_run=raw_dry_run,
            emit_ledger=not raw_dry_run,
        )

    if action == "dispatch":
        execute = args.get("execute", False)
        if not isinstance(execute, bool):
            raise MCPToolError("Field 'execute' must be a boolean when provided.")
        return run_dispatch(
            root,
            goal=goal,
            scope=scope,
            epic_issue=args.get("epic_issue"),
            granularity=granularity,
            parent_cid=parent_cid,
            wave_id=wave_id,
            manifest_out=manifest_out,
            include_tests=bool(args.get("include_tests", False)),
            execute=execute,
            emit_ledger=execute,
        )

    if action == "status":
        return run_status(root, plan_path=plan_path)

    return run_handoff(
        root,
        plan_path=plan_path,
        out_path=out_path,
        parent_cid=parent_cid,
        note=_validate_optional_str(args, "note"),
    )


_SHATTER_TOOL_SPEC = MCPToolSpec(
    name="shatter",
    description=(
        "AST-disjoint wave shattering over fractalpus.bus.shatter / wave_compiler "
        "(actions: partition, dispatch, status, handoff). Defaults to read-only dry_run."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(SHATTER_ACTIONS),
                "description": "Shatter operation to execute.",
            },
            "goal": {"type": "string", "description": "Mission goal or epic description."},
            "scope": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional repo-relative paths or glob patterns.",
            },
            "epic_issue": {"description": "Optional GitHub epic issue number or string."},
            "granularity": {
                "type": "string",
                "enum": ["micro", "cluster"],
                "default": "micro",
            },
            "parent_cid": {"type": "string"},
            "wave_id": {"type": "string"},
            "budget_tokens": {"type": "integer"},
            "include_tests": {"type": "boolean", "default": False},
            "dry_run": {"type": "boolean", "default": True},
            "execute": {"type": "boolean", "default": False},
            "plan_path": {"type": "string"},
            "out_path": {"type": "string"},
            "manifest_out": {"type": "string"},
            "board_plan_out": {"type": "string"},
            "note": {"type": "string"},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    handler=_handle_shatter,
    read_only=False,
    tags=("shatter", "architect", "bus", "wave"),
)

SHATTER_TOOL_SPECS: tuple[MCPToolSpec, ...] = (_SHATTER_TOOL_SPEC,)
_SHATTER_TOOL_MAP: dict[str, MCPToolSpec] = {spec.name: spec for spec in SHATTER_TOOL_SPECS}


def list_shatter_tools() -> list[dict[str, Any]]:
    """Return shatter MCP tool definitions sorted deterministically by name."""
    return [spec.to_mcp_dict() for spec in sorted(SHATTER_TOOL_SPECS, key=lambda s: s.name)]


def get_shatter_tool(name: str) -> MCPToolSpec | None:
    """Return a shatter MCP tool spec by name, or ``None``."""
    return _SHATTER_TOOL_MAP.get(name)


def register_shatter_tools() -> list[str]:
    """Explicit opt-in helper that registers shatter MCP tools into ``_TOOL_REGISTRY``."""
    for spec in SHATTER_TOOL_SPECS:
        _TOOL_REGISTRY[spec.name] = spec
    return sorted(spec.name for spec in SHATTER_TOOL_SPECS)


def unregister_shatter_tools() -> list[str]:
    """Remove shatter MCP tools from ``_TOOL_REGISTRY`` if present."""
    removed: list[str] = []
    for spec in SHATTER_TOOL_SPECS:
        if _TOOL_REGISTRY.pop(spec.name, None) is not None:
            removed.append(spec.name)
    return sorted(removed)


def call_shatter_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Invoke a shatter MCP tool with fail-closed validation and JSON-safe output."""
    if name not in _SHATTER_TOOL_MAP:
        raise MCPToolError(f"Unknown shatter MCP tool: '{name}'.")
    if arguments is not None and not isinstance(arguments, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    result = _handle_shatter(dict(arguments or {}), root)
    safe_result = _json_safe(result)
    if not isinstance(safe_result, dict):
        safe_result = {"result": safe_result}
    json.dumps(safe_result)
    return safe_result


__all__ = [
    "SHATTER_ACTIONS",
    "SHATTER_TOOL_SPECS",
    "call_shatter_tool",
    "get_shatter_tool",
    "list_shatter_tools",
    "register_shatter_tools",
    "unregister_shatter_tools",
]
