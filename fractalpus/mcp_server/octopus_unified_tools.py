"""Curated unified Octopus MCP tool surface (9 high-leverage tools, 23 total default).

Thin facade & schema wiring layer over ``fractalpus.mcp_server.tool_dispatch_cells``:
  1. ``octopus_census``   — organ activation census & ledger summary
  2. ``wave_compile``     — wave conflict/guard compilation (read-only by default)
  3. ``blood_bench``      — native Blood crate audit/bench
  4. ``octopus_brain``    — unified Brain/Profiler/Autophagy dispatcher
  5. ``octopus_quality``  — unified Quality/Proof/Causal-Replay dispatcher
  6. ``octopus_mesh``     — unified Mesh/Wire/Quorum/Arena/Onboard/Probes dispatcher
  7. ``astra_sniper``     — Astra peer sniper status / dry-run / fail-closed opt-in audit
  8. ``epistemic_tablets``— lazy-optional R51 epistemic tablets surface
  9. ``reopen_radar``     — lazy-optional R51 reopen radar surface

Pure Python 3.10+ stdlib only, zero import-time mutation of ``_TOOL_REGISTRY``
and zero eager imports of heavy backend providers (e.g. ``ClaudeCodeProvider``).
Call ``register_octopus_unified_tools()`` to register idempotently.
"""

from __future__ import annotations

from typing import Any

from fractalpus.mcp_server.tool_dispatch_cells import (
    BRAIN_ACTIONS as _BRAIN_ACTIONS,
)
from fractalpus.mcp_server.tool_dispatch_cells import (
    MESH_ACTIONS as _MESH_ACTIONS,
)
from fractalpus.mcp_server.tool_dispatch_cells import (
    QUALITY_ACTIONS as _QUALITY_ACTIONS,
)
from fractalpus.mcp_server.tool_dispatch_cells import (
    handle_astra_sniper as _handle_astra_sniper,
)
from fractalpus.mcp_server.tool_dispatch_cells import (
    handle_blood_bench as _handle_blood_bench,
)
from fractalpus.mcp_server.tool_dispatch_cells import (
    handle_epistemic_tablets as _handle_epistemic_tablets,
)
from fractalpus.mcp_server.tool_dispatch_cells import (
    handle_octopus_brain as _handle_octopus_brain,
)
from fractalpus.mcp_server.tool_dispatch_cells import (
    handle_octopus_census as _handle_octopus_census,
)
from fractalpus.mcp_server.tool_dispatch_cells import (
    handle_octopus_mesh as _handle_octopus_mesh,
)
from fractalpus.mcp_server.tool_dispatch_cells import (
    handle_octopus_quality as _handle_octopus_quality,
)
from fractalpus.mcp_server.tool_dispatch_cells import (
    handle_reopen_radar as _handle_reopen_radar,
)
from fractalpus.mcp_server.tool_dispatch_cells import (
    handle_wave_compile as _handle_wave_compile,
)
from fractalpus.mcp_server.tool_dispatch_cells import (
    has_explicit_override_module as _has_explicit_override_module,  # noqa: F401
)
from fractalpus.mcp_server.tool_dispatch_cells import (
    load_peer_sniper_flags as _load_peer_sniper_flags,  # noqa: F401
)
from fractalpus.mcp_server.tool_dispatch_cells import (
    read_repo_json as _read_repo_json,  # noqa: F401
)
from fractalpus.mcp_server.tool_dispatch_cells import (
    safe_dict as _safe_dict,  # noqa: F401
)
from fractalpus.mcp_server.tool_dispatch_cells import (
    try_optional_organ as _try_optional_organ,  # noqa: F401
)
from fractalpus.mcp_server.tools import _TOOL_REGISTRY, MCPToolSpec

MCP_AUTO_REGISTER = True

__all__ = [
    "OCTOPUS_UNIFIED_TOOL_SPECS",
    "list_octopus_unified_tools",
    "register_octopus_unified_tools",
    "unregister_octopus_unified_tools",
]

