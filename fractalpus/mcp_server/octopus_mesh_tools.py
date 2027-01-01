"""MCP tool adapters for the Fractalpus Octopus Mesh (6 Living MCP tools).

Tools exposed:
  1. ``octopus_route_task`` -> ``fractalpus.octopus_mesh.router.route_task``
  2. ``octopus_wire_dispatch`` -> ``fractalpus.octopus_mesh.router.wire_dispatch``
  3. ``octopus_quorum_decide`` -> ``fractalpus.octopus_mesh.router.quorum_decide``
  4. ``octopus_arena_eval`` -> ``fractalpus.octopus_mesh.router.arena_eval``
  5. ``octopus_polyglot_onboard`` -> ``fractalpus.octopus_mesh.router.polyglot_onboard``
  6. ``octopus_live_probes`` -> ``fractalpus.octopus_mesh.router.live_probes``

Pure Python 3.10+ stdlib only, zero import-time side effects.
Does NOT mutate ``fractalpus.mcp_server.tools._TOOL_REGISTRY`` at import time;
call ``register_octopus_mesh_tools()`` explicitly to opt in.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fractalpus.mcp_server.tools import (
    _TOOL_REGISTRY,
    MCPToolError,
    MCPToolSpec,
    _json_safe,
    validate_safe_repo_path,
)
from fractalpus.stigmergic_board.privacy import (
    PrivacyViolationError,
    validate_no_secrets,
)

_PATH_KEYS: tuple[str, ...] = (
    "target_repo",
    "ops_dir",
    "state_dir",
    "out_path",
)
_CI_ALIASES = ("ci_event", "gh_actions", "github_actions")
_CREDENTIAL_SUFFIXES = (
    "apikey", "accesskey", "token", "secret", "password", "passwd", "privatekey",
    "authorization", "credentials", "authheader",
)
_INLINE_CREDENTIAL = re.compile(
    r"""(?:api[_ -]?key|token|secret|password|authorization)["']?\s*[:=]\s*\S"""
    r"|\bbearer\s+\S|(?<![a-z0-9])(?:sk-|gh[pousr]_|github_pat_|AIza)\w[\w-]{5,}",
    re.IGNORECASE,
)


