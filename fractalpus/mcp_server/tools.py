"""Cellular MCP Tool Registry wrapping live Fractalpus organs.

Self-registering via ``@register_mcp_tool(...)`` with fail-closed path-traversal
and Hard Privacy Rail (secret/credential file) guards.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

_FORBIDDEN_FILENAMES = frozenset(
    {
        ".env",
        ".env.local",
        ".env.production",
        ".env.development",
        "id_rsa",
        "id_ed25519",
        "credentials",
        "credentials.json",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
        ".npmrc",
        ".pypirc",
        ".netrc",
    }
)

_FORBIDDEN_SUFFIXES = frozenset(
    {
        ".pem",
        ".key",
        ".p12",
        ".pfx",
        ".jks",
        ".keystore",
        ".kdbx",
    }
)

_FORBIDDEN_PATH_PARTS = frozenset(
    {
        ".ssh",
        ".aws",
        ".gnupg",
    }
)


class MCPToolError(ValueError):
    """Raised when an MCP tool invocation fails validation or execution."""


@dataclass(frozen=True)
class MCPToolSpec:
    """Metadata and handler for a single registered MCP tool."""

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any], Path], dict[str, Any]]
    read_only: bool = True
    tags: tuple[str, ...] = field(default_factory=tuple)

    def to_mcp_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


_TOOL_REGISTRY: dict[str, MCPToolSpec] = {}


def register_mcp_tool(
    *,
    name: str,
    description: str,
    input_schema: dict[str, Any] | None = None,
    read_only: bool = True,
    tags: tuple[str, ...] = (),
) -> Callable[[Callable[[dict[str, Any], Path], dict[str, Any]]], Callable[[dict[str, Any], Path], dict[str, Any]]]:
    """Decorator to self-register an MCP tool in the cellular registry."""
    schema = input_schema or {"type": "object", "properties": {}, "additionalProperties": False}

    def decorator(
        fn: Callable[[dict[str, Any], Path], dict[str, Any]],
    ) -> Callable[[dict[str, Any], Path], dict[str, Any]]:
        spec = MCPToolSpec(
            name=name,
            description=description,
            input_schema=schema,
            handler=fn,
            read_only=read_only,
            tags=tags,
        )
        _TOOL_REGISTRY[name] = spec
        return fn

    return decorator


def unregister_mcp_tool(name: str) -> bool:
    """Remove a tool from the registry (primarily for test isolation)."""
    return _TOOL_REGISTRY.pop(name, None) is not None


def get_tool(name: str) -> MCPToolSpec | None:
    """Return a registered tool spec by name, or ``None``."""
    return _TOOL_REGISTRY.get(name)


def list_tools() -> list[dict[str, Any]]:
    """Return all registered MCP tools sorted deterministically by name."""
    return [_TOOL_REGISTRY[k].to_mcp_dict() for k in sorted(_TOOL_REGISTRY)]


def _is_forbidden_secret_path(path: Path) -> bool:
    name_lower = path.name.lower()
    if name_lower in _FORBIDDEN_FILENAMES or name_lower.startswith(".env."):
        return True
    if path.suffix.lower() in _FORBIDDEN_SUFFIXES:
        return True
    for part in path.parts:
        if part.lower() in _FORBIDDEN_PATH_PARTS:
            return True
    return False


def validate_safe_repo_path(
    candidate: str | Path | None,
    repo_root: Path,
    *,
    allow_none: bool = True,
) -> Path:
    """Fail-closed path-traversal and Hard Privacy Rail guard.

    Rejects paths that escape ``repo_root`` or target forbidden credential/secret files.
    """
    resolved_root = Path(repo_root).resolve()
    if candidate is None or str(candidate).strip() == "":
        if allow_none:
            return resolved_root
        raise MCPToolError("Path argument is required and cannot be empty.")

    raw_str = str(candidate)
    if "\x00" in raw_str:
        raise MCPToolError("Invalid path: null byte rejected.")

    cand_path = Path(raw_str)
    if not cand_path.is_absolute():
        resolved = (resolved_root / cand_path).resolve()
    else:
        resolved = cand_path.resolve()

    if _is_forbidden_secret_path(cand_path) or _is_forbidden_secret_path(resolved):
        raise MCPToolError(
            f"Access denied by Hard Privacy Rail: forbidden secret/credential path '{raw_str}'."
        )

    try:
        resolved.relative_to(resolved_root)
    except ValueError as exc:
        raise MCPToolError(
            f"Path traversal rejected: '{raw_str}' escapes repository root '{resolved_root}'."
        ) from exc

    return resolved


def _json_safe(obj: Any) -> Any:
    """Convert dataclasses, Paths, sets, and arbitrary objects into JSON-serializable data."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, Path):
        return str(obj)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return _json_safe(dataclasses.asdict(obj))
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_json_safe(item) for item in obj]
    return str(obj)