OCTOPUS_UNIFIED_TOOL_SPECS: tuple[MCPToolSpec, ...] = (
    MCPToolSpec(
        name="octopus_census",
        description="Run the Fractalpus organ activation census and capability ledger summary.",
        input_schema={
            "type": "object",
            "properties": {
                "ops_dir": {
                    "type": "string",
                    "description": "Optional relative path to .ops directory.",
                },
                "top_n": {"type": "integer", "default": 10},
                "compact": {"type": "boolean", "default": True},
                "status_filter": {"type": "string"},
            },
            "additionalProperties": False,
        },
        handler=_handle_octopus_census,
        read_only=True,
        tags=("octopus", "census", "ledger"),
    ),
    MCPToolSpec(
        name="wave_compile",
        description="Compile anti-serial wave guards or check disjoint wave task file plans.",
        input_schema={
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["guards", "plan"],
                    "description": "Defaults to plan with tasks, otherwise guards.",
                },
                "tasks": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "required": ["files"],
                        "properties": {
                            "files": {
                                "type": "array",
                                "minItems": 1,
                                "items": {"type": "string", "minLength": 1},
                            },
                        },
                    },
                },
                "ttl_days": {"type": "integer", "default": 30},
                "dry_run": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
        handler=_handle_wave_compile,
        read_only=True,
        tags=("wave", "compile", "topology"),
    ),
    MCPToolSpec(
        name="blood_bench",
        description="Audit and optionally benchmark native Blood crates inside the repository.",
        input_schema={
            "type": "object",
            "properties": {
                "compile": {"type": "boolean", "default": False},
                "verify": {"type": "boolean", "default": False},
                "record_ledger": {"type": "boolean", "default": False},
                "prune_cache": {"type": "boolean", "default": False},
                "dry_run": {"type": "boolean", "default": False},
            },
            "additionalProperties": False,
        },
        handler=_handle_blood_bench,
        read_only=True,
        tags=("blood", "native", "bench"),
    ),
    MCPToolSpec(
        name="octopus_brain",
        description="Unified Octopus Brain dispatcher (profile, cycle, rollback, autophagy, approve_tier_b).",
        input_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": sorted(_BRAIN_ACTIONS),
                    "default": "profile",
                },
                "params": {"type": "object"},
            },
            "additionalProperties": False,
        },
        handler=_handle_octopus_brain,
        read_only=False,
        tags=("octopus", "brain", "autophagy"),
    ),
    MCPToolSpec(
        name="octopus_quality",
        description="Unified Octopus Quality dispatcher (reflex, verify_capsule, causal_replay).",
        input_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": sorted(_QUALITY_ACTIONS),
                    "default": "reflex",
                },
                "params": {"type": "object"},
            },
            "additionalProperties": False,
        },
        handler=_handle_octopus_quality,
        read_only=False,
        tags=("octopus", "quality", "proof"),
    ),
    MCPToolSpec(
        name="octopus_mesh",
        description="Unified Octopus Mesh dispatcher (route_task, wire_dispatch, quorum_decide, arena_eval, polyglot_onboard, live_probes).",
        input_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": sorted(_MESH_ACTIONS),
                    "default": "live_probes",
                },
                "params": {"type": "object"},
            },
            "additionalProperties": False,
        },
        handler=_handle_octopus_mesh,
        read_only=False,
        tags=("octopus", "mesh", "wire"),
    ),
    MCPToolSpec(
        name="astra_sniper",
        description="Astra peer sniper status, forbidden-path dry-run, or fail-closed opt-in audit dispatch.",
        input_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["status", "dry_run", "audit"],
                    "default": "status",
                },
                "prompt": {"type": "string"},
                "effort": {"type": "string", "default": "medium"},
                "slot": {"type": "string", "default": "mcp-audit"},
                "provider": {
                    "type": "string",
                    "enum": ["auto", "claude-code", "codex"],
                    "default": "auto",
                },
            },
            "additionalProperties": False,
        },
        handler=_handle_astra_sniper,
        read_only=True,
        tags=("astra", "peer_reviewer", "sniper"),
    ),
    MCPToolSpec(
        name="epistemic_tablets",
        description="Lazy-optional R51 epistemic tablets interface (gracefully reports unavailable when absent).",
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "default": "status"},
                "params": {"type": "object"},
            },
            "additionalProperties": False,
        },
        handler=_handle_epistemic_tablets,
        read_only=True,
        tags=("epistemic", "tablets"),
    ),
    MCPToolSpec(
        name="reopen_radar",
        description="Lazy-optional R51 reopen radar interface (gracefully reports unavailable when absent).",
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "default": "status"},
                "params": {"type": "object"},
            },
            "additionalProperties": False,
        },
        handler=_handle_reopen_radar,
        read_only=True,
        tags=("reopen", "radar", "vitals"),
    ),
)


def list_octopus_unified_tools() -> list[dict[str, Any]]:
    return [
        spec.to_mcp_dict()
        for spec in sorted(OCTOPUS_UNIFIED_TOOL_SPECS, key=lambda s: s.name)
    ]


def register_octopus_unified_tools() -> list[str]:
    """Idempotently register the 9 curated unified Octopus MCP tools."""
    for spec in OCTOPUS_UNIFIED_TOOL_SPECS:
        _TOOL_REGISTRY[spec.name] = spec
    return sorted(spec.name for spec in OCTOPUS_UNIFIED_TOOL_SPECS)


def unregister_octopus_unified_tools() -> list[str]:
    """Remove all curated unified Octopus MCP tools from ``_TOOL_REGISTRY``."""
    removed: list[str] = []
    for spec in OCTOPUS_UNIFIED_TOOL_SPECS:
        if _TOOL_REGISTRY.pop(spec.name, None) is not None:
            removed.append(spec.name)
    return sorted(removed)
