"""Self-discovering SmartScripts Library Hub registry.

Pure Python 3.10+ stdlib, zero external dependencies.

Auto-discovers:
1. Declarative pack manifests under ``smartscripts/packs/**/*.smartscript.json``
   via :func:`fractalpus.smartscripts.pack_loader.discover_declarative_packs`.
2. Drop-in Python handler modules matching
   ``fractalpus/smartscripts/library/*_packs.py`` exposing ``PACK_HANDLERS``
   (and optional ``PACK_METADATA``) with zero hardcoded pack lists.
"""

from __future__ import annotations

import copy
import importlib
import importlib.util
import inspect
import json
import logging
import os
import pkgutil
import re
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.dag import NODE_KIND_ALIASES, DagNode, DagPlan, compile_dag
from fractalpus.smartscripts.dag_executor import HybridDagExecutor
from fractalpus.smartscripts.pack_loader import (
    PACK_MANIFEST_SUFFIX,
    discover_declarative_packs,
    get_packs_dir,
    get_packs_provenance,
)

__all__ = [
    "ALLOWED_MODULE_PREFIX",
    "HYBRID_DAG_PACK_SPECS",
    "discover_library_packs",
    "doctor_library_packs",
    "inspect_library_pack",
    "materialize_library_packs",
    "run_library_pack",
    "validate_entrypoint_allowlist",
]

ALLOWED_MODULE_PREFIX = "fractalpus."
_VALID_MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
_VALID_ATTR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LIBRARY_PACKAGE = "fractalpus.smartscripts.library"
logger = logging.getLogger(__name__)

_HYBRID_NODE_KINDS: frozenset[str] = frozenset(
    {"jev_s1", "embedded_s2", "agentic_explore", "escalate_s2"}
)

HYBRID_DAG_PACK_SPECS: dict[str, dict[str, Any]] = {
    "dev-diff-review": {
        "s0_node_id": "s0_diff_metrics",
        "s1_node_id": "s1_risk_score",
        "s2_node_id": "s2_review_guidance",
        "s1_wire_type": "score",
        "s1_questions": [
            {
                "id": "diff_risk_score",
                "type": "score",
                "instructions": (
                    "Score the regression and merge risk of this diff from 0.0 (safe/trivial) "
                    "to 1.0 (high-risk change requiring deep review)."
                ),
            }
        ],
        "s2_prompt_template": (
            "Synthesize concise diff review guidance for pack `dev-diff-review`.\n"
            "Inputs: {inputs}\n"
            "S0 deterministic output: {s0_diff_metrics}\n"
            "S1 risk score judgment: {s1_risk_score}\n"
            "Provide concrete risk hotspots, verification steps, and review priorities."
        ),
        "s2_system_prompt": "You are a senior code reviewer providing grounded, concise review guidance.",
        "cost_tier": "hybrid_s0_s1_s2",
    },
    "quality-slop-audit": {
        "s0_node_id": "s0_slop_scan",
        "s1_node_id": "s1_slop_triage",
        "s2_node_id": "s2_remediation_plan",
        "s1_wire_type": "choice",
        "s1_questions": [
            {
                "id": "slop_severity",
                "type": "choice",
                "instructions": "Classify the overall anti-slop quality finding severity for these scan results.",
                "criteria": {
                    "clean": "No meaningful slop or hygiene issues detected.",
                    "minor": "Low-impact cleanup items that do not block merge.",
                    "moderate": "Notable boilerplate, dead code, or clarity issues to fix soon.",
                    "severe": "Substantial slop, placeholders, or misleading patterns requiring immediate remediation.",
                },
            }
        ],
        "s2_prompt_template": (
            "Synthesize a concrete anti-slop remediation plan for pack `quality-slop-audit`.\n"
            "Inputs: {inputs}\n"
            "S0 deterministic scan output: {s0_slop_scan}\n"
            "S1 triage classification: {s1_slop_triage}\n"
            "List prioritized remediation actions grounded strictly in the scan evidence."
        ),
        "s2_system_prompt": "You are a strict engineering quality auditor focused on eliminating AI slop.",
        "cost_tier": "hybrid_s0_s1_s2",
    },
    "swarm-wave-readiness": {
        "s0_node_id": "s0_wave_probe",
        "s1_node_id": "s1_readiness_check",
        "s2_node_id": "s2_unblock_plan",
        "s1_wire_type": "noul",
        "s1_questions": [
            {
                "id": "wave_ready_to_launch",
                "type": "noul",
                "instructions": (
                    "Is the swarm wave ready to launch based on the deterministic readiness probe "
                    "(disjoint ownership, clean gates, and no unresolved blockers)?"
                ),
            }
        ],
        "s2_prompt_template": (
            "Synthesize wave readiness status and an unblock plan for pack `swarm-wave-readiness`.\n"
            "Inputs: {inputs}\n"
            "S0 deterministic readiness probe: {s0_wave_probe}\n"
            "S1 readiness judgment: {s1_readiness_check}\n"
            "State whether to proceed or hold and list concrete unblock actions."
        ),
        "s2_system_prompt": "You are an orchestration lead preparing a multi-agent swarm wave.",
        "cost_tier": "hybrid_s0_s1_s2",
    },
}


def _normalize_dag_kind(raw_kind: Any) -> str:
    if not isinstance(raw_kind, str):
        return ""
    k = raw_kind.strip().lower()
    return NODE_KIND_ALIASES.get(k, k)


def _extract_declarative_hybrid_spec(
    pack_id: str,
    manifest: Mapping[str, Any] | None = None,
    stages: Sequence[Any] | None = None,
) -> dict[str, Any] | None:
    """Detect and normalize a declarative S1/S2 hybrid DAG spec from manifest or stages."""
    if isinstance(manifest, Mapping):
        raw_dag = manifest.get("dag")
        if isinstance(raw_dag, Mapping):
            raw_nodes = raw_dag.get("nodes")
            if isinstance(raw_nodes, Sequence) and not isinstance(raw_nodes, (str, bytes)):
                node_kinds = {
                    _normalize_dag_kind(n.get("kind"))
                    for n in raw_nodes
                    if isinstance(n, Mapping)
                }
                if node_kinds & _HYBRID_NODE_KINDS:
                    return {
                        "source": "manifest_dag",
                        "plan_id": str(raw_dag.get("plan_id") or f"catalog:{pack_id}"),
                        "nodes": copy.deepcopy([dict(n) for n in raw_nodes if isinstance(n, Mapping)]),
                        "cost_tier": "hybrid_s0_s1_s2",
                    }

    candidate_stages = stages
    if candidate_stages is None and isinstance(manifest, Mapping):
        raw_stages = manifest.get("stages")
        if isinstance(raw_stages, list):
            candidate_stages = raw_stages

    if isinstance(candidate_stages, Sequence) and not isinstance(candidate_stages, (str, bytes)):
        stage_kinds = {
            _normalize_dag_kind(s.get("kind") or s.get("node_kind"))
            for s in candidate_stages
            if isinstance(s, Mapping)
        }
        if stage_kinds & _HYBRID_NODE_KINDS:
            return {
                "source": "manifest_stages",
                "plan_id": f"catalog:{pack_id}",
                "nodes": copy.deepcopy([dict(s) for s in candidate_stages if isinstance(s, Mapping)]),
                "cost_tier": "hybrid_s0_s1_s2",
            }
    return None


