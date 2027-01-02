"""Dynamic Universal Capability Census for Fractalpus.

Discovers every Python module under ``fractalpus/**/*.py`` and every Rust crate
under ``fractalpus-native/**/Cargo.toml`` without hardcoded organ lists, computes
AST import/call-graph reachability from live entrypoint roots, joins ledger
events from ``capability_ledger.jsonl``, and classifies every organ on the
Honesty Ladder:

- ``EFFECTIVE_LIVE``: observed ``effective`` events > 0
- ``INVOKED_ONLY``: observed ``invoked``/``executed`` events > 0, ``effective`` == 0
- ``WIRED_IDLE``: zero invocations, reachable from at least one live entrypoint
- ``UNWIRED``: zero invocations, not reachable from any live entrypoint
"""

from __future__ import annotations

import ast
from collections import defaultdict, deque
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from typing import Any

from fractalpus.effective_work import (
    has_positive_operational_credit,
    is_live_event,
    is_plumbing_receipt,
    load_integration_backlog,
    normalize_execution_mode,
    upsert_integration_backlog,
)
from .emitter import LEDGER_FILENAME, emit_decision_effect, read_ledger_events, resolve_ledger_path

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

ORGAN_STATUSES: tuple[str, ...] = (
    "EFFECTIVE_LIVE",
    "INVOKED_ONLY",
    "WIRED_IDLE",
    "UNWIRED",
)

SCHEMA_VERSION = "1.0"

_PACKAGE_SECTION_RE = re.compile(r"^\s*\[package\]\s*(?:#.*)?$", re.MULTILINE)
_NEXT_SECTION_RE = re.compile(r"^\s*\[[^\]]+\]\s*(?:#.*)?$", re.MULTILINE)
_TOML_NAME_RE = re.compile(r'^\s*name\s*=\s*(["\'])([^"\']+)\1\s*(?:#.*)?$', re.MULTILINE)
_BLOOD_PKG_NAME_RE = re.compile(r'^\s*name\s*:\s*"([^"]+)"', re.MULTILINE)
_BLOOD_MEMBERS_RE = re.compile(r"members\s*:\s*\[([^\]]*)\]", re.DOTALL)
_BLOOD_QUOTED_RE = re.compile(r'"([^"]+)"')
_HOOK_PY_PATH_RE = re.compile(r"(?:\./)?(hooks/[A-Za-z0-9_./-]+\.py)\b")
_EXCLUDED_BLOOD_DIRS = frozenset(
    {"neg_compile_test", "negative_compile", "target", ".blood-cache"}
)
_BOILERPLATE_FILENAMES = frozenset(
    {
        "__init__.py",
        "__main__.py",
        "_build_backend.py",
        "_paths.py",
        "types.py",
        "models.py",
        "schema.py",
        "constants.py",
        "_constants.py",
        "_helpers.py",
        "_shared.py",
    }
)
_CANONICAL_CAPABILITY_ALIASES: dict[str, str] = {
    "architect_cones": "fractalpus.architect.ast_conflict_cones",
    "architect_scan": "fractalpus.architect.wave_compiler",
    "blood_bench": "fractalpus.commands.blood_bench_cell",
    "day0_awakening": "fractalpus.octopus_bootstrap.day0",
    "smartscripts_seed": "fractalpus.smartscripts.stack_packs",
    "smartscript_adhoc_interceptor": "fractalpus.smartscripts.adhoc_interceptor",
    "stack_profiler": "fractalpus.stack_profiler.detector",
    "cognitive_profiler": "fractalpus.cognitive_profiler",
    "worktree_pool": "fractalpus.bus.worktree_pool",
    "oss_shield": "fractalpus.oss_shield",
    "anti_sandbag_auditor": "fractalpus.anti_sandbag_auditor",
    "elegance_gate": "fractalpus.elegance_gate",
    "pcp.capability_hints": "fractalpus.infra.card_hints",
    "pre_pr_verify": "fractalpus.smartscripts.fleet_ops",
    "ci_unblock": "fractalpus.smartscripts.fleet_ops",
    "merge_closeout": "fractalpus.smartscripts.fleet_ops",
    "retire_and_prune": "fractalpus.smartscripts.fleet_ops",
    "seed_epic_tree": "fractalpus.smartscripts.fleet_ops",
    "shift_rotate": "fractalpus.smartscripts.fleet_ops",
    "stack_python_verify": "fractalpus.smartscripts.stack_packs",
    "stack_rust_cargo_verify": "fractalpus.smartscripts.stack_packs",
    "stack_node_ts_verify": "fractalpus.smartscripts.stack_packs",
    "stack_blood_verify_prune": "fractalpus.smartscripts.stack_packs",
}