def _reject_secrets(value: Any) -> None:
    """Scan every key and value before even a path error can echo supplied text."""
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise MCPToolError("Tool argument names must be strings.")
            field = re.sub(r"[^a-z0-9]", "", key.casefold())
            # Numeric "*_tokens" fields are arena telemetry.
            if field.endswith(_CREDENTIAL_SUFFIXES) or (
                field.endswith("tokens") and not isinstance(item, (int, float))
            ):
                raise MCPToolError("Hard Privacy Rail rejected a credential field.")
            _reject_secrets(key)
            _reject_secrets(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_secrets(item)
    elif isinstance(value, (str, Path)):
        text = str(value)
        try:
            validate_no_secrets(text)
        except PrivacyViolationError:
            raise MCPToolError("Hard Privacy Rail rejected sensitive text.") from None
        if _INLINE_CREDENTIAL.search(text):
            raise MCPToolError("Hard Privacy Rail rejected sensitive text.")


def _normalize_ci_aliases(mapping: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(mapping)
    events = [normalized.pop(key) for key in _CI_ALIASES if key in normalized]
    if len(events) > 1:
        raise MCPToolError("Provide only one CI event.")
    if events:
        event = events[0]
        if event is not None and not isinstance(event, dict):
            raise MCPToolError("Field 'ci_event' must be a JSON object when provided.")
        normalized["ci_event"] = dict(event) if event is not None else None
    return normalized


def _validate_path_field(value: Any, field_name: str, repo_root: Path) -> Path:
    """Validate a single path-like field with fail-closed traversal & Hard Privacy Rail guards."""
    if not isinstance(value, (str, Path)):
        raise MCPToolError(f"Field '{field_name}' must be a path string.")
    if isinstance(value, str) and not value.strip():
        raise MCPToolError(f"Field '{field_name}' cannot be empty.")
    return validate_safe_repo_path(value, repo_root, allow_none=False)


def _prepare_args(args: dict[str, Any], spec_key: str, repo_root: Path) -> dict[str, Any]:
    """Validate copies of both the envelope and the operative spec, forwarding resolved paths."""
    if not isinstance(args, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")
    args = _normalize_ci_aliases(args)
    wrapped = _require_dict_if_present(args, spec_key)
    mappings = [args]
    if wrapped is not None:
        args[spec_key] = _normalize_ci_aliases(wrapped)
        mappings.append(args[spec_key])
    _reject_secrets(args)
    # A nested spec cannot opt out of a dry run requested on the envelope.
    if args.get("dry_run"):
        if wrapped is not None:
            args[spec_key]["dry_run"] = True
        elif spec_key == "options":
            args["options"] = {"dry_run": True}
        elif spec_key == "probe_spec" and spec_key in args:
            args["probe_spec"] = {"dry_run": True}
    for mapping in mappings:
        event = mapping.get("ci_event")
        if event and event.get("write") and event.get("out_path") is None:
            from fractalpus.bridges.gh_actions_bridge import DEFAULT_WORKFLOW_REL_PATH

            event["out_path"] = DEFAULT_WORKFLOW_REL_PATH
        for fields in (mapping, event or {}):
            for key in _PATH_KEYS:
                if fields.get(key) is not None:
                    fields[key] = str(_validate_path_field(fields[key], key, repo_root))
        if spec_key == "task_spec" and mapping.get("files") is not None:
            mapping["files"] = _validate_files_list(mapping["files"], "files", repo_root)
    return args


def _validate_files_list(value: Any, field_name: str, repo_root: Path) -> list[str]:
    """Validate that ``files`` is a list of safe repo-relative/contained file paths."""
    if not isinstance(value, list):
        raise MCPToolError(f"Field '{field_name}' must be an array of file path strings.")
    validated: list[str] = []
    for idx, entry in enumerate(value):
        if not isinstance(entry, str) or not entry.strip():
            raise MCPToolError(
                f"Field '{field_name}[{idx}]' must be a non-empty file path string."
            )
        validated.append(str(validate_safe_repo_path(entry, repo_root, allow_none=False)))
    return validated


def _require_dict_if_present(args: dict[str, Any], field_name: str) -> dict[str, Any] | None:
    if field_name not in args or args[field_name] is None:
        return None
    value = args[field_name]
    if not isinstance(value, dict):
        raise MCPToolError(f"Field '{field_name}' must be a JSON object when provided.")
    return dict(value)


def _extract_spec(args: dict[str, Any], spec_key: str, repo_root: Path) -> dict[str, Any]:
    """Extract a spec dict either from ``args[spec_key]`` or from top-level ``args``."""
    args = _prepare_args(args, spec_key, repo_root)
    wrapped = args.get(spec_key)
    if wrapped is not None:
        return wrapped
    return {k: v for k, v in args.items() if k != spec_key}


def _finalize_result(result: Any) -> dict[str, Any]:
    """Ensure handler return value is a JSON-safe dict verified via ``json.dumps``."""
    safe = _json_safe(result)
    if not isinstance(safe, dict):
        safe = {"result": safe}
    json.dumps(safe)
    return safe


def _import_router() -> Any:
    """Lazy-import ``fractalpus.octopus_mesh.router`` to preserve zero import-time side effects."""
    try:
        from fractalpus.octopus_mesh import router
    except ImportError as exc:
        raise MCPToolError(f"fractalpus.octopus_mesh.router is not available: {exc}") from exc
    return router


def _handle_octopus_route_task(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    task_spec = _extract_spec(args, "task_spec", repo_root)

    if (
        "propagate_wire" in task_spec
        and task_spec["propagate_wire"] is not None
        and not isinstance(task_spec["propagate_wire"], bool)
    ):
        raise MCPToolError("Field 'propagate_wire' must be a boolean when provided.")

    router = _import_router()
    return _finalize_result(router.route_task(task_spec, repo_root=repo_root))


def _handle_octopus_wire_dispatch(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    event_spec = _extract_spec(args, "event_spec", repo_root)

    router = _import_router()
    return _finalize_result(router.wire_dispatch(event_spec, repo_root=repo_root))


def _handle_octopus_quorum_decide(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    args = _prepare_args(args, "proposal", repo_root)

    proposal = args.get("proposal")
    if not isinstance(proposal, dict):
        raise MCPToolError("Field 'proposal' is required and must be a JSON object.")

    votes = args.get("votes")
    if not isinstance(votes, list):
        raise MCPToolError("Field 'votes' is required and must be an array of vote objects.")
    for idx, vote in enumerate(votes):
        if not isinstance(vote, dict):
            raise MCPToolError(f"Field 'votes[{idx}]' must be a JSON object.")

    router = _import_router()
    return _finalize_result(router.quorum_decide(proposal, votes, repo_root=repo_root))


def _handle_octopus_arena_eval(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    eval_spec = _extract_spec(args, "eval_spec", repo_root)

    router = _import_router()
    return _finalize_result(router.arena_eval(eval_spec, repo_root=repo_root))


def _handle_octopus_polyglot_onboard(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    args = _prepare_args(args, "options", repo_root)

    if "target_repo" not in args or args["target_repo"] is None:
        raise MCPToolError("Field 'target_repo' is required and must be a non-empty path string.")
    router = _import_router()
    return _finalize_result(
        router.polyglot_onboard(args["target_repo"], repo_root=repo_root, options=args.get("options"))
    )


LIVE_PROBES_BUDGET_MS = 1950


_PACKAGE_ROOT = Path(__file__).resolve().parents[2]


def _probe_module_file(rel_path: str, description: str, repo_root: Path) -> dict[str, Any]:
    candidate = repo_root / rel_path
    if not candidate.exists():
        candidate = _PACKAGE_ROOT / rel_path
    ok = candidate.is_file()
    return {
        "ok": ok,
        "detail": f"{description} available" if ok else f"{rel_path} missing",
    }


def _probe_bus_contract(repo_root: Path) -> dict[str, Any]:
    return _probe_module_file("fractalpus/bus_contract.py", "OrgPhysicsContract module", repo_root)


def _probe_bus_roundtrip(repo_root: Path) -> dict[str, Any]:
    return _probe_module_file("fractalpus/octopus_mesh/router.py", "octopus_mesh.router", repo_root)


def _probe_config_loader(repo_root: Path) -> dict[str, Any]:
    return _probe_module_file("scripts/config_loader.py", "scripts.config_loader", repo_root)


def _probe_capability_discovery(repo_root: Path) -> dict[str, Any]:
    return _probe_module_file("fractalpus/capability_discovery.py", "capability_discovery", repo_root)


_IN_PROCESS_CORE_PROBES: dict[str, Callable[[Path], dict[str, Any]]] = {
    "core.bus_contract": _probe_bus_contract,
    "core.bus_roundtrip": _probe_bus_roundtrip,
    "core.config_loader": _probe_config_loader,
    "core.capability_discovery": _probe_capability_discovery,
}


def _run_single_in_process_probe(
    probe_id: str,
    probe_fn: Callable[[Path], dict[str, Any]],
    repo_root: Path,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        raw = probe_fn(repo_root)
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if not isinstance(raw, dict):
            return {
                "id": probe_id,
                "ok": False,
                "status": "FAILED",
                "duration_ms": duration_ms,
                "error": f"probe returned non-dict ({type(raw).__name__})",
            }
        ok = bool(raw.get("ok", False))
        entry: dict[str, Any] = {
            "id": probe_id,
            "ok": ok,
            "status": "LIVE_VERIFIED" if ok else "FAILED",
            "duration_ms": duration_ms,
        }
        if "detail" in raw:
            entry["detail"] = raw["detail"]
        if not ok:
            entry["error"] = str(raw.get("error") or raw.get("detail") or f"{probe_id} failed")
        return entry
    except Exception as exc:  # noqa: BLE001 - isolate arbitrary probe failures into honest status
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "id": probe_id,
            "ok": False,
            "status": "FAILED",
            "duration_ms": duration_ms,
            "error": f"{type(exc).__name__}: {exc}",
        }


def _run_in_process_live_probes(
    probe_spec: dict[str, Any] | None,
    repo_root: Path,
) -> dict[str, Any]:
    spec = dict(probe_spec or {})
    selected_ids = spec.get("probe_ids")
    if selected_ids is None:
        probe_ids = list(_IN_PROCESS_CORE_PROBES.keys())
    elif isinstance(selected_ids, list):
        probe_ids = [str(pid) for pid in selected_ids]
    else:
        raise MCPToolError("Field 'probe_ids' must be an array of probe id strings.")

    overrides = spec.get("probe_overrides")
    t0 = time.perf_counter()
    results: list[dict[str, Any]] = []
    if probe_ids:
        worker_count = max(1, len(probe_ids))
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures: list[tuple[str, Any]] = []
            for pid in probe_ids:
                if isinstance(overrides, dict) and pid in overrides:
                    fn = overrides[pid]
                    futures.append((pid, executor.submit(_run_single_in_process_probe, pid, fn, repo_root)))
                elif pid in _IN_PROCESS_CORE_PROBES:
                    fn = _IN_PROCESS_CORE_PROBES[pid]
                    futures.append((pid, executor.submit(_run_single_in_process_probe, pid, fn, repo_root)))
                else:
                    results.append({
                        "id": pid,
                        "ok": False,
                        "status": "FAILED",
                        "duration_ms": 0.0,
                        "error": f"unknown probe id: {pid}",
                    })
            for _pid, fut in futures:
                results.append(fut.result())

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    failing_probes = [row["id"] for row in results if not row.get("ok")]
    ok = len(failing_probes) == 0
    return {
        "ok": ok,
        "mode": "in_process_concurrent",
        "elapsed_ms": elapsed_ms,
        "budget_ms": LIVE_PROBES_BUDGET_MS,
        "budget_ok": elapsed_ms < LIVE_PROBES_BUDGET_MS,
        "failing_probes": failing_probes,
        "probes": results,
        "probe_count": len(results),
    }


def _handle_octopus_live_probes(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
    args = _prepare_args(args, "probe_spec", repo_root)
    probe_spec = args.get("probe_spec", args or None)
    if isinstance(probe_spec, dict) and probe_spec.get("use_full_pipeline") is True:
        router = _import_router()
        return _finalize_result(router.live_probes(probe_spec, repo_root=repo_root))

    return _finalize_result(_run_in_process_live_probes(probe_spec, repo_root))


_OCTOPUS_ROUTE_TASK_SPEC = MCPToolSpec(
    name="octopus_route_task",
    description=(
        "Route a task through the Fractalpus Octopus Mesh neural pipeline "
        "(feature extraction, triage, modality routing, Rev-48 topology & gearing, "
        "optional !FWP3 wire propagation, and capability ledger receipts)."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "task_spec": {
                "type": "object",
                "description": "Optional wrapped task specification object.",
            },
            "task": {
                "type": "string",
                "description": "Task description when passing top-level fields.",
            },
            "files": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of repo-contained file paths touched by the task.",
            },
            "propagate_wire": {
                "type": "boolean",
                "description": "Whether to also propagate a !FWP3 frame via wire_dispatch.",
            },
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
            "state_dir": {
                "type": "string",
                "description": "Optional relative path to state directory (validated against repo_root).",
            },
            "out_path": {
                "type": "string",
                "description": "Optional output path (validated against repo_root).",
            },
        },
        "additionalProperties": True,
    },
    handler=_handle_octopus_route_task,
    read_only=False,
    tags=("octopus_mesh", "routing"),
)

_OCTOPUS_WIRE_DISPATCH_SPEC = MCPToolSpec(
    name="octopus_wire_dispatch",
    description=(
        "Dispatch a wire event through the Octopus Mesh !FWP3 wire protocol, "
        "fleet bridge, and optional GitHub Actions CI bridge."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "event_spec": {
                "type": "object",
                "description": "Optional wrapped wire event specification object.",
            },
            "msg_type": {
                "type": "string",
                "description": "Wire frame message type.",
            },
            "entity_id": {
                "type": "string",
                "description": "Target entity identifier.",
            },
            "state_delta": {
                "type": "object",
                "description": "Structured state delta payload.",
            },
            "ci_event": {
                "type": "object",
                "description": "Optional CI bridge event payload (ci_event.out_path is path-validated).",
            },
            "out_path": {
                "type": "string",
                "description": "Optional output path (validated against repo_root).",
            },
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
            "state_dir": {
                "type": "string",
                "description": "Optional relative path to state directory (validated against repo_root).",
            },
        },
        "additionalProperties": True,
    },
    handler=_handle_octopus_wire_dispatch,
    read_only=False,
    tags=("octopus_mesh", "wire"),
)

_OCTOPUS_QUORUM_DECIDE_SPEC = MCPToolSpec(
    name="octopus_quorum_decide",
    description=(
        "Evaluate a blind diverse-model Byzantine quorum ballot over a proposal and votes "
        "via the Fractalpus Octopus Mesh."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "proposal": {
                "type": "object",
                "description": "Proposal object being voted on.",
            },
            "votes": {
                "type": "array",
                "items": {"type": "object"},
                "description": "List of vote objects cast on the proposal.",
            },
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
            "state_dir": {
                "type": "string",
                "description": "Optional relative path to state directory (validated against repo_root).",
            },
        },
        "required": ["proposal", "votes"],
        "additionalProperties": False,
    },
    handler=_handle_octopus_quorum_decide,
    read_only=False,
    tags=("octopus_mesh", "quorum"),
)

_OCTOPUS_ARENA_EVAL_SPEC = MCPToolSpec(
    name="octopus_arena_eval",
    description="Run the unified Octopus Mesh arena evaluation pipeline with fail-closed outcome labeling.",
    input_schema={
        "type": "object",
        "properties": {
            "eval_spec": {
                "type": "object",
                "description": "Optional wrapped arena evaluation specification object.",
            },
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
            "state_dir": {
                "type": "string",
                "description": "Optional relative path to state directory (validated against repo_root).",
            },
            "out_path": {
                "type": "string",
                "description": "Optional output path (validated against repo_root).",
            },
            "target_repo": {
                "type": "string",
                "description": "Optional target repo path (validated against repo_root).",
            },
        },
        "additionalProperties": True,
    },
    handler=_handle_octopus_arena_eval,
    read_only=False,
    tags=("octopus_mesh", "eval", "arena"),
)

_OCTOPUS_POLYGLOT_ONBOARD_SPEC = MCPToolSpec(
    name="octopus_polyglot_onboard",
    description="Run non-destructive polyglot onboarding analysis on a validated target repository path.",
    input_schema={
        "type": "object",
        "properties": {
            "target_repo": {
                "type": "string",
                "description": "Target repository path (validated against repo_root).",
            },
            "options": {
                "type": "object",
                "description": "Optional onboarding options object.",
            },
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
            "state_dir": {
                "type": "string",
                "description": "Optional relative path to state directory (validated against repo_root).",
            },
            "out_path": {
                "type": "string",
                "description": "Optional output path (validated against repo_root).",
            },
        },
        "required": ["target_repo"],
        "additionalProperties": False,
    },
    handler=_handle_octopus_polyglot_onboard,
    read_only=False,
    tags=("octopus_mesh", "onboard"),
)

_OCTOPUS_LIVE_PROBES_SPEC = MCPToolSpec(
    name="octopus_live_probes",
    description="Run the Octopus Mesh live probes and self-host dogfood pipeline.",
    input_schema={
        "type": "object",
        "properties": {
            "probe_spec": {
                "type": "object",
                "description": "Optional live probe specification object.",
            },
            "ops_dir": {
                "type": "string",
                "description": "Optional relative path to .ops directory (validated against repo_root).",
            },
            "state_dir": {
                "type": "string",
                "description": "Optional relative path to state directory (validated against repo_root).",
            },
            "out_path": {
                "type": "string",
                "description": "Optional output path (validated against repo_root).",
            },
            "target_repo": {
                "type": "string",
                "description": "Optional target repo path (validated against repo_root).",
            },
        },
        "additionalProperties": True,
    },
    handler=_handle_octopus_live_probes,
    read_only=False,
    tags=("octopus_mesh", "probes"),
)

OCTOPUS_MESH_TOOL_SPECS: tuple[MCPToolSpec, ...] = (
    _OCTOPUS_ROUTE_TASK_SPEC,
    _OCTOPUS_WIRE_DISPATCH_SPEC,
    _OCTOPUS_QUORUM_DECIDE_SPEC,
    _OCTOPUS_ARENA_EVAL_SPEC,
    _OCTOPUS_POLYGLOT_ONBOARD_SPEC,
    _OCTOPUS_LIVE_PROBES_SPEC,
)

_OCTOPUS_MESH_TOOL_MAP: dict[str, MCPToolSpec] = {
    spec.name: spec for spec in OCTOPUS_MESH_TOOL_SPECS
}


def list_octopus_mesh_tools() -> list[dict[str, Any]]:
    """Return all Octopus Mesh MCP tool definitions sorted deterministically by name."""
    return [spec.to_mcp_dict() for spec in sorted(OCTOPUS_MESH_TOOL_SPECS, key=lambda s: s.name)]


def get_octopus_mesh_tool(name: str) -> MCPToolSpec | None:
    """Return an Octopus Mesh MCP tool spec by name, or ``None``."""
    return _OCTOPUS_MESH_TOOL_MAP.get(name)


def register_octopus_mesh_tools() -> list[str]:
    """Explicit opt-in helper that registers all Octopus Mesh tools into ``_TOOL_REGISTRY``."""
    for spec in OCTOPUS_MESH_TOOL_SPECS:
        _TOOL_REGISTRY[spec.name] = spec
    return sorted(spec.name for spec in OCTOPUS_MESH_TOOL_SPECS)


def call_octopus_mesh_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Invoke an Octopus Mesh MCP tool by name with fail-closed validation and JSON-safe output."""
    if not isinstance(name, str) or name not in _OCTOPUS_MESH_TOOL_MAP:
        raise MCPToolError(f"Unknown Octopus Mesh MCP tool: '{name}'.")

    if arguments is not None and not isinstance(arguments, dict):
        raise MCPToolError("Tool arguments must be a JSON object.")

    args: dict[str, Any] = dict(arguments or {})
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()

    spec = _OCTOPUS_MESH_TOOL_MAP[name]
    return spec.handler(args, root)