def _resolve_hybrid_dag_spec(
    pack_id: str,
    manifest: Mapping[str, Any] | None = None,
    stages: Sequence[Any] | None = None,
) -> dict[str, Any] | None:
    """Resolve whether a pack runs as a hybrid DAG (manifest-declared or catalog spec)."""
    declarative = _extract_declarative_hybrid_spec(pack_id, manifest=manifest, stages=stages)
    if declarative is not None:
        return declarative
    spec = HYBRID_DAG_PACK_SPECS.get(pack_id)
    if spec is not None:
        out = copy.deepcopy(spec)
        out["source"] = "catalog_spec"
        return out
    return None


def _resolve_execution_mode(
    pack_id: str,
    manifest: Mapping[str, Any] | None = None,
    stages: Sequence[Any] | None = None,
) -> str:
    return "hybrid_dag" if _resolve_hybrid_dag_spec(pack_id, manifest=manifest, stages=stages) is not None else "s0_handler"


def _build_hybrid_stage_preview(
    pack_id: str,
    hybrid_spec: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Build a JSON-serializable preview of planned DAG stages for dry-run."""
    if hybrid_spec.get("source") in ("manifest_dag", "manifest_stages"):
        preview: list[dict[str, Any]] = []
        for idx, raw_node in enumerate(hybrid_spec.get("nodes") or ()):
            if not isinstance(raw_node, Mapping):
                continue
            kind = _normalize_dag_kind(raw_node.get("kind") or raw_node.get("node_kind") or "det")
            cost_tier = (
                "S0/$0"
                if kind == "det"
                else ("S1/Jev" if kind == "jev_s1" else ("S2/LLM" if kind in ("embedded_s2", "escalate_s2", "agentic_explore") else "other"))
            )
            preview.append(
                {
                    "id": str(raw_node.get("id") or f"stage_{idx}"),
                    "kind": kind,
                    "depends_on": list(raw_node.get("depends_on") or ()),
                    "cost_tier": cost_tier,
                }
            )
        return preview

    s0_id = str(hybrid_spec["s0_node_id"])
    s1_id = str(hybrid_spec["s1_node_id"])
    s2_id = str(hybrid_spec["s2_node_id"])
    wire_type = str(hybrid_spec["s1_wire_type"])
    return [
        {
            "id": s0_id,
            "kind": "det",
            "depends_on": [],
            "cost_tier": "S0/$0",
            "stage": "s0",
        },
        {
            "id": s1_id,
            "kind": "jev_s1",
            "depends_on": [s0_id],
            "cost_tier": "S1/Jev",
            "wire_type": wire_type,
            "stage": "s1",
        },
        {
            "id": s2_id,
            "kind": "embedded_s2",
            "depends_on": [s0_id, s1_id],
            "cost_tier": "S2/LLM",
            "stage": "s2",
        },
    ]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_entrypoint_allowlist(entrypoint: str) -> tuple[str, str | None]:
    """Validate an entrypoint string against the strict ``fractalpus.`` allowlist.

    Accepts ``"fractalpus.mod.path:func_name"`` or a bare module path
    ``"fractalpus.mod.path"`` (returning ``(module_path, None)``).

    Raises:
        PermissionError: If the module path does not start with ``fractalpus.``.
        ValueError: If the entrypoint syntax or identifiers are invalid.
    """
    if not isinstance(entrypoint, str) or not entrypoint.strip():
        raise ValueError("Entrypoint must be a non-empty string")
    raw = entrypoint.strip()
    if ":" in raw:
        module_path, attr_name = raw.split(":", 1)
        module_path = module_path.strip()
        attr_name = attr_name.strip()
        if not attr_name or not _VALID_ATTR_RE.match(attr_name):
            raise ValueError(f"Invalid callable attribute name in entrypoint: {entrypoint!r}")
    else:
        module_path, attr_name = raw, None

    if not module_path.startswith(ALLOWED_MODULE_PREFIX):
        raise PermissionError(
            f"Disallowed entrypoint module {module_path!r}: "
            f"must start with {ALLOWED_MODULE_PREFIX!r}"
        )
    if not _VALID_MODULE_RE.match(module_path):
        raise ValueError(f"Invalid module path syntax in entrypoint: {entrypoint!r}")
    return module_path, attr_name


def _resolve_callable_from_entrypoint(
    entrypoint: str,
) -> tuple[Callable[..., Any] | None, str | None, str | None]:
    """Resolve a callable from an entrypoint or nozzle module path.

    Returns ``(callable_or_none, resolved_entrypoint_str, error_message)``.
    """
    try:
        module_path, attr_name = validate_entrypoint_allowlist(entrypoint)
    except (PermissionError, ValueError) as exc:
        return None, None, str(exc)

    try:
        mod = importlib.import_module(module_path)
    except (ImportError, OSError, SyntaxError, ValueError, RuntimeError) as exc:
        return None, None, f"Failed to import {module_path}: {type(exc).__name__}: {exc}"

    if attr_name is not None:
        fn = getattr(mod, attr_name, None)
        if callable(fn):
            return fn, f"{module_path}:{attr_name}", None
        return None, None, f"Attribute {attr_name!r} in {module_path} is missing or not callable"

    for candidate in ("run", "execute", "main"):
        fn = getattr(mod, candidate, None)
        if callable(fn):
            return fn, f"{module_path}:{candidate}", None
    return None, None, f"Module {module_path} has no callable 'run', 'execute', or 'main'"


def _discover_handler_modules(
    library_dir: Path | str | None = None,
) -> tuple[dict[str, tuple[Callable[..., Any], str]], dict[str, dict[str, Any]]]:
    """Scan ``*_packs.py`` modules in the library directory for ``PACK_HANDLERS``.

    Returns ``(handlers_by_id, metadata_by_id)`` where each handler entry is
    ``(callable, "module:func")``.
    """
    handlers: dict[str, tuple[Callable[..., Any], str]] = {}
    metadata: dict[str, dict[str, Any]] = {}

    if library_dir is None:
        from fractalpus.smartscripts.library import (
            dev_packs,
            polyglot_packs,
            quality_packs,
            swarm_packs,
        )

        loaded_modules: set[str] = set()
        for builtin_mod in (dev_packs, polyglot_packs, quality_packs, swarm_packs):
            _extract_module_packs(builtin_mod, builtin_mod.__name__, handlers, metadata)
            loaded_modules.add(builtin_mod.__name__)

        lib_path = Path(__file__).resolve().parent
        module_names: list[str] = []
        for mod_info in pkgutil.iter_modules([str(lib_path)]):
            if mod_info.name.endswith("_packs") and not mod_info.name.startswith("_"):
                full_name = f"{_LIBRARY_PACKAGE}.{mod_info.name}"
                if full_name not in loaded_modules:
                    module_names.append(full_name)
        for full_name in sorted(module_names):
            try:
                mod = importlib.import_module(full_name)
            except (ImportError, OSError, SyntaxError, ValueError, RuntimeError) as exc:
                logger.warning("Skipping library pack module %s: %s", full_name, exc)
                continue
            _extract_module_packs(mod, full_name, handlers, metadata)
        return handlers, metadata

    scan_dir = Path(library_dir).resolve()
    if not scan_dir.is_dir():
        return handlers, metadata

    for py_file in sorted(scan_dir.glob("*_packs.py")):
        if py_file.name.startswith("_") or not py_file.is_file():
            continue
        mod_name = f"{_LIBRARY_PACKAGE}._dynamic_{py_file.stem}"
        try:
            spec = importlib.util.spec_from_file_location(mod_name, py_file)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except (ImportError, OSError, SyntaxError, ValueError, RuntimeError) as exc:
            logger.warning("Skipping dynamic pack module %s: %s", py_file, exc)
            continue
        _extract_module_packs(mod, mod_name, handlers, metadata)
    return handlers, metadata


def _extract_module_packs(
    mod: Any,
    module_name: str,
    handlers: dict[str, tuple[Callable[..., Any], str]],
    metadata: dict[str, dict[str, Any]],
) -> None:
    raw_handlers = getattr(mod, "PACK_HANDLERS", None)
    if isinstance(raw_handlers, Mapping):
        for pack_id, fn in raw_handlers.items():
            if isinstance(pack_id, str) and pack_id.strip() and callable(fn):
                fn_name = getattr(fn, "__name__", "handler")
                handlers[pack_id.strip()] = (fn, f"{module_name}:{fn_name}")
    raw_meta = getattr(mod, "PACK_METADATA", None)
    if isinstance(raw_meta, Mapping):
        for pack_id, meta in raw_meta.items():
            if isinstance(pack_id, str) and pack_id.strip() and isinstance(meta, Mapping):
                metadata[pack_id.strip()] = copy.deepcopy(dict(meta))


def _normalize_input_schema(raw_schema: Any) -> list[dict[str, Any]]:
    """Normalize list-style or JSON-Schema-style ``input_schema`` to a list of dicts."""
    if isinstance(raw_schema, list):
        normalized: list[dict[str, Any]] = []
        for item in raw_schema:
            if not isinstance(item, Mapping):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            param_type = str(item.get("param_type") or item.get("type") or "str").strip().lower()
            entry: dict[str, Any] = {
                "name": name,
                "type": param_type,
                "required": bool(item.get("required", False)),
            }
            if "default" in item:
                entry["default"] = copy.deepcopy(item["default"])
            if item.get("description"):
                entry["description"] = str(item["description"])
            normalized.append(entry)
        return normalized

    if isinstance(raw_schema, Mapping):
        props = raw_schema.get("properties")
        req_set = set(raw_schema.get("required") or []) if isinstance(raw_schema.get("required"), list) else set()
        if isinstance(props, Mapping):
            normalized = []
            for name, spec in props.items():
                if not isinstance(name, str) or not name.strip():
                    continue
                spec_map = spec if isinstance(spec, Mapping) else {}
                param_type = str(spec_map.get("type") or spec_map.get("param_type") or "str").strip().lower()
                entry = {
                    "name": name.strip(),
                    "type": param_type,
                    "required": name in req_set or bool(spec_map.get("required", False)),
                }
                if "default" in spec_map:
                    entry["default"] = copy.deepcopy(spec_map["default"])
                if spec_map.get("description"):
                    entry["description"] = str(spec_map["description"])
                normalized.append(entry)
            return normalized
    return []


def _infer_category(manifest: Mapping[str, Any], manifest_path: Path | None, base_dir: Path | None) -> str:
    raw_cat = manifest.get("category")
    if isinstance(raw_cat, str) and raw_cat.strip():
        return raw_cat.strip().lower()
    if manifest_path is not None and base_dir is not None:
        try:
            rel = manifest_path.resolve().relative_to(base_dir.resolve())
            if len(rel.parts) > 1:
                return rel.parts[0].strip().lower()
        except ValueError:
            pass
    raw_stack = manifest.get("stack")
    if isinstance(raw_stack, str) and raw_stack.strip():
        return "stack"
    return "general"


def _infer_cost_tier(manifest: Mapping[str, Any]) -> str:
    explicit = manifest.get("cost_tier")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    if manifest.get("uses_jev") is True:
        return "S1/Jev"
    runtime = manifest.get("runtime")
    if isinstance(runtime, Mapping) and runtime.get("provider"):
        return "S2/LLM"
    return "$0"


def _infer_mutating(manifest: Mapping[str, Any]) -> bool:
    if "mutating" in manifest:
        return bool(manifest["mutating"])
    if "mutates_when_apply" in manifest:
        return bool(manifest["mutates_when_apply"])
    return False


def _infer_tags(manifest: Mapping[str, Any], category: str) -> list[str]:
    tags: set[str] = set()
    if category:
        tags.add(category.lower())
    raw_tags = manifest.get("tags")
    if isinstance(raw_tags, list):
        for t in raw_tags:
            if isinstance(t, str) and t.strip():
                tags.add(t.strip().lower())
    raw_stack = manifest.get("stack")
    if isinstance(raw_stack, str) and raw_stack.strip():
        tags.add(raw_stack.strip().lower())
    return sorted(tags)


def _infer_entrypoint(
    manifest: Mapping[str, Any],
    pack_id: str,
    handlers: Mapping[str, tuple[Callable[..., Any], str]],
) -> str | None:
    raw_ep = manifest.get("entrypoint")
    if isinstance(raw_ep, str) and raw_ep.strip():
        return raw_ep.strip()
    raw_nozzle = manifest.get("nozzle_module")
    if isinstance(raw_nozzle, str) and raw_nozzle.strip():
        return raw_nozzle.strip()
    if pack_id in handlers:
        return handlers[pack_id][1]
    return None


def _check_callable_availability(
    pack_id: str,
    entrypoint: str | None,
    handlers: Mapping[str, tuple[Callable[..., Any], str]],
) -> tuple[bool, str | None, str | None]:
    if pack_id in handlers:
        _, ep_str = handlers[pack_id]
        return True, ep_str, None
    if entrypoint:
        fn, resolved, err = _resolve_callable_from_entrypoint(entrypoint)
        return (fn is not None), resolved, err
    return False, None, None


def _normalize_pack_entry(
    pack_id: str,
    manifest: Mapping[str, Any],
    manifest_path: Path | None,
    base_dir: Path | None,
    handlers: Mapping[str, tuple[Callable[..., Any], str]],
) -> dict[str, Any]:
    name = str(manifest.get("name") or manifest.get("workflow_name") or pack_id).strip()
    category = _infer_category(manifest, manifest_path, base_dir)
    description = str(manifest.get("description") or "").strip()
    mutating = _infer_mutating(manifest)
    tags = _infer_tags(manifest, category)
    entrypoint = _infer_entrypoint(manifest, pack_id, handlers)
    input_schema = _normalize_input_schema(manifest.get("input_schema"))
    raw_stages = manifest.get("stages") if isinstance(manifest.get("stages"), list) else manifest.get("steps")
    stages = copy.deepcopy(raw_stages) if isinstance(raw_stages, list) else []
    hybrid_spec = _resolve_hybrid_dag_spec(pack_id, manifest=manifest, stages=stages)
    execution_mode = "hybrid_dag" if hybrid_spec is not None else "s0_handler"
    cost_tier = "hybrid_s0_s1_s2" if hybrid_spec is not None else _infer_cost_tier(manifest)
    callable_available, _, _ = _check_callable_availability(pack_id, entrypoint, handlers)

    entry: dict[str, Any] = {
        "id": pack_id,
        "name": name,
        "category": category,
        "description": description,
        "cost_tier": cost_tier,
        "execution_mode": execution_mode,
        "mutating": mutating,
        "tags": tags,
        "entrypoint": entrypoint,
        "input_schema": input_schema,
        "stages": stages,
        "manifest_path": str(manifest_path) if manifest_path is not None else None,
        "callable_available": callable_available,
    }
    if isinstance(manifest.get("dag"), Mapping):
        entry["dag"] = copy.deepcopy(dict(manifest["dag"]))
    return entry


def _scan_manifest_files(packs_dir: Path | str | None = None) -> tuple[dict[str, Path], Path | None]:
    if packs_dir is None:
        try:
            base = get_packs_dir()
            discovered = discover_declarative_packs()
            return discovered, base
        except FileNotFoundError:
            return {}, None
    base = Path(packs_dir).resolve()
    if not base.is_dir():
        return {}, base
    discovered = {}
    for path in sorted(base.rglob(f"*{PACK_MANIFEST_SUFFIX}")):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Skipping unreadable pack manifest %s: %s", path, exc)
            continue
        if not isinstance(data, dict):
            continue
        raw_id = data.get("id") or data.get("skill_id")
        if isinstance(raw_id, str) and raw_id.strip():
            pid = raw_id.strip()
        else:
            pid = path.name[: -len(PACK_MANIFEST_SUFFIX)]
        discovered[pid] = path
    return discovered, base


def discover_library_packs(
    category: str | None = None,
    tag: str | None = None,
    query: str | None = None,
    *,
    packs_dir: Path | str | None = None,
    library_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Dynamically discover and normalize all SmartScript library packs.

    Combines declarative ``*.smartscript.json`` manifests with drop-in
    ``fractalpus/smartscripts/library/*_packs.py`` handler modules.
    """
    manifest_paths, base_dir = _scan_manifest_files(packs_dir=packs_dir)
    handlers, handler_meta = _discover_handler_modules(library_dir=library_dir)

    records_by_id: dict[str, dict[str, Any]] = {}

    for pack_id, path in manifest_paths.items():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Skipping invalid pack manifest %s: %s", path, exc)
            continue
        if not isinstance(raw, dict):
            continue
        merged = dict(raw)
        if pack_id in handler_meta:
            for k, v in handler_meta[pack_id].items():
                merged.setdefault(k, v)
        records_by_id[pack_id] = _normalize_pack_entry(pack_id, merged, path, base_dir, handlers)

    for pack_id in sorted(set(handlers.keys()) | set(handler_meta.keys())):
        if pack_id in records_by_id:
            continue
        meta = dict(handler_meta.get(pack_id) or {})
        meta.setdefault("id", pack_id)
        records_by_id[pack_id] = _normalize_pack_entry(pack_id, meta, None, base_dir, handlers)

    results = list(records_by_id.values())

    if category is not None and category.strip():
        cat_norm = category.strip().lower()
        results = [r for r in results if r["category"].lower() == cat_norm]

    if tag is not None and tag.strip():
        tag_norm = tag.strip().lower()
        results = [r for r in results if tag_norm in [t.lower() for t in r["tags"]]]

    if query is not None and query.strip():
        q = query.strip().lower()
        filtered: list[dict[str, Any]] = []
        for r in results:
            haystack = " ".join(
                [
                    r["id"],
                    r["name"],
                    r["category"],
                    r["description"],
                    " ".join(r["tags"]),
                ]
            ).lower()
            if q in haystack:
                filtered.append(r)
        results = filtered

    results.sort(key=lambda r: (r["category"], r["id"]))
    return results


def _build_example_cli(pack_id: str, input_schema: Sequence[Mapping[str, Any]]) -> str:
    parts = ["fractalpus", "catalog", "run", pack_id]
    for spec in input_schema:
        if spec.get("required"):
            name = spec["name"]
            default = spec.get("default")
            val = str(default) if default is not None else f"<{name}>"
            parts.extend(["--input", f"{name}={val}"])
    parts.append("--dry-run")
    return " ".join(parts)


def inspect_library_pack(
    pack_id: str,
    *,
    packs_dir: Path | str | None = None,
    library_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Return full structured metadata, schema, example CLI, and live resolution status."""
    packs = discover_library_packs(packs_dir=packs_dir, library_dir=library_dir)
    match = next((p for p in packs if p["id"] == pack_id), None)
    if match is None:
        raise KeyError(f"Unknown SmartScript library pack: {pack_id!r}")

    handlers, _ = _discover_handler_modules(library_dir=library_dir)
    callable_ok, resolved_ep, res_err = _check_callable_availability(
        pack_id,
        match.get("entrypoint"),
        handlers,
    )

    spec = copy.deepcopy(match)
    hybrid_spec = _resolve_hybrid_dag_spec(
        pack_id,
        manifest=spec,
        stages=spec.get("stages"),
    )
    spec["execution_mode"] = "hybrid_dag" if hybrid_spec is not None else "s0_handler"
    if hybrid_spec is not None:
        spec["cost_tier"] = "hybrid_s0_s1_s2"
        spec["dag_plan_preview"] = _build_hybrid_stage_preview(pack_id, hybrid_spec)
    spec["callable_available"] = callable_ok
    spec["resolved_entrypoint"] = resolved_ep
    spec["resolution_error"] = res_err
    spec["example_cli"] = _build_example_cli(pack_id, spec["input_schema"])
    return spec


def _coerce_and_validate_inputs(
    input_schema: Sequence[Mapping[str, Any]],
    raw_inputs: Mapping[str, Any] | None,
) -> dict[str, Any]:
    provided = dict(raw_inputs or {})
    validated: dict[str, Any] = dict(provided)

    type_map: dict[str, tuple[type, ...]] = {
        "str": (str,),
        "string": (str,),
        "int": (int,),
        "integer": (int,),
        "float": (int, float),
        "number": (int, float),
        "bool": (bool,),
        "boolean": (bool,),
        "list": (list,),
        "array": (list,),
        "dict": (dict,),
        "object": (dict,),
    }

    for spec in input_schema:
        name = str(spec["name"])
        required = bool(spec.get("required", False))
        expected_type = str(spec.get("type") or "str").lower()

        if name not in validated:
            if "default" in spec:
                validated[name] = copy.deepcopy(spec["default"])
                continue
            if required:
                raise ValueError(f"Missing required input {name!r}")
            continue

        val = validated[name]
        allowed_types = type_map.get(expected_type)
        if allowed_types is not None:
            # In Python bool is a subclass of int; reject bool for int/float fields.
            if expected_type in ("int", "integer", "float", "number") and isinstance(val, bool):
                raise TypeError(f"Input {name!r} expected {expected_type}, got bool")
            if not isinstance(val, allowed_types):
                raise TypeError(
                    f"Input {name!r} expected {expected_type}, got {type(val).__name__}"
                )
    return validated


def _invoke_handler(
    fn: Callable[..., Any],
    *,
    repo_root: str,
    inputs: dict[str, Any],
    dry_run: bool,
) -> Any:
    sig = inspect.signature(fn)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())

    kwargs: dict[str, Any] = {}
    if "repo_root" in params or has_var_kw:
        kwargs["repo_root"] = repo_root
    if "inputs" in params or has_var_kw:
        kwargs["inputs"] = inputs
    if "dry_run" in params or has_var_kw:
        kwargs["dry_run"] = dry_run

    if kwargs:
        return fn(**kwargs)
    if len(params) == 1:
        return fn(inputs)
    return fn()


def _build_hybrid_dag_plan(
    pack_id: str,
    hybrid_spec: Mapping[str, Any],
    *,
    s0_callable_name: str,
    inputs: Mapping[str, Any],
    repo_root: str,
) -> tuple[DagPlan, str, str | None, str | None]:
    """Construct a validated ``smartscript.v2`` DagPlan for a hybrid library pack.

    Returns ``(plan, s0_node_id, s1_node_id, s2_node_id)``.
    """
    source = hybrid_spec.get("source")
    if source in ("manifest_dag", "manifest_stages"):
        raw_nodes = hybrid_spec.get("nodes") or ()
        nodes: list[DagNode] = []
        s0_id = ""
        s1_id: str | None = None
        s2_id: str | None = None
        prev_id: str | None = None
        for idx, raw_node in enumerate(raw_nodes):
            if not isinstance(raw_node, Mapping):
                continue
            nid = str(raw_node.get("id") or f"stage_{idx}")
            kind = _normalize_dag_kind(raw_node.get("kind") or raw_node.get("node_kind") or "det")
            deps = tuple(str(d) for d in (raw_node.get("depends_on") or ()))
            if not deps and prev_id is not None and source == "manifest_stages":
                deps = (prev_id,)
            node_spec = copy.deepcopy(dict(raw_node.get("spec") or {}))
            if kind == "det":
                if not s0_id:
                    s0_id = nid
                if not any(node_spec.get(k) for k in ("callable", "command", "ref")):
                    node_spec["callable"] = str(raw_node.get("callable") or s0_callable_name)
            elif kind == "jev_s1":
                if s1_id is None:
                    s1_id = nid
                wire_type = str(raw_node.get("wire_type") or node_spec.get("wire_type") or "noul")
                node_spec.setdefault("wire_type", wire_type)
                node_spec.setdefault(
                    "questions",
                    raw_node.get("questions")
                    or [
                        {
                            "id": f"{nid}_q",
                            "type": wire_type,
                            "instructions": str(
                                raw_node.get("instructions")
                                or f"Evaluate {pack_id} stage {nid} based on inputs."
                            ),
                        }
                    ],
                )
                node_spec.setdefault("state", {"pack_id": pack_id, "inputs": dict(inputs), "repo_root": repo_root})
            elif kind == "embedded_s2":
                if s2_id is None:
                    s2_id = nid
                template = (
                    raw_node.get("prompt_template")
                    or raw_node.get("prompt")
                    or node_spec.get("prompt_template")
                    or node_spec.get("prompt")
                    or f"Synthesize results for {pack_id} stage {nid}. Inputs: {{inputs}}"
                )
                node_spec["prompt_template"] = str(template)
            nodes.append(DagNode(id=nid, kind=kind, depends_on=deps, spec=node_spec))
            prev_id = nid
        if not s0_id:
            s0_id = nodes[0].id if nodes else f"{pack_id}_s0"
        plan = compile_dag(
            plan_id=str(hybrid_spec.get("plan_id") or f"catalog:{pack_id}"),
            nodes=tuple(nodes),
            metadata={"pack_id": pack_id, "execution_mode": "hybrid_dag"},
        )
        return plan, s0_id, s1_id, s2_id

    s0_id = str(hybrid_spec["s0_node_id"])
    s1_id = str(hybrid_spec["s1_node_id"])
    s2_id = str(hybrid_spec["s2_node_id"])
    wire_type = str(hybrid_spec["s1_wire_type"])
    questions = copy.deepcopy(list(hybrid_spec["s1_questions"]))
    prompt_template = str(hybrid_spec["s2_prompt_template"])
    system_prompt = hybrid_spec.get("s2_system_prompt")

    s0_node = DagNode(
        id=s0_id,
        kind="det",
        depends_on=(),
        spec={"callable": s0_callable_name, "effect_class": "pure", "idempotent": True},
    )
    s1_node = DagNode(
        id=s1_id,
        kind="jev_s1",
        depends_on=(s0_id,),
        spec={
            "wire_type": wire_type,
            "questions": questions,
            "state": {"pack_id": pack_id, "inputs": dict(inputs), "repo_root": repo_root},
        },
    )
    s2_spec: dict[str, Any] = {
        "prompt_template": prompt_template,
        "output_schema": "text",
    }
    if system_prompt:
        s2_spec["system_prompt"] = str(system_prompt)
    s2_node = DagNode(
        id=s2_id,
        kind="embedded_s2",
        depends_on=(s0_id, s1_id),
        spec=s2_spec,
    )
    plan = compile_dag(
        plan_id=f"catalog:{pack_id}",
        nodes=(s0_node, s1_node, s2_node),
        metadata={"pack_id": pack_id, "execution_mode": "hybrid_dag"},
    )
    return plan, s0_id, s1_id, s2_id


def _load_secrets_json_has_key(*key_names: str) -> bool:
    secrets_path = Path.home() / ".fractalpus" / "secrets.json"
    if not secrets_path.is_file():
        return False
    try:
        data = json.loads(secrets_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return False
    if not isinstance(data, Mapping):
        return False
    for name in key_names:
        val = data.get(name)
        if isinstance(val, str) and val.strip():
            return True
    return False


def _has_jev_api_key() -> bool:
    if (os.environ.get("TYPESAFE_API_KEY") or "").strip() or (
        os.environ.get("JEV_API_KEY") or ""
    ).strip():
        return True
    return _load_secrets_json_has_key(
        "TYPESAFE_API_KEY",
        "JEV_API_KEY",
        "typesafe_api_key",
        "jev_api_key",
    )


def _has_openrouter_api_key() -> bool:
    if (os.environ.get("OPENROUTER_API_KEY") or "").strip():
        return True
    return _load_secrets_json_has_key("OPENROUTER_API_KEY", "openrouter_api_key")


def run_library_pack(
    pack_id: str,
    *,
    repo_root: str | Path = ".",
    inputs: Mapping[str, Any] | None = None,
    dry_run: bool = False,
    packs_dir: Path | str | None = None,
    library_dir: Path | str | None = None,
    ask_pack_fn: Callable[..., Any] | None = None,
    embedded_s2_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute (or dry-run preview) a discovered library pack and return a receipt."""
    t0 = time.perf_counter()
    spec = inspect_library_pack(pack_id, packs_dir=packs_dir, library_dir=library_dir)
    validated_inputs = _coerce_and_validate_inputs(spec["input_schema"], inputs)
    resolved_repo = str(Path(repo_root).resolve())
    hybrid_spec = _resolve_hybrid_dag_spec(
        pack_id,
        manifest=spec,
        stages=spec.get("stages"),
    )
    execution_mode = "hybrid_dag" if hybrid_spec is not None else "s0_handler"

    handlers, _ = _discover_handler_modules(library_dir=library_dir)
    handler_fn: Callable[..., Any] | None = None
    resolved_ep: str | None = None

    if pack_id in handlers:
        handler_fn, resolved_ep = handlers[pack_id]
    elif spec.get("entrypoint"):
        # Security allowlist enforced unconditionally before any import.
        validate_entrypoint_allowlist(str(spec["entrypoint"]))
        fn, ep_str, err = _resolve_callable_from_entrypoint(str(spec["entrypoint"]))
        if fn is None:
            if not dry_run:
                raise RuntimeError(err or f"Unable to resolve entrypoint for {pack_id!r}")
            resolved_ep = str(spec["entrypoint"])
        else:
            handler_fn = fn
            resolved_ep = ep_str

    if dry_run:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        dag_plan_preview = (
            _build_hybrid_stage_preview(pack_id, hybrid_spec)
            if hybrid_spec is not None
            else None
        )
        summary = f"[dry-run] {pack_id} ({spec['category']}) ready via {resolved_ep or 'manifest-only'}"
        if execution_mode == "hybrid_dag":
            summary = f"[dry-run] {pack_id} ({spec['category']}) hybrid DAG ({len(dag_plan_preview or [])} stages)"
        markdown = (
            f"### SmartScript Dry-Run: `{pack_id}`\n"
            f"- **Category:** {spec['category']}\n"
            f"- **Execution Mode:** `{execution_mode}`\n"
            f"- **Entrypoint:** `{resolved_ep or 'none'}`\n"
            f"- **Repo Root:** `{resolved_repo}`\n"
            f"- **Validated Inputs:** `{json.dumps(validated_inputs, sort_keys=True)}`\n"
        )
        res_body: dict[str, Any] = {
            "would_run": resolved_ep,
            "repo_root": resolved_repo,
            "validated_inputs": validated_inputs,
        }
        if dag_plan_preview is not None:
            res_body["dag_plan_preview"] = dag_plan_preview
        return {
            "ok": True,
            "pack_id": pack_id,
            "category": spec["category"],
            "execution_mode": execution_mode,
            "elapsed_ms": elapsed_ms,
            "summary": summary,
            "markdown": markdown,
            "result": res_body,
            "dry_run": True,
            "dag_plan_preview": dag_plan_preview,
            "dag_receipt": None,
            "fallbacks": [],
        }

    if handler_fn is None:
        raise RuntimeError(
            f"Pack {pack_id!r} has no executable Python entrypoint or PACK_HANDLERS binding"
        )

    if hybrid_spec is not None:
        s0_callable_name = f"pack_s0:{pack_id}"
        s0_captured: dict[str, Any] = {}

        def _s0_fn(_ctx: Mapping[str, Any]) -> Any:
            raw = _invoke_handler(
                handler_fn,
                repo_root=resolved_repo,
                inputs=validated_inputs,
                dry_run=False,
            )
            s0_captured["raw"] = raw
            return raw

        plan, s0_node_id, s1_node_id, s2_node_id = _build_hybrid_dag_plan(
            pack_id,
            hybrid_spec,
            s0_callable_name=s0_callable_name,
            inputs=validated_inputs,
            repo_root=resolved_repo,
        )

        fallbacks: list[dict[str, Any]] = []

        # Effective S1 ask_pack_fn with honest offline fallback.
        if ask_pack_fn is not None:
            def _effective_ask_pack(state: Any, questions: Any, **kwargs: Any) -> Any:
                try:
                    resp = ask_pack_fn(state, questions, **kwargs)
                except Exception as exc:  # noqa: BLE001 - isolate user-supplied S1 callback boundary
                    fb = {
                        "stage": "s1",
                        "node_id": s1_node_id,
                        "status": "offline_fallback",
                        "live_called": False,
                        "reason": f"{type(exc).__name__}: {exc}",
                    }
                    fallbacks.append(fb)
                    return {
                        "status": "offline_fallback",
                        "live_called": False,
                        "answer": None,
                        "reason": fb["reason"],
                        "input_tokens": 0,
                        "output_tokens": 0,
                    }
                if isinstance(resp, Mapping) and str(resp.get("status", "")).lower() in (
                    "offline_fallback",
                    "unconfigured",
                    "error",
                ):
                    fallbacks.append(
                        {
                            "stage": "s1",
                            "node_id": s1_node_id,
                            "status": "offline_fallback",
                            "live_called": bool(resp.get("live_called", False)),
                            "reason": str(resp.get("reason") or resp.get("error") or resp.get("status")),
                        }
                    )
                return resp

            effective_ask_pack_fn: Callable[..., Any] | None = _effective_ask_pack
        elif not _has_jev_api_key():
            def _offline_ask_pack(_state: Any, _questions: Any, **_kwargs: Any) -> dict[str, Any]:
                reason = "TYPESAFE_API_KEY/JEV_API_KEY not configured"
                fallbacks.append(
                    {
                        "stage": "s1",
                        "node_id": s1_node_id,
                        "status": "offline_fallback",
                        "live_called": False,
                        "reason": reason,
                    }
                )
                return {
                    "status": "offline_fallback",
                    "live_called": False,
                    "answer": None,
                    "reason": reason,
                    "input_tokens": 0,
                    "output_tokens": 0,
                }

            effective_ask_pack_fn = _offline_ask_pack
        else:
            effective_ask_pack_fn = None

        # Effective S2 embedded_s2_fn with honest offline fallback.
        if embedded_s2_fn is not None:
            def _effective_embedded_s2(**kwargs: Any) -> dict[str, Any]:
                try:
                    resp = dict(embedded_s2_fn(**kwargs))
                except Exception as exc:  # noqa: BLE001 - isolate user-supplied S2 callback boundary
                    fb = {
                        "stage": "s2",
                        "node_id": s2_node_id,
                        "status": "offline_fallback",
                        "live_called": False,
                        "reason": f"{type(exc).__name__}: {exc}",
                    }
                    fallbacks.append(fb)
                    return {
                        "status": "unconfigured",
                        "live_called": False,
                        "reason": fb["reason"],
                    }
                status_val = str(resp.get("status", "ok")).lower()
                if status_val in ("offline_fallback", "unconfigured", "error"):
                    fallbacks.append(
                        {
                            "stage": "s2",
                            "node_id": s2_node_id,
                            "status": "offline_fallback",
                            "live_called": bool(resp.get("live_called", False)),
                            "reason": str(resp.get("reason") or resp.get("error") or status_val),
                        }
                    )
                    if status_val == "offline_fallback":
                        resp = dict(resp)
                        resp["status"] = "unconfigured"
                return resp

            effective_embedded_s2_fn: Callable[..., dict[str, Any]] | None = _effective_embedded_s2
        elif not _has_openrouter_api_key():
            def _offline_embedded_s2(**_kwargs: Any) -> dict[str, Any]:
                reason = "OPENROUTER_API_KEY not configured"
                fallbacks.append(
                    {
                        "stage": "s2",
                        "node_id": s2_node_id,
                        "status": "offline_fallback",
                        "live_called": False,
                        "reason": reason,
                    }
                )
                return {
                    "status": "unconfigured",
                    "live_called": False,
                    "reason": reason,
                }

            effective_embedded_s2_fn = _offline_embedded_s2
        else:
            effective_embedded_s2_fn = None

        executor = HybridDagExecutor(
            callables={s0_callable_name: _s0_fn},
            ask_pack_fn=effective_ask_pack_fn,
            embedded_s2_fn=effective_embedded_s2_fn,
            repo_root=resolved_repo,
            dry_run=False,
            record_trajectories=False,
            enable_frontier_verification=False,
            enable_causal_blame=False,
            required_commands=(),
            worktree_path=None,
        )
        dag_receipt_obj = executor.execute(
            plan,
            context={
                "pack_id": pack_id,
                "inputs": validated_inputs,
                "repo_root": resolved_repo,
                "state": {"pack_id": pack_id, "inputs": validated_inputs, "repo_root": resolved_repo},
            },
        )
        raw_receipt = dag_receipt_obj.to_dict()
        node_receipts = raw_receipt.get("node_receipts") or []

        # Capture any unconfigured/error live fallback from executor (e.g. missing adapter or HTTP failure).
        recorded_fb_nodes = {fb.get("node_id") for fb in fallbacks}
        for nr in node_receipts:
            nid = nr.get("node_id")
            nkind = nr.get("node_kind")
            nstatus = nr.get("status")
            if nkind in ("jev_s1", "embedded_s2") and nstatus in ("skipped_unconfigured", "error", "escalated") and nid not in recorded_fb_nodes:
                if nkind == "jev_s1" and nr.get("error"):
                    err_text = str(nr.get("error"))
                    err_low = err_text.lower()
                    is_unconfigured = (
                        "unavailable" in err_low
                        or "not configured" in err_low
                        or "missing" in err_low
                    )
                    s1_live_called = bool(effective_ask_pack_fn is None and not is_unconfigured)
                    fallbacks.append(
                        {
                            "stage": "s1",
                            "node_id": nid,
                            "status": "offline_fallback",
                            "live_called": s1_live_called,
                            "reason": err_text,
                        }
                    )
                    recorded_fb_nodes.add(nid)
                elif nkind == "embedded_s2" and nstatus in ("skipped_unconfigured", "error"):
                    fallbacks.append(
                        {
                            "stage": "s2",
                            "node_id": nid,
                            "status": "offline_fallback",
                            "live_called": bool(
                                effective_embedded_s2_fn is None and nstatus == "error"
                            ),
                            "reason": str(nr.get("error") or nstatus),
                        }
                    )
                    recorded_fb_nodes.add(nid)

        # Honesty invariant: normalize offline S1 node receipts and never count
        # non-live S1 offline fallbacks as hosted Jev calls.
        non_live_s1_reasons: dict[Any, str] = {
            fb.get("node_id"): str(fb.get("reason") or "offline_fallback")
            for fb in fallbacks
            if fb.get("stage") == "s1" and not fb.get("live_called", False)
        }
        normalized_node_receipts: list[dict[str, Any]] = []
        for nr in node_receipts:
            entry = dict(nr)
            if entry.get("node_id") in non_live_s1_reasons:
                entry["status"] = "offline_fallback"
                entry["jev_model_id"] = None
                entry["live_called"] = False
                entry["error"] = non_live_s1_reasons[entry.get("node_id")]
            normalized_node_receipts.append(entry)

        adjusted_hosted_jev_calls = max(
            0,
            int(raw_receipt.get("hosted_jev_calls", 0) or 0) - len(non_live_s1_reasons),
        )

        dag_receipt_summary: dict[str, Any] = {
            "plan_id": raw_receipt.get("plan_id"),
            "plan_hash": raw_receipt.get("plan_hash"),
            "status": raw_receipt.get("status"),
            "wave_count": raw_receipt.get("wave_count"),
            "node_receipts": normalized_node_receipts,
            "backend": raw_receipt.get("backend"),
            "stages_executed": [str(nr.get("node_id")) for nr in normalized_node_receipts],
            "offline_fallbacks": list(fallbacks),
            "hosted_jev_calls": adjusted_hosted_jev_calls,
            "total_estimated_cost_usd": raw_receipt.get("total_estimated_cost_usd", 0.0),
        }

        s0_receipt = next((nr for nr in node_receipts if nr.get("node_id") == s0_node_id), None)
        s0_exec_ok = s0_receipt is not None and s0_receipt.get("status") == "ok"
        raw_result = s0_captured.get("raw") if "raw" in s0_captured else (s0_receipt.get("output") if s0_receipt else None)

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if isinstance(raw_result, Mapping):
            ok = bool(s0_exec_ok and raw_result.get("ok", True))
            summary = str(raw_result.get("summary") or f"Executed {pack_id} (ok={ok})")
            markdown = str(raw_result.get("markdown") or f"### `{pack_id}`\n\n{summary}\n")
            result_payload: Any = dict(raw_result)
        else:
            ok = bool(s0_exec_ok)
            summary = f"Executed {pack_id} (ok={ok})"
            markdown = f"### `{pack_id}`\n\n{summary}\n"
            result_payload = raw_result

        return {
            "ok": ok,
            "pack_id": pack_id,
            "category": spec["category"],
            "execution_mode": "hybrid_dag",
            "elapsed_ms": elapsed_ms,
            "summary": summary,
            "markdown": markdown,
            "result": result_payload,
            "dry_run": False,
            "dag_receipt": dag_receipt_summary,
            "fallbacks": list(fallbacks),
        }

    raw_result = _invoke_handler(
        handler_fn,
        repo_root=resolved_repo,
        inputs=validated_inputs,
        dry_run=False,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    if isinstance(raw_result, Mapping):
        ok = bool(raw_result.get("ok", True))
        summary = str(raw_result.get("summary") or f"Executed {pack_id} (ok={ok})")
        markdown = str(raw_result.get("markdown") or f"### `{pack_id}`\n\n{summary}\n")
        result_payload = dict(raw_result)
    else:
        ok = True
        summary = f"Executed {pack_id} (ok=True)"
        markdown = f"### `{pack_id}`\n\n{summary}\n"
        result_payload = raw_result

    return {
        "ok": ok,
        "pack_id": pack_id,
        "category": spec["category"],
        "execution_mode": "s0_handler",
        "elapsed_ms": elapsed_ms,
        "summary": summary,
        "markdown": markdown,
        "result": result_payload,
        "dry_run": False,
        "dag_receipt": None,
        "fallbacks": [],
    }


def materialize_library_packs(
    repo_root: str | Path = ".",
    *,
    pack_ids: Sequence[str] | None = None,
    category: str | None = None,
    packs_dir: Path | str | None = None,
    library_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Materialize SHA-256-sealed SmartScript manifests into ``<repo_root>/.ops/smartscripts/``."""
    from fractalpus.smartscripts._primitives import InputParamSpec
    from fractalpus.smartscripts.compiler import (
        SmartScriptManifest,
        SmartScriptStep,
        _write_version_artifacts,
        generate_script_source,
    )

    root = Path(repo_root).resolve()
    store_dir = root / ".ops" / "smartscripts"
    store_dir.mkdir(parents=True, exist_ok=True)

    packs = discover_library_packs(
        category=category,
        packs_dir=packs_dir,
        library_dir=library_dir,
    )
    if pack_ids is not None:
        wanted = set(pack_ids)
        packs = [p for p in packs if p["id"] in wanted]

    materialized: list[dict[str, Any]] = []
    errors: list[str] = []

    for pack in packs:
        pid = pack["id"]
        try:
            input_specs = [
                InputParamSpec(
                    name=str(item["name"]),
                    param_type=str(item.get("type") or "str"),
                    required=bool(item.get("required", False)),
                    default=item.get("default"),
                )
                for item in pack.get("input_schema") or []
            ]
            action = str(pack.get("entrypoint") or f"catalog.run.{pid}")
            step = SmartScriptStep(
                step_index=0,
                step_kind="python_callable",
                modality="python",
                action=action,
                params={"pack_id": pid, "category": pack["category"]},
                expected_exit_code=0,
            )
            manifest = SmartScriptManifest(
                skill_id=pid,
                workflow_name=pack["name"],
                version=1,
                provenance="live_execution",
                verified_run_count=1,
                input_schema=input_specs,
                steps=[step],
                compiled_at_utc=_utc_now_iso(),
                script_filename="v1_script.py",
            )
            source = generate_script_source(manifest, store_dir=store_dir)
            script_path, manifest_path = _write_version_artifacts(
                store_dir,
                manifest,
                source,
                active_reason="catalog_materialized",
            )
            materialized.append(
                {
                    "pack_id": pid,
                    "category": pack["category"],
                    "manifest_path": str(manifest_path),
                    "script_path": str(script_path),
                    "manifest_sha256": manifest.manifest_sha256,
                    "script_sha256": manifest.script_sha256,
                }
            )
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            errors.append(f"{pid}: {type(exc).__name__}: {exc}")

    return {
        "ok": len(errors) == 0,
        "repo_root": str(root),
        "store_dir": str(store_dir),
        "materialized_count": len(materialized),
        "materialized": materialized,
        "errors": errors,
    }


def doctor_library_packs(
    *,
    packs_dir: Path | str | None = None,
    library_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Verify every discovered pack manifest is valid JSON, unique, safe, and resolvable."""
    errors: list[str] = []
    warnings: list[str] = []
    packs_report: list[dict[str, Any]] = []

    if packs_dir is None:
        try:
            prov = get_packs_provenance()
            base = Path(prov["packs_dir"])
            packs_source = str(prov["source"])
        except FileNotFoundError as exc:
            return {
                "ok": False,
                "checked_count": 0,
                "packs_dir": None,
                "packs_source": None,
                "errors": [str(exc)],
                "warnings": [],
                "packs": [],
            }
    else:
        base = Path(packs_dir).resolve()
        packs_source = "custom"
        if not base.is_dir():
            return {
                "ok": False,
                "checked_count": 0,
                "packs_dir": str(base),
                "packs_source": packs_source,
                "errors": [f"Packs directory does not exist: {base}"],
                "warnings": [],
                "packs": [],
            }

    handlers, _ = _discover_handler_modules(library_dir=library_dir)
    seen_ids: dict[str, Path] = {}
    manifest_files = sorted(p for p in base.rglob(f"*{PACK_MANIFEST_SUFFIX}") if p.is_file())

    for path in manifest_files:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"{path}: invalid JSON ({exc})")
            continue
        if not isinstance(raw, dict):
            errors.append(f"{path}: manifest root must be a JSON object")
            continue

        raw_id = raw.get("id") or raw.get("skill_id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            errors.append(f"{path}: missing non-empty 'id' or 'skill_id'")
            continue
        pid = raw_id.strip()

        if pid in seen_ids:
            errors.append(f"Duplicate pack id {pid!r} in {path} (already seen in {seen_ids[pid]})")
            continue
        seen_ids[pid] = path

        # Validate input_schema shape if provided
        if "input_schema" in raw and not isinstance(raw["input_schema"], (list, dict)):
            errors.append(f"{pid}: 'input_schema' must be a list or object")

        ep = _infer_entrypoint(raw, pid, handlers)
        callable_ok = False
        ep_error: str | None = None
        if raw.get("entrypoint"):
            declared = str(raw["entrypoint"]).strip()
            try:
                validate_entrypoint_allowlist(declared)
            except (PermissionError, ValueError) as exc:
                errors.append(f"{pid}: unsafe entrypoint {declared!r}: {exc}")
                ep_error = str(exc)
            else:
                fn, _, err = _resolve_callable_from_entrypoint(declared)
                if fn is None:
                    errors.append(f"{pid}: unresolvable entrypoint {declared!r}: {err}")
                    ep_error = err
                else:
                    callable_ok = True
        elif raw.get("nozzle_module"):
            declared = str(raw["nozzle_module"]).strip()
            try:
                validate_entrypoint_allowlist(declared)
            except (PermissionError, ValueError) as exc:
                errors.append(f"{pid}: unsafe nozzle_module {declared!r}: {exc}")
                ep_error = str(exc)
            else:
                fn, _, err = _resolve_callable_from_entrypoint(declared)
                if fn is None:
                    warnings.append(f"{pid}: legacy nozzle_module {declared!r} unavailable ({err})")
                    ep_error = err
                else:
                    callable_ok = True
        elif pid in handlers:
            callable_ok = True

        hybrid_spec = _resolve_hybrid_dag_spec(pid, manifest=raw)
        execution_mode = "hybrid_dag" if hybrid_spec is not None else "s0_handler"
        cost_tier = "hybrid_s0_s1_s2" if hybrid_spec is not None else _infer_cost_tier(raw)

        packs_report.append(
            {
                "id": pid,
                "category": _infer_category(raw, path, base),
                "execution_mode": execution_mode,
                "cost_tier": cost_tier,
                "manifest_path": str(path),
                "entrypoint": ep,
                "callable_available": callable_ok,
                "error": ep_error,
            }
        )

    return {
        "ok": len(errors) == 0,
        "checked_count": len(manifest_files),
        "packs_dir": str(base),
        "packs_source": packs_source,
        "errors": errors,
        "warnings": warnings,
        "packs": packs_report,
    }
