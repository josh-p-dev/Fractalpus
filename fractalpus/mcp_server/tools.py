"""Thin lazy MCP tool-group dispatcher facade wrapping live Fractalpus organs.

Self-registering via ``@register_mcp_tool(...)`` with fail-closed path-traversal
and Hard Privacy Rail guards. Heavy built-in tool implementations are isolated
under ``fractalpus.mcp_server.tool_cells`` and loaded lazily on first invocation.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.mcp_server.tool_cells.error_hints import (
    MCPToolError,
    build_tool_error_payload,
    infer_remediation_hint,
    sanitize_error_message,
)
from fractalpus.mcp_server.tool_cells.error_hints import json_safe as _json_safe
from fractalpus.mcp_server.tool_cells.registry import (
    BUILTIN_TOOL_DEFS,
    LAZY_EXPORTS,
    import_tool_cell,
)
from fractalpus.mcp_server.tool_cells.security import (
    discover_workspace_from_cwd,
    parse_root_uri_or_path,
    resolve_workspace_root,
    validate_safe_repo_path,
)
from fractalpus.mcp_server.tool_cells.telemetry import (
    _is_effective_mcp_result,
    _record_mcp_ledger_event,
    record_mcp_consumption_effect,
)

__all__ = [
    "MCPToolError",
    "MCPToolSpec",
    "build_tool_error_payload",
    "call_tool",
    "call_tool_safe",
    "discover_workspace_from_cwd",
    "filter_tools_for_stage",
    "get_active_do_stage",
    "get_tool",
    "infer_remediation_hint",
    "list_tools",
    "parse_root_uri_or_path",
    "record_mcp_consumption_effect",
    "register_mcp_tool",
    "resolve_workspace_root",
    "sanitize_error_message",
    "unregister_mcp_tool",
    "validate_safe_repo_path",
]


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
_DEFAULT_TOOLS_BOOTSTRAPPED: bool = False
_LAST_BOOTSTRAPPED_MODULES: tuple[str, ...] = ()
_LAZY_PROXY_NAMES: set[str] = set()
_CACHED_ORGAN_NAMES: tuple[str, ...] = ()

_STAGE_ESSENTIAL_TAGS = frozenset({"status", "comms", "board"})
_DO_STAGE_FILENAME = "capability_stages.json"
_PATH_ARG_KEYS: tuple[str, ...] = (
    "path",
    "target_path",
    "subpath",
    "file_path",
    "store_dir",
    "ops_dir",
    "ledger_path",
    "capsule_path",
    "capsule_out_dir",
    "replay_out_dir",
    "state_dir",
    "out_path",
    "target_repo",
)

def __getattr__(name: str) -> Any:
    """Lazily resolve legacy built-in tool handler and helper symbols on first access."""
    target = LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    return getattr(import_tool_cell(mod_name), attr_name)


def _make_cell_loader(module_name: str, attr_name: str) -> Callable[[dict[str, Any], Path], dict[str, Any]]:
    """Build a zero-overhead lazy wrapper that imports a tool-cell module on first call."""

    def _invoke(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
        handler = getattr(import_tool_cell(module_name), attr_name)
        return handler(args, repo_root)

    return _invoke


def _clear_lazy_proxies() -> None:
    """Remove any lazy schema-cache proxy entries from ``_TOOL_REGISTRY``."""
    for proxy_name in list(_LAZY_PROXY_NAMES):
        _TOOL_REGISTRY.pop(proxy_name, None)
    _LAZY_PROXY_NAMES.clear()


def _make_lazy_handler(tool_name: str) -> Callable[[dict[str, Any], Path], dict[str, Any]]:
    """Return a lazy handler that triggers full discovery before invoking the real tool."""

    def _lazy_handler(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
        _ensure_default_tools_registered()
        real_spec = _TOOL_REGISTRY.get(tool_name)
        if real_spec is None or tool_name in _LAZY_PROXY_NAMES:
            raise MCPToolError(f"Unknown MCP tool: '{tool_name}'.", tool_name=tool_name)
        return real_spec.handler(args, repo_root)

    return _lazy_handler


def _hydrate_lazy_proxies_from_cache(cached_payload: dict[str, Any]) -> list[str]:
    """Populate lightweight lazy proxy specs from a validated cache payload."""
    raw_tools = cached_payload.get("tools")
    if isinstance(raw_tools, list):
        for entry in raw_tools:
            if not isinstance(entry, dict):
                continue
            t_name = entry.get("name")
            if not isinstance(t_name, str) or not t_name or t_name in _TOOL_REGISTRY:
                continue
            raw_schema = entry.get("input_schema")
            t_schema = (
                dict(raw_schema)
                if isinstance(raw_schema, dict)
                else {"type": "object", "properties": {}, "additionalProperties": False}
            )
            raw_tags = entry.get("tags")
            t_tags = tuple(str(tag) for tag in raw_tags) if isinstance(raw_tags, (list, tuple)) else ()
            _TOOL_REGISTRY[t_name] = MCPToolSpec(
                name=t_name,
                description=str(entry.get("description") or ""),
                input_schema=t_schema,
                handler=_make_lazy_handler(t_name),
                read_only=bool(entry.get("read_only", True)),
                tags=t_tags,
            )
            _LAZY_PROXY_NAMES.add(t_name)

    raw_organs = cached_payload.get("organ_names")
    if isinstance(raw_organs, list):
        return [o for o in raw_organs if isinstance(o, str) and o]
    return []


def _snapshot_tool_specs() -> list[dict[str, Any]]:
    """Return a JSON-serializable snapshot of all registered tool specs sorted by name."""
    return [
        {
            "name": spec.name,
            "description": spec.description,
            "input_schema": spec.input_schema,
            "read_only": spec.read_only,
            "tags": list(spec.tags),
        }
        for spec in (_TOOL_REGISTRY[name] for name in sorted(_TOOL_REGISTRY))
    ]


def _ensure_default_tools_registered() -> None:
    """Lazily, idempotently, and fail-open discover and register opted-in MCP tool modules."""
    global _DEFAULT_TOOLS_BOOTSTRAPPED, _LAST_BOOTSTRAPPED_MODULES
    if _DEFAULT_TOOLS_BOOTSTRAPPED:
        return
    try:
        from fractalpus.mcp_server.discovery import discover_tool_modules

        _clear_lazy_proxies()
        _LAST_BOOTSTRAPPED_MODULES = tuple(discover_tool_modules())
        _DEFAULT_TOOLS_BOOTSTRAPPED = True
    except Exception as exc:  # noqa: BLE001 - fail-open bootstrap
        import logging

        logging.getLogger(__name__).warning("MCP default tool bootstrap failed: %s", exc)


def _schema_with_repo_root(spec: MCPToolSpec) -> dict[str, Any]:
    """Return MCP tool dict injecting optional ``repo_root`` when not natively defined."""
    schema = dict(spec.input_schema or {"type": "object", "properties": {}, "additionalProperties": False})
    props = dict(schema.get("properties") or {})
    if "repo_root" not in props:
        props["repo_root"] = {
            "type": "string",
            "description": "Optional target directory within the allowed workspace roots.",
        }
        schema["properties"] = props
    return {"name": spec.name, "description": spec.description, "inputSchema": schema}


def _spec_has_native_repo_root(spec: MCPToolSpec) -> bool:
    return "repo_root" in ((spec.input_schema or {}).get("properties") or {})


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
        _LAZY_PROXY_NAMES.discard(name)
        _TOOL_REGISTRY[name] = MCPToolSpec(
            name=name,
            description=description,
            input_schema=schema,
            handler=fn,
            read_only=read_only,
            tags=tags,
        )
        return fn

    return decorator


def unregister_mcp_tool(name: str) -> bool:
    """Remove a tool from the registry (primarily for test isolation)."""
    _LAZY_PROXY_NAMES.discard(name)
    return _TOOL_REGISTRY.pop(name, None) is not None


def get_tool(name: str) -> MCPToolSpec | None:
    """Return a registered tool spec by name, or ``None``."""
    _ensure_default_tools_registered()
    return _TOOL_REGISTRY.get(name)


def _extract_stage_int(val: Any) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool):
        return max(0, min(3, val))
    return None


def get_active_do_stage(repo_root: str | Path | None = None) -> int:
    """Resolve the active Fractalpus ``do`` progressive-collapse stage (0..3)."""
    root: Path | None
    if repo_root is not None:
        try:
            root = Path(repo_root).expanduser().resolve()
        except (OSError, ValueError):
            root = None
    else:
        root = discover_workspace_from_cwd()

    try:
        from fractalpus.do_cells.stage_controller import StageController

        if callable(StageController):
            ctrl = None
            try:
                ctrl = StageController(root) if root is not None else StageController()
            except TypeError:
                try:
                    ctrl = StageController()
                except TypeError:
                    ctrl = None
            if ctrl is not None:
                for attr in ("get_stage", "current_stage", "stage", "state"):
                    if not hasattr(ctrl, attr):
                        continue
                    raw = getattr(ctrl, attr)
                    val = raw() if callable(raw) else raw
                    if isinstance(val, dict):
                        for key in ("stage", "active_stage", "global_stage", "default_stage"):
                            parsed = _extract_stage_int(val.get(key))
                            if parsed is not None:
                                return parsed
                    else:
                        parsed = _extract_stage_int(val)
                        if parsed is not None:
                            return parsed
    except Exception:  # noqa: BLE001, S110 - optional stage controller fallback
        pass

    if root is None:
        return 0
    stages_path = root / ".ops" / "smartscripts" / _DO_STAGE_FILENAME
    if not stages_path.is_file():
        return 0
    try:
        data = json.loads(stages_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return 0
    if not isinstance(data, dict):
        return 0
    for key in ("stage", "active_stage", "global_stage", "default_stage"):
        parsed = _extract_stage_int(data.get(key))
        if parsed is not None:
            return parsed
    cap_stages = [
        p
        for v in data.values()
        for p in (
            _extract_stage_int(v)
            if not isinstance(v, dict)
            else _extract_stage_int(v.get("stage")),
        )
        if p is not None
    ]
    return min(cap_stages) if cap_stages else 0


def filter_tools_for_stage(tools: list[dict[str, Any]], stage: int) -> list[dict[str, Any]]:
    """Collapse MCP tool surface progressively at Stage >= 2."""
    if stage < 2:
        return list(tools)
    retained: list[dict[str, Any]] = []
    for tool in tools:
        name = str(tool.get("name") or "")
        if name == "fractalpus_do":
            retained.append(tool)
            continue
        spec = _TOOL_REGISTRY.get(name)
        if spec is not None and _STAGE_ESSENTIAL_TAGS.intersection(spec.tags):
            retained.append(tool)
            continue
        if name.startswith(("bus_", "board_")) or "status" in name or "board" in name:
            retained.append(tool)
    return retained


def list_tools(
    *,
    stage: int | None = None,
    repo_root: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Return registered MCP tools sorted deterministically and filtered by active ``do`` stage."""
    global _CACHED_ORGAN_NAMES
    organ_names: list[str] = []

    if not _DEFAULT_TOOLS_BOOTSTRAPPED:
        cache_hit = False
        fingerprint = None
        cache_path = None
        save_schema_cache = None
        try:
            from fractalpus.mcp_server.discovery import (
                compute_discovery_fingerprint,
                default_schema_cache_path,
                load_schema_cache,
                save_schema_cache,
            )

            pkg_dir = Path(__file__).resolve().parent
            cache_path = default_schema_cache_path(repo_root)
            fingerprint = compute_discovery_fingerprint((pkg_dir, pkg_dir / "gen3_organs"))
            cached_payload = load_schema_cache(cache_path, fingerprint)
            if cached_payload is not None:
                organ_names = _hydrate_lazy_proxies_from_cache(cached_payload)
                _CACHED_ORGAN_NAMES = tuple(organ_names)
                cache_hit = True
        except Exception:  # noqa: BLE001 - fail-open cache lookup
            cache_hit = False

        if not cache_hit:
            _ensure_default_tools_registered()
            try:
                from fractalpus.mcp_server.discovery import discover_gen3_organs

                organ_names = [o["name"] for o in discover_gen3_organs()]
            except Exception:  # noqa: BLE001 - fail-open organ schema enrichment
                organ_names = []
            _CACHED_ORGAN_NAMES = tuple(organ_names)
            if fingerprint is not None and cache_path is not None and save_schema_cache is not None:
                try:
                    save_schema_cache(
                        cache_path,
                        fingerprint,
                        {"tools": _snapshot_tool_specs(), "organ_names": organ_names},
                    )
                except Exception:  # noqa: BLE001, S110 - fail-open cache persist
                    pass
    else:
        try:
            from fractalpus.mcp_server.discovery import discover_gen3_organs

            organ_names = [o["name"] for o in discover_gen3_organs()]
        except Exception:  # noqa: BLE001 - fail-open organ schema enrichment
            organ_names = list(_CACHED_ORGAN_NAMES)

    all_tools = [_schema_with_repo_root(_TOOL_REGISTRY[k]) for k in sorted(_TOOL_REGISTRY)]
    if organ_names:
        for tool in all_tools:
            if tool.get("name") == "fractalpus_do":
                schema = dict(tool.get("inputSchema") or {})
                props = dict(schema.get("properties") or {})
                organ_prop = dict(props.get("organ") or {"type": ["string", "null"], "default": None})
                organ_prop["description"] = (
                    "Optional Gen-3 organ to dispatch to (or 'list' to enumerate). "
                    f"Discovered organs: {', '.join(organ_names)}."
                )
                props["organ"] = organ_prop
                schema["properties"] = props
                tool["inputSchema"] = schema
                break
    active_stage = get_active_do_stage(repo_root) if stage is None else _extract_stage_int(stage)
    return filter_tools_for_stage(all_tools, 0 if active_stage is None else active_stage)