def _organ_subsystem(organ_id: str, kind: str) -> str:
    """Return canonical domain subsystem key for an organ or Blood crate."""
    if kind == "native_crate" or organ_id.startswith("native."):
        return organ_id
    parts = organ_id.split(".")
    if len(parts) >= 2 and parts[0] == "fractalpus":
        return f"fractalpus.{parts[1]}"
    return parts[0] or "unknown"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _path_to_module_id(rel_path: str) -> str:
    """Convert a POSIX relative ``.py`` path to a dotted module name."""
    parts = list(Path(rel_path).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _module_package(rel_path: str, module_id: str) -> str:
    """Return the package name for a module path (for resolving relative imports)."""
    if rel_path.endswith("/__init__.py") or rel_path == "__init__.py":
        return module_id
    if "." in module_id:
        return module_id.rsplit(".", 1)[0]
    return ""


def _parse_cargo_package_name(cargo_path: Path) -> str | None:
    """Extract ``[package].name`` from a ``Cargo.toml`` file, or None if workspace-only."""
    try:
        raw_text = cargo_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None

    if tomllib is not None:
        try:
            data = tomllib.loads(raw_text)
        except Exception:
            data = None
        if isinstance(data, dict):
            pkg = data.get("package")
            if isinstance(pkg, dict):
                name = pkg.get("name")
                if isinstance(name, str) and name.strip():
                    return name.strip()
            return None

    # Pure-stdlib regex fallback for Python 3.10 (or malformed TOML).
    pkg_match = _PACKAGE_SECTION_RE.search(raw_text)
    if not pkg_match:
        return None
    section_start = pkg_match.end()
    next_match = _NEXT_SECTION_RE.search(raw_text, section_start)
    section_body = raw_text[section_start : next_match.start() if next_match else len(raw_text)]
    name_match = _TOML_NAME_RE.search(section_body)
    if not name_match:
        return None
    name = name_match.group(2).strip()
    return name or None


def _discover_python_organs(repo_root: Path) -> list[dict[str, str]]:
    """Discover all Python modules under ``fractalpus/**/*.py``."""
    pkg_root = repo_root / "fractalpus"
    if not pkg_root.is_dir():
        return []

    organs: list[dict[str, str]] = []
    for py_file in sorted(pkg_root.rglob("*.py")):
        if "__pycache__" in py_file.parts or py_file.name in _BOILERPLATE_FILENAMES:
            continue
        rel_path = py_file.relative_to(repo_root).as_posix()
        module_id = _path_to_module_id(rel_path)
        if not module_id:
            continue
        organs.append(
            {
                "organ_id": module_id,
                "kind": "python_module",
                "rel_path": rel_path,
                "stem": py_file.stem if py_file.stem != "__init__" else py_file.parent.name,
            }
        )
    return organs


def _parse_blood_package_name(pkg_path: Path) -> str | None:
    """Extract top-level ``name: "..."`` from a Blood ``package.blood`` manifest."""
    try:
        raw_text = pkg_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    stripped = "\n".join(line.split("//", 1)[0] for line in raw_text.splitlines())
    match = _BLOOD_PKG_NAME_RE.search(stripped)
    if not match:
        return None
    name = match.group(1).strip()
    return name or None


def _discover_active_hook_paths(repo_root: Path) -> set[str] | None:
    """Dynamically parse active ``hooks/*.py`` entrypoints from ``hooks.json``.

    Returns ``None`` only when ``hooks.json`` is absent (legacy synthetic test repos).
    """
    hooks_json = repo_root / "hooks.json"
    if not hooks_json.is_file():
        return None
    try:
        data = json.loads(hooks_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()

    active: set[str] = set()

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("enabled") is False:
                return
            cmd = node.get("command")
            if isinstance(cmd, str):
                for match in _HOOK_PY_PATH_RE.finditer(cmd.replace("\\", "/")):
                    active.add(match.group(1).lstrip("./"))
            for val in node.values():
                _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    if isinstance(data, dict):
        for group in data.values():
            _walk(group)
    return active


def _discover_native_crates(repo_root: Path) -> list[dict[str, str]]:
    """Discover Blood crates (``package.blood``) with legacy ``Cargo.toml`` fallback."""
    crates: list[dict[str, str]] = []
    seen_dirs: set[Path] = set()
    for base_name in ("fractalpus-native", "crates"):
        native_root = repo_root / base_name
        if not native_root.is_dir():
            continue
        for pkg_file in sorted(native_root.rglob("package.blood")):
            if any(part in _EXCLUDED_BLOOD_DIRS for part in pkg_file.relative_to(native_root).parts):
                continue
            crate_dir = pkg_file.parent.resolve()
            if crate_dir in seen_dirs:
                continue
            crate_name = _parse_blood_package_name(pkg_file)
            if not crate_name:
                continue
            seen_dirs.add(crate_dir)
            rel_path = pkg_file.relative_to(repo_root).as_posix()
            crates.append(
                {
                    "organ_id": f"native.{crate_name}",
                    "kind": "native_crate",
                    "rel_path": rel_path,
                    "stem": crate_name,
                    "manifest_kind": "package.blood",
                }
            )
        for cargo_file in sorted(native_root.rglob("Cargo.toml")):
            if "target" in cargo_file.parts:
                continue
            crate_dir = cargo_file.parent.resolve()
            if crate_dir in seen_dirs:
                continue
            crate_name = _parse_cargo_package_name(cargo_file)
            if not crate_name:
                continue
            seen_dirs.add(crate_dir)
            rel_path = cargo_file.relative_to(repo_root).as_posix()
            crates.append(
                {
                    "organ_id": f"native.{crate_name}",
                    "kind": "native_crate",
                    "rel_path": rel_path,
                    "stem": crate_name,
                    "manifest_kind": "Cargo.toml",
                }
            )
    return crates


def _is_entrypoint_root(rel_path: str, active_hooks: set[str] | None = None) -> bool:
    """Seed only hooks.json-active hooks, package entrypoints and known launchers."""
    if active_hooks is not None:
        is_active_hook = rel_path in active_hooks
    else:
        is_active_hook = rel_path.startswith("hooks/") and rel_path.endswith(".py")
    return (
        is_active_hook
        or (rel_path.startswith("fractalpus/") and rel_path.endswith("/__main__.py"))
        or rel_path in {
            "fractalpus/cli.py",
            "fractalpus/bus/__init__.py",
            "fractalpus/mcp_server/server.py",
            "fractalpus/mcp_server/tools.py",
            "fractalpus/autopilot/__init__.py",
            "fractalpus/consolidation/__init__.py",
            "fractalpus/octopus_bootstrap/__init__.py",
            "scripts/fractalpus_cli.py",
            "scripts/org_bus.py",
            "scripts/init_org.py",
            "scripts/upgrade.py",
            "scripts/anti_theater_guard.py",
            "scripts/check_organ_wiring.py",
        }
    )


def _declares_cell(tree: ast.Module, package: str) -> bool:
    """Recognize the registries' dynamic imports without executing repo code."""
    if package == "fractalpus.commands":
        spec, constructor, decorator = "COMMAND_SPEC", "CommandSpec", "register_command"
    elif package == "fractalpus.bus":
        spec, constructor, decorator = "BUS_COMMAND_SPEC", "BusCommandSpec", "register_bus_command"
    else:
        return False
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == spec for t in node.targets)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == constructor
        ):
            return True
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
            isinstance(d, ast.Call) and isinstance(d.func, ast.Name) and d.func.id == decorator
            for d in node.decorator_list
        ):
            return True
    return False


