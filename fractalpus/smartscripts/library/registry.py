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
import pkgutil
import re
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.pack_loader import (
    PACK_MANIFEST_SUFFIX,
    discover_declarative_packs,
    get_packs_dir,
)

__all__ = [
    "ALLOWED_MODULE_PREFIX",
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
        lib_path = Path(__file__).resolve().parent
        module_names: list[str] = []
        for mod_info in pkgutil.iter_modules([str(lib_path)]):
            if mod_info.name.endswith("_packs") and not mod_info.name.startswith("_"):
                module_names.append(f"{_LIBRARY_PACKAGE}.{mod_info.name}")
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
    cost_tier = _infer_cost_tier(manifest)
    mutating = _infer_mutating(manifest)
    tags = _infer_tags(manifest, category)
    entrypoint = _infer_entrypoint(manifest, pack_id, handlers)
    input_schema = _normalize_input_schema(manifest.get("input_schema"))
    raw_stages = manifest.get("stages") if isinstance(manifest.get("stages"), list) else manifest.get("steps")
    stages = copy.deepcopy(raw_stages) if isinstance(raw_stages, list) else []
    callable_available, _, _ = _check_callable_availability(pack_id, entrypoint, handlers)

    return {
        "id": pack_id,
        "name": name,
        "category": category,
        "description": description,
        "cost_tier": cost_tier,
        "mutating": mutating,
        "tags": tags,
        "entrypoint": entrypoint,
        "input_schema": input_schema,
        "stages": stages,
        "manifest_path": str(manifest_path) if manifest_path is not None else None,
        "callable_available": callable_available,
    }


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


def run_library_pack(
    pack_id: str,
    *,
    repo_root: str | Path = ".",
    inputs: Mapping[str, Any] | None = None,
    dry_run: bool = False,
    packs_dir: Path | str | None = None,
    library_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Execute (or dry-run preview) a discovered library pack and return a receipt."""
    t0 = time.perf_counter()
    spec = inspect_library_pack(pack_id, packs_dir=packs_dir, library_dir=library_dir)
    validated_inputs = _coerce_and_validate_inputs(spec["input_schema"], inputs)
    resolved_repo = str(Path(repo_root).resolve())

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
        summary = f"[dry-run] {pack_id} ({spec['category']}) ready via {resolved_ep or 'manifest-only'}"
        markdown = (
            f"### SmartScript Dry-Run: `{pack_id}`\n"
            f"- **Category:** {spec['category']}\n"
            f"- **Entrypoint:** `{resolved_ep or 'none'}`\n"
            f"- **Repo Root:** `{resolved_repo}`\n"
            f"- **Validated Inputs:** `{json.dumps(validated_inputs, sort_keys=True)}`\n"
        )
        return {
            "ok": True,
            "pack_id": pack_id,
            "category": spec["category"],
            "elapsed_ms": elapsed_ms,
            "summary": summary,
            "markdown": markdown,
            "result": {
                "would_run": resolved_ep,
                "repo_root": resolved_repo,
                "validated_inputs": validated_inputs,
            },
            "dry_run": True,
        }

    if handler_fn is None:
        raise RuntimeError(
            f"Pack {pack_id!r} has no executable Python entrypoint or PACK_HANDLERS binding"
        )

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
        result_payload: Any = dict(raw_result)
    else:
        ok = True
        summary = f"Executed {pack_id} (ok=True)"
        markdown = f"### `{pack_id}`\n\n{summary}\n"
        result_payload = raw_result

    return {
        "ok": ok,
        "pack_id": pack_id,
        "category": spec["category"],
        "elapsed_ms": elapsed_ms,
        "summary": summary,
        "markdown": markdown,
        "result": result_payload,
        "dry_run": False,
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
            base = get_packs_dir()
        except FileNotFoundError as exc:
            return {
                "ok": False,
                "checked_count": 0,
                "errors": [str(exc)],
                "warnings": [],
                "packs": [],
            }
    else:
        base = Path(packs_dir).resolve()
        if not base.is_dir():
            return {
                "ok": False,
                "checked_count": 0,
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

        packs_report.append(
            {
                "id": pid,
                "category": _infer_category(raw, path, base),
                "manifest_path": str(path),
                "entrypoint": ep,
                "callable_available": callable_ok,
                "error": ep_error,
            }
        )

    return {
        "ok": len(errors) == 0,
        "checked_count": len(manifest_files),
        "errors": errors,
        "warnings": warnings,
        "packs": packs_report,
    }