def _validate_required_arguments(spec: MCPToolSpec, args: dict[str, Any]) -> None:
    required = (spec.input_schema or {}).get("required") or ()
    for field_name in required:
        if field_name not in args or args[field_name] is None:
            raise MCPToolError(
                f"Missing required argument '{field_name}' for tool '{spec.name}'.",
                tool_name=spec.name,
                code="MISSING_REQUIRED_ARGUMENT",
            )


def call_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
    client_roots: list[str | Path] | tuple[str | Path, ...] | None = None,
    return_error_payload: bool = False,
) -> dict[str, Any]:
    """Invoke a registered MCP tool by name with fail-closed validation and honest telemetry.

    Raises ``MCPToolError`` on validation failure by default for backward compatibility.
    When ``return_error_payload=True``, returns a structured traceback-free dict with
    ``ok: False``, ``error``, and ``remediation_hint``.
    """
    t0 = time.perf_counter()
    try:
        _ensure_default_tools_registered()
        spec = _TOOL_REGISTRY.get(name)
        if spec is None:
            raise MCPToolError(
                f"Unknown MCP tool: '{name}'.",
                tool_name=name,
                code="UNKNOWN_TOOL",
            )
        if arguments is not None and not isinstance(arguments, dict):
            raise MCPToolError(
                "Tool arguments must be a JSON object.",
                tool_name=name,
                code="INVALID_ARGUMENTS",
            )
        args = dict(arguments or {})
        _validate_required_arguments(spec, args)

        arg_repo_root: str | Path | None = None
        if not _spec_has_native_repo_root(spec) and "repo_root" in args:
            raw_arg_root = args.pop("repo_root")
            if raw_arg_root is not None:
                if not isinstance(raw_arg_root, (str, Path)):
                    raise MCPToolError(
                        "Argument 'repo_root' must be a string path.",
                        tool_name=name,
                        code="INVALID_ARGUMENT_TYPE",
                    )
                arg_repo_root = raw_arg_root

        root = resolve_workspace_root(
            arg_repo_root=arg_repo_root,
            client_roots=client_roots,
            explicit_server_root=repo_root,
        )
    except Exception as exc:
        if return_error_payload:
            return build_tool_error_payload(exc, tool_name=name)
        raise

    exec_id = f"mcp_{uuid.uuid4().hex[:12]}"
    try:
        for key in _PATH_ARG_KEYS:
            if key in args and args[key] is not None:
                validate_safe_repo_path(args[key], root, allow_none=False)
        result = spec.handler(args, root)
        safe_result = _json_safe(result)
        json.dumps(safe_result)
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        _record_mcp_ledger_event(
            root,
            name,
            execution_id=exec_id,
            effective=False,
            latency_ms=elapsed_ms,
            error=sanitize_error_message(f"{type(exc).__name__}: {exc}"),
            args=args,
        )
        if return_error_payload:
            return build_tool_error_payload(exc, tool_name=name)
        raise

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    result_eligible = _is_effective_mcp_result(safe_result)
    result_err = safe_result.get("error") if isinstance(safe_result, dict) else None
    if isinstance(safe_result, dict) and safe_result.get("ok") is False and "remediation_hint" not in safe_result:
        safe_result["remediation_hint"] = infer_remediation_hint(
            str(result_err or safe_result.get("reason") or ""),
            tool_name=name,
        )
    _record_mcp_ledger_event(
        root,
        name,
        execution_id=exec_id,
        effective=False,
        result_eligible=result_eligible,
        latency_ms=elapsed_ms,
        error=sanitize_error_message(str(result_err)) if result_err is not None else None,
        args=args,
    )
    return safe_result


def call_tool_safe(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
    client_roots: list[str | Path] | tuple[str | Path, ...] | None = None,
) -> dict[str, Any]:
    """Invoke an MCP tool and always return a structured dict with ``remediation_hint`` on error."""
    return call_tool(
        name,
        arguments,
        repo_root=repo_root,
        client_roots=client_roots,
        return_error_payload=True,
    )


# ---------------------------------------------------------------------------
# Lazy Built-in Living-Organism MCP Tool Registrations
# ---------------------------------------------------------------------------

for _t_name, _t_desc, _t_schema, _t_ro, _t_tags, _t_mod, _t_attr in BUILTIN_TOOL_DEFS:
    register_mcp_tool(
        name=_t_name,
        description=_t_desc,
        input_schema=_t_schema,
        read_only=_t_ro,
        tags=_t_tags,
    )(_make_cell_loader(_t_mod, _t_attr))