def _resolve_relative_import(package: str, level: int, module: str | None) -> str | None:
    """Resolve a relative ``from ... import ...`` base module name."""
    pkg_parts = package.split(".") if package else []
    up = level - 1
    if up > len(pkg_parts):
        return None
    base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else pkg_parts
    if module:
        base_parts = base_parts + module.split(".")
    resolved = ".".join(part for part in base_parts if part)
    return resolved or None


def _extract_dynamic_import_literal(node: ast.Call) -> str | None:
    """Extract string literal from ``importlib.import_module("...")`` or ``__import__("...")``."""
    func = node.func
    is_dynamic = False
    if isinstance(func, ast.Name) and func.id == "__import__":
        is_dynamic = True
    elif isinstance(func, ast.Attribute) and func.attr == "import_module":
        is_dynamic = True
    if not is_dynamic or not node.args:
        return None
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        target = first.value.strip()
        if target.startswith("fractalpus"):
            return target
    return None


def _extract_import_edges(
    tree: ast.AST,
    *,
    package: str,
    known_modules: set[str],
) -> set[str]:
    """Extract internal ``fractalpus`` import targets from a parsed Python AST."""
    edges: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.name
                if name in known_modules:
                    edges.add(name)
                elif name.startswith("fractalpus."):
                    # Also check parent packages if a submodule import wasn't exact.
                    parts = name.split(".")
                    for idx in range(len(parts) - 1, 0, -1):
                        candidate = ".".join(parts[:idx])
                        if candidate in known_modules:
                            edges.add(candidate)
                            break
        elif isinstance(node, ast.ImportFrom):
            base: str | None
            if node.level > 0:
                base = _resolve_relative_import(package, node.level, node.module)
            else:
                base = node.module

            if not base:
                continue
            if base in known_modules:
                edges.add(base)
            for alias in node.names:
                if alias.name == "*":
                    continue
                sub = f"{base}.{alias.name}"
                if sub in known_modules:
                    edges.add(sub)
        elif isinstance(node, ast.Call):
            dyn_target = _extract_dynamic_import_literal(node)
            if not dyn_target:
                continue
            if dyn_target in known_modules:
                edges.add(dyn_target)
            else:
                parts = dyn_target.split(".")
                for idx in range(len(parts) - 1, 0, -1):
                    candidate = ".".join(parts[:idx])
                    if candidate in known_modules:
                        edges.add(candidate)
                        break

    return edges


def _build_import_graph(
    repo_root: Path,
    known_py_organs: set[str],
) -> tuple[dict[str, set[str]], set[str], dict[str, str]]:
    """Parse Python files under ``fractalpus/``, ``hooks/``, and ``scripts/``."""
    graph: dict[str, set[str]] = defaultdict(set)
    entrypoint_roots: set[str] = set()
    sources: dict[str, str] = {}

    scan_dirs = (repo_root / "fractalpus", repo_root / "hooks", repo_root / "scripts")
    all_nodes = set(known_py_organs)
    active_hooks = _discover_active_hook_paths(repo_root)

    parsed_files: list[tuple[str, str, ast.Module]] = []
    for scan_dir in scan_dirs:
        if not scan_dir.is_dir():
            continue
        for py_file in sorted(scan_dir.rglob("*.py")):
            if "__pycache__" in py_file.parts:
                continue
            rel_path = py_file.relative_to(repo_root).as_posix()
            module_id = _path_to_module_id(rel_path)
            if not module_id:
                continue
            try:
                source_text = py_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            sources[module_id] = source_text
            all_nodes.add(module_id)
            try:
                tree = ast.parse(source_text, filename=rel_path)
            except SyntaxError:
                continue
            if _is_entrypoint_root(rel_path, active_hooks=active_hooks):
                entrypoint_roots.add(module_id)
            parsed_files.append((rel_path, module_id, tree))

    for rel_path, module_id, tree in parsed_files:
        package = _module_package(rel_path, module_id)
        if not Path(rel_path).name.startswith("_") and _declares_cell(tree, package):
            graph[package].add(module_id)
        targets = _extract_import_edges(tree, package=package, known_modules=all_nodes)
        targets.discard(module_id)
        if targets:
            graph[module_id].update(targets)

    return graph, entrypoint_roots, sources


def _compute_reachability(
    graph: dict[str, set[str]],
    entrypoint_roots: set[str],
) -> dict[str, list[str]]:
    """Compute sorted entrypoint root IDs that can reach each module via BFS."""
    reachable_by_node: dict[str, set[str]] = defaultdict(set)

    for root in sorted(entrypoint_roots):
        visited: set[str] = {root}
        queue: deque[str] = deque([root])
        while queue:
            current = queue.popleft()
            reachable_by_node[current].add(root)
            for neighbor in graph.get(current, ()):
                if neighbor not in visited:
                    visited.add(neighbor)
                    queue.append(neighbor)

    return {node: sorted(roots) for node, roots in reachable_by_node.items()}


