"""MCP tool adapters for Fractalpus Universal Capability Ledger & Organ Census.

Exposes two read-only MCP tools:
- ``octopus_organ_census``
- ``octopus_ledger_report``

Pure Python 3.10+ stdlib only, zero import-time side effects.
Does NOT mutate ``fractalpus.mcp_server.tools._TOOL_REGISTRY`` at import time;
call ``register_octopus_ledger_tools()`` explicitly to opt in.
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

ORGAN_STATUSES: tuple[str, ...] = (
    "EFFECTIVE_LIVE",
    "INVOKED_ONLY",
    "WIRED_IDLE",
    "UNWIRED",
)

_CENSUS_ALLOWED_ARGS: frozenset[str] = frozenset(
    {
        "ops_dir",
        "top_n",
        "autophagy_min_waves",
        "status_filter",
        "compact",
    }
)

_REPORT_ALLOWED_ARGS: frozenset[str] = frozenset(
    {
        "ops_dir",
        "organ_id",
        "kind",
        "limit",
    }
)


def _reject_unknown_args(args: dict[str, Any], allowed: frozenset[str], tool_name: str) -> None:
    """Enforce ``additionalProperties: False`` at handler runtime."""
    unknown = sorted(k for k in args if k not in allowed)
    if unknown:
        raise MCPToolError(
            f"Unknown argument(s) for '{tool_name}': {', '.join(repr(k) for k in unknown)}."
        )


def _resolve_repo_root(repo_root: str | Path | None) -> Path:
    """Validate and resolve a caller-supplied ``repo_root`` via ``validate_safe_repo_path``."""
    if repo_root is None:
        return Path.cwd().resolve()
    raw_str = str(repo_root)
    if "\x00" in raw_str or not raw_str.strip():
        return validate_safe_repo_path(repo_root, Path.cwd().resolve(), allow_none=False)
    resolved = Path(raw_str).resolve()
    return validate_safe_repo_path(repo_root, resolved, allow_none=False)


def _resolve_ops_dir(args: dict[str, Any], repo_root: Path) -> Path:
    """Resolve and validate ``ops_dir`` with fail-closed path-traversal & Hard Privacy Rail guards."""
    raw_ops_dir = args.get("ops_dir")
    if raw_ops_dir is not None:
        if not isinstance(raw_ops_dir, str):
            raise MCPToolError("Field 'ops_dir' must be a string when provided.")
        return validate_safe_repo_path(raw_ops_dir, repo_root, allow_none=False)
    return (repo_root / ".ops").resolve()


def _validate_optional_str(args: dict[str, Any], field_name: str) -> str | None:
    value = args.get(field_name)
    if value is None:
        return None
    if not isinstance(value, str):
        raise MCPToolError(f"Field '{field_name}' must be a string when provided.")
    return value


def _validate_int(
    args: dict[str, Any],
    field_name: str,
    *,
    default: int,
    min_value: int,
) -> int:
    value = args.get(field_name, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < min_value:
        qualifier = "a positive integer" if min_value == 1 else f"an integer >= {min_value}"
        raise MCPToolError(f"Field '{field_name}' must be {qualifier}.")
    return value


def _validate_enum(
    args: dict[str, Any],
    field_name: str,
    allowed: tuple[str, ...],
) -> str | None:
    value = args.get(field_name)
    if value is None:
        return None
    if not isinstance(value, str) or value not in allowed:
        raise MCPToolError(
            f"Invalid '{field_name}': {value!r}. Must be one of: {', '.join(allowed)}."
        )
    return value


def _handle_octopus_organ_census(
    args: dict[str, Any],
    repo_root: Path,
) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")
    _reject_unknown_args(args, _CENSUS_ALLOWED_ARGS, "octopus_organ_census")

    root = _resolve_repo_root(repo_root)
    ops_dir = _resolve_ops_dir(args, root)
    top_n = _validate_int(args, "top_n", default=10, min_value=1)
    autophagy_min_waves = _validate_int(args, "autophagy_min_waves", default=3, min_value=1)
    status_filter = _validate_enum(args, "status_filter", ORGAN_STATUSES)

    compact = args.get("compact", False)
    if not isinstance(compact, bool):
        raise MCPToolError("Field 'compact' must be a boolean when provided.")

    try:
        from fractalpus.octopus_ledger.census import format_census_digest, run_organ_census
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.octopus_ledger.census is not available: {exc}") from exc

    try:
        report = run_organ_census(
            repo_root=root,
            ops_dir=ops_dir,
            autophagy_min_waves=autophagy_min_waves,
            top_n=top_n,
            status_filter=status_filter,
        )
    except ValueError as exc:
        raise MCPToolError(str(exc)) from exc

    if compact:
        digest_banner = report.get("digest_banner")
        if not digest_banner:
            digest_banner = format_census_digest(report)
        return {
            "counts": report.get("counts"),
            "digest_banner": digest_banner,
            "top_roi_organs": report.get("top_roi_organs", []),
            "autophagy_candidates": report.get("autophagy_candidates", []),
            "ledger_summary": report.get("ledger_summary"),
        }

    return report


def _handle_octopus_ledger_report(
    args: dict[str, Any],
    repo_root: Path,
) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")
    _reject_unknown_args(args, _REPORT_ALLOWED_ARGS, "octopus_ledger_report")

    root = _resolve_repo_root(repo_root)
    ops_dir = _resolve_ops_dir(args, root)
    organ_id = _validate_optional_str(args, "organ_id")
    kind = _validate_optional_str(args, "kind")
    limit = _validate_int(args, "limit", default=20, min_value=0)

    try:
        from fractalpus.octopus_ledger.emitter import read_ledger_events, summarize_ledger
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.octopus_ledger.emitter is not available: {exc}") from exc

    try:
        summary = summarize_ledger(
            ops_dir=ops_dir,
            organ_id=organ_id,
            kind=kind,
        )
        recent_events: list[dict[str, Any]] = []
        if limit > 0:
            events = read_ledger_events(ops_dir=ops_dir)
            if organ_id is not None:
                events = [e for e in events if e.get("organ_id") == organ_id]
            if kind is not None:
                events = [e for e in events if e.get("kind") == kind]
            recent_events = events[-limit:]
    except ValueError as exc:
        raise MCPToolError(str(exc)) from exc

    return {
        "summary": summary,
        "recent_events": recent_events,
    }


_OCTOPUS_ORGAN_CENSUS_SPEC = MCPToolSpec(
    name="octopus_organ_census",
    description=(
        "Run dynamic AST/call-graph + capability ledger organ activation census "
        "across all Fractalpus Python modules and native crates."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
            "top_n": {
                "type": "integer",
                "default": 10,
                "description": "Number of top ROI organs to highlight (positive integer).",
            },
            "autophagy_min_waves": {
                "type": "integer",
                "default": 3,
                "description": "Minimum idle waves before flagging an organ for autophagy (positive integer).",
            },
            "status_filter": {
                "type": "string",
                "enum": list(ORGAN_STATUSES),
                "description": "Optional filter by organ activation status.",
            },
            "compact": {
                "type": "boolean",
                "default": False,
                "description": (
                    "When true, omit full organs array and return counts, digest_banner, "
                    "top_roi_organs, autophagy_candidates, and ledger_summary."
                ),
            },
        },
        "additionalProperties": False,
    },
    handler=_handle_octopus_organ_census,
    read_only=True,
    tags=("octopus", "ledger", "census", "telemetry"),
)

_OCTOPUS_LEDGER_REPORT_SPEC = MCPToolSpec(
    name="octopus_ledger_report",
    description=(
        "Summarize .ops/capability_ledger.jsonl organ activation events "
        "(available, enabled, invoked, effective, latency, tokens/USD saved) "
        "and optional recent events."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
            "organ_id": {
                "type": "string",
                "description": "Optional organ identifier filter.",
            },
            "kind": {
                "type": "string",
                "description": "Optional event kind filter.",
            },
            "limit": {
                "type": "integer",
                "default": 20,
                "description": "Number of recent events to include (integer >= 0).",
            },
        },
        "additionalProperties": False,
    },
    handler=_handle_octopus_ledger_report,
    read_only=True,
    tags=("octopus", "ledger", "telemetry"),
)

OCTOPUS_LEDGER_TOOL_SPECS: tuple[MCPToolSpec, ...] = (
    _OCTOPUS_ORGAN_CENSUS_SPEC,
    _OCTOPUS_LEDGER_REPORT_SPEC,
)

_OCTOPUS_LEDGER_TOOL_MAP: dict[str, MCPToolSpec] = {
    spec.name: spec for spec in OCTOPUS_LEDGER_TOOL_SPECS
}


def list_octopus_ledger_tools() -> list[dict[str, Any]]:
    """Return all octopus ledger MCP tool definitions sorted deterministically by name."""
    return [spec.to_mcp_dict() for spec in sorted(OCTOPUS_LEDGER_TOOL_SPECS, key=lambda s: s.name)]


def get_octopus_ledger_tool(name: str) -> MCPToolSpec | None:
    """Return an octopus ledger MCP tool spec by name, or ``None``."""
    return _OCTOPUS_LEDGER_TOOL_MAP.get(name)


def register_octopus_ledger_tools() -> list[str]:
    """Explicit opt-in helper that registers all octopus ledger tools into ``_TOOL_REGISTRY``."""
    for spec in OCTOPUS_LEDGER_TOOL_SPECS:
        _TOOL_REGISTRY[spec.name] = spec
    return sorted(spec.name for spec in OCTOPUS_LEDGER_TOOL_SPECS)


def call_octopus_ledger_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Invoke an octopus ledger MCP tool by name with fail-closed validation and JSON-safe output."""
    spec = _OCTOPUS_LEDGER_TOOL_MAP.get(name)
    if spec is None:
        raise MCPToolError(f"Unknown octopus ledger MCP tool: '{name}'.")

    if arguments is not None and not isinstance(arguments, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")

    args: dict[str, Any] = dict(arguments or {})
    root = _resolve_repo_root(repo_root)

    if "ops_dir" in args and args["ops_dir"] is not None:
        if not isinstance(args["ops_dir"], str):
            raise MCPToolError("Field 'ops_dir' must be a string when provided.")
        validate_safe_repo_path(args["ops_dir"], root, allow_none=False)

    if name == "octopus_organ_census":
        result = _handle_octopus_organ_census(args, root)
    elif name == "octopus_ledger_report":
        result = _handle_octopus_ledger_report(args, root)
    else:
        raise MCPToolError(f"Unknown octopus ledger MCP tool: '{name}'.")

    safe_result = _json_safe(result)
    json.dumps(safe_result)
    return safe_result
