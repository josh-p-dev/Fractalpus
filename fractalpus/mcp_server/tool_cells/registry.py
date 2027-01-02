"""Declarative built-in MCP tool specs and lazy cell-handler export map.

Keeping schema definitions separate from ``fractalpus.mcp_server.tools`` keeps
the dispatcher facade compact while ensuring zero heavy tool implementations
are imported at module load time.
"""

from __future__ import annotations

import importlib
from typing import Any


def import_tool_cell(module_name: str) -> Any:
    """Lazily import a tool-cell module via function-scoped static imports.

    Using explicit branch imports keeps cold ``import fractalpus.mcp_server.tools``
    completely lazy while ensuring static AST reachability of every cell module.
    """
    if module_name == "fractalpus.mcp_server.tool_cells.audit_memory":
        from fractalpus.mcp_server.tool_cells import audit_memory

        return audit_memory
    if module_name == "fractalpus.mcp_server.tool_cells.core_ops":
        from fractalpus.mcp_server.tool_cells import core_ops

        return core_ops
    if module_name == "fractalpus.mcp_server.tool_cells.smartscript_do":
        from fractalpus.mcp_server.tool_cells import smartscript_do

        return smartscript_do
    return importlib.import_module(module_name)

# Maps legacy private handler/helper symbol names to lazy (module, attribute) targets.
LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "_FORBIDDEN_FILENAMES": ("fractalpus.mcp_server.tool_cells.security", "_FORBIDDEN_FILENAMES"),
    "_FORBIDDEN_PATH_PARTS": ("fractalpus.mcp_server.tool_cells.security", "_FORBIDDEN_PATH_PARTS"),
    "_FORBIDDEN_SUFFIXES": ("fractalpus.mcp_server.tool_cells.security", "_FORBIDDEN_SUFFIXES"),
    "_WIN_DRIVE_PREFIX_RE": ("fractalpus.mcp_server.tool_cells.security", "_WIN_DRIVE_PREFIX_RE"),
    "_WIN_DRIVE_RELATIVE_RE": ("fractalpus.mcp_server.tool_cells.security", "_WIN_DRIVE_RELATIVE_RE"),
    "_WORKSPACE_ROOT_ENV": ("fractalpus.mcp_server.tool_cells.security", "_WORKSPACE_ROOT_ENV"),
    "_is_forbidden_secret_path": ("fractalpus.mcp_server.tool_cells.security", "_is_forbidden_secret_path"),
    "_is_plugin_install_dir": ("fractalpus.mcp_server.tool_cells.security", "_is_plugin_install_dir"),
    "_strip_win_part": ("fractalpus.mcp_server.tool_cells.security", "_strip_win_part"),
    "_validate_explicit_repo_root": ("fractalpus.mcp_server.tool_cells.security", "_validate_explicit_repo_root"),
    "_LEDGER_SELF_MANAGED_TOOLS": ("fractalpus.mcp_server.tool_cells.telemetry", "_LEDGER_SELF_MANAGED_TOOLS"),
    "_find_eligible_invocation": ("fractalpus.mcp_server.tool_cells.telemetry", "_find_eligible_invocation"),
    "_has_verified_consumption": ("fractalpus.mcp_server.tool_cells.telemetry", "_has_verified_consumption"),
    "_resolve_active_wave_id": ("fractalpus.mcp_server.tool_cells.telemetry", "_resolve_active_wave_id"),
    "_should_record_mcp_ledger": ("fractalpus.mcp_server.tool_cells.telemetry", "_should_record_mcp_ledger"),
    "_tool_fractalpus_status": ("fractalpus.mcp_server.tool_cells.core_ops", "tool_fractalpus_status"),
    "_tool_fractalpus_doctor": ("fractalpus.mcp_server.tool_cells.core_ops", "tool_fractalpus_doctor"),
    "_tool_fractalpus_capabilities": ("fractalpus.mcp_server.tool_cells.core_ops", "tool_fractalpus_capabilities"),
    "_tool_fractalpus_vitals": ("fractalpus.mcp_server.tool_cells.core_ops", "tool_fractalpus_vitals"),
    "_tool_fractalpus_architect_scan": ("fractalpus.mcp_server.tool_cells.audit_memory", "tool_fractalpus_architect_scan"),
    "_tool_fractalpus_exorcise": ("fractalpus.mcp_server.tool_cells.audit_memory", "tool_fractalpus_exorcise"),
    "_tool_fractalpus_memory_query": ("fractalpus.mcp_server.tool_cells.audit_memory", "tool_fractalpus_memory_query"),
    "_tool_fractalpus_smartscript_run": ("fractalpus.mcp_server.tool_cells.smartscript_do", "tool_fractalpus_smartscript_run"),
    "_tool_fractalpus_do": ("fractalpus.mcp_server.tool_cells.smartscript_do", "tool_fractalpus_do"),
}