def _build_native_reference_corpus(
    repo_root: Path,
    reachable_modules: set[str],
    sources: dict[str, str],
) -> dict[str, str]:
    """Collect text corpus used to detect native crate wiring references."""
    corpus: dict[str, str] = {}

    for module_id in sorted(reachable_modules):
        text = sources.get(module_id)
        if text:
            corpus[module_id] = text

    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            corpus["pyproject.toml"] = pyproject.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            pass

    scripts_dir = repo_root / "scripts"
    if scripts_dir.is_dir():
        for script_file in sorted(scripts_dir.rglob("*")):
            if not script_file.is_file() or "__pycache__" in script_file.parts:
                continue
            rel_path = script_file.relative_to(repo_root).as_posix()
            if rel_path.endswith(".py"):
                mod_id = _path_to_module_id(rel_path)
                if mod_id in corpus:
                    continue
            try:
                corpus[rel_path] = script_file.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue

    native_root = repo_root / "fractalpus-native"
    if native_root.is_dir():
        cli_dir = native_root / "cli"
        if cli_dir.is_dir():
            for blood_file in sorted(cli_dir.glob("*.blood")):
                if blood_file.name in {"package.blood"} or blood_file.name.endswith("_tests.blood"):
                    continue
                rel_path = blood_file.relative_to(repo_root).as_posix()
                try:
                    raw = blood_file.read_text(encoding="utf-8", errors="ignore")
                    corpus[rel_path] = "\n".join(line.split("//", 1)[0] for line in raw.splitlines())
                except OSError:
                    continue

    return corpus


def _find_crate_references(crate_name: str, corpus: dict[str, str]) -> list[str]:
    """Return sorted source IDs/rel_paths referencing ``crate_name`` (exact, -, or _)."""
    variants = {
        crate_name,
        crate_name.replace("-", "_"),
        crate_name.replace("_", "-"),
    }
    pattern = re.compile(
        r"(?<![A-Za-z0-9_-])(?:"
        + "|".join(re.escape(v) for v in sorted(variants, key=len, reverse=True))
        + r")(?![A-Za-z0-9_-])"
    )
    refs: list[str] = []
    for source_id, text in corpus.items():
        if pattern.search(text):
            refs.append(source_id)
    return sorted(refs)


def _coerce_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _extract_metric(event: dict[str, Any], detail: dict[str, Any], key: str) -> float | None:
    val = _coerce_float(event.get(key))
    if val is not None:
        return val
    return _coerce_float(detail.get(key))


def _normalize_hyphen_underscore(name: str) -> str:
    return name.lower().replace("-", "_")


