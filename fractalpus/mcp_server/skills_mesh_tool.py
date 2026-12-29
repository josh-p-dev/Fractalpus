"""MCP tool adapter for ``fractalpus skills-mesh`` (list|route|graph|verify|doctor).

Pure Python 3.10+ stdlib + internal Fractalpus imports, zero import-time
side effects. Does NOT mutate ``fractalpus.mcp_server.tools._TOOL_REGISTRY``
at import time; call ``register_skills_mesh_tools()`` explicitly to opt in.

Delegates directly to ``fractalpus.commands.skills_mesh_cmd`` (which lazily
imports sibling ``fractalpus.skills_mesh.*`` modules and degrades gracefully
to ``.ops/skills_mesh_index.json`` or direct ``skills/*/SKILL.md`` scanning).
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

MCP_AUTO_REGISTER = True

SKILLS_MESH_ACTIONS: tuple[str, ...] = ("list", "route", "graph", "verify", "doctor")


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


def _handle_skills_mesh(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    action = args.get("action")
    if not isinstance(action, str) or action not in SKILLS_MESH_ACTIONS:
        raise MCPToolError(
            f"Field 'action' is required and must be one of: {', '.join(SKILLS_MESH_ACTIONS)}."
        )

    from fractalpus.commands.skills_mesh_cmd import (
        run_doctor,
        run_graph,
        run_list,
        run_route,
        run_verify,
    )

    root = Path(repo_root).resolve()
    index_path = _validate_optional_path(args, "index_path", root)

    if action == "list":
        hook = _validate_optional_str(args, "hook")
        rebuild = args.get("rebuild", False)
        if not isinstance(rebuild, bool):
            raise MCPToolError("Field 'rebuild' must be a boolean when provided.")
        return run_list(root, hook=hook, index_path=index_path, rebuild=rebuild)

    if action == "route":
        query = _validate_optional_str(args, "query").strip()
        if not query:
            raise MCPToolError("Field 'query' is required and must be non-empty for action 'route'.")
        hook = _validate_optional_str(args, "hook")
        raw_top_k = args.get("top_k", 5)
        if isinstance(raw_top_k, bool) or not isinstance(raw_top_k, int) or raw_top_k < 1:
            raise MCPToolError("Field 'top_k' must be a positive integer when provided.")
        return run_route(root, query=query, hook=hook, top_k=raw_top_k, index_path=index_path)

    if action == "graph":
        fmt = _validate_optional_str(args, "format", default="json")
        if fmt not in ("json", "mermaid", "text"):
            raise MCPToolError("Field 'format' must be one of: json, mermaid, text.")
        return run_graph(root, index_path=index_path, format_name=fmt)

    if action == "verify":
        strict = args.get("strict", False)
        if not isinstance(strict, bool):
            raise MCPToolError("Field 'strict' must be a boolean when provided.")
        return run_verify(root, index_path=index_path, strict=strict)

    return run_doctor(root, index_path=index_path)


_SKILLS_MESH_TOOL_SPEC = MCPToolSpec(
    name="skills_mesh",
    description=(
        "Unified autonomic Skills Reflex Mesh "
        "(actions: list, route, graph, verify, doctor). "
        "Uses fractalpus.skills_mesh.* when available with graceful fallback "
        "to .ops/skills_mesh_index.json and skills/*/SKILL.md scanning."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(SKILLS_MESH_ACTIONS),
                "description": "Skills mesh operation to execute.",
            },
            "query": {
                "type": "string",
                "description": "Natural-language routing query (required for action='route').",
            },
            "hook": {
                "type": "string",
                "description": "Optional autonomic_hooks filter for list/route.",
            },
            "top_k": {
                "type": "integer",
                "default": 5,
                "description": "Maximum route candidates to return.",
            },
            "rebuild": {
                "type": "boolean",
                "default": False,
                "description": "Rebuild index via manifest_indexer or directory scan.",
            },
            "format": {
                "type": "string",
                "enum": ["json", "mermaid", "text"],
                "default": "json",
                "description": "Graph output format for action='graph'.",
            },
            "strict": {
                "type": "boolean",
                "default": False,
                "description": "Treat warnings and cycles as errors for action='verify'.",
            },
            "index_path": {
                "type": "string",
                "description": "Optional repo-relative path overriding .ops/skills_mesh_index.json.",
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    handler=_handle_skills_mesh,
    read_only=True,
    tags=("skills_mesh", "routing", "autonomic", "cli"),
)

SKILLS_MESH_TOOL_SPECS: tuple[MCPToolSpec, ...] = (_SKILLS_MESH_TOOL_SPEC,)
_SKILLS_MESH_TOOL_MAP: dict[str, MCPToolSpec] = {spec.name: spec for spec in SKILLS_MESH_TOOL_SPECS}


def list_skills_mesh_tools() -> list[dict[str, Any]]:
    """Return skills_mesh MCP tool definitions sorted deterministically by name."""
    return [spec.to_mcp_dict() for spec in sorted(SKILLS_MESH_TOOL_SPECS, key=lambda s: s.name)]


def get_skills_mesh_tool(name: str) -> MCPToolSpec | None:
    """Return a skills_mesh MCP tool spec by name, or ``None``."""
    return _SKILLS_MESH_TOOL_MAP.get(name)


def register_skills_mesh_tools() -> list[str]:
    """Explicit opt-in helper that registers skills_mesh MCP tools into ``_TOOL_REGISTRY``."""
    for spec in SKILLS_MESH_TOOL_SPECS:
        _TOOL_REGISTRY[spec.name] = spec
    return sorted(spec.name for spec in SKILLS_MESH_TOOL_SPECS)


def unregister_skills_mesh_tools() -> list[str]:
    """Remove skills_mesh MCP tools from ``_TOOL_REGISTRY`` if present."""
    removed: list[str] = []
    for spec in SKILLS_MESH_TOOL_SPECS:
        if _TOOL_REGISTRY.pop(spec.name, None) is not None:
            removed.append(spec.name)
    return sorted(removed)


def call_skills_mesh_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Invoke a skills_mesh MCP tool with fail-closed validation and JSON-safe output."""
    if name not in _SKILLS_MESH_TOOL_MAP:
        raise MCPToolError(f"Unknown skills_mesh MCP tool: '{name}'.")
    if arguments is not None and not isinstance(arguments, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    result = _handle_skills_mesh(dict(arguments or {}), root)
    safe_result = _json_safe(result)
    if not isinstance(safe_result, dict):
        safe_result = {"result": safe_result}
    json.dumps(safe_result)
    return safe_result


__all__ = [
    "SKILLS_MESH_ACTIONS",
    "SKILLS_MESH_TOOL_SPECS",
    "call_skills_mesh_tool",
    "get_skills_mesh_tool",
    "list_skills_mesh_tools",
    "register_skills_mesh_tools",
    "unregister_skills_mesh_tools",
]