# Tuple format: (name, description, input_schema, read_only, tags, module_name, attr_name)
BUILTIN_TOOL_DEFS: tuple[tuple[str, str, dict[str, Any], bool, tuple[str, ...], str, str], ...] = (
    (
        "fractalpus_status",
        "Read live Fractalpus organism status, mission state, and active telemetry.",
        {
            "type": "object",
            "properties": {
                "include_telemetry": {
                    "type": "boolean",
                    "description": "Include telemetry summary when available.",
                    "default": True,
                },
            },
            "additionalProperties": False,
        },
        True,
        ("status", "organism"),
        "fractalpus.mcp_server.tool_cells.core_ops",
        "tool_fractalpus_status",
    ),
    (
        "fractalpus_doctor",
        "Run read-only Fractalpus organism health diagnostics (never mutates files).",
        {
            "type": "object",
            "properties": {
                "check": {"type": "string", "description": "Optional specific check name to run."},
                "strict": {"type": "boolean", "description": "Treat warnings as errors.", "default": False},
            },
            "additionalProperties": False,
        },
        True,
        ("doctor", "health"),
        "fractalpus.mcp_server.tool_cells.core_ops",
        "tool_fractalpus_doctor",
    ),
    (
        "fractalpus_capabilities",
        "Discover live Fractalpus organism capabilities and organ activation summary.",
        {
            "type": "object",
            "properties": {
                "task_context": {
                    "type": "string",
                    "description": "Optional task description to rank relevant capabilities.",
                },
                "max_hints": {
                    "type": "integer",
                    "description": "Maximum number of capability hints to return.",
                    "default": 6,
                },
            },
            "additionalProperties": False,
        },
        True,
        ("capabilities", "discovery"),
        "fractalpus.mcp_server.tool_cells.core_ops",
        "tool_fractalpus_capabilities",
    ),
    (
        "fractalpus_architect_scan",
        "Scan repository for Amdahl contention and monolith hotspots.",
        {
            "type": "object",
            "properties": {
                "top_n": {
                    "type": "integer",
                    "description": "Number of top hotspot files to return.",
                    "default": 10,
                },
                "max_commits": {
                    "type": "integer",
                    "description": "Maximum git commits to inspect.",
                    "default": 100,
                },
                "exclude_tests": {
                    "type": "boolean",
                    "description": "Exclude test files from contention hotspots.",
                    "default": True,
                },
            },
            "additionalProperties": False,
        },
        True,
        ("architect", "amdahl"),
        "fractalpus.mcp_server.tool_cells.audit_memory",
        "tool_fractalpus_architect_scan",
    ),
    (
        "fractalpus_exorcise",
        "Read-only brownfield trauma/bloat evidence harvest via fractalpus.exorcist (never mutates).",
        {
            "type": "object",
            "properties": {
                "subpath": {
                    "type": "string",
                    "description": "Optional relative subdirectory inside repo_root to inspect.",
                },
                "max_files": {
                    "type": "integer",
                    "description": "Optional cap on files inspected.",
                    "default": 200,
                },
            },
            "additionalProperties": False,
        },
        True,
        ("exorcist", "audit"),
        "fractalpus.mcp_server.tool_cells.audit_memory",
        "tool_fractalpus_exorcise",
    ),
    (
        "fractalpus_smartscript_run",
        "Inspect, dry-run validate, or execute a registered SmartScript with strict safety checks. A 0 exit code confirms only that its declared steps ran (operational_ok), not that the user's end-to-end objective is verified.",
        {
            "type": "object",
            "properties": {
                "skill_id": {
                    "type": "string",
                    "description": "Registered SmartScript skill identifier. Omit to list registered skills.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["status", "dry_run", "execute"],
                    "description": "Execution mode: 'status' (default), 'dry_run', or 'execute'.",
                    "default": "status",
                },
                "params": {
                    "type": "object",
                    "description": "Optional runtime parameters for SmartScript execution.",
                },
                "store_dir": {
                    "type": "string",
                    "description": "Relative path to SmartScript store (default: .ops/smartscripts).",
                    "default": ".ops/smartscripts",
                },
            },
            "additionalProperties": False,
        },
        False,
        ("smartscripts", "runtime"),
        "fractalpus.mcp_server.tool_cells.smartscript_do",
        "tool_fractalpus_smartscript_run",
    ),
    (
        "fractalpus_vitals",
        "Collect Fractalpus organism vitals summary (fast local-only by default).",
        {
            "type": "object",
            "properties": {
                "fast_local_only": {
                    "type": "boolean",
                    "description": "Skip slow network/remote checks.",
                    "default": True,
                },
                "include_friction_radar": {
                    "type": "boolean",
                    "description": "Include friction radar telemetry.",
                    "default": False,
                },
            },
            "additionalProperties": False,
        },
        True,
        ("vitals", "organism"),
        "fractalpus.mcp_server.tool_cells.core_ops",
        "tool_fractalpus_vitals",
    ),
    (
        "fractalpus_memory_query",
        "Read-only query over local .ops/ memory, graveyard scars, and decisions.",
        {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Free-text query to match against local .ops/ memory, scars, and decisions.",
                    "default": "",
                },
                "ops_dir": {
                    "type": "string",
                    "description": "Relative path inside repo_root to the .ops directory (default: .ops).",
                    "default": ".ops",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum number of matched entries to return.",
                    "default": 10,
                },
                "include_scars": {
                    "type": "boolean",
                    "description": "Include graveyard scar context in the consult output.",
                    "default": True,
                },
            },
            "additionalProperties": False,
        },
        True,
        ("memory", "rsi", "ops"),
        "fractalpus.mcp_server.tool_cells.audit_memory",
        "tool_fractalpus_memory_query",
    ),
    (
        "fractalpus_do",
        "Semantic door to route, compose, or execute Fractalpus intents via fractalpus.do_router. A 0 exit code confirms only that its declared steps ran (operational_ok), not that the user's end-to-end objective is verified.",
        {
            "type": "object",
            "properties": {
                "intent": {
                    "type": "string",
                    "description": "Semantic intent to route, compose, or execute via fractalpus.do_router.",
                },
                "target_paths": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                    "description": "Optional repo-relative target paths (validated against repo_root and Hard Privacy Rail).",
                },
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, plan/route without executing side effects.",
                },
                "allow_auto_compose": {
                    "type": "boolean",
                    "default": True,
                    "description": "Allow S2 in-the-moment SmartScript composition when no existing pack fits.",
                },
                "escape_valve_reason": {
                    "type": ["string", "null"],
                    "default": None,
                    "description": "Optional audited reason when requesting an escape lease.",
                },
                "organ": {
                    "type": ["string", "null"],
                    "default": None,
                    "description": "Optional Gen-3 organ to dispatch to (or 'list' to enumerate discovered organs).",
                },
                "organ_params": {
                    "type": ["object", "null"],
                    "default": None,
                    "description": "Optional organ-specific parameters passed to the selected Gen-3 organ cell.",
                },
            },
            "required": ["intent"],
            "additionalProperties": False,
        },
        False,
        ("do", "smartscripts", "meta"),
        "fractalpus.mcp_server.tool_cells.smartscript_do",
        "tool_fractalpus_do",
    ),
)