def _build_organ_matcher(
    organs: list[dict[str, str]],
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Build exact, unambiguous stem, and normalized hyphen/underscore lookup maps."""
    exact_map: dict[str, str] = {}
    stem_candidates: dict[str, list[str]] = defaultdict(list)
    norm_candidates: dict[str, list[str]] = defaultdict(list)

    for organ in organs:
        organ_id = organ["organ_id"]
        stem = organ["stem"]
        exact_map[organ_id] = organ_id
        exact_map[organ_id.lower()] = organ_id

        stem_candidates[stem].append(organ_id)
        stem_candidates[stem.lower()].append(organ_id)

        norm_candidates[_normalize_hyphen_underscore(organ_id)].append(organ_id)
        norm_candidates[_normalize_hyphen_underscore(stem)].append(organ_id)

    unambiguous_stem = {
        key: vals[0] for key, vals in stem_candidates.items() if len(set(vals)) == 1
    }
    unambiguous_norm = {
        key: vals[0] for key, vals in norm_candidates.items() if len(set(vals)) == 1
    }
    return exact_map, unambiguous_stem, unambiguous_norm


def _match_event_to_organ(
    event_id: str,
    exact_map: dict[str, str],
    stem_map: dict[str, str],
    norm_map: dict[str, str],
) -> str | None:
    """Match a ledger event ID (including canonical aliases/prefixes) to a discovered ``organ_id``."""
    candidates = [event_id]
    if event_id.startswith("organ:") and len(event_id) > 6:
        candidates.append(event_id[6:])
    if event_id.startswith("mcp:"):
        candidates.append("fractalpus.mcp_server.tools")
    elif event_id.startswith("peer_reviewer:"):
        candidates.append("fractalpus.astra_pool.dispatcher")
    elif event_id.startswith("native_blood.") and len(event_id) > len("native_blood."):
        candidates.append(f"native.{event_id[len('native_blood.'):]}")
    elif event_id.startswith("stack-"):
        candidates.append("fractalpus.smartscripts.stack_packs")
    norm_id = _normalize_hyphen_underscore(event_id)
    alias_target = _CANONICAL_CAPABILITY_ALIASES.get(norm_id)
    if alias_target:
        candidates.append(alias_target)
    for cand in candidates:
        if cand in exact_map:
            return exact_map[cand]
        lower = cand.lower()
        if lower in exact_map:
            return exact_map[lower]
        if cand in stem_map:
            return stem_map[cand]
        if lower in stem_map:
            return stem_map[lower]
        norm = _normalize_hyphen_underscore(cand)
        if norm in norm_map:
            return norm_map[norm]
        if norm in _CANONICAL_CAPABILITY_ALIASES:
            mapped = _CANONICAL_CAPABILITY_ALIASES[norm]
            if mapped in exact_map:
                return exact_map[mapped]
    return None


def _is_private_helper_path(rel_path: str) -> bool:
    return Path(rel_path).name.startswith("_")


def _new_stats_bucket() -> dict[str, Any]:
    return {
        "available": 0,
        "enabled": 0,
        "invoked": 0,
        "effective": 0,
        "verified_effective": 0,
        "attempted": 0,
        "executed": 0,
        "delivered": 0,
        "consumed": 0,
        "outcome_verified": 0,
        "latency_ms_sum": 0.0,
        "latency_ms_count": 0,
        "tokens_saved_est": 0,
        "cost_usd_saved": 0.0,
        "last_ts_utc": None,
    }


def _event_has_failed_postcondition(event: dict[str, Any]) -> bool:
    detail = event.get("detail") if isinstance(event.get("detail"), dict) else {}
    for container in (event, detail):
        for key in (
            "verified",
            "post_condition_passed",
            "post_conditions_passed",
            "verification_passed",
            "outcome_verified",
        ):
            if container.get(key) is False:
                return True
        status = str(container.get("verification_status") or "").strip().lower()
        if status in {"failed", "error", "rejected"}:
            return True
    return False


def _event_has_explicit_verification_evidence(event: dict[str, Any]) -> bool:
    if _event_has_failed_postcondition(event):
        return False
    detail = event.get("detail") if isinstance(event.get("detail"), dict) else {}
    for container in (event, detail):
        status = str(container.get("verification_status") or "").strip().lower()
        if status == "unverified":
            return False
    for container in (event, detail):
        for key in (
            "verified",
            "post_condition_passed",
            "post_conditions_passed",
            "verification_passed",
            "shadow_verified",
            "outcome_verified",
        ):
            if container.get(key) is True:
                return True
        status = str(container.get("verification_status") or "").strip().lower()
        if status in {"passed", "verified", "ok", "aligned"}:
            return True
    return False


def _record_event_into_bucket(
    bucket: dict[str, Any],
    event: dict[str, Any],
    state: str,
    ts_utc: str | None,
) -> None:
    plumbing = is_plumbing_receipt(event)
    if state == "available":
        bucket["available"] += 1
    elif state == "enabled":
        bucket["enabled"] += 1
    elif state == "attempted":
        bucket["attempted"] += 1
    elif state == "delivered":
        bucket["delivered"] += 1
    elif state == "consumed":
        bucket["consumed"] += 1
    elif state in ("invoked", "executed"):
        bucket["invoked"] += 1
        bucket["executed"] += 1
    elif state in ("effective", "outcome_verified"):
        d_map = event.get("detail") if isinstance(event.get("detail"), dict) else {}
        if (
            plumbing
            or _event_has_failed_postcondition(event)
            or d_map.get("unverified_effective")
            or d_map.get("downgraded_from")
            or (
                state == "effective"
                and not _event_has_explicit_verification_evidence(event)
                and not has_positive_operational_credit(
                    d_map.get("operational_credit")
                    if "operational_credit" in d_map
                    else event.get("operational_credit")
                )
            )
        ):
            bucket["invoked"] += 1
            bucket["executed"] += 1
        else:
            bucket["effective"] += 1
            bucket["outcome_verified"] += 1
            op_credit = (
                d_map.get("operational_credit")
                if "operational_credit" in d_map
                else event.get("operational_credit")
            )
            exec_mode = (
                event.get("execution_mode")
                if event.get("execution_mode") is not None
                else normalize_execution_mode(
                    d_map.get("execution_mode"),
                    provenance=event.get("provenance"),
                    detail=d_map,
                    default="mock",
                )
            )
            if (
                event.get("provenance") == "live_execution"
                and exec_mode == "live"
                and has_positive_operational_credit(op_credit)
            ):
                bucket["verified_effective"] += 1

    detail = event.get("detail")
    detail_dict = detail if isinstance(detail, dict) else {}

    latency = _extract_metric(event, detail_dict, "latency_ms")
    if latency is not None:
        bucket["latency_ms_sum"] += latency
        bucket["latency_ms_count"] += 1

    tokens_saved = _extract_metric(event, detail_dict, "tokens_saved_est")
    if tokens_saved is not None:
        bucket["tokens_saved_est"] += int(tokens_saved)

    cost_saved = _extract_metric(event, detail_dict, "cost_usd_saved")
    if cost_saved is not None:
        bucket["cost_usd_saved"] += cost_saved

    if ts_utc:
        prev = bucket["last_ts_utc"]
        if prev is None or ts_utc > prev:
            bucket["last_ts_utc"] = ts_utc


def _classify_organ(invoked: int, effective: int, wired: bool) -> str:
    if invoked <= 0:
        return "WIRED_IDLE" if wired else "UNWIRED"
    if effective > 0:
        return "EFFECTIVE_LIVE"
    return "INVOKED_ONLY"


def _inactivity_classification(status: str, invoked: int, effective: int) -> str:
    """Rev 62 Pillar 4: never treat invoked==0 as compost/delete; classify gap vs potential."""
    if invoked > 0 or effective > 0:
        return "ACTIVE"
    if status == "UNWIRED":
        return "INTEGRATION_GAP"
    return "UNREALIZED_POTENTIAL"


def _recommended_action(status: str) -> str:
    if status == "UNWIRED":
        return "investigate_integration_gap"
    if status == "WIRED_IDLE":
        return "investigate_unrealized_potential"
    return "monitor"


def format_census_digest(report: dict[str, Any], *, max_len: int = 200) -> str:
    """Format a compact single-line census digest strictly within ``max_len`` chars."""
    if max_len <= 0:
        return ""
    counts = report.get("counts", {}) if isinstance(report, dict) else {}
    total = int(counts.get("total", 0))
    eff = int(counts.get("effective_live", 0))
    inv = int(counts.get("invoked_only", 0))
    wired = int(counts.get("wired_idle", 0))
    unwired = int(counts.get("unwired", 0))

    ledger = report.get("ledger_summary", {}) if isinstance(report, dict) else {}
    tokens_saved = int(ledger.get("tokens_saved_est", 0))
    cost_saved = float(ledger.get("cost_usd_saved", 0.0))

    candidates = [
        (
            f"CENSUS {total} organs | EFFECTIVE_LIVE={eff} INVOKED_ONLY={inv} "
            f"WIRED_IDLE={wired} UNWIRED={unwired} | saved={tokens_saved}tok ${cost_saved:.2f}"
        ),
        (
            f"CENSUS {total} | EFF={eff} INV={inv} WIRED={wired} UNW={unwired} "
            f"| {tokens_saved}tok ${cost_saved:.2f}"
        ),
        f"CENSUS {total}: EFF={eff} INV={inv} W={wired} U={unwired}",
        f"{total}: E{eff}/I{inv}/W{wired}/U{unwired}",
    ]

    for candidate in candidates:
        single = " ".join(candidate.replace("\r", " ").replace("\n", " ").split())
        if len(single) <= max_len:
            return single

    fallback = " ".join(candidates[-1].replace("\r", " ").replace("\n", " ").split())
    if max_len <= 3:
        return fallback[:max_len]
    return fallback[: max_len - 3] + "..."


def _is_package_install_path(path: Path) -> bool:
    """Return True when ``path`` lives under site-packages or dist-packages."""
    return any(part.lower() in {"site-packages", "dist-packages"} for part in path.parts)


def resolve_repo_root(repo_root: str | Path | None = None) -> Path:
    """Resolve the repository root, failing closed if it lands inside site-packages."""
    if repo_root is not None:
        candidate = Path(repo_root).resolve()
        if _is_package_install_path(candidate):
            raise ValueError(
                f"Refusing site-packages/dist-packages as repo root: {candidate}"
            )
        return candidate
    env_root = os.environ.get("FRACTALPUS_REPO_ROOT")
    if env_root:
        candidate = Path(env_root).resolve()
        if _is_package_install_path(candidate):
            raise ValueError(
                f"FRACTALPUS_REPO_ROOT resolves inside site-packages/dist-packages: {candidate}"
            )
        return candidate
    module_root = Path(__file__).resolve().parents[2]
    if _is_package_install_path(module_root):
        cwd_root = Path.cwd().resolve()
        if _is_package_install_path(cwd_root):
            raise ValueError(
                f"Cannot resolve repo root: both module ({module_root}) and cwd ({cwd_root}) "
                "land inside site-packages/dist-packages."
            )
        return cwd_root
    return module_root


def _resolve_default_repo_root() -> Path:
    """Resolve the default repo root without falling back to site-packages."""
    return resolve_repo_root(None)


def run_organ_census(
    repo_root: str | Path | None = None,
    *,
    ops_dir: str | Path | None = None,
    ledger_path: str | Path | None = None,
    autophagy_min_waves: int = 3,
    top_n: int = 10,
    status_filter: str | None = None,
    emit_receipt: bool = False,
    persist_backlog: bool | None = None,
) -> dict[str, Any]:
    """Run a dynamic capability census across Python modules and Blood native crates."""
    t0 = time.perf_counter()
    root = resolve_repo_root(repo_root)
    resolved_ledger = (
        Path(ledger_path)
        if ledger_path is not None
        else resolve_ledger_path(ops_dir=ops_dir, repo_root=root)
    )

    py_organs = _discover_python_organs(root)
    native_crates = _discover_native_crates(root)
    all_discovered = py_organs + native_crates
    known_py_ids = {item["organ_id"] for item in py_organs}

    graph, entrypoint_roots, sources = _build_import_graph(root, known_py_ids)
    reachability = _compute_reachability(graph, entrypoint_roots)
    reachable_py_modules = set(reachability.keys())
    native_corpus = _build_native_reference_corpus(root, reachable_py_modules, sources)

    exact_map, stem_map, norm_map = _build_organ_matcher(all_discovered)
    organ_stats: dict[str, dict[str, Any]] = {
        item["organ_id"]: _new_stats_bucket() for item in all_discovered
    }
    ledger_only_stats: dict[str, dict[str, Any]] = {}

    events = read_ledger_events(ledger_path=resolved_ledger)
    ledger_total_events = 0
    ledger_effective_events = 0
    ledger_invoked_events = 0
    ledger_quarantined_events = 0
    ledger_tokens_saved = 0
    ledger_cost_saved = 0.0

    raw_provenance_present: list[bool] = []
    raw_execution_mode_present: list[bool] = []
    if resolved_ledger.is_file():
        try:
            with resolved_ledger.open("r", encoding="utf-8", errors="replace") as _fh:
                for _ln in _fh:
                    _s = _ln.strip()
                    if not _s:
                        continue
                    try:
                        _obj = json.loads(_s)
                    except (ValueError, TypeError):
                        continue
                    if isinstance(_obj, dict):
                        raw_provenance_present.append(
                            "provenance" in _obj and _obj["provenance"] is not None
                        )
                        _raw_detail = _obj.get("detail") if isinstance(_obj.get("detail"), dict) else {}
                        raw_execution_mode_present.append(
                            ("execution_mode" in _obj and _obj["execution_mode"] is not None)
                            or ("execution_mode" in _raw_detail and _raw_detail["execution_mode"] is not None)
                        )
        except OSError:
            pass

    for _ev_idx, event in enumerate(events):
        _has_explicit_prov = (
            raw_provenance_present[_ev_idx] if _ev_idx < len(raw_provenance_present) else True
        )
        _has_explicit_mode = (
            raw_execution_mode_present[_ev_idx] if _ev_idx < len(raw_execution_mode_present) else True
        )
        _has_non_live_flag = any(
            container.get(flag)
            for container in (event, event.get("detail"))
            if isinstance(container, dict)
            for flag in ("dry_run", "fixture", "synthetic_test")
        )
        _has_non_live_mode = _has_explicit_mode and event.get("execution_mode") != "live"
        if (
            _has_non_live_flag
            or _has_non_live_mode
            or not _has_explicit_prov
            or not is_live_event(event)
        ):
            ledger_quarantined_events += 1
            continue
        raw_id = event.get("organ_id") or event.get("capability_id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            continue
        event_id = raw_id.strip()
        raw_state = event.get("state") or event.get("event_type")
        state = raw_state.strip().lower() if isinstance(raw_state, str) else ""
        raw_ts = event.get("ts_utc") or event.get("timestamp_utc")
        ts_utc = raw_ts.strip() if isinstance(raw_ts, str) and raw_ts.strip() else None

        detail = event.get("detail")
        detail_dict = detail if isinstance(detail, dict) else {}
        if (
            str(event.get("outcome") or "").strip().lower() == "noop"
            or str(detail_dict.get("outcome") or "").strip().lower() == "noop"
        ):
            continue

        _plumbing = is_plumbing_receipt(event)
        _failed_postcond = _event_has_failed_postcondition(event)
        _op_credit = (
            detail_dict.get("operational_credit")
            if "operational_credit" in detail_dict
            else event.get("operational_credit")
        )
        _unverified_eff = bool(
            detail_dict.get("unverified_effective")
            or detail_dict.get("downgraded_from")
            or (
                state == "effective"
                and not _event_has_explicit_verification_evidence(event)
                and not has_positive_operational_credit(_op_credit)
            )
        )
        ledger_total_events += 1
        if state in ("effective", "outcome_verified") and (
            _failed_postcond or _unverified_eff
        ):
            ledger_quarantined_events += 1
            ledger_invoked_events += 1
        elif state in ("effective", "outcome_verified") and not _plumbing:
            ledger_effective_events += 1
        elif state in ("invoked", "executed") or (
            state in ("effective", "outcome_verified") and _plumbing
        ):
            ledger_invoked_events += 1

        tok = _extract_metric(event, detail_dict, "tokens_saved_est")
        if tok is not None:
            ledger_tokens_saved += int(tok)
        cost = _extract_metric(event, detail_dict, "cost_usd_saved")
        if cost is not None:
            ledger_cost_saved += cost

        matched_organ_id = _match_event_to_organ(event_id, exact_map, stem_map, norm_map)
        if matched_organ_id is not None:
            _record_event_into_bucket(organ_stats[matched_organ_id], event, state, ts_utc)
        else:
            bucket = ledger_only_stats.setdefault(event_id, _new_stats_bucket())
            _record_event_into_bucket(bucket, event, state, ts_utc)

    organ_rows: list[dict[str, Any]] = []
    status_counts = {status: 0 for status in ORGAN_STATUSES}

    for item in all_discovered:
        organ_id = item["organ_id"]
        kind = item["kind"]
        rel_path = item["rel_path"]
        stats = organ_stats[organ_id]

        if kind == "python_module":
            reachable_from = reachability.get(organ_id, [])
            wired = bool(reachable_from)
        else:
            reachable_from = _find_crate_references(item["stem"], native_corpus)
            wired = bool(reachable_from)

        invoked = int(stats["invoked"])
        effective = int(stats["effective"])
        status = _classify_organ(invoked, effective, wired)
        status_counts[status] += 1

        latency_count = int(stats["latency_ms_count"])
        avg_latency: float | None = (
            round(stats["latency_ms_sum"] / latency_count, 3) if latency_count > 0 else None
        )

        inactivity_class = _inactivity_classification(status, invoked, effective)
        organ_rows.append(
            {
                "organ_id": organ_id,
                "kind": kind,
                "rel_path": rel_path,
                "status": status,
                "inactivity_classification": inactivity_class,
                "compost_eligible": False,
                "operational_credit": 1.0 if (invoked > 0 and int(stats.get("verified_effective", 0)) > 0) else 0.0,
                "wired": wired,
                "reachable_from": reachable_from,
                "available": int(stats["available"]),
                "enabled": int(stats["enabled"]),
                "invoked": invoked,
                "effective": effective,
                "latency_ms": avg_latency,
                "tokens_saved_est": int(stats["tokens_saved_est"]),
                "cost_usd_saved": round(float(stats["cost_usd_saved"]), 6),
                "last_ts_utc": stats["last_ts_utc"],
            }
        )

    counts = {
        "total": len(organ_rows),
        "effective_live": status_counts["EFFECTIVE_LIVE"],
        "invoked_only": status_counts["INVOKED_ONLY"],
        "wired_idle": status_counts["WIRED_IDLE"],
        "unwired": status_counts["UNWIRED"],
        "python_organs": len(py_organs),
        "native_crates": len(native_crates),
    }

    top_roi_organs = sorted(
        organ_rows,
        key=lambda row: (
            row["cost_usd_saved"],
            row["tokens_saved_est"],
            row["effective"],
            row["invoked"],
        ),
        reverse=True,
    )[: max(0, top_n)]

    integration_gaps = [
        {
            "organ_id": row["organ_id"],
            "kind": row["kind"],
            "rel_path": row["rel_path"],
            "status": "open",
            "discovery_status": row["status"],
            "classification": row["inactivity_classification"],
            "gap_type": "INTEGRATION_GAP" if row["status"] == "UNWIRED" else "UNREALIZED_POTENTIAL",
            "operational_credit": 0.0,
            "compost_eligible": False,
            "owner": "org",
            "owner_scope": "org",
            "diagnostic_checks": ["check_trigger", "check_discovery", "check_consumer"],
            "autophagy_min_waves": autophagy_min_waves,
            "recommended_action": _recommended_action(row["status"]),
        }
        for row in organ_rows
        if row["invoked"] == 0 and not _is_private_helper_path(row["rel_path"])
    ]
    unrealized_potential = [
        item for item in integration_gaps if item["classification"] == "UNREALIZED_POTENTIAL"
    ]
    invoked_only_scars = [
        {
            "organ_id": row["organ_id"],
            "kind": row["kind"],
            "rel_path": row["rel_path"],
            "status": row["status"],
            "invoked": row["invoked"],
            "effective": row["effective"],
            "scar_type": "INTEGRATION_GAP",
            "compost_eligible": False,
            "recommended_action": "wire_consumer_effect_receipt",
            "reason": (
                f"Organ invoked {row['invoked']} times with 0 verified effective outcomes."
            ),
        }
        for row in organ_rows
        if row["status"] == "INVOKED_ONLY" and row["invoked"] >= 20
    ]
    # Legacy alias preserved for downstream readers; Rev 62 Pillar 4 guarantees
    # compost_eligible=False and never tags invoked==0 organs for deletion/pruning.
    autophagy_candidates = integration_gaps

    ledger_only_capabilities = [
        {
            "capability_id": cap_id,
            "available": int(stats["available"]),
            "enabled": int(stats["enabled"]),
            "invoked": int(stats["invoked"]),
            "effective": int(stats["effective"]),
            "tokens_saved_est": int(stats["tokens_saved_est"]),
            "cost_usd_saved": round(float(stats["cost_usd_saved"]), 6),
            "last_ts_utc": stats["last_ts_utc"],
        }
        for cap_id, stats in sorted(ledger_only_stats.items())
    ]

    filtered_organs = organ_rows
    if status_filter is not None and status_filter.strip():
        target_status = status_filter.strip().upper()
        filtered_organs = [row for row in organ_rows if row["status"] == target_status]

    ledger_summary = {
        "total_events": ledger_total_events,
        "effective_events": ledger_effective_events,
        "invoked_events": ledger_invoked_events,
        "quarantined_events": ledger_quarantined_events,
        "tokens_saved_est": ledger_tokens_saved,
        "cost_usd_saved": round(ledger_cost_saved, 6),
    }

    subsystem_counts: dict[str, dict[str, Any]] = {}
    unwired_by_subsystem: dict[str, list[str]] = defaultdict(list)
    for row in organ_rows:
        subsys = _organ_subsystem(row["organ_id"], row["kind"])
        sb = subsystem_counts.setdefault(
            subsys,
            {
                "total": 0,
                "effective_live": 0,
                "invoked_only": 0,
                "wired_idle": 0,
                "unwired": 0,
                "operational_credit": 0.0,
            },
        )
        sb["total"] += 1
        sb[row["status"].lower()] += 1
        if row["operational_credit"] > sb["operational_credit"]:
            sb["operational_credit"] = row["operational_credit"]
        if row["status"] == "UNWIRED" and not _is_private_helper_path(row["rel_path"]):
            unwired_by_subsystem[subsys].append(row["organ_id"])

    unwired_subsystem_gaps = [
        {
            "item_id": f"subsystem:{subsys}",
            "organ_id": subsys,
            "kind": "subsystem",
            "status": "open",
            "discovery_status": "UNWIRED",
            "classification": "UNREALIZED_POTENTIAL",
            "gap_type": "INTEGRATION_GAP",
            "operational_credit": 0.0,
            "compost_eligible": False,
            "owner": "org",
            "owner_scope": "org",
            "diagnostic_checks": ["check_trigger", "check_discovery", "check_consumer"],
            "recommended_action": "investigate_integration_gap",
            "reason": f"{len(mods)} UNWIRED module(s) in domain subsystem {subsys}",
            "depends_on": sorted(mods),
        }
        for subsys, mods in sorted(unwired_by_subsystem.items())
    ]

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": _utc_now_iso(),
        "counts": counts,
        "subsystem_counts": subsystem_counts,
        "digest_banner": "",
        "top_roi_organs": top_roi_organs,
        "integration_gaps": integration_gaps,
        "invoked_only_scars": invoked_only_scars,
        "unwired_subsystem_gaps": unwired_subsystem_gaps,
        "unrealized_potential": unrealized_potential,
        "autophagy_candidates": autophagy_candidates,
        "organs": filtered_organs,
        "ledger_only_capabilities": ledger_only_capabilities,
        "ledger_summary": ledger_summary,
    }
    report["digest_banner"] = format_census_digest(report, max_len=200)
    target_ops_dir = Path(ops_dir) if ops_dir is not None else resolved_ledger.parent
    should_persist_backlog = (
        persist_backlog is True
        or (
            persist_backlog is None
            and resolved_ledger.name == LEDGER_FILENAME
            and target_ops_dir.is_dir()
        )
    )
    if should_persist_backlog and not _is_package_install_path(target_ops_dir):
        try:
            active_subsystem_gap_ids = {g["item_id"] for g in unwired_subsystem_gaps}
            resolve_ids: list[str] = [
                row["organ_id"]
                for row in organ_rows
                if row["invoked"] > 0 or row["effective"] > 0
            ]
            resolve_ids.extend(
                cap["capability_id"]
                for cap in ledger_only_capabilities
                if cap["invoked"] > 0 or cap["effective"] > 0
            )
            drop_ids: list[str] = []
            backlog_file = target_ops_dir / "integration_backlog.json"
            if backlog_file.is_file():
                existing_entries = load_integration_backlog(target_ops_dir).get("entries") or {}
                for item_id, entry in existing_entries.items():
                    if not isinstance(entry, dict):
                        continue
                    kind = str(entry.get("kind") or "")
                    if kind == "python_module":
                        rel_p = str(entry.get("rel_path") or "")
                        org_id = str(entry.get("organ_id") or item_id)
                        if (rel_p and _is_private_helper_path(rel_p)) or org_id.rsplit(".", 1)[-1].startswith("_"):
                            drop_ids.append(item_id)
                    elif item_id.startswith("subsystem:") and item_id not in active_subsystem_gap_ids:
                        resolve_ids.append(item_id)

            backlog_res = upsert_integration_backlog(
                target_ops_dir,
                [*integration_gaps, *unwired_subsystem_gaps],
                source="census",
                resolve_active_ids=resolve_ids,
                drop_item_ids=drop_ids,
            )
            report["integration_backlog_path"] = backlog_res["path"]
        except Exception:
            pass
    if emit_receipt and resolved_ledger.name == LEDGER_FILENAME and resolved_ledger.parent.is_dir():
        try:
            emit_decision_effect(
                "fractalpus.octopus_ledger.census",
                consumer_id="session_start.organ_census_consumer",
                activation_mechanism="session_start:organ_census_completed",
                phase="census",
                before="uncensused",
                after=f"censused:{counts['total']}",
                receipt_id=f"census:{counts['total']}:{counts['effective_live']}",
                effective=True,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                ops_dir=resolved_ledger.parent,
                detail={
                    "total_organs": counts["total"],
                    "native_crates": counts["native_crates"],
                    "integration_gaps": len(integration_gaps),
                },
            )
        except Exception:
            pass
    return report