def call_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Invoke a registered MCP tool by name with fail-closed path validation."""
    spec = _TOOL_REGISTRY.get(name)
    if spec is None:
        raise MCPToolError(f"Unknown MCP tool: '{name}'.")

    args = dict(arguments or {})
    if not isinstance(args, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")

    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()

    # Validate any path-like arguments before dispatching to the organ.
    for key in ("path", "target_path", "subpath", "file_path", "store_dir"):
        if key in args and args[key] is not None:
            validate_safe_repo_path(args[key], root, allow_none=False)

    result = spec.handler(args, root)
    safe_result = _json_safe(result)
    # Guarantee JSON-serializability up front.
    json.dumps(safe_result)
    return safe_result


# ---------------------------------------------------------------------------
# Built-in Living-Organism MCP Tools
# ---------------------------------------------------------------------------


@register_mcp_tool(
    name="fractalpus_status",
    description="Read live Fractalpus organism status, mission state, and active telemetry.",
    input_schema={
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
    read_only=True,
    tags=("status", "organism"),
)
def _tool_fractalpus_status(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.status_reader import read_status

    include_telemetry = bool(args.get("include_telemetry", True))
    return read_status(repo_root=repo_root, include_telemetry=include_telemetry)


@register_mcp_tool(
    name="fractalpus_doctor",
    description="Run read-only Fractalpus organism health diagnostics (never mutates files).",
    input_schema={
        "type": "object",
        "properties": {
            "check": {
                "type": "string",
                "description": "Optional specific check name to run.",
            },
            "strict": {
                "type": "boolean",
                "description": "Treat warnings as errors.",
                "default": False,
            },
        },
        "additionalProperties": False,
    },
    read_only=True,
    tags=("doctor", "health"),
)
def _tool_fractalpus_doctor(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.doctor import run_doctor

    check = args.get("check")
    strict = bool(args.get("strict", False))
    return run_doctor(
        repo_root=repo_root,
        fix=False,
        dry_run=True,
        strict=strict,
        check=str(check) if check else None,
        verify_live=False,
    )


@register_mcp_tool(
    name="fractalpus_capabilities",
    description="Discover live Fractalpus organism capabilities and organ activation summary.",
    input_schema={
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
    read_only=True,
    tags=("capabilities", "discovery"),
)
def _tool_fractalpus_capabilities(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.capability_discovery import (
        build_action_time_capability_index,
        get_organ_activation_summary,
    )

    task_context = args.get("task_context")
    max_hints = int(args.get("max_hints", 6))
    index = build_action_time_capability_index(
        repo_root=repo_root,
        task_context=str(task_context) if task_context is not None else None,
        max_hints=max_hints,
    )
    activation = get_organ_activation_summary(repo_root)
    return {
        "repo_root": str(repo_root),
        "capability_index": index,
        "organ_activation": activation,
    }


@register_mcp_tool(
    name="fractalpus_architect_scan",
    description="Scan repository for Amdahl contention and monolith hotspots.",
    input_schema={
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
    read_only=True,
    tags=("architect", "amdahl"),
)
def _tool_fractalpus_architect_scan(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.architect import scan_contention

    top_n = int(args.get("top_n", 10))
    max_commits = int(args.get("max_commits", 100))
    exclude_tests = bool(args.get("exclude_tests", True))
    return scan_contention(
        repo_path=repo_root,
        top_n=top_n,
        max_commits=max_commits,
        exclude_tests=exclude_tests,
    )


@register_mcp_tool(
    name="fractalpus_exorcise",
    description="Read-only brownfield trauma/bloat evidence harvest via fractalpus.exorcist (never mutates).",
    input_schema={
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
    read_only=True,
    tags=("exorcist", "audit"),
)
def _tool_fractalpus_exorcise(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.exorcist import harvest_repo_evidence

    target_root = validate_safe_repo_path(args.get("subpath"), repo_root, allow_none=True)
    max_files = int(args.get("max_files", 200))
    packet = harvest_repo_evidence(target_root, max_files=max_files)
    return {
        "mode": "read_only_diagnosis",
        "mutated": False,
        "target_root": str(target_root),
        "evidence": _json_safe(packet),
    }


@register_mcp_tool(
    name="fractalpus_smartscript_run",
    description="Inspect, dry-run validate, or execute a registered SmartScript with strict safety checks.",
    input_schema={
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
    read_only=False,
    tags=("smartscripts", "runtime"),
)
def _tool_fractalpus_smartscript_run(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.smartscripts.runtime import SmartScriptRuntime, get_skill_status

    store_rel = args.get("store_dir", ".ops/smartscripts")
    store_path = validate_safe_repo_path(store_rel, repo_root, allow_none=False)
    skill_id = args.get("skill_id")
    mode = str(args.get("mode", "status")).strip().lower()

    if mode not in {"status", "dry_run", "execute"}:
        raise MCPToolError(f"Unsupported SmartScript mode: '{mode}'. Use status, dry_run, or execute.")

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
    params = args.get("params") or {}
    if not isinstance(params, dict):
        raise MCPToolError("SmartScript 'params' must be a JSON object.")
    receipt = runtime.run(str(skill_id), params=params)
    return {
        "mode": "execute",
        "skill_id": str(skill_id),
        "receipt": _json_safe(receipt),
    }


@register_mcp_tool(
    name="fractalpus_vitals",
    description="Collect Fractalpus organism vitals summary (fast local-only by default).",
    input_schema={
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
    read_only=True,
    tags=("vitals", "organism"),
)
def _tool_fractalpus_vitals(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    from fractalpus.vitals import run_vitals

    fast_local_only = bool(args.get("fast_local_only", True))
    include_friction_radar = bool(args.get("include_friction_radar", False))
    return run_vitals(
        repo_root=repo_root,
        fast_local_only=fast_local_only,
        include_friction_radar=include_friction_radar,
    )
