"""MCP tool adapters for Fractalpus Octopus Brain, Cognitive Profiler, and Autophagy organs.

Pure Python 3.10+ stdlib only, zero import-time side effects.
Does NOT mutate ``fractalpus.mcp_server.tools._TOOL_REGISTRY`` at import time;
call ``register_octopus_brain_tools()`` explicitly or start the opt-in stdio
server with ``python -m fractalpus.mcp_server.octopus_brain_tools --repo-root PATH``.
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

OCTOPUS_BRAIN_TOOL_NAMES: tuple[str, ...] = (
    "octopus_brain_cycle",
    "octopus_brain_profile",
    "octopus_brain_rollback",
    "octopus_autophagy_report",
    "octopus_approve_tier_b",
)

_PATH_GUARD_FIELDS: tuple[str, ...] = ("repo_path", "target_path", "ops_dir")


def _guard_path_fields(args: dict[str, Any], repo_root: Path) -> None:
    """Validate any supplied path-like fields against ``repo_root`` and Hard Privacy Rail."""
    for field_name in _PATH_GUARD_FIELDS:
        raw_val = args.get(field_name)
        if raw_val is not None:
            if not isinstance(raw_val, str) or not raw_val.strip():
                raise MCPToolError(
                    f"Field '{field_name}' must be a non-empty string when provided."
                )
            validate_safe_repo_path(raw_val.strip(), repo_root, allow_none=False)


def _resolve_target_root(args: dict[str, Any], repo_root: Path) -> Path:
    """Resolve and validate target ``repo_path`` against ``repo_root`` (fail-closed)."""
    _guard_path_fields(args, repo_root)
    raw_repo_path = args.get("repo_path")
    if raw_repo_path is not None:
        return validate_safe_repo_path(raw_repo_path.strip(), repo_root, allow_none=False)
    return repo_root.resolve()


def _require_non_empty_str(args: dict[str, Any], field_name: str) -> str:
    value = args.get(field_name)
    if not isinstance(value, str) or not value.strip():
        raise MCPToolError(f"Field '{field_name}' is required and must be a non-empty string.")
    return value.strip()


def _optional_non_empty_str(args: dict[str, Any], field_name: str) -> str | None:
    value = args.get(field_name)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise MCPToolError(f"Field '{field_name}' must be a non-empty string when provided.")
    return value.strip()


def _optional_str(args: dict[str, Any], field_name: str, default: str = "") -> str:
    value = args.get(field_name)
    if value is None:
        return default
    if not isinstance(value, str):
        raise MCPToolError(f"Field '{field_name}' must be a string when provided.")
    return value


def _optional_bool(args: dict[str, Any], field_name: str, default: bool) -> bool:
    value = args.get(field_name)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise MCPToolError(f"Field '{field_name}' must be a boolean when provided.")
    return value


def _optional_positive_int(args: dict[str, Any], field_name: str, default: int = 1) -> int:
    value = args.get(field_name)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise MCPToolError(f"Field '{field_name}' must be an integer >= 1.")
    return value


def _optional_list_of_dicts(args: dict[str, Any], field_name: str) -> list[dict[str, Any]] | None:
    value = args.get(field_name)
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise MCPToolError(f"Field '{field_name}' must be a list of JSON objects when provided.")
    return value


def _finalize_json_safe(payload: Any) -> dict[str, Any]:
    """Normalize handler output into a verified JSON-serializable dict."""
    safe = _json_safe(payload)
    if not isinstance(safe, dict):
        safe = {"result": safe}
    json.dumps(safe)
    return safe


def _handle_octopus_brain_cycle(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    trajectories = _optional_list_of_dicts(args, "trajectories")
    outcomes = _optional_list_of_dicts(args, "outcomes")
    extra_candidates = _optional_list_of_dicts(args, "extra_candidates")
    min_observation_waves = _optional_positive_int(args, "min_observation_waves", default=1)
    execution_id = _optional_non_empty_str(args, "execution_id")
    target_root = _resolve_target_root(args, repo_root)

    try:
        from fractalpus.octopus_brain.cycle import run_self_tooling_cycle
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.octopus_brain.cycle is not available: {exc}") from exc

    result = run_self_tooling_cycle(
        target_root,
        trajectories=trajectories,
        outcomes=outcomes,
        extra_candidates=extra_candidates,
        min_observation_waves=min_observation_waves,
        execution_id=execution_id,
    )
    return _finalize_json_safe(result)


def _handle_octopus_brain_profile(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    execution_id = _optional_str(args, "execution_id", default="")
    emit_ledger = _optional_bool(args, "emit_ledger", default=True)
    target_root = _resolve_target_root(args, repo_root)

    try:
        from fractalpus.cognitive_profiler import profile_repo_cognitive_state
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.cognitive_profiler is not available: {exc}") from exc

    try:
        from fractalpus.octopus_brain.ledger import summarize_organ_ledger
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.octopus_brain.ledger is not available: {exc}") from exc

    raw_profile = profile_repo_cognitive_state(
        target_root,
        execution_id=execution_id,
        emit_ledger=emit_ledger,
    )
    raw_ledger_summary = summarize_organ_ledger(target_root)

    profile_data = _json_safe(raw_profile)
    ledger_summary = _json_safe(raw_ledger_summary)
    profile_map = profile_data if isinstance(profile_data, dict) else {}

    combined: dict[str, Any] = {
        "blindspots": profile_map.get("blindspots", []),
        "failure_hotspots": profile_map.get("failure_hotspots", []),
        "stack_idioms": profile_map.get("stack_idioms", []),
        "profile": profile_data,
        "ledger_summary": ledger_summary,
    }
    return _finalize_json_safe(combined)


def _handle_octopus_brain_rollback(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    candidate_id = _require_non_empty_str(args, "candidate_id")
    target_root = _resolve_target_root(args, repo_root)

    try:
        from fractalpus.octopus_brain.promote_gate import rollback_promotion
    except ImportError as exc:
        raise MCPToolError(
            f"fractalpus.octopus_brain.promote_gate is not available: {exc}"
        ) from exc

    result = rollback_promotion(candidate_id, target_root)
    return _finalize_json_safe(result)


def _handle_octopus_autophagy_report(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    min_observation_waves = _optional_positive_int(args, "min_observation_waves", default=1)
    execution_id = _optional_str(args, "execution_id", default="")
    emit_ledger = _optional_bool(args, "emit_ledger", default=True)
    target_root = _resolve_target_root(args, repo_root)

    try:
        from fractalpus.autophagy import score_organ_roi_from_ledger
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.autophagy is not available: {exc}") from exc

    result = score_organ_roi_from_ledger(
        target_root,
        min_observation_waves=min_observation_waves,
        execution_id=execution_id,
        emit_ledger=emit_ledger,
    )
    return _finalize_json_safe(result)


def _handle_octopus_approve_tier_b(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    candidate_id = _require_non_empty_str(args, "candidate_id")
    target_root = _resolve_target_root(args, repo_root)
    token = args.get("approval_token")
    approved_by = args.get("approved_by")
    if not all(isinstance(s, str) and s.strip() for s in (token, approved_by)):
        raise MCPToolError("Operator confirmation required for this pending Tier B candidate.")
    reason = _optional_str(args, "reason", default="")

    try:
        from fractalpus.octopus_brain.promote_gate import approve_tier_b_candidate
    except ImportError as exc:
        raise MCPToolError(
            f"fractalpus.octopus_brain.promote_gate is not available: {exc}"
        ) from exc

    try:
        result = approve_tier_b_candidate(
            candidate_id,
            target_root,
            approved_by=approved_by,
            approval_token=token,
            reason=reason,
        )
    except PermissionError as exc:
        raise MCPToolError(str(exc)) from exc
    return _finalize_json_safe(result)


_OCTOPUS_BRAIN_CYCLE_SPEC = MCPToolSpec(
    name="octopus_brain_cycle",
    description=(
        "Run a Fractalpus Octopus Brain self-tooling cycle over optional trajectories, "
        "outcomes, and candidate specs."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "trajectories": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Optional list of trajectory objects.",
            },
            "outcomes": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Optional list of outcome objects.",
            },
            "extra_candidates": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Optional list of extra candidate objects.",
            },
            "min_observation_waves": {
                "type": "integer",
                "minimum": 1,
                "default": 1,
                "description": "Minimum observation waves required (integer >= 1).",
            },
            "execution_id": {
                "type": "string",
                "description": "Optional non-empty execution identifier.",
            },
            "repo_path": {
                "type": "string",
                "description": "Optional relative path inside repo_root (validated by Hard Privacy Rail).",
            },
        },
        "additionalProperties": False,
    },
    handler=_handle_octopus_brain_cycle,
    read_only=False,
    tags=("octopus_brain", "self_tooling", "cycle"),
)

_OCTOPUS_BRAIN_PROFILE_SPEC = MCPToolSpec(
    name="octopus_brain_profile",
    description=(
        "Read-only cognitive profile of the repository combined with the live "
        "Octopus Brain organ ledger summary."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "execution_id": {
                "type": "string",
                "default": "",
                "description": "Optional execution identifier.",
            },
            "emit_ledger": {
                "type": "boolean",
                "default": True,
                "description": "Whether to emit a ledger entry for the profile run.",
            },
            "repo_path": {
                "type": "string",
                "description": "Optional relative path inside repo_root (validated by Hard Privacy Rail).",
            },
        },
        "additionalProperties": False,
    },
    handler=_handle_octopus_brain_profile,
    read_only=True,
    tags=("octopus_brain", "cognitive_profiler", "ledger"),
)

_OCTOPUS_BRAIN_ROLLBACK_SPEC = MCPToolSpec(
    name="octopus_brain_rollback",
    description="Roll back a promoted Octopus Brain candidate by candidate_id.",
    input_schema={
        "type": "object",
        "properties": {
            "candidate_id": {
                "type": "string",
                "description": "Required non-empty candidate identifier to roll back.",
            },
            "repo_path": {
                "type": "string",
                "description": "Optional relative path inside repo_root (validated by Hard Privacy Rail).",
            },
        },
        "required": ["candidate_id"],
        "additionalProperties": False,
    },
    handler=_handle_octopus_brain_rollback,
    read_only=False,
    tags=("octopus_brain", "promote_gate", "rollback"),
)

_OCTOPUS_AUTOPHAGY_REPORT_SPEC = MCPToolSpec(
    name="octopus_autophagy_report",
    description="Score organ ROI from the Octopus Brain ledger (read-only autophagy report).",
    input_schema={
        "type": "object",
        "properties": {
            "min_observation_waves": {
                "type": "integer",
                "minimum": 1,
                "default": 1,
                "description": "Minimum observation waves required (integer >= 1).",
            },
            "execution_id": {
                "type": "string",
                "default": "",
                "description": "Optional execution identifier.",
            },
            "emit_ledger": {
                "type": "boolean",
                "default": True,
                "description": "Whether to emit a ledger entry for the report.",
            },
            "repo_path": {
                "type": "string",
                "description": "Optional relative path inside repo_root (validated by Hard Privacy Rail).",
            },
        },
        "additionalProperties": False,
    },
    handler=_handle_octopus_autophagy_report,
    read_only=True,
    tags=("octopus_brain", "autophagy", "roi"),
)

_OCTOPUS_APPROVE_TIER_B_SPEC = MCPToolSpec(
    name="octopus_approve_tier_b",
    description=(
        "Promote a pending Tier B candidate with operator confirmation bound "
        "to its SHA-256 digest, approver and reason."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "candidate_id": {
                "type": "string",
                "description": "Required non-empty candidate identifier.",
            },
            "approved_by": {
                "type": "string",
                "description": "Operator identity bound to the approval token.",
            },
            "approval_token": {
                "type": "string",
                "description": "Operator authorization for the exact pending candidate.",
            },
            "reason": {
                "type": "string",
                "default": "",
                "description": "Optional human-readable approval rationale.",
            },
            "repo_path": {
                "type": "string",
                "description": "Optional relative path inside repo_root (validated by Hard Privacy Rail).",
            },
        },
        "required": ["candidate_id", "approved_by", "approval_token"],
        "additionalProperties": False,
    },
    handler=_handle_octopus_approve_tier_b,
    read_only=False,
    tags=("octopus_brain", "promote_gate", "tier_b"),
)

OCTOPUS_BRAIN_TOOL_SPECS: tuple[MCPToolSpec, ...] = (
    _OCTOPUS_BRAIN_CYCLE_SPEC,
    _OCTOPUS_BRAIN_PROFILE_SPEC,
    _OCTOPUS_BRAIN_ROLLBACK_SPEC,
    _OCTOPUS_AUTOPHAGY_REPORT_SPEC,
    _OCTOPUS_APPROVE_TIER_B_SPEC,
)

_OCTOPUS_BRAIN_TOOL_MAP: dict[str, MCPToolSpec] = {
    spec.name: spec for spec in OCTOPUS_BRAIN_TOOL_SPECS
}


def list_octopus_brain_tools() -> list[dict[str, Any]]:
    """Return all Octopus Brain MCP tool definitions sorted deterministically by name."""
    return [spec.to_mcp_dict() for spec in sorted(OCTOPUS_BRAIN_TOOL_SPECS, key=lambda s: s.name)]


def get_octopus_brain_tool(name: str) -> MCPToolSpec | None:
    """Return an Octopus Brain MCP tool spec by name, or ``None``."""
    return _OCTOPUS_BRAIN_TOOL_MAP.get(name)


def register_octopus_brain_tools() -> tuple[str, ...]:
    """Explicit opt-in helper that registers all 5 Octopus Brain tools into ``_TOOL_REGISTRY``."""
    for spec in OCTOPUS_BRAIN_TOOL_SPECS:
        _TOOL_REGISTRY[spec.name] = spec
    return tuple(spec.name for spec in OCTOPUS_BRAIN_TOOL_SPECS)


def call_octopus_brain_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Invoke an Octopus Brain MCP tool by name with fail-closed validation and JSON-safe output."""
    spec = _OCTOPUS_BRAIN_TOOL_MAP.get(name)
    if spec is None:
        raise MCPToolError(f"Unknown Octopus Brain MCP tool: '{name}'.")

    if arguments is not None and not isinstance(arguments, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")

    args: dict[str, Any] = dict(arguments or {})
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()

    _guard_path_fields(args, root)

    result = spec.handler(args, root)
    safe_result = _json_safe(result)
    json.dumps(safe_result)
    return safe_result


if __name__ == "__main__":
    from .__main__ import main

    register_octopus_brain_tools()
    raise SystemExit(main())
