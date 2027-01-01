#!/usr/bin/env python3
"""Fail-Closed Must-Be-Wired CI Gate & Blood-Aware Wiring Auditor (Rev 61 + Rev 62).

Pure Python 3.10+ stdlib (``python -I`` / ``PYTHONPATH=""`` safe).

Enforces 4 mandatory rules + Rev 62 Pillars 4 & 6:
  - RULE 1 (Reachability + Real Downstream Consumption): Every non-exempt organ
    under ``fractalpus/`` or ``fractalpus-native/`` must be statically reachable
    from a live non-test entrypoint AND have real downstream consumption (not an
    unused import, TYPE_CHECKING-only import, or silently swallowed no-op call).
  - RULE 2 (No sys.modules-Only Dead Wiring): Rejects ``sys.modules.get('fractalpus.*')``
    without a real import fallback in the same scope.
  - RULE 3 (Live Entrypoint Behavioral Test): Every PR introducing a new organ
    must include a test invoking a live entrypoint with behavioral assertions.
  - RULE 4 (Ledger Provenance Schema): Every write to ``capability_ledger.jsonl``
    must pass canonical string provenance ('live_execution' | 'dry_run' | 'synthetic_test').
  - PILLAR 4 (Reverse Inactivity Interpretation): Organs with ``invoked == 0`` are
    classified as ``INTEGRATION_GAP`` or ``UNREALIZED_POTENTIAL`` — NEVER compost/delete.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import pickle
import re
import subprocess
import sys
import time
import uuid
from collections import Counter, defaultdict, deque
from collections.abc import Iterable, Sequence
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
CANONICAL_PROVENANCES = frozenset({"live_execution", "dry_run", "synthetic_test"})
EXEMPT_BASENAMES = frozenset(
    {"types.py", "models.py", "schema.py", "constants.py", "__init__.py", "__main__.py"}
)
_EXCLUDED_BLOOD_DIRS = frozenset(
    {"neg_compile_test", "negative_compile", "target", ".blood-cache"}
)
_EXCLUDED_PYTHON_DIRS = frozenset({"__pycache__", ".git"})
_EXCLUDED_SCAN_DIRS = frozenset(
    {
        ".git",
        ".ops",
        ".worktrees",
        "target",
        "dist",
        "build",
        "__pycache__",
        "node_modules",
        ".blood-cache",
        "neg_compile_test",
        "negative_compile",
    }
)
_IMPORT_STMT_RE = re.compile(
    r"(?m)(?:^|[;:])[ \t]*(?:from[ \t]+([A-Za-z0-9_.]+)[ \t]+import[ \t]*(\([^)]*\)|[^\n#\\;]*(?:\\\r?\n[^\n#\\;]*)*)"
    r"|import[ \t]+([^\n#\\;]*(?:\\\r?\n[^\n#\\;]*)*))"
)
_IDENT_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\b")
_DYN_IMPORT_LIT_RE = re.compile(
    r"""(?:import_module|__import__|_load_sibling_module|_load_guard_cell)\s*\(\s*['"]([^'"]+)['"]"""
)
_DYN_IMPORT_KIND_RE = re.compile(
    r"""(import_module|__import__|_load_sibling_module|_load_guard_cell)\s*\(\s*['"]([^'"]+)['"]\s*[,)]"""
)


def _strip_inline_py_comment(text: str) -> str:
    if "#" not in text:
        return text
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def _add_exact_module(by_target: dict[str, set[str]], target: str, mod_id: str) -> None:
    if target:
        by_target[target].add(mod_id)


_AMBIGUOUS_IMPORT_RE = re.compile(
    r"(?m)(?:\\\r?\n[ \t]*import\b|\bfrom[ \t]*\\\r?\n|\bimport\b[^\n]*\([^)]*#[^\n]*\)|\b(?:from|import)\b[^\n#]*(?:[ \t]\.|\.[ \t]))"
)
_ANY_DYN_LOADER_RE = re.compile(
    r"\b(?:import_module|__import__|_load_sibling_module|_load_guard_cell)\s*\("
)


def _build_import_mention_index(
    sources: dict[str, str],
    rel_paths: dict[str, str],
    all_nodes: set[str],
) -> tuple[dict[str, set[str]], set[str]]:
    """Build a sound regex reverse-index mapping exact target module IDs -> candidate importers.

    Also returns ``ambiguous_importers`` containing files whose import syntax uses
    backslash continuations before ``import``, ``)`` inside comments within parenthesized
    imports, whitespace around dotted module components, or dynamic loader calls not
    matched as simple single-line literals — those are AST-verified as a sound fallback
    whenever the fast index does not already prove reachability.
    """
    by_target: dict[str, set[str]] = defaultdict(set)
    ambiguous_importers: set[str] = set()
    for mod_id, src in sources.items():
        if "import" in src and _AMBIGUOUS_IMPORT_RE.search(src):
            ambiguous_importers.add(mod_id)
        if any(
            k in src
            for k in ("import_module", "__import__", "_load_sibling_module", "_load_guard_cell")
        ):
            total_calls = len(_ANY_DYN_LOADER_RE.findall(src))
            matched_calls = len(_DYN_IMPORT_KIND_RE.findall(src))
            if total_calls > matched_calls:
                ambiguous_importers.add(mod_id)
        rel = rel_paths.get(mod_id, "")
        cand_pkg = _module_package(rel, mod_id)
        for m in _IMPORT_STMT_RE.finditer(src):
            from_mod, from_names, imp_list = m.group(1), m.group(2), m.group(3)
            if from_mod:
                stripped = from_mod.lstrip(".")
                level = len(from_mod) - len(stripped)
                base = (
                    _resolve_relative_import(cand_pkg, level, stripped or None)
                    if level > 0
                    else from_mod
                )
                if not base:
                    continue
                resolved_base = _resolve_target_module(base, all_nodes)
                if resolved_base:
                    _add_exact_module(by_target, resolved_base, mod_id)
                if from_names:
                    cleaned = _strip_inline_py_comment(from_names.strip("()")).replace("\\", " ")
                    for item in cleaned.split(","):
                        tok = item.strip()
                        if not tok or tok == "*":
                            continue
                        name = tok.split()[0].strip()
                        sub = f"{base}.{name}"
                        if sub in all_nodes:
                            by_target[sub].add(mod_id)
            elif imp_list:
                cleaned = _strip_inline_py_comment(imp_list).replace("\\", " ")
                for item in cleaned.split(","):
                    tok = item.strip()
                    if not tok:
                        continue
                    name = tok.split()[0].strip()
                    if name.startswith(("fractalpus", "hooks", "scripts")):
                        resolved = _resolve_target_module(name, all_nodes)
                        if resolved:
                            _add_exact_module(by_target, resolved, mod_id)
        if (
            "import_module" in src
            or "__import__" in src
            or "_load_sibling_module" in src
            or "_load_guard_cell" in src
        ):
            for dm in _DYN_IMPORT_KIND_RE.finditer(src):
                kind, lit = dm.group(1), dm.group(2).strip()
                if kind == "_load_sibling_module":
                    cand = f"{cand_pkg}.{lit}" if cand_pkg else lit
                    if cand in all_nodes:
                        by_target[cand].add(mod_id)
                elif kind == "_load_guard_cell":
                    cand = f"hooks.guards.{lit}"
                    if cand in all_nodes:
                        by_target[cand].add(mod_id)
                elif lit.startswith(("fractalpus", "hooks", "scripts")):
                    resolved = _resolve_target_module(lit, all_nodes)
                    if resolved:
                        _add_exact_module(by_target, resolved, mod_id)
    return by_target, ambiguous_importers
_EXEMPT_TAG_RE = re.compile(r"#\s*wiring-exempt\s*:(.*)$", re.IGNORECASE)
_CLI_ONLY_TAG_RE = re.compile(r"#\s*cli-only-intentional\s*:(.*)$", re.IGNORECASE)
_EXEMPT_FIELDS_RE = re.compile(
    r"reason\s*=\s*(?P<reason>.+?)\s+expiry\s*=\s*(?P<expiry>\d{4}-\d{2}-\d{2})\b"
    r"|expiry\s*=\s*(?P<expiry2>\d{4}-\d{2}-\d{2})\s+reason\s*=\s*(?P<reason2>.+?)\s*$",
    re.IGNORECASE,
)
_HOOK_PY_PATH_RE = re.compile(r"(?:\./)?(hooks/[A-Za-z0-9_./-]+\.py)\b")
_BLOOD_PKG_NAME_RE = re.compile(r'^\s*name\s*:\s*"([^"]+)"', re.MULTILINE)
_BLOOD_DEP_PATH_RE = re.compile(
    r'Dep\s*\{\s*name\s*:\s*"([^"]+)"[^}]*\.Path\s*\{\s*path\s*:\s*"([^"]+)"',
    re.DOTALL,
)
_BLOOD_FORMAL_VERIFY_DEP_RE = re.compile(
    r'Dep\s*\{\s*name\s*:\s*"verify"\s*,\s*source\s*:\s*\.Blood\b'
)
_BLOOD_PKG_ENTRY_RE = re.compile(r"^\s*entry\s*:", re.MULTILINE)
_BLOOD_EMPTY_CAPS_RE = re.compile(r"^\s*caps\s*:\s*\[\s*\]", re.MULTILINE)
_BLOOD_MEMBERS_RE = re.compile(r"members\s*:\s*\[([^\]]*)\]", re.DOTALL)
_BLOOD_QUOTED_RE = re.compile(r'"([^"]+)"')
_BLOOD_TEST_FN_RE = re.compile(r"(?:@test\b|\bfn\s+test_[A-Za-z0-9_]*\s*\()")
_LEDGER_WRITER_MARKERS = (
    "capability_ledger.jsonl",
    "LEDGER_FILENAME",
    "emit_organ_event",
    "record_organ_activation",
    "emit_capability_event",
    "record_capability_event",
)
_LEDGER_CALL_NAMES = frozenset(
    {
        "emit_organ_event",
        "record_organ_activation",
        "emit_capability_event",
        "record_capability_event",
    }
)
_RUNTIME_AUTONOMIC_SEAM_MODULES: dict[str, tuple[str, ...]] = {
    "fractalpus/bus": ("__init__.py", "launch.py", "retire.py"),
    "fractalpus/mcp_server": ("server.py", "tools.py"),
    "fractalpus/autopilot": (
        "__init__.py",
        "daemon_supervisor.py",
        "multi_repo_hub.py",
        "heartbeat_supervisor.py",
    ),
    "fractalpus/smartscripts": ("dag_executor.py",),
    "fractalpus/ghost_hands": ("runner.py",),
    "fractalpus/supervisor": ("__init__.py",),
    "fractalpus/consolidation": ("__init__.py", "sleep_engine.py"),
    "fractalpus/octopus_bootstrap": ("__init__.py", "day0.py"),
    "scripts": ("org_bus.py",),
}
_RUNTIME_AUTONOMIC_ENTRYPOINTS: frozenset[str] = frozenset(
    f"{pkg}/{mod}"
    for pkg, mods in _RUNTIME_AUTONOMIC_SEAM_MODULES.items()
    for mod in mods
)
_SUGGESTED_LIVE_SEAM_DIRS: tuple[str, ...] = (
    "hooks/",
    "fractalpus/bus/",
    "fractalpus/release_train/",
    "fractalpus/mcp_server/",
    "fractalpus/consolidation/",
    "fractalpus/supervisor/",
    "fractalpus/octopus_bootstrap/",
)
_SUGGESTED_LIVE_SEAMS: tuple[str, ...] = (
    _SUGGESTED_LIVE_SEAM_DIRS[0],
    _SUGGESTED_LIVE_SEAM_DIRS[1],
    *(
        f"fractalpus/autopilot/{mod}"
        for mod in _RUNTIME_AUTONOMIC_SEAM_MODULES["fractalpus/autopilot"]
        if mod != "__init__.py"
    ),
    _SUGGESTED_LIVE_SEAM_DIRS[2],
    "fractalpus/smartscripts/dag_executor.py",
    "fractalpus/ghost_hands/runner.py",
    "fractalpus/ghost_hands/studio*.py",
    *_SUGGESTED_LIVE_SEAM_DIRS[3:],
    "scripts/org_bus.py",
)
_CLI_PASSIVE_ENTRYPOINTS = frozenset(
    {
        "fractalpus/cli.py",
        "fractalpus/commands/__init__.py",
        "fractalpus/org_bus.py",
        "scripts/fractalpus_cli.py",
        "scripts/routing_bandit.py",
    }
)
_AUTONOMIC_ORGAN_PREFIXES: tuple[str, ...] = (
    "fractalpus/metacognition/",
    "fractalpus/reopen_radar/",
    "fractalpus/evals/",
    "fractalpus/eval/",
    "fractalpus/faculty_formation/",
    "fractalpus/specialization/",
    "fractalpus/routing/",
    "fractalpus/rsi/",
    "fractalpus/planner_council/",
)
_KNOWN_LIVE_ENTRYPOINTS = (
    _RUNTIME_AUTONOMIC_ENTRYPOINTS
    | _CLI_PASSIVE_ENTRYPOINTS
    | frozenset(
        {
            "scripts/init_org.py",
            "scripts/upgrade.py",
            "scripts/anti_theater_guard.py",
            "scripts/check_organ_wiring.py",
        }
    )
)


def _is_autonomic_organ_path(rel_path: str) -> bool:
    norm = _norm_path(rel_path)
    return any(norm.startswith(prefix) for prefix in _AUTONOMIC_ORGAN_PREFIXES)


def _is_cli_shelfware_candidate(rel_path: str) -> bool:
    norm = _norm_path(rel_path)
    name = Path(norm).name
    if _is_autonomic_organ_path(norm):
        return True
    if norm.startswith("fractalpus/autopilot/"):
        return not name.endswith("_crucible.py") and norm not in {
            "fractalpus/autopilot/daemon_supervisor.py",
            "fractalpus/autopilot/multi_repo_hub.py",
            "fractalpus/autopilot/heartbeat_supervisor.py",
            "fractalpus/autopilot/__init__.py",
        }
    if norm.startswith("fractalpus/release_train/"):
        return not name.endswith("_crucible.py") and name != "__init__.py"
    if norm.startswith("fractalpus/vitals/"):
        return name != "__init__.py"
    if norm.startswith("fractalpus/smartscripts/"):
        return (
            not name.endswith("_crucible.py")
            and norm != "fractalpus/smartscripts/dag_executor.py"
            and name != "__init__.py"
        )
    if norm.startswith("fractalpus/ghost_hands/"):
        return name != "__init__.py"
    if norm.startswith("fractalpus/upgrade_cells/"):
        return name != "__init__.py"
    if norm.startswith("fractalpus/quality/"):
        return name != "__init__.py"
    return False


def _is_cli_barrier_rel_path(rel_path: str) -> bool:
    """Return True for CLI dispatcher modules that must not bridge runtime seams to shelfware."""
    norm = _norm_path(rel_path)
    return (
        norm == "fractalpus/cli.py"
        or norm == "scripts/fractalpus_cli.py"
        or norm.startswith("fractalpus/commands/")
    )


def _is_runtime_autonomic_entrypoint(
    mod_id: str,
    rel_paths: dict[str, str],
    active_hooks: set[str],
) -> bool:
    rel = _norm_path(rel_paths.get(mod_id, ""))
    if not rel:
        return False
    return (
        rel in active_hooks
        or rel in _RUNTIME_AUTONOMIC_ENTRYPOINTS
        or rel.startswith(
            (
                "hooks/",
                "fractalpus/bus/",
                "fractalpus/mcp_server/",
                "fractalpus/consolidation/",
                "fractalpus/supervisor/",
                "fractalpus/octopus_bootstrap/",
            )
        )
        or (rel.startswith("fractalpus/ghost_hands/") and Path(rel).name.startswith("studio"))
    )


def _iter_files_pruned(
    base: Path,
    *,
    suffix: str,
    excluded_dirs: frozenset[str] = _EXCLUDED_SCAN_DIRS,
) -> list[Path]:
    """Walk ``base`` via ``os.walk`` pruning ignored directories in-place."""
    if not base.is_dir():
        return []
    found: list[Path] = []
    case_insensitive = sys.platform == "win32"
    suffix_check = suffix.lower() if case_insensitive else suffix
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in excluded_dirs)
        for fn in filenames:
            fn_check = fn.lower() if case_insensitive else fn
            if fn_check.endswith(suffix_check):
                found.append(Path(dirpath) / fn)
    found.sort()
    return found


def _norm_path(raw: str) -> str:
    return raw.replace("\\", "/").lstrip("./")


def _path_to_module_id(rel_path: str) -> str:
    parts = list(Path(rel_path).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _module_package(rel_path: str, module_id: str) -> str:
    if rel_path.endswith("/__init__.py") or rel_path == "__init__.py":
        return module_id
    return module_id.rsplit(".", 1)[0] if "." in module_id else ""


def _is_test_rel_path(rel_path: str) -> bool:
    norm = _norm_path(rel_path)
    parts = Path(norm).parts
    lower_parts = [p.lower() for p in parts]
    if any(p in {"tests", "test", "__pycache__", "neg_compile_test", "negative_compile"} for p in lower_parts):
        return True
    name = Path(norm).name.lower()
    return (
        name.startswith("test_") or name.endswith(("_test.py", "_tests.blood", "_test.blood"))
    )


def _is_static_exempt_python(rel_path: str) -> str | None:
    norm = _norm_path(rel_path)
    if _is_test_rel_path(norm):
        return "test_file"
    name = Path(norm).name
    if name in EXEMPT_BASENAMES:
        return f"exempt_basename:{name}"
    if name.startswith("_"):
        return "private_helper"
    return None


def parse_wiring_exemption(source: str, today: date) -> dict[str, Any] | None:
    """Parse ``# wiring-exempt: reason=<...> expiry=YYYY-MM-DD`` comment."""
    for lineno, line in enumerate(source.splitlines(), start=1):
        tag = _EXEMPT_TAG_RE.search(line)
        if not tag:
            continue
        body = tag.group(1).strip()
        match = _EXEMPT_FIELDS_RE.search(body)
        if not match:
            return {"status": "malformed", "line": lineno, "raw": body}
        reason = (match.group("reason") or match.group("reason2") or "").strip().strip('"').strip("'")
        expiry_str = (match.group("expiry") or match.group("expiry2") or "").strip()
        if not reason or reason in {"<...>", "TODO", "TBD"}:
            return {"status": "malformed", "line": lineno, "raw": body}
        try:
            expiry_date = date.fromisoformat(expiry_str)
        except ValueError:
            return {"status": "malformed", "line": lineno, "raw": body}
        if today > expiry_date:
            return {
                "status": "expired",
                "line": lineno,
                "reason": reason,
                "expiry": expiry_str,
                "today": today.isoformat(),
            }
        return {
            "status": "valid",
            "line": lineno,
            "reason": reason,
            "expiry": expiry_str,
        }
    return None


def parse_cli_only_exemption(source: str, today: date) -> dict[str, Any] | None:
    """Parse ``# cli-only-intentional: reason=<...> expiry=YYYY-MM-DD`` comment."""
    for lineno, line in enumerate(source.splitlines(), start=1):
        tag = _CLI_ONLY_TAG_RE.search(line)
        if not tag:
            continue
        body = tag.group(1).strip()
        match = _EXEMPT_FIELDS_RE.search(body)
        if not match:
            return {"status": "malformed", "line": lineno, "raw": body}
        reason = (match.group("reason") or match.group("reason2") or "").strip().strip('"').strip("'")
        expiry_str = (match.group("expiry") or match.group("expiry2") or "").strip()
        if not reason or reason in {"<...>", "TODO", "TBD"}:
            return {"status": "malformed", "line": lineno, "raw": body}
        try:
            expiry_date = date.fromisoformat(expiry_str)
        except ValueError:
            return {"status": "malformed", "line": lineno, "raw": body}
        if today > expiry_date:
            return {
                "status": "expired",
                "line": lineno,
                "reason": reason,
                "expiry": expiry_str,
                "today": today.isoformat(),
            }
        return {
            "status": "valid",
            "line": lineno,
            "reason": reason,
            "expiry": expiry_str,
        }
    return None


def parse_active_hooks_from_json(repo_root: Path) -> set[str]:
    """Dynamically parse active ``hooks/*.py`` entrypoints from ``hooks.json``."""
    hooks_json = repo_root / "hooks.json"
    if not hooks_json.is_file():
        return set()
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
                for m in _HOOK_PY_PATH_RE.finditer(cmd.replace("\\", "/")):
                    active.add(_norm_path(m.group(1)))
            for val in node.values():
                _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    if isinstance(data, dict):
        for group in data.values():
            _walk(group)
    return active


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return bool(isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")


def _iter_runtime_nodes(tree: ast.AST) -> Iterable[ast.AST]:
    """Walk AST skipping ``if TYPE_CHECKING:`` branches."""
    stack: list[ast.AST] = [tree]
    while stack:
        current = stack.pop()
        if isinstance(current, ast.If) and _is_type_checking_if(current):
            stack.extend(current.orelse)
            continue
        yield current
        stack.extend(ast.iter_child_nodes(current))


def _resolve_relative_import(package: str, level: int, module: str | None) -> str | None:
    pkg_parts = package.split(".") if package else []
    up = level - 1
    if up > len(pkg_parts):
        return None
    base_parts = pkg_parts[: len(pkg_parts) - up] if up > 0 else pkg_parts
    if module:
        base_parts = base_parts + module.split(".")
    resolved = ".".join(part for part in base_parts if part)
    return resolved or None


def _declares_cell_registration(tree: ast.Module, package: str) -> str | None:
    """Return parent registry package when module self-registers as a cell."""
    if package == "fractalpus.mcp_server.gen3_organs":
        has_meta = False
        has_handle = False
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "ORGAN_META" for t in node.targets)
            ) or (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == "ORGAN_META"
            ):
                has_meta = True
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "handle":
                has_handle = True
        if has_meta and has_handle:
            return package
    rules: dict[str, tuple[str, str, str]] = {
        "fractalpus.commands": ("COMMAND_SPEC", "CommandSpec", "register_command"),
        "fractalpus.bus": ("BUS_COMMAND_SPEC", "BusCommandSpec", "register_bus_command"),
        "fractalpus.organ_probes": ("ORGAN_PROBE", "OrganProbe", "register_organ_probe"),
    }
    for prefix, (spec_name, ctor_name, dec_name) in rules.items():
        if package != prefix and not package.startswith(prefix + "."):
            continue
        for node in tree.body:
            if (
                isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == spec_name for t in node.targets)
                and isinstance(node.value, ast.Call)
                and (
                    (isinstance(node.value.func, ast.Name) and node.value.func.id == ctor_name)
                    or (isinstance(node.value.func, ast.Attribute) and node.value.func.attr == ctor_name)
                )
            ):
                return prefix
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                isinstance(d, ast.Call)
                and (
                    (isinstance(d.func, ast.Name) and d.func.id == dec_name)
                    or (isinstance(d.func, ast.Attribute) and d.func.attr == dec_name)
                )
                for d in node.decorator_list
            ):
                return prefix
            if (
                isinstance(node, ast.Expr)
                and isinstance(node.value, ast.Call)
                and (
                    (isinstance(node.value.func, ast.Name) and node.value.func.id == dec_name)
                    or (isinstance(node.value.func, ast.Attribute) and node.value.func.attr == dec_name)
                )
            ):
                return prefix
    return None


def _extract_dynamic_import_literal(node: ast.Call) -> str | None:
    func = node.func
    is_dyn = (isinstance(func, ast.Name) and func.id == "__import__") or (
        isinstance(func, ast.Attribute) and func.attr == "import_module"
    )
    if not is_dyn or not node.args:
        return None
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        val = first.value.strip()
        if val.startswith("fractalpus"):
            return val
    return None


def _resolve_target_module(name: str, known_modules: set[str]) -> str | None:
    if name in known_modules:
        return name
    if name.startswith("fractalpus."):
        parts = name.split(".")
        for idx in range(len(parts) - 1, 0, -1):
            cand = ".".join(parts[:idx])
            if cand in known_modules:
                return cand
    return None


def _extract_excluded_module_names(tree: ast.Module) -> set[str]:
    """Extract literal module names assigned to ``_EXCLUDED_MODULES``."""
    excluded: set[str] = set()
    for node in tree.body:
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets = node.targets
            value = node.value
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
            value = node.value
        if value is None or not any(
            isinstance(t, ast.Name) and t.id == "_EXCLUDED_MODULES" for t in targets
        ):
            continue
        seq: ast.expr | None = value
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id in {"frozenset", "set", "tuple", "list"}
            and value.args
        ):
            seq = value.args[0]
        if isinstance(seq, (ast.Set, ast.List, ast.Tuple)):
            for elt in seq.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    excluded.add(elt.value.strip())
    return excluded


def _extract_dynamic_hook_edges(
    tree: ast.Module,
    *,
    rel_path: str,
    package: str,
    known_modules: set[str],
    rel_paths: dict[str, str],
) -> set[str]:
    """Extract dynamic sibling/guard-cell loading edges in ``hooks/`` and ``pkgutil`` packages."""
    norm_rel = _norm_path(rel_path)
    is_hooks = norm_rel.startswith("hooks/")
    is_pkg_init = norm_rel.endswith("/__init__.py")
    if not is_hooks and not is_pkg_init:
        return set()

    edges: set[str] = set()
    has_iter_modules = False
    has_import_module = False
    has_py_glob = False

    for node in _iter_runtime_nodes(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        fname = (
            func.id
            if isinstance(func, ast.Name)
            else (func.attr if isinstance(func, ast.Attribute) else None)
        )
        if is_hooks and fname == "_load_sibling_module" and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                target_name = first.value.strip()
                cand = f"{package}.{target_name}" if package else target_name
                if cand in known_modules:
                    edges.add(cand)
        elif is_hooks and fname == "_load_guard_cell" and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                target_name = first.value.strip()
                cand = f"hooks.guards.{target_name}"
                if cand in known_modules:
                    edges.add(cand)
        elif is_pkg_init:
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "iter_modules"
                and isinstance(func.value, ast.Name)
                and func.value.id == "pkgutil"
            ):
                has_iter_modules = True
            elif (
                isinstance(func, ast.Attribute)
                and func.attr == "import_module"
                and isinstance(func.value, ast.Name)
                and func.value.id == "importlib"
            ) or (isinstance(func, ast.Name) and func.id == "import_module"):
                has_import_module = True
            elif (
                is_hooks
                and isinstance(func, ast.Attribute)
                and func.attr == "glob"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == "*.py"
            ):
                has_py_glob = True

    should_link_siblings = (is_hooks and is_pkg_init and (has_iter_modules or has_py_glob)) or (
        is_pkg_init and has_iter_modules and has_import_module
    )
    if should_link_siblings:
        mod_id = _path_to_module_id(norm_rel)
        prefix = mod_id + "."
        excluded = _extract_excluded_module_names(tree)
        for sib_id in known_modules:
            if not sib_id.startswith(prefix) or "." in sib_id[len(prefix) :]:
                continue
            sib_rel = rel_paths.get(sib_id, "")
            sib_name = Path(sib_rel).name if sib_rel else sib_id.rsplit(".", 1)[-1]
            sib_stem = Path(sib_rel).stem if sib_rel else sib_name
            if sib_name.startswith("_") or sib_stem in excluded or _is_test_rel_path(sib_rel):
                continue
            edges.add(sib_id)

    return edges


def _extract_all_literal_names(tree: ast.Module) -> set[str]:
    """Extract literal string names declared in module-level ``__all__``."""
    names: set[str] = set()

    def _collect_seq(expr: ast.expr | None) -> None:
        if expr is None:
            return
        if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
            for elt in expr.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    names.add(elt.value)
        elif (
            isinstance(expr, ast.BinOp)
            and isinstance(expr.op, ast.Add)
        ):
            _collect_seq(expr.left)
            _collect_seq(expr.right)

    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
        ) or (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
        ) or (
            isinstance(node, ast.AugAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
            and isinstance(node.op, ast.Add)
        ):
            _collect_seq(node.value)
        elif (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and isinstance(node.value.func.value, ast.Name)
            and node.value.func.value.id == "__all__"
            and node.value.func.attr == "extend"
            and node.value.args
        ):
            _collect_seq(node.value.args[0])
    return names


def _iter_module_level_runtime_stmts(stmts: list[ast.stmt]) -> Iterable[ast.stmt]:
    """Yield runtime module-level statements, skipping ``TYPE_CHECKING`` and defs."""
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(stmt, ast.If) and _is_type_checking_if(stmt):
            yield from _iter_module_level_runtime_stmts(stmt.orelse)
            continue
        yield stmt
        if isinstance(stmt, (ast.If, ast.While, ast.For, ast.AsyncFor, ast.With, ast.AsyncWith, ast.Try)):
            for branch_name in ("body", "orelse", "finalbody"):
                branch = getattr(stmt, branch_name, None)
                if branch:
                    yield from _iter_module_level_runtime_stmts(branch)
            for h in getattr(stmt, "handlers", ()):
                yield from _iter_module_level_runtime_stmts(h.body)


def _extract_facade_getters(
    tree: ast.Module,
    *,
    mod_id: str,
    package: str,
    known_modules: set[str],
) -> dict[str, str]:
    """Return ``{f'{mod_id}.{fn_name}': target_mod}`` for simple module-returning getters.

    Matches top-level zero-arg functions whose body (ignoring docstring) imports a
    known module and immediately returns that imported local name — e.g.::

        def launch_facade():
            import fractalpus.bus.launch as _launch
            return _launch
    """
    getters: dict[str, str] = {}
    for stmt in tree.body:
        if not isinstance(stmt, ast.FunctionDef):
            continue
        if stmt.args.args or stmt.args.posonlyargs or stmt.args.kwonlyargs:
            continue
        body = list(stmt.body)
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            body = body[1:]
        if len(body) != 2:
            continue
        imp_stmt, ret_stmt = body
        if not (isinstance(ret_stmt, ast.Return) and isinstance(ret_stmt.value, ast.Name)):
            continue
        ret_name = ret_stmt.value.id
        target_mod: str | None = None
        if isinstance(imp_stmt, ast.Import) and len(imp_stmt.names) == 1:
            alias = imp_stmt.names[0]
            local = alias.asname or alias.name.split(".", 1)[0]
            if local == ret_name:
                target_mod = _resolve_target_module(alias.name, known_modules)
        elif isinstance(imp_stmt, ast.ImportFrom) and len(imp_stmt.names) == 1:
            alias = imp_stmt.names[0]
            local = alias.asname or alias.name
            if local == ret_name:
                base = (
                    _resolve_relative_import(package, imp_stmt.level, imp_stmt.module)
                    if imp_stmt.level > 0
                    else imp_stmt.module
                )
                if base:
                    sub = f"{base}.{alias.name}"
                    target_mod = sub if sub in known_modules else _resolve_target_module(base, known_modules)
        if target_mod:
            getters[f"{mod_id}.{stmt.name}"] = target_mod
    return getters


def _extract_facade_getter_call_attrs(
    tree: ast.Module,
    *,
    package: str,
    known_modules: set[str],
) -> dict[str, set[str]]:
    """Return ``{getter_fqn: set_of_attrs_accessed_on_result}`` for ``v = getter(); v.attr``."""
    imported_getters: dict[str, str] = {}
    for stmt in _iter_module_level_runtime_stmts(tree.body):
        if isinstance(stmt, ast.ImportFrom):
            base = (
                _resolve_relative_import(package, stmt.level, stmt.module)
                if stmt.level > 0
                else stmt.module
            )
            if not base or base not in known_modules:
                continue
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                imported_getters[local] = f"{base}.{alias.name}"

    if not imported_getters:
        return {}

    attrs_by_getter: dict[str, set[str]] = defaultdict(set)

    def _scan_scope(stmts: list[ast.stmt]) -> None:
        bound_vars: dict[str, str] = {}
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                _scan_scope(node.body)
                continue
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Assign)
                    and len(sub.targets) == 1
                    and isinstance(sub.targets[0], ast.Name)
                    and isinstance(sub.value, ast.Call)
                    and isinstance(sub.value.func, ast.Name)
                    and not sub.value.args
                    and not sub.value.keywords
                    and sub.value.func.id in imported_getters
                ):
                    bound_vars[sub.targets[0].id] = imported_getters[sub.value.func.id]
        if not bound_vars:
            return
        for node in stmts:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Attribute)
                    and isinstance(sub.value, ast.Name)
                    and sub.value.id in bound_vars
                ):
                    attrs_by_getter[bound_vars[sub.value.id]].add(sub.attr)

    _scan_scope(tree.body)
    return {k: set(v) for k, v in attrs_by_getter.items()}


def _extract_reexport_map(
    tree: ast.Module,
    *,
    package: str,
    known_modules: set[str],
) -> dict[str, set[str]]:
    """Return ``{target_mod: set_of_reexported_local_names}`` for explicit re-exports.

    A binding is considered re-exported if and only if:
      - it is listed in the module's literal ``__all__``, OR
      - it uses a PEP 484 redundant re-export alias (``from target import sym as sym``
        or ``import target as target``).
    """
    all_names = _extract_all_literal_names(tree)
    reexports: dict[str, set[str]] = defaultdict(set)

    for stmt in _iter_module_level_runtime_stmts(tree.body):
        if isinstance(stmt, ast.ImportFrom):
            base = (
                _resolve_relative_import(package, stmt.level, stmt.module)
                if stmt.level > 0
                else stmt.module
            )
            if not base:
                continue
            resolved_base = _resolve_target_module(base, known_modules)
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                sub = f"{base}.{alias.name}"
                local = alias.asname or alias.name
                target_mod = sub if sub in known_modules else resolved_base
                if not target_mod:
                    continue
                is_redundant_alias = alias.asname is not None and alias.asname == alias.name
                if is_redundant_alias or local in all_names:
                    reexports[target_mod].add(local)
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.asname is not None and alias.asname == alias.name:
                    resolved = _resolve_target_module(alias.name, known_modules)
                    if resolved:
                        reexports[resolved].add(alias.asname)

    return {k: set(v) for k, v in reexports.items()}


def _extract_runtime_import_bindings(
    tree: ast.Module,
    *,
    package: str,
    known_modules: set[str],
) -> tuple[set[str], dict[str, list[tuple[str, str | None]]]]:
    """Return (edge_targets, {target_module: [(local_name, attr_tail_or_None), ...]})."""
    edges: set[str] = set()
    bindings: dict[str, list[tuple[str, str | None]]] = defaultdict(list)

    for node in _iter_runtime_nodes(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                resolved = _resolve_target_module(alias.name, known_modules)
                if not resolved:
                    continue
                edges.add(resolved)
                if alias.asname:
                    bindings[resolved].append((alias.asname, None))
                else:
                    root_name = alias.name.split(".", 1)[0]
                    tail = alias.name.split(".", 1)[1] if "." in alias.name else None
                    bindings[resolved].append((root_name, tail))
        elif isinstance(node, ast.ImportFrom):
            base = (
                _resolve_relative_import(package, node.level, node.module)
                if node.level > 0
                else node.module
            )
            if not base:
                continue
            resolved_base = _resolve_target_module(base, known_modules)
            if resolved_base:
                edges.add(resolved_base)
            for alias in node.names:
                if alias.name == "*":
                    if resolved_base:
                        bindings[resolved_base].append(("*", None))
                    continue
                sub = f"{base}.{alias.name}"
                local = alias.asname or alias.name
                if sub in known_modules:
                    edges.add(sub)
                    bindings[sub].append((local, None))
                elif resolved_base:
                    bindings[resolved_base].append((local, None))
        elif isinstance(node, ast.Call):
            dyn = _extract_dynamic_import_literal(node)
            if not dyn:
                continue
            resolved = _resolve_target_module(dyn, known_modules)
            if resolved:
                edges.add(resolved)
                bindings[resolved].append(("__dynamic__", None))

    return edges, bindings


def _is_silent_except_handler(handler: ast.ExceptHandler) -> bool:
    if not handler.body:
        return True
    if len(handler.body) == 1:
        stmt = handler.body[0]
        if isinstance(stmt, ast.Pass):
            return True
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
            return True
        if isinstance(stmt, ast.Return) and (
            stmt.value is None
            or (isinstance(stmt.value, ast.Constant) and stmt.value.value in (None, False, 0))
        ):
            return True
    return False


def _collect_binding_refs(node: ast.AST) -> tuple[set[str], set[str]]:
    """Single-pass iterative collection of loaded variable names and dotted attr prefixes."""
    loaded_names: set[str] = set()
    attr_chains: set[str] = set()
    stack: list[ast.AST] = [node]
    while stack:
        sub = stack.pop()
        sub_type = type(sub)
        if sub_type is ast.Name:
            if isinstance(sub.ctx, ast.Load):
                loaded_names.add(sub.id)
            continue
        if sub_type is ast.Attribute:
            chain: list[str] = [sub.attr]
            cur: ast.AST = sub.value
            while type(cur) is ast.Attribute:
                chain.append(cur.attr)
                cur = cur.value
            if type(cur) is ast.Name:
                chain.reverse()
                acc = cur.id
                for part in chain:
                    acc = f"{acc}.{part}"
                    attr_chains.add(acc)
            # Still push inner expressions (e.g., call args inside `foo(bar).baz`)
            stack.append(cur)
            continue
        stack.extend(ast.iter_child_nodes(sub))
    return loaded_names, attr_chains


def _refs_match_binding(
    loaded_names: set[str],
    attr_chains: set[str],
    binding_list: list[tuple[str, str | None]],
) -> bool:
    for local_name, attr_tail in binding_list:
        if local_name in {"*", "__dynamic__"}:
            return True
        if not attr_tail:
            if local_name in loaded_names:
                return True
        elif f"{local_name}.{attr_tail}" in attr_chains:
            return True
    return False


def _node_references_binding(node: ast.AST, local_name: str, attr_tail: str | None) -> bool:
    if local_name in {"*", "__dynamic__"}:
        return True
    loaded_names, attr_chains = _collect_binding_refs(node)
    if not attr_tail:
        return local_name in loaded_names
    return f"{local_name}.{attr_tail}" in attr_chains


def _is_all_assignment(stmt: ast.stmt) -> bool:
    return isinstance(stmt, ast.Assign) and all(
        isinstance(t, ast.Name) and t.id == "__all__" for t in stmt.targets
    )


def _collect_loaded_names_single(stmt: ast.stmt) -> set[str]:
    names: set[str] = set()
    for sub in _iter_runtime_nodes(stmt):
        if type(sub) is ast.Name and isinstance(sub.ctx, ast.Load):
            names.add(sub.id)
    return names


def _collect_loaded_names(stmts: list[ast.stmt], skip_node: ast.AST) -> set[str]:
    names: set[str] = set()
    for stmt in stmts:
        if stmt is skip_node:
            continue
        names.update(_collect_loaded_names_single(stmt))
    return names


def _scope_has_real_consumption(
    stmts: list[ast.stmt],
    binding_list: list[tuple[str, str | None]],
    *,
    in_silent_try: bool = False,
    outer_loaded_names: frozenset[str] = frozenset(),
) -> bool:
    """Return True if any statement in ``stmts`` genuinely consumes an imported binding."""
    # Lazy scope-level loaded-name occurrence counter (O(N) instead of O(N^2) per Assign).
    name_stmt_count: Counter[str] | None = None
    stmt_loaded_cache: dict[int, set[str]] | None = None

    def _ensure_loaded_cache() -> tuple[Counter[str], dict[int, set[str]]]:
        nonlocal name_stmt_count, stmt_loaded_cache
        if name_stmt_count is None or stmt_loaded_cache is None:
            name_stmt_count = Counter()
            stmt_loaded_cache = {}
            for i, s in enumerate(stmts):
                loaded = _collect_loaded_names_single(s)
                stmt_loaded_cache[i] = loaded
                name_stmt_count.update(loaded)
        return name_stmt_count, stmt_loaded_cache

    def _loaded_elsewhere_intersects(assigned_names: set[str], skip_idx: int) -> bool:
        counts, cache = _ensure_loaded_cache()
        skip_loaded = cache.get(skip_idx, set())
        return any(
            counts[n] > (1 if n in skip_loaded else 0)
            for n in assigned_names
        )

    def _outer_names_for_child(skip_idx: int) -> frozenset[str]:
        counts, cache = _ensure_loaded_cache()
        skip_loaded = cache.get(skip_idx, set())
        elsewhere = {n for n, c in counts.items() if c > (1 if n in skip_loaded else 0)}
        return outer_loaded_names | elsewhere

    for idx, stmt in enumerate(stmts):
        if isinstance(stmt, (ast.Import, ast.ImportFrom)) or _is_all_assignment(stmt):
            continue
        if isinstance(stmt, ast.If) and _is_type_checking_if(stmt):
            child_outer = _outer_names_for_child(idx)
            if _scope_has_real_consumption(
                stmt.orelse,
                binding_list,
                in_silent_try=in_silent_try,
                outer_loaded_names=child_outer,
            ):
                return True
            continue
        if isinstance(stmt, ast.Try):
            silent = bool(stmt.handlers) and all(_is_silent_except_handler(h) for h in stmt.handlers)
            child_outer = _outer_names_for_child(idx)
            if _scope_has_real_consumption(
                stmt.body,
                binding_list,
                in_silent_try=in_silent_try or silent,
                outer_loaded_names=child_outer,
            ):
                return True
            if _scope_has_real_consumption(
                stmt.orelse,
                binding_list,
                in_silent_try=in_silent_try,
                outer_loaded_names=child_outer,
            ):
                return True
            if _scope_has_real_consumption(
                stmt.finalbody,
                binding_list,
                in_silent_try=in_silent_try,
                outer_loaded_names=child_outer,
            ):
                return True
            for h in stmt.handlers:
                if _scope_has_real_consumption(
                    h.body,
                    binding_list,
                    in_silent_try=in_silent_try,
                    outer_loaded_names=child_outer,
                ):
                    return True
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if stmt.decorator_list:
                for d in stmt.decorator_list:
                    ln, ac = _collect_binding_refs(d)
                    if _refs_match_binding(ln, ac, binding_list):
                        return True
            if _scope_has_real_consumption(stmt.body, binding_list, in_silent_try=False):
                return True
            continue
        if isinstance(stmt, ast.ClassDef):
            for b in (*stmt.bases, *stmt.decorator_list):
                ln, ac = _collect_binding_refs(b)
                if _refs_match_binding(ln, ac, binding_list):
                    return True
            if _scope_has_real_consumption(stmt.body, binding_list, in_silent_try=False):
                return True
            continue
        if isinstance(stmt, (ast.If, ast.While, ast.For, ast.AsyncFor, ast.With, ast.AsyncWith)):
            header_nodes: list[ast.AST] = []
            if isinstance(stmt, (ast.If, ast.While)):
                header_nodes.append(stmt.test)
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                header_nodes.append(stmt.iter)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                header_nodes.extend(item.context_expr for item in stmt.items)
            for h in header_nodes:
                ln, ac = _collect_binding_refs(h)
                if _refs_match_binding(ln, ac, binding_list):
                    return True
            child_outer = _outer_names_for_child(idx)
            if _scope_has_real_consumption(
                stmt.body,
                binding_list,
                in_silent_try=in_silent_try,
                outer_loaded_names=child_outer,
            ):
                return True
            orelse = getattr(stmt, "orelse", [])
            if orelse and _scope_has_real_consumption(
                orelse,
                binding_list,
                in_silent_try=in_silent_try,
                outer_loaded_names=child_outer,
            ):
                return True
            continue

        # Leaf statements: Assign, AnnAssign, AugAssign, Return, Yield, Assert, Raise, Expr
        if isinstance(stmt, (ast.Return, ast.Assert, ast.Raise)):
            ln, ac = _collect_binding_refs(stmt)
            if _refs_match_binding(ln, ac, binding_list):
                return True
            continue
        if isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            value = stmt.value
            if value is None:
                continue
            ln, ac = _collect_binding_refs(value)
            if not _refs_match_binding(ln, ac, binding_list):
                continue
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            # Assigning into an attribute/subscript mutates downstream state directly.
            if any(isinstance(t, (ast.Attribute, ast.Subscript)) for t in targets):
                return True
            assigned_names = {
                sub.id
                for t in targets
                for sub in ast.walk(t)
                if isinstance(sub, ast.Name) and sub.id != "_"
            }
            if not assigned_names:
                continue
            if _loaded_elsewhere_intersects(assigned_names, idx):
                return True
            if not in_silent_try and (assigned_names & outer_loaded_names):
                return True
            # Module-level constant/spec exports used by callers (e.g. COMMAND_SPEC = ...)
            if any(n.isupper() for n in assigned_names):
                return True
            continue
        if isinstance(stmt, ast.Expr):
            val = stmt.value
            if isinstance(val, ast.Call):
                # Passing the imported symbol/result as an argument to another call consumes it.
                arg_nodes = [*val.args, *(kw.value for kw in val.keywords)]
                matched_arg = False
                for arg in arg_nodes:
                    ln, ac = _collect_binding_refs(arg)
                    if _refs_match_binding(ln, ac, binding_list):
                        matched_arg = True
                        break
                if matched_arg:
                    return True
                # Direct call `mod.fn(...)` as bare Expr: reject if swallowed in silent try
                # OR zero-arg discarded ping; allow state-mutating calls with non-literal state args
                # outside silent try.
                fn_ln, fn_ac = _collect_binding_refs(val.func)
                if _refs_match_binding(fn_ln, fn_ac, binding_list):
                    if in_silent_try:
                        continue
                    has_state_arg = any(
                        not isinstance(a, ast.Constant) for a in arg_nodes
                    )
                    if has_state_arg:
                        return True
            else:
                ln, ac = _collect_binding_refs(val)
                if _refs_match_binding(ln, ac, binding_list):
                    # Bare attribute/name expression does not consume anything.
                    continue

    return False


def _dynamic_import_consumed(tree: ast.Module, target_mod: str) -> bool:
    """Return True only if ``import_module(target_mod)`` / ``__import__(target_mod)`` is consumed."""
    def _matches_target(call: ast.Call) -> bool:
        dyn = _extract_dynamic_import_literal(call)
        return bool(dyn and (dyn == target_mod or dyn.startswith(target_mod + ".")))

    def _stmts_consume(stmts: list[ast.stmt]) -> bool:
        for stmt in stmts:
            if isinstance(stmt, ast.If) and _is_type_checking_if(stmt):
                if _stmts_consume(stmt.orelse):
                    return True
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if _stmts_consume(stmt.body):
                    return True
                continue
            if isinstance(stmt, (ast.If, ast.While, ast.For, ast.AsyncFor, ast.With, ast.AsyncWith, ast.Try)):
                for branch_name in ("body", "orelse", "finalbody"):
                    branch = getattr(stmt, branch_name, None)
                    if branch and _stmts_consume(branch):
                        return True
                for h in getattr(stmt, "handlers", ()):
                    if _stmts_consume(h.body):
                        return True
                continue
            if isinstance(stmt, (ast.Return, ast.Assert, ast.Raise)):
                if any(isinstance(sub, ast.Call) and _matches_target(sub) for sub in ast.walk(stmt)):
                    return True
                continue
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                val = stmt.value
                if val is None or not any(
                    isinstance(sub, ast.Call) and _matches_target(sub) for sub in ast.walk(val)
                ):
                    continue
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                if any(isinstance(t, (ast.Attribute, ast.Subscript)) for t in targets):
                    return True
                assigned = {
                    sub.id
                    for t in targets
                    for sub in ast.walk(t)
                    if isinstance(sub, ast.Name) and not sub.id.startswith("_")
                }
                if assigned and (assigned & _collect_loaded_names(stmts, skip_node=stmt)):
                    return True
                continue
            if isinstance(stmt, ast.Expr):
                for sub in ast.walk(stmt.value):
                    if (
                        isinstance(sub, ast.Attribute)
                        and isinstance(sub.value, ast.Call)
                        and _matches_target(sub.value)
                    ):
                        return True
                    if isinstance(sub, ast.Call) and not _matches_target(sub):
                        args = [*sub.args, *(kw.value for kw in sub.keywords)]
                        if any(
                            isinstance(a, ast.Call) and _matches_target(a)
                            for arg in args
                            for a in ast.walk(arg)
                        ):
                            return True
        return False

    return _stmts_consume(tree.body)


def _consumer_uses_target(
    tree: ast.Module,
    target_mod: str,
    bindings_by_target: dict[str, list[tuple[str, str | None]]],
) -> bool:
    binding_list = bindings_by_target.get(target_mod)
    if not binding_list:
        return False
    non_dyn = [(n, t) for n, t in binding_list if n != "__dynamic__"]
    if non_dyn and _scope_has_real_consumption(tree.body, non_dyn):
        return True
    if any(name == "__dynamic__" for name, _ in binding_list):
        return _dynamic_import_consumed(tree, target_mod)
    return False


def _extract_import_alias_map(
    tree: ast.Module,
    *,
    package: str,
    known_modules: set[str],
) -> dict[tuple[str, str], str]:
    """Map ``(resolved_target_mod, local_name) -> original_exported_name`` for ``from ... import a as b``."""
    alias_map: dict[tuple[str, str], str] = {}
    for node in _iter_runtime_nodes(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        base = (
            _resolve_relative_import(package, node.level, node.module)
            if node.level > 0
            else node.module
        )
        if not base:
            continue
        resolved_base = _resolve_target_module(base, known_modules)
        if not resolved_base:
            continue
        for alias in node.names:
            if alias.name == "*" or not alias.asname or alias.asname == alias.name:
                continue
            sub = f"{base}.{alias.name}"
            if sub in known_modules:
                continue
            alias_map[(resolved_base, alias.asname)] = alias.name
    return alias_map


def _consumed_symbols_for_target(
    tree: ast.Module,
    target_mod: str,
    bindings_by_target: dict[str, list[tuple[str, str | None]]],
    all_loaded: set[str],
    all_attr_chains: set[str],
    *,
    required_symbols: set[str] | None = None,
    import_alias_map: dict[tuple[str, str], str] | None = None,
) -> set[str]:
    """Return the subset of symbols from ``target_mod`` genuinely consumed by ``tree``.

    Supports both direct symbol imports (``from facade import sym`` and
    ``from facade import orig as alias``) and module-attribute accesses
    (``from pkg import facade; facade.sym()`` or ``import facade as f; f.sym()``).
    """
    binding_list = bindings_by_target.get(target_mod)
    if not binding_list:
        return set()
    consumed: set[str] = set()
    target_leaf = target_mod.rsplit(".", 1)[-1]
    attr_prefix_map: dict[str, list[str]] = defaultdict(list)
    for chain in all_attr_chains:
        parts = chain.split(".")
        if len(parts) >= 2:
            parent_chain = ".".join(parts[:-1])
            attr_prefix_map[parent_chain].append(parts[-1])

    for local_name, attr_tail in binding_list:
        if local_name in {"*", "__dynamic__"}:
            if local_name == "__dynamic__":
                if _dynamic_import_consumed(tree, target_mod):
                    consumed.add(local_name)
            elif _scope_has_real_consumption(tree.body, [(local_name, attr_tail)]):
                consumed.add(local_name)
            continue
        if local_name not in all_loaded:
            continue
        # Direct symbol import (e.g. `from facade import orig as alias`): resolve exported name.
        exported_name = (
            import_alias_map.get((target_mod, local_name), local_name)
            if import_alias_map is not None
            else local_name
        )
        if (
            (required_symbols is None or exported_name in required_symbols)
            and _scope_has_real_consumption(tree.body, [(local_name, attr_tail)])
        ):
            consumed.add(exported_name)
        # Module/facade binding (e.g. `from pkg import facade; facade.sym()`): check attrs.
        base_chain = f"{local_name}.{attr_tail}" if attr_tail else local_name
        attrs = attr_prefix_map.get(base_chain)
        if attrs and (attr_tail is not None or local_name == target_leaf or local_name in all_loaded):
            for attr in set(attrs):
                if required_symbols is not None and attr not in required_symbols:
                    continue
                if attr in consumed:
                    continue
                full_tail = f"{attr_tail}.{attr}" if attr_tail else attr
                if _scope_has_real_consumption(tree.body, [(local_name, full_tail)]):
                    consumed.add(attr)
    return consumed


def _extract_consumed_symbols_map(
    tree: ast.Module,
    bindings_by_target: dict[str, list[tuple[str, str | None]]],
    mod_id: str,
    *,
    import_alias_map: dict[tuple[str, str], str] | None = None,
) -> tuple[set[str], dict[str, set[str]]]:
    """Compute ``(consumed_targets, {target: set_of_consumed_symbols})`` in one ref pass."""
    all_loaded, all_attr_chains = _collect_binding_refs(tree)
    consumed_targets: set[str] = set()
    consumed_symbols: dict[str, set[str]] = {}
    for tgt in bindings_by_target:
        if tgt == mod_id:
            continue
        syms = _consumed_symbols_for_target(
            tree,
            tgt,
            bindings_by_target,
            all_loaded,
            all_attr_chains,
            import_alias_map=import_alias_map,
        )
        if syms:
            consumed_targets.add(tgt)
            consumed_symbols[tgt] = syms
    return consumed_targets, consumed_symbols


def _walk_scope_nodes(scope: ast.AST) -> Iterable[ast.AST]:
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield current
        stack.extend(ast.iter_child_nodes(current))


def _is_sys_modules_attr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "modules"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def scan_sys_modules_dead_wiring(
    source: str,
    rel_path: str,
    *,
    tree: ast.Module | None = None,
) -> list[dict[str, Any]]:
    """RULE 2: Reject ``sys.modules.get('fractalpus.*')`` without a real import fallback."""
    if source.isascii() and ("sys" not in source or "modules" not in source):
        return []
    parsed_tree = tree if tree is not None else ast.parse(source, filename=rel_path)
    findings: list[dict[str, Any]] = []

    # Collect module-level real imports as valid fallbacks too.
    module_imports: set[str] = set()
    for stmt in parsed_tree.body:
        if isinstance(stmt, ast.Import):
            for a in stmt.names:
                module_imports.add(a.name)
        elif isinstance(stmt, ast.ImportFrom) and stmt.module:
            module_imports.add(stmt.module)
            for a in stmt.names:
                module_imports.add(f"{stmt.module}.{a.name}")

    scopes: list[ast.AST] = [parsed_tree]
    for node in ast.walk(parsed_tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scopes.append(node)

    for scope in scopes:
        if isinstance(scope, ast.FunctionDef) and scope.name == "get_facade_module":
            continue
        lookups: list[tuple[int, str]] = []
        scope_imports: set[str] = set(module_imports)
        dyn_literal_targets: set[str] = set()
        has_var_dynamic_loader = False

        for node in _walk_scope_nodes(scope):
            if isinstance(node, ast.Import):
                for a in node.names:
                    scope_imports.add(a.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                scope_imports.add(stmt_mod := node.module)
                for a in node.names:
                    scope_imports.add(f"{stmt_mod}.{a.name}")
            elif isinstance(node, ast.Call):
                func = node.func
                fname = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else None)
                if fname in {"import_module", "spec_from_file_location", "__import__"}:
                    if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                        dyn_literal_targets.add(node.args[0].value.strip())
                    else:
                        has_var_dynamic_loader = True
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr == "get"
                    and _is_sys_modules_attr(func.value)
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                    and node.args[0].value.startswith("fractalpus")
                ):
                    lookups.append((getattr(node, "lineno", 1), node.args[0].value))

        if has_var_dynamic_loader:
            continue
        for lineno, target in lookups:
            if any(
                imp == target or imp.startswith(target + ".")
                for imp in (*scope_imports, *dyn_literal_targets)
            ):
                continue
            findings.append(
                {
                    "rule": "sys_modules_dead_wiring",
                    "file": _norm_path(rel_path),
                    "line": lineno,
                    "organ_id": target,
                    "classification": "INTEGRATION_GAP",
                    "message": (
                        f"Dead sys.modules-only wiring: sys.modules.get({target!r}) has no real "
                        "import / importlib fallback in scope."
                    ),
                    "remediation": f"Import {target} directly (or via importlib.import_module) when absent from sys.modules.",
                }
            )
    return findings


def _is_bad_provenance_expr(node: ast.AST) -> str | None:
    if isinstance(node, ast.Dict):
        return "dict literal"
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return f"{type(node).__name__.lower()} literal"
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
        return "dict(...) call"
    if isinstance(node, ast.IfExp):
        return _is_bad_provenance_expr(node.body) or _is_bad_provenance_expr(node.orelse)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            if node.value not in CANONICAL_PROVENANCES:
                return f"non-canonical string {node.value!r}"
            return None
        return f"non-string constant {node.value!r}"
    return None


def scan_ledger_provenance(
    source: str,
    rel_path: str,
    *,
    tree: ast.Module | None = None,
) -> list[dict[str, Any]]:
    """RULE 4: Enforce canonical string provenance on all capability_ledger.jsonl writes."""
    if not any(marker in source for marker in _LEDGER_WRITER_MARKERS):
        return []
    parsed_tree = tree if tree is not None else ast.parse(source, filename=rel_path)
    findings: list[dict[str, Any]] = []
    seen: set[int] = set()

    for node in ast.walk(parsed_tree):
        if isinstance(node, ast.Dict):
            for key, val in zip(node.keys, node.values):
                if isinstance(key, ast.Constant) and key.value == "provenance" and val is not None:
                    bad = _is_bad_provenance_expr(val)
                    lineno = getattr(val, "lineno", getattr(node, "lineno", 1))
                    if bad and lineno not in seen:
                        seen.add(lineno)
                        findings.append(
                            {
                                "rule": "invalid_ledger_provenance",
                                "file": _norm_path(rel_path),
                                "line": lineno,
                                "message": (
                                    f"capability_ledger.jsonl record sets 'provenance' to {bad}; "
                                    f"must be one of {sorted(CANONICAL_PROVENANCES)}."
                                ),
                                "remediation": "Pass canonical string provenance ('live_execution' | 'dry_run' | 'synthetic_test') and move metadata into 'detail'.",
                            }
                        )
        elif isinstance(node, ast.Call):
            func = node.func
            fname = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else None)
            if fname in _LEDGER_CALL_NAMES:
                for kw in node.keywords:
                    if kw.arg == "provenance":
                        bad = _is_bad_provenance_expr(kw.value)
                        lineno = getattr(kw.value, "lineno", getattr(node, "lineno", 1))
                        if bad and lineno not in seen:
                            seen.add(lineno)
                            findings.append(
                                {
                                    "rule": "invalid_ledger_provenance",
                                    "file": _norm_path(rel_path),
                                    "line": lineno,
                                    "message": (
                                        f"{fname}(..., provenance=...) passes {bad}; "
                                        f"must be one of {sorted(CANONICAL_PROVENANCES)}."
                                    ),
                                    "remediation": "Pass canonical string provenance ('live_execution' | 'dry_run' | 'synthetic_test').",
                                }
                            )
    return findings


def _strip_blood_comments(text: str) -> str:
    return "\n".join(line.split("//", 1)[0] for line in text.splitlines())


def discover_blood_workspace(repo_root: Path) -> dict[str, Any]:
    """Discover Blood crates, workspace members, CLI dependency closure, and callsites."""
    native_root = repo_root / "fractalpus-native"
    crates: dict[str, dict[str, Any]] = {}
    if not native_root.is_dir():
        return {"crates": crates, "members": set(), "cli_closure": set(), "consumed_crates": set()}

    members: set[str] = set()
    ws_file = native_root / "workspace.blood"
    if ws_file.is_file():
        ws_clean = _strip_blood_comments(ws_file.read_text(encoding="utf-8", errors="ignore"))
        m = _BLOOD_MEMBERS_RE.search(ws_clean)
        if m:
            for raw_member in _BLOOD_QUOTED_RE.findall(m.group(1)):
                norm = _norm_path(raw_member)
                members.add("." if norm in {"", "."} else norm)

    path_to_crate_dir: dict[Path, str] = {}
    for pkg_file in _iter_files_pruned(
        native_root,
        suffix="package.blood",
        excluded_dirs=_EXCLUDED_BLOOD_DIRS,
    ):
        if pkg_file.name != "package.blood":
            continue
        raw = _strip_blood_comments(pkg_file.read_text(encoding="utf-8", errors="ignore"))
        name_m = _BLOOD_PKG_NAME_RE.search(raw)
        if not name_m:
            continue
        crate_name = name_m.group(1).strip()
        crate_dir = pkg_file.parent
        rel_dir = crate_dir.relative_to(native_root).as_posix()
        rel_dir = "." if rel_dir in {"", "."} else rel_dir
        deps_rel: list[tuple[str, Path]] = []
        for dep_name, dep_path in _BLOOD_DEP_PATH_RE.findall(raw):
            deps_rel.append((dep_name.strip(), (crate_dir / dep_path).resolve()))
        crates[rel_dir] = {
            "organ_id": f"native.{crate_name}",
            "crate_name": crate_name,
            "rel_dir": rel_dir,
            "rel_path": pkg_file.relative_to(repo_root).as_posix(),
            "in_workspace": rel_dir in members,
            "is_formal_verify": bool(
                _BLOOD_FORMAL_VERIFY_DEP_RE.search(raw)
                and not _BLOOD_PKG_ENTRY_RE.search(raw)
                and _BLOOD_EMPTY_CAPS_RE.search(raw)
            ),
            "deps_resolved": deps_rel,
            "dep_dirs": [],
        }
        path_to_crate_dir[crate_dir.resolve()] = rel_dir

    for info in crates.values():
        dep_dirs: list[str] = []
        for _dep_name, dep_abs in info["deps_resolved"]:
            target_dir = path_to_crate_dir.get(dep_abs)
            if target_dir:
                dep_dirs.append(target_dir)
        info["dep_dirs"] = dep_dirs

    # Transitive dependency closure from cli/package.blood
    cli_closure: set[str] = set()
    if "cli" in crates:
        q: deque[str] = deque(["cli"])
        cli_closure.add("cli")
        while q:
            cur = q.popleft()
            for dep_dir in crates[cur]["dep_dirs"]:
                if dep_dir not in cli_closure:
                    cli_closure.add(dep_dir)
                    q.append(dep_dir)

    # Check non-test .blood source consumption for every crate in cli_closure
    consumed_crates: set[str] = set()
    if "." in crates and crates["."]["in_workspace"]:
        consumed_crates.add(".")
    if "cli" in crates and crates["cli"]["in_workspace"]:
        consumed_crates.add("cli")
    # Compile-time SMT/formal-verification crates cannot link into runtime cli/package.blood;
    # listing them in workspace.blood ensures `blood check` executes their proofs.
    for rel_dir, info in crates.items():
        if info.get("is_formal_verify") and info.get("in_workspace"):
            consumed_crates.add(rel_dir)

    # Collect non-test .blood source text per crate dir
    crate_sources: dict[str, str] = {}
    for rel_dir in cli_closure:
        cdir = native_root if rel_dir == "." else native_root / rel_dir
        chunks: list[str] = []
        for bfile in sorted(cdir.glob("*.blood")):
            if bfile.name == "package.blood" or _is_test_rel_path(bfile.name):
                continue
            try:
                chunks.append(_strip_blood_comments(bfile.read_text(encoding="utf-8", errors="ignore")))
            except OSError:
                continue
        crate_sources[rel_dir] = "\n".join(chunks)

    for rel_dir in cli_closure:
        if rel_dir in {"cli", "."}:
            continue
        cname = crates[rel_dir]["crate_name"]
        # Require an executable callsite (not bare `use <crate>`).
        alt_ns = cname.replace("_", ".") if cname.startswith("fractalpus_") else cname
        pat = re.compile(
            rf"\b(?:{re.escape(cname)}|{re.escape(alt_ns)})\s*\.\s*[A-Za-z_][A-Za-z0-9_]*\s*\("
            rf"|\b{re.escape(cname.removeprefix('fractalpus_'))}_self_check\s*\("
        )
        for caller_dir in cli_closure:
            if rel_dir not in crates[caller_dir]["dep_dirs"]:
                continue
            if pat.search(crate_sources.get(caller_dir, "")):
                consumed_crates.add(rel_dir)
                break

    return {
        "crates": crates,
        "members": members,
        "cli_closure": cli_closure,
        "consumed_crates": consumed_crates,
    }


# Module-level worker state for ProcessPoolExecutor (read-only per worker).
_WORKER_ALL_NODES: set[str] = set()
_WORKER_REL_PATHS: dict[str, str] = {}
_WORKER_COMPUTE_RULE24: bool = False
_WORKER_EDGES_ONLY: bool = False


def _init_worker_state(
    all_nodes: set[str],
    rel_paths: dict[str, str],
    compute_rule24: bool = True,
    edges_only: bool = False,
) -> None:
    global _WORKER_ALL_NODES, _WORKER_REL_PATHS, _WORKER_COMPUTE_RULE24, _WORKER_EDGES_ONLY
    _WORKER_ALL_NODES = all_nodes
    _WORKER_REL_PATHS = rel_paths
    _WORKER_COMPUTE_RULE24 = compute_rule24
    _WORKER_EDGES_ONLY = edges_only


def _analyze_python_module_summary(
    mod_id: str,
    rel: str,
    src: str,
    *,
    all_nodes: set[str],
    rel_paths: dict[str, str],
    compute_rule24: bool,
    edges_only: bool = False,
) -> tuple[
    str,
    str | None,
    bool,
    set[str],
    set[str],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, str],
    dict[str, set[str]],
    list[dict[str, Any]],
    dict[str, str] | None,
]:
    """Single-pass AST parse + edge/consumption/reexport/rule2+4 summary (pickle-safe)."""
    try:
        tree = ast.parse(src, filename=rel)
    except SyntaxError as exc:
        return mod_id, None, False, set(), set(), {}, {}, {}, {}, [], {"file": rel, "error": str(exc)}

    pkg = _module_package(rel, mod_id)
    reg_parent: str | None = None
    if not Path(rel).name.startswith("_"):
        reg_parent = _declares_cell_registration(tree, pkg)
    has_discover_cells = (
        rel.endswith("/__init__.py")
        and "discover_cell_names" in src
        and '.glob("*.py")' in src
    )
    edges, bindings = _extract_runtime_import_bindings(
        tree, package=pkg, known_modules=all_nodes
    )
    edges.update(
        _extract_dynamic_hook_edges(
            tree,
            rel_path=rel,
            package=pkg,
            known_modules=all_nodes,
            rel_paths=rel_paths,
        )
    )
    edges.discard(mod_id)

    if edges_only:
        consumed_targets: set[str] = set()
        consumed_symbols: dict[str, set[str]] = {}
        reexports: dict[str, set[str]] = {}
        facade_getters: dict[str, str] = {}
        getter_call_attrs: dict[str, set[str]] = {}
    else:
        import_aliases = _extract_import_alias_map(tree, package=pkg, known_modules=all_nodes)
        consumed_targets, consumed_symbols = _extract_consumed_symbols_map(
            tree,
            bindings,
            mod_id,
            import_alias_map=import_aliases,
        )
        reexports = _extract_reexport_map(tree, package=pkg, known_modules=all_nodes)
        facade_getters = _extract_facade_getters(tree, mod_id=mod_id, package=pkg, known_modules=all_nodes)
        getter_call_attrs = _extract_facade_getter_call_attrs(tree, package=pkg, known_modules=all_nodes)

    rule24_findings: list[dict[str, Any]] = []
    if compute_rule24:
        rule24_findings.extend(scan_sys_modules_dead_wiring(src, rel, tree=tree))
        rule24_findings.extend(scan_ledger_provenance(src, rel, tree=tree))

    return (
        mod_id,
        reg_parent,
        has_discover_cells,
        edges,
        consumed_targets,
        consumed_symbols,
        reexports,
        facade_getters,
        getter_call_attrs,
        rule24_findings,
        None,
    )


def _analyze_chunk_worker(
    chunk: list[tuple[str, str, str]],
) -> list[
    tuple[
        str,
        str | None,
        bool,
        set[str],
        set[str],
        dict[str, set[str]],
        dict[str, set[str]],
        dict[str, str],
        dict[str, set[str]],
        list[dict[str, Any]],
        dict[str, str] | None,
    ]
]:
    out = []
    for mod_id, rel, src in chunk:
        out.append(
            _analyze_python_module_summary(
                mod_id,
                rel,
                src,
                all_nodes=_WORKER_ALL_NODES,
                rel_paths=_WORKER_REL_PATHS,
                compute_rule24=_WORKER_COMPUTE_RULE24,
                edges_only=_WORKER_EDGES_ONLY,
            )
        )
    return out


def _build_python_graph(
    repo_root: Path,
    *,
    target_organs_hint: set[str] | None = None,
    compute_rule24: bool = False,
    full_entrypoints_for: set[str] | None = None,
    edges_only: bool = False,
) -> dict[str, Any]:
    active_hooks = parse_active_hooks_from_json(repo_root)
    py_organs: dict[str, str] = {}  # module_id -> rel_path
    all_nodes: set[str] = set()
    rel_paths: dict[str, str] = {}
    sources: dict[str, str] = {}
    parse_errors: list[dict[str, str]] = []

    for sub in ("fractalpus", "hooks", "scripts"):
        base = repo_root / sub
        if not base.is_dir():
            continue
        for py_file in _iter_files_pruned(base, suffix=".py", excluded_dirs=_EXCLUDED_PYTHON_DIRS):
            rel = py_file.relative_to(repo_root).as_posix()
            if _is_test_rel_path(rel):
                continue
            mod_id = _path_to_module_id(rel)
            if not mod_id:
                continue
            all_nodes.add(mod_id)
            rel_paths[mod_id] = rel
            if sub == "fractalpus":
                py_organs[mod_id] = rel
            try:
                sources[mod_id] = py_file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                parse_errors.append({"file": rel, "error": str(exc)})

    entrypoint_roots: set[str] = set()
    for mod_id, rel in rel_paths.items():
        if rel in active_hooks or rel in _KNOWN_LIVE_ENTRYPOINTS or rel.endswith("/__main__.py"):
            entrypoint_roots.add(mod_id)

    # Sound demand-driven AST parsing in diff_gate mode: only parse files whose
    # text can possibly import or register modules on a backward path from targets.
    trees: dict[str, ast.Module] = {}
    graph: dict[str, set[str]] = defaultdict(set)
    reverse_consumers: dict[str, set[str]] = defaultdict(set)
    bindings_by_consumer: dict[str, dict[str, list[tuple[str, str | None]]]] = {}
    consumed_by_consumer: dict[str, set[str]] = {}
    consumed_symbols_by_consumer: dict[str, dict[str, set[str]]] = {}
    reexports_by_consumer: dict[str, dict[str, set[str]]] = {}
    facade_getters: dict[str, str] = {}
    getter_call_attrs_by_consumer: dict[str, dict[str, set[str]]] = {}
    registered_cells: set[str] = set()
    rule24_findings: list[dict[str, Any]] = []

    def _apply_discover_cells(mod_id: str) -> None:
        prefix = mod_id + "."
        for sib_id, sib_rel in py_organs.items():
            if (
                sib_id.startswith(prefix)
                and "." not in sib_id[len(prefix) :]
                and not Path(sib_rel).name.startswith("_")
            ):
                graph[mod_id].add(sib_id)
                reverse_consumers[sib_id].add(mod_id)
                registered_cells.add(sib_id)

    def _parse_and_link(mod_id: str) -> None:
        if mod_id in trees:
            return
        src = sources.get(mod_id)
        if src is None:
            return
        rel = rel_paths[mod_id]
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            parse_errors.append({"file": rel, "error": str(exc)})
            return
        trees[mod_id] = tree
        pkg = _module_package(rel, mod_id)
        if not Path(rel).name.startswith("_"):
            reg_parent = _declares_cell_registration(tree, pkg)
            if reg_parent:
                graph[reg_parent].add(mod_id)
                reverse_consumers[mod_id].add(reg_parent)
                registered_cells.add(mod_id)
        if rel.endswith("/__init__.py") and "discover_cell_names" in src and '.glob("*.py")' in src:
            _apply_discover_cells(mod_id)
        edges, bindings = _extract_runtime_import_bindings(
            tree, package=pkg, known_modules=all_nodes
        )
        edges.update(
            _extract_dynamic_hook_edges(
                tree,
                rel_path=rel,
                package=pkg,
                known_modules=all_nodes,
                rel_paths=rel_paths,
            )
        )
        edges.discard(mod_id)
        if edges:
            graph[mod_id].update(edges)
            for tgt in edges:
                reverse_consumers[tgt].add(mod_id)
        bindings_by_consumer[mod_id] = bindings
        reexports_by_consumer[mod_id] = _extract_reexport_map(
            tree, package=pkg, known_modules=all_nodes
        )
        facade_getters.update(
            _extract_facade_getters(tree, mod_id=mod_id, package=pkg, known_modules=all_nodes)
        )
        g_attrs = _extract_facade_getter_call_attrs(
            tree, package=pkg, known_modules=all_nodes
        )
        if g_attrs:
            getter_call_attrs_by_consumer[mod_id] = g_attrs

    if target_organs_hint is not None:
        # Build sound regex reverse-import index in one pass (~0.5s), then run
        # shortest-path BFS outward from each target organ, AST-parsing ONLY
        # candidates on candidate paths until a real consumed live entrypoint
        # (and runtime autonomic entrypoint if applicable) is verified.
        import_index, ambiguous_importers = _build_import_mention_index(
            sources, rel_paths, all_nodes
        )
        need_full_eps = full_entrypoints_for or set()

        def _has_verified_consumed_root(org_id: str) -> bool:
            # 1) Backward BFS over already-parsed runtime edges to find live entrypoint roots.
            org_rel = rel_paths.get(org_id, "")
            need_runtime = _is_autonomic_organ_path(org_rel) or _is_cli_shelfware_candidate(org_rel)
            back_q: deque[str] = deque([org_id])
            back_seen: set[str] = {org_id}
            found_roots: set[str] = set()
            while back_q:
                cur_n = back_q.popleft()
                if cur_n in entrypoint_roots:
                    found_roots.add(cur_n)
                for cons in reverse_consumers.get(cur_n, ()):
                    if cons not in back_seen:
                        back_seen.add(cons)
                        back_q.append(cons)
            if not found_roots:
                return False
            if need_runtime:
                no_cli_q: deque[str] = deque([org_id])
                no_cli_seen: set[str] = {org_id}
                found_runtime_no_cli = False
                while no_cli_q:
                    cur_n = no_cli_q.popleft()
                    if (
                        cur_n in entrypoint_roots
                        and _is_runtime_autonomic_entrypoint(cur_n, rel_paths, active_hooks)
                        and not _is_cli_barrier_rel_path(rel_paths.get(cur_n, ""))
                    ):
                        found_runtime_no_cli = True
                        break
                    for cons in reverse_consumers.get(cur_n, ()):
                        if cons not in no_cli_seen and not _is_cli_barrier_rel_path(
                            rel_paths.get(cons, "")
                        ):
                            no_cli_seen.add(cons)
                            no_cli_q.append(cons)
                if not found_runtime_no_cli:
                    return False
            # Registered cells and entrypoints themselves do not need a separate consumer statement.
            if org_id in registered_cells or org_id in entrypoint_roots:
                return True
            # 2) Compute the exact forward-reachable consumer set from found_roots so
            # an unreachable consumer can NEVER falsely satisfy consumption.
            reachable_from_roots: set[str] = set()
            fwd_q: deque[str] = deque(found_roots)
            reachable_from_roots.update(found_roots)
            while fwd_q:
                cur_f = fwd_q.popleft()
                for nxt in graph.get(cur_f, ()):
                    if nxt in back_seen and nxt not in reachable_from_roots:
                        reachable_from_roots.add(nxt)
                        fwd_q.append(nxt)
            # 3) Verify real downstream consumption along reachable consumers & re-export facades.
            cq: deque[tuple[str, set[str] | None]] = deque([(org_id, None)])
            seen_any: set[str] = {org_id}
            seen_syms: dict[str, set[str]] = defaultdict(set)
            while cq:
                t_n, req_syms = cq.popleft()
                for cons in reverse_consumers.get(t_n, ()):
                    if cons not in reachable_from_roots:
                        continue
                    ct = trees.get(cons)
                    if ct is None:
                        continue
                    cons_bindings = bindings_by_consumer.get(cons, {})
                    if req_syms is None:
                        if _consumer_uses_target(ct, t_n, cons_bindings):
                            return True
                    else:
                        ln, ac = _collect_binding_refs(ct)
                        cons_aliases = _extract_import_alias_map(
                            ct,
                            package=_module_package(rel_paths.get(cons, ""), cons),
                            known_modules=all_nodes,
                        )
                        if _consumed_symbols_for_target(
                            ct,
                            t_n,
                            cons_bindings,
                            ln,
                            ac,
                            required_symbols=req_syms,
                            import_alias_map=cons_aliases,
                        ):
                            return True
                    reexp = reexports_by_consumer.get(cons, {}).get(t_n)
                    if rel_paths.get(cons, "").endswith("/__init__.py"):
                        if cons not in seen_any:
                            seen_any.add(cons)
                            cq.append((cons, None))
                    elif reexp:
                        fwd_syms = set(reexp) if req_syms is None else (set(reexp) & req_syms)
                        if fwd_syms:
                            new_syms = fwd_syms - seen_syms[cons]
                            if new_syms:
                                seen_syms[cons].update(new_syms)
                                cq.append((cons, new_syms))
            return False

        for org_id in sorted(target_organs_hint & all_nodes):
            _parse_and_link(org_id)
            allow_early_exit = org_id not in need_full_eps
            if allow_early_exit and _has_verified_consumed_root(org_id):
                continue

            # Shortest-path BFS over regex reverse-import index with lazy AST verification.
            need_runtime = _is_autonomic_organ_path(rel_paths.get(org_id, ""))
            expanded: set[str] = set()
            frontier: deque[str] = deque([org_id])
            for parent_reg in reverse_consumers.get(org_id, ()):
                if parent_reg not in expanded:
                    frontier.appendleft(parent_reg)

            while frontier:
                tgt = frontier.popleft()
                if tgt in expanded:
                    continue
                expanded.add(tgt)
                if tgt in entrypoint_roots:
                    if allow_early_exit and _has_verified_consumed_root(org_id):
                        break
                    continue

                # Check parent package (__init__.py) auto-discovery / re-export first.
                parent_pkg = tgt.rsplit(".", 1)[0] if "." in tgt else ""
                if parent_pkg in all_nodes:
                    _parse_and_link(parent_pkg)
                    if tgt in graph.get(parent_pkg, ()) and parent_pkg not in expanded:
                        if parent_pkg in entrypoint_roots:
                            frontier.appendleft(parent_pkg)
                        else:
                            frontier.append(parent_pkg)

                # Restore reverse-consumer expansion at every BFS hop (e.g. registered cells).
                for consumer in list(reverse_consumers.get(tgt, ())):
                    if consumer not in expanded:
                        if consumer in entrypoint_roots:
                            frontier.appendleft(consumer)
                        else:
                            frontier.append(consumer)

                # Prioritize direct live entrypoint candidates before deeper hops.
                cands = set(import_index.get(tgt, ()))
                # Sound fallback: include any ambiguous-syntax importer that mentions tgt's leaf name.
                tgt_leaf = tgt.rsplit(".", 1)[-1]
                for amb_id in ambiguous_importers:
                    if amb_id != tgt and amb_id not in cands and tgt_leaf in sources.get(amb_id, ""):
                        cands.add(amb_id)
                ep_cands = [c for c in cands if c in entrypoint_roots]
                other_cands = [c for c in cands if c not in entrypoint_roots]
                if need_runtime:
                    ep_cands.sort(
                        key=lambda c: (
                            0 if _is_runtime_autonomic_entrypoint(c, rel_paths, active_hooks) else 1,
                            c,
                        )
                    )
                else:
                    ep_cands.sort()

                verified_hit = False
                for cand_id in ep_cands:
                    if cand_id == tgt:
                        continue
                    _parse_and_link(cand_id)
                    if allow_early_exit and tgt in graph.get(cand_id, ()) and _has_verified_consumed_root(org_id):
                        verified_hit = True
                        break
                if verified_hit:
                    break

                for cand_id in sorted(other_cands):
                    if cand_id == tgt:
                        continue
                    _parse_and_link(cand_id)
                    if tgt in graph.get(cand_id, ()):
                        if allow_early_exit and _has_verified_consumed_root(org_id):
                            verified_hit = True
                            break
                        if cand_id not in expanded:
                            frontier.append(cand_id)
                if verified_hit:
                    break
    else:
        items = [(mod_id, rel_paths[mod_id], sources[mod_id]) for mod_id in sorted(sources)]
        results = None
        if len(items) >= 64:
            workers = max(1, os.cpu_count() or 1)
            if sys.platform == "win32":
                # Windows WaitForMultipleObjects OS limit (_MAX_WINDOWS_WORKERS = 61 in CPython).
                workers = min(workers, 61)  # anti-spoon-exempt: Windows WaitForMultipleObjects OS limit (_MAX_WINDOWS_WORKERS=61)
            # Send the exact parent-captured source snapshot so workers and parent never
            # evaluate mismatched file versions if a file changes mid-audit.
            items_by_size = sorted(items, key=lambda x: len(x[2]), reverse=True)
            chunks: list[list[tuple[str, str, str]]] = [
                [] for _ in range(min(workers, len(items_by_size)))
            ]
            for idx, item in enumerate(items_by_size):
                chunks[idx % len(chunks)].append(item)
            try:
                with ProcessPoolExecutor(
                    max_workers=len(chunks),
                    initializer=_init_worker_state,
                    initargs=(all_nodes, rel_paths, compute_rule24, edges_only),
                ) as pool:
                    results = [
                        row
                        for chunk_res in pool.map(_analyze_chunk_worker, chunks)
                        for row in chunk_res
                    ]
            except (OSError, PermissionError, RuntimeError, ValueError, pickle.PicklingError):
                results = None

        if results is not None:
            for (
                mod_id,
                reg_parent,
                has_discover_cells,
                edges,
                consumed_targets,
                consumed_symbols,
                reexports,
                mod_getters,
                mod_getter_attrs,
                r24,
                perr,
            ) in results:
                if perr is not None:
                    parse_errors.append(perr)
                    continue
                if reg_parent:
                    graph[reg_parent].add(mod_id)
                    reverse_consumers[mod_id].add(reg_parent)
                    registered_cells.add(mod_id)
                if has_discover_cells:
                    _apply_discover_cells(mod_id)
                if edges:
                    graph[mod_id].update(edges)
                    for tgt in edges:
                        reverse_consumers[tgt].add(mod_id)
                consumed_by_consumer[mod_id] = consumed_targets
                consumed_symbols_by_consumer[mod_id] = consumed_symbols
                reexports_by_consumer[mod_id] = reexports
                if mod_getters:
                    facade_getters.update(mod_getters)
                if mod_getter_attrs:
                    getter_call_attrs_by_consumer[mod_id] = mod_getter_attrs
                if r24:
                    rule24_findings.extend(r24)
        else:
            for mod_id, rel, src in items:
                (
                    _mid,
                    reg_parent,
                    has_discover_cells,
                    edges,
                    consumed_targets,
                    consumed_symbols,
                    reexports,
                    mod_getters,
                    mod_getter_attrs,
                    r24,
                    perr,
                ) = _analyze_python_module_summary(
                    mod_id,
                    rel,
                    src,
                    all_nodes=all_nodes,
                    rel_paths=rel_paths,
                    compute_rule24=compute_rule24,
                    edges_only=edges_only,
                )
                if perr is not None:
                    parse_errors.append(perr)
                    continue
                if reg_parent:
                    graph[reg_parent].add(mod_id)
                    reverse_consumers[mod_id].add(reg_parent)
                    registered_cells.add(mod_id)
                if has_discover_cells:
                    _apply_discover_cells(mod_id)
                if edges:
                    graph[mod_id].update(edges)
                    for tgt in edges:
                        reverse_consumers[tgt].add(mod_id)
                consumed_by_consumer[mod_id] = consumed_targets
                consumed_symbols_by_consumer[mod_id] = consumed_symbols
                reexports_by_consumer[mod_id] = reexports
                if mod_getters:
                    facade_getters.update(mod_getters)
                if mod_getter_attrs:
                    getter_call_attrs_by_consumer[mod_id] = mod_getter_attrs
                if r24:
                    rule24_findings.extend(r24)

    # Link facade-getter attribute consumptions (e.g. `lf = launch_facade(); lf.sym(...)`)
    # back to the returned facade module so multi-hop symbol tracing sees them cleanly.
    if facade_getters and getter_call_attrs_by_consumer:
        for caller_mod, attrs_map in getter_call_attrs_by_consumer.items():
            for getter_fqn, attrs in attrs_map.items():
                target_facade = facade_getters.get(getter_fqn)
                if not target_facade or not attrs:
                    continue
                reverse_consumers[target_facade].add(caller_mod)
                consumed_by_consumer.setdefault(caller_mod, set()).add(target_facade)
                sym_map = consumed_symbols_by_consumer.setdefault(caller_mod, {})
                sym_map.setdefault(target_facade, set()).update(attrs)

    # BFS reachability from live entrypoint roots
    reachable_from: dict[str, set[str]] = defaultdict(set)
    for root in sorted(entrypoint_roots):
        if root not in graph and root not in trees and target_organs_hint is not None:
            continue
        visited = {root}
        q: deque[str] = deque([root])
        while q:
            cur = q.popleft()
            reachable_from[cur].add(root)
            for nxt in graph.get(cur, ()):
                if nxt not in visited:
                    visited.add(nxt)
                    q.append(nxt)

    # Dedicated BFS from runtime autonomic entrypoints blocking traversal through
    # CLI dispatcher modules (fractalpus/cli.py, fractalpus/commands/*, scripts/fractalpus_cli.py).
    runtime_reachable_no_cli: dict[str, set[str]] = defaultdict(set)
    for root in sorted(entrypoint_roots):
        if root not in graph and root not in trees and target_organs_hint is not None:
            continue
        if not _is_runtime_autonomic_entrypoint(root, rel_paths, active_hooks):
            continue
        if _is_cli_barrier_rel_path(rel_paths.get(root, "")):
            continue
        visited = {root}
        q = deque([root])
        while q:
            cur = q.popleft()
            runtime_reachable_no_cli[cur].add(root)
            for nxt in graph.get(cur, ()):
                if nxt not in visited and not _is_cli_barrier_rel_path(rel_paths.get(nxt, "")):
                    visited.add(nxt)
                    q.append(nxt)

    return {
        "py_organs": py_organs,
        "active_hooks": active_hooks,
        "entrypoint_roots": entrypoint_roots,
        "reachable_from": {k: sorted(v) for k, v in reachable_from.items()},
        "runtime_reachable_no_cli": {k: sorted(v) for k, v in runtime_reachable_no_cli.items()},
        "reverse_consumers": reverse_consumers,
        "bindings_by_consumer": bindings_by_consumer,
        "consumed_by_consumer": consumed_by_consumer,
        "consumed_symbols_by_consumer": consumed_symbols_by_consumer,
        "reexports_by_consumer": reexports_by_consumer,
        "registered_cells": registered_cells,
        "trees": trees,
        "rel_paths": rel_paths,
        "sources": sources,
        "parse_errors": parse_errors,
        "rule24_findings": rule24_findings,
        "rule24_computed": compute_rule24,
    }


def _has_real_downstream_consumption(mod_id: str, py_graph: dict[str, Any]) -> bool:
    if mod_id in py_graph["entrypoint_roots"] or mod_id in py_graph["registered_cells"]:
        return True
    reachable = py_graph["reachable_from"]
    reverse_consumers = py_graph["reverse_consumers"]
    bindings_by_consumer = py_graph["bindings_by_consumer"]
    consumed_by_consumer = py_graph.get("consumed_by_consumer", {})
    consumed_symbols_by_consumer = py_graph.get("consumed_symbols_by_consumer", {})
    reexports_by_consumer = py_graph.get("reexports_by_consumer", {})
    trees = py_graph["trees"]
    rel_paths = py_graph["rel_paths"]

    # Walk direct consumers and trace multi-hop through explicit re-export facades
    # (literal ``__all__`` or PEP 484 ``sym as sym`` aliases) and package ``__init__.py``.
    queue: deque[tuple[str, set[str] | None]] = deque([(mod_id, None)])
    seen_any: set[str] = {mod_id}
    seen_syms: dict[str, set[str]] = defaultdict(set)
    while queue:
        target, req_syms = queue.popleft()
        for consumer in reverse_consumers.get(target, ()):
            if consumer not in reachable:
                continue
            precomputed = consumed_by_consumer.get(consumer)
            if precomputed is not None:
                if req_syms is None:
                    if target in precomputed:
                        return True
                else:
                    csyms = consumed_symbols_by_consumer.get(consumer, {}).get(target)
                    if csyms and (
                        "*" in csyms
                        or "__dynamic__" in csyms
                        or bool(csyms & req_syms)
                    ):
                        return True
            if precomputed is None or consumer in bindings_by_consumer:
                tree = trees.get(consumer)
                if tree is not None:
                    cons_bindings = bindings_by_consumer.get(consumer, {})
                    if req_syms is None:
                        if _consumer_uses_target(tree, target, cons_bindings):
                            return True
                    else:
                        ln, ac = _collect_binding_refs(tree)
                        cons_aliases = _extract_import_alias_map(
                            tree,
                            package=_module_package(rel_paths.get(consumer, ""), consumer),
                            known_modules=set(rel_paths.keys()),
                        )
                        if _consumed_symbols_for_target(
                            tree,
                            target,
                            cons_bindings,
                            ln,
                            ac,
                            required_symbols=req_syms,
                            import_alias_map=cons_aliases,
                        ):
                            return True
            # Multi-hop re-export facade bridge (strictly scoped to re-exported symbols).
            # Package ``__init__.py`` preserves package-level re-export bridging.
            reexp = reexports_by_consumer.get(consumer, {}).get(target)
            if rel_paths.get(consumer, "").endswith("/__init__.py"):
                if consumer not in seen_any:
                    seen_any.add(consumer)
                    queue.append((consumer, None))
            elif reexp:
                fwd_syms = set(reexp) if req_syms is None else (set(reexp) & req_syms)
                if fwd_syms:
                    new_syms = fwd_syms - seen_syms[consumer]
                    if new_syms:
                        seen_syms[consumer].update(new_syms)
                        queue.append((consumer, new_syms))
    pkg_prefix = f"{mod_id.rsplit('.', 1)[0]}." if "." in mod_id else ""
    if pkg_prefix:
        mod_leaf = mod_id.rsplit(".", 1)[-1]
        sources = py_graph.get("sources", {})
        for sib_id, sib_src in sources.items():
            if (
                sib_id == mod_id
                or not sib_id.startswith(pkg_prefix)
                or sib_id in trees
                or mod_leaf not in sib_src
            ):
                continue
            try:
                sib_tree = ast.parse(sib_src)
            except SyntaxError:
                continue
            imported_names: set[str] = set()
            for node in ast.walk(sib_tree):
                if isinstance(node, ast.ImportFrom) and node.module == mod_id:
                    for alias in node.names:
                        if alias.name != "*":
                            imported_names.add(alias.asname or alias.name)
            if not imported_names:
                continue
            for node in ast.walk(sib_tree):
                if (
                    isinstance(node, ast.Name)
                    and node.id in imported_names
                    and isinstance(node.ctx, ast.Load)
                ):
                    return True
    return False


def _is_nontrivial_assert(node: ast.Assert) -> bool:
    test = node.test
    if isinstance(test, ast.Constant):
        return False
    # Reject bare `assert mod is not None` when mod is only an imported module name.
    return not (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.IsNot)
        and isinstance(test.left, ast.Name)
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
    )


def _test_has_behavioral_assertion(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert) and _is_nontrivial_assert(node):
            return True
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
            if name in {"raises", "assertEqual", "assertIn", "assertNotEqual"}:
                return True
    return False


def _test_invokes_entrypoint_ast(
    tree: ast.Module,
    target_modules: set[str],
    target_paths: set[str],
) -> bool:
    """AST-only check: test must import+call an entrypoint/consumer OR execute it via subprocess/CLI."""
    imported_locals: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in target_modules:
                    imported_locals[alias.asname or alias.name.split(".", 1)[0]] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if alias.name == "*":
                    if node.module in target_modules:
                        imported_locals["*"] = node.module
                    continue
                full = f"{node.module}.{alias.name}"
                if full in target_modules:
                    imported_locals[alias.asname or alias.name] = full
                elif node.module in target_modules:
                    imported_locals[alias.asname or alias.name] = node.module

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        # 1) Direct call to an imported entrypoint/consumer symbol or attribute (`session_start.main(...)`)
        root_name: str | None = None
        cur: ast.AST = func
        while isinstance(cur, ast.Attribute):
            cur = cur.value
        if isinstance(cur, ast.Name):
            root_name = cur.id
        if root_name and root_name in imported_locals:
            return True
        # 2) Subprocess / CLI / dynamic invocation referencing entrypoint path or module in call args
        str_args = [
            sub.value
            for arg in (*node.args, *(kw.value for kw in node.keywords))
            for sub in ast.walk(arg)
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str)
        ]
        if any(
            any(tok in s.replace("\\", "/") for tok in (*target_modules, *target_paths))
            for s in str_args
        ):
            return True
    return False


def _check_python_live_entrypoint_test(
    repo_root: Path,
    mod_id: str,
    entrypoints: list[str],
    consumers: set[str],
    candidate_test_paths: list[str],
) -> bool:
    """RULE 3 + Pillar 6: Verify at least one test invokes a live entrypoint with assertions (AST-only)."""
    target_modules: set[str] = {ep for ep in (*entrypoints, *consumers) if ep != mod_id}
    if mod_id in entrypoints:
        target_modules.add(mod_id)
    target_paths: set[str] = {m.replace(".", "/") + ".py" for m in target_modules}

    for rel in candidate_test_paths:
        full = repo_root / rel
        if not full.is_file():
            continue
        try:
            src = full.read_text(encoding="utf-8", errors="ignore")
            tree = ast.parse(src, filename=rel)
        except (OSError, SyntaxError):
            continue
        if not _test_has_behavioral_assertion(tree):
            continue
        if _test_invokes_entrypoint_ast(tree, target_modules, target_paths):
            return True
    return False


def _has_real_blood_source(repo_root: Path, rel_dir: str) -> bool:
    if not rel_dir or rel_dir == ".":
        return False
    crate_dir = repo_root / "fractalpus-native" / rel_dir
    if not crate_dir.is_dir() or not (crate_dir / "package.blood").is_file():
        return False
    for bfile in _iter_files_pruned(
        crate_dir, suffix=".blood", excluded_dirs=_EXCLUDED_BLOOD_DIRS
    ):
        if bfile.name == "package.blood":
            continue
        rel = bfile.relative_to(repo_root).as_posix()
        if _is_test_rel_path(rel):
            continue
        try:
            src = bfile.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if _strip_blood_comments(src).strip():
            return True
    return False


def _collect_live_python_runtime_sources(
    repo_root: Path, py_graph: dict[str, Any]
) -> list[tuple[str, str]]:
    py_organs: dict[str, str] = py_graph.get("py_organs") or {}
    rel_to_mod: dict[str, str] = {}
    for k, v in py_organs.items():
        if isinstance(v, str) and v.endswith(".py"):
            rel_to_mod[v] = k
        elif isinstance(k, str) and k.endswith(".py") and isinstance(v, str):
            rel_to_mod[k] = v
    reachable_from: dict[str, Any] = py_graph.get("reachable_from") or {}
    cached_sources: dict[str, str] = py_graph.get("sources") or {}

    results: list[tuple[str, str]] = []
    for top in ("fractalpus", "hooks"):
        base_dir = repo_root / top
        if not base_dir.is_dir():
            continue
        for pyfile in _iter_files_pruned(
            base_dir, suffix=".py", excluded_dirs=_EXCLUDED_PYTHON_DIRS
        ):
            rel = pyfile.relative_to(repo_root).as_posix()
            if rel.startswith(("tests/", "scripts/")) or _is_test_rel_path(rel):
                continue
            mod_id = rel_to_mod.get(rel)
            if (
                mod_id is not None
                and _is_static_exempt_python(rel) is None
                and not reachable_from.get(mod_id)
            ):
                continue
            src = cached_sources.get(mod_id, "") if mod_id is not None else ""
            if not src:
                try:
                    src = pyfile.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
            if src:
                results.append((rel, src))
    return results


def _is_cellular_python_wired_blood_crate(
    repo_root: Path,
    rel_dir: str,
    crate_name: str,
    live_py_sources: list[tuple[str, str]],
) -> bool:
    if not _has_real_blood_source(repo_root, rel_dir):
        return False
    tokens = {
        tok
        for tok in (crate_name, rel_dir, rel_dir.rsplit("/", 1)[-1])
        if tok and tok != "."
    }
    if not tokens:
        return False
    pat = re.compile(
        r"(?<![A-Za-z0-9_])(?:"
        + "|".join(re.escape(t) for t in sorted(tokens))
        + r")(?![A-Za-z0-9_])"
    )
    return any(pat.search(src) for _rel, src in live_py_sources)


def _check_blood_live_entrypoint_test(
    repo_root: Path,
    crate_name: str,
    rel_dir: str,
    candidate_blood_tests: list[str],
) -> bool:
    alt_ns = crate_name.replace("_", ".") if crate_name.startswith("fractalpus_") else crate_name
    call_pat = re.compile(
        rf"\b(?:{re.escape(crate_name)}|{re.escape(alt_ns)})\s*\.\s*[A-Za-z_][A-Za-z0-9_]*\s*\("
        rf"|\b(?:route_args|run_cli_args|run_cli)\s*\("
    )
    for rel in candidate_blood_tests:
        full = repo_root / rel
        if not full.is_file():
            continue
        src = _strip_blood_comments(full.read_text(encoding="utf-8", errors="ignore"))
        if not _BLOOD_TEST_FN_RE.search(src):
            continue
        if call_pat.search(src) and (
            crate_name in src
            or alt_ns in src
            or rel.startswith(f"fractalpus-native/{rel_dir}/")
        ):
            return True
    return False


def _git_changed_files(repo_root: Path, diff_base: str) -> tuple[dict[str, str], str | None]:
    """Return ({rel_path: status 'A'|'M'|...}, error_or_None) across base...HEAD + working tree."""
    status_map: dict[str, str] = {}

    def _run_git(args: list[str]) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(
                ["git", *args],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
                creationflags=(
                    getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                    if sys.platform == "win32"
                    else 0
                ),
            )
        except (OSError, subprocess.SubprocessError):
            return None

    proc = _run_git(["diff", "--name-status", f"{diff_base}...HEAD"])
    if proc is None:
        return {}, "git executable unavailable"
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip().splitlines()
        return {}, msg[0] if msg else f"git diff failed for {diff_base}"

    def _parse_name_status(output: str) -> None:
        for line in output.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            code = parts[0].strip()
            path = _norm_path(parts[-1].strip())
            if code.startswith("D"):
                status_map.pop(path, None)
            elif code.startswith("A"):
                status_map[path] = "A"
            elif path not in status_map:
                status_map[path] = "M"

    _parse_name_status(proc.stdout)
    for extra in (["diff", "--name-status", "--cached"], ["diff", "--name-status"]):
        p2 = _run_git(extra)
        if p2 is None:
            return {}, f"git {' '.join(extra)} unavailable"
        if p2.returncode != 0:
            msg = (p2.stderr or p2.stdout or "").strip().splitlines()
            return {}, msg[0] if msg else f"git {' '.join(extra)} failed"
        _parse_name_status(p2.stdout)

    untracked = _run_git(["ls-files", "--others", "--exclude-standard"])
    if untracked is None:
        return {}, "git ls-files unavailable"
    if untracked.returncode != 0:
        msg = (untracked.stderr or untracked.stdout or "").strip().splitlines()
        return {}, msg[0] if msg else "git ls-files failed"
    for raw in untracked.stdout.splitlines():
        p = _norm_path(raw.strip())
        if p:
            status_map[p] = "A"

    return status_map, None


def _discover_removed_wiring_targets(
    repo_root: Path,
    diff_base: str,
    changed_status: dict[str, str],
) -> tuple[set[str], set[str]]:
    """Detect existing Python organs or Blood crates whose wiring was removed in this diff."""
    py_recheck: set[str] = set()
    blood_recheck: set[str] = set()

    def _run_git(args: list[str]) -> str:
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
                creationflags=(
                    getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                    if sys.platform == "win32"
                    else 0
                ),
            )
            return proc.stdout if proc.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    # 1) Removed Python imports or hooks.json entries across committed + staged + unstaged diffs.
    py_or_hook_changed = any(
        p == "hooks.json" or p.endswith(".py") for p in changed_status
    )
    if py_or_hook_changed:
        diff_chunks = [
            _run_git(["diff", "--unified=0", f"{diff_base}...HEAD", "--", "*.py", "hooks.json"]),
            _run_git(["diff", "--unified=0", "--cached", "--", "*.py", "hooks.json"]),
            _run_git(["diff", "--unified=0", "--", "*.py", "hooks.json"]),
        ]
        removed_hooks: set[str] = set()
        imp_re = re.compile(
            r"\b(?:from|import)\s+(fractalpus(?:\.[A-Za-z_][A-Za-z0-9_]*)+)"
            r"|import_module\s*\(\s*['\"](fractalpus(?:\.[A-Za-z_][A-Za-z0-9_]*)+)['\"]"
        )
        for chunk in diff_chunks:
            for line in chunk.splitlines():
                if not line.startswith("-") or line.startswith("---"):
                    continue
                body = line[1:]
                for m in imp_re.finditer(body):
                    mod = m.group(1) or m.group(2)
                    if mod:
                        py_recheck.add(mod)
                for hm in _HOOK_PY_PATH_RE.finditer(body.replace("\\", "/")):
                    removed_hooks.add(_norm_path(hm.group(1)))
        for hook_rel in removed_hooks:
            hook_path = repo_root / hook_rel
            if hook_path.is_file():
                try:
                    hsrc = hook_path.read_text(encoding="utf-8", errors="ignore")
                    for m in imp_re.finditer(hsrc):
                        mod = m.group(1) or m.group(2)
                        if mod:
                            py_recheck.add(mod)
                except OSError:
                    pass

    # 2) Blood manifests/CLI edits: compare base workspace.blood & cli/package.blood vs HEAD.
    blood_wiring_touched = any(
        p == "fractalpus-native/workspace.blood"
        or p.startswith("fractalpus-native/cli/")
        or p.endswith("/package.blood")
        for p in changed_status
    )
    if blood_wiring_touched:
        base_ws = _strip_blood_comments(_run_git(["show", f"{diff_base}:fractalpus-native/workspace.blood"]))
        m = _BLOOD_MEMBERS_RE.search(base_ws)
        if m:
            for raw_member in _BLOOD_QUOTED_RE.findall(m.group(1)):
                norm = _norm_path(raw_member)
                blood_recheck.add("." if norm in {"", "."} else norm)
        base_cli_pkg = _strip_blood_comments(
            _run_git(["show", f"{diff_base}:fractalpus-native/cli/package.blood"])
        )
        for _dep_name, dep_path in _BLOOD_DEP_PATH_RE.findall(base_cli_pkg):
            rel_dir = _norm_path(dep_path.removeprefix("../"))
            if rel_dir:
                blood_recheck.add(rel_dir)

    return py_recheck, blood_recheck


def _read_invoked_counts(repo_root: Path) -> dict[str, int]:
    ledger_path = repo_root / ".ops" / "capability_ledger.jsonl"
    counts: dict[str, int] = defaultdict(int)
    if not ledger_path.is_file():
        return counts
    try:
        with ledger_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                prov = ev.get("provenance")
                if isinstance(prov, str) and prov in {"dry_run", "synthetic_test"}:
                    continue
                state = str(ev.get("state") or ev.get("event_type") or "").lower()
                if state in {"invoked", "executed"}:
                    oid = str(ev.get("organ_id") or ev.get("capability_id") or "").strip()
                    if oid:
                        counts[oid] += 1
    except OSError:
        return counts
    return counts


def _emit_gate_ledger_receipt(
    repo_root: Path,
    *,
    passed: bool,
    violations_blocked: int,
    mode: str,
    latency_ms: float,
) -> None:
    ops_dir = repo_root / ".ops"
    if not ops_dir.is_dir():
        return
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            "organ:must_be_wired_gate",
            phase="ci_gate",
            invoked=True,
            effective=True,
            latency_ms=latency_ms,
            detail={
                "mode": mode,
                "passed": passed,
                "violations_blocked": violations_blocked,
            },
            ops_dir=ops_dir,
            kind="ci_gate",
        )
        return
    except (ImportError, OSError, RuntimeError, ValueError, TypeError):
        pass  # Fall through to pure-stdlib ledger fallback below.
    # Pure-stdlib fallback (python -I / PYTHONPATH="" safe)
    try:
        ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        exec_id = uuid.uuid4().hex
        base = {
            "schema_version": "1.0",
            "execution_id": exec_id,
            "capability_id": "organ:must_be_wired_gate",
            "organ_id": "organ:must_be_wired_gate",
            "kind": "ci_gate",
            "phase": "ci_gate",
            "ts_utc": ts,
            "timestamp_utc": ts,
            "provenance": "live_execution",
            "latency_ms": round(latency_ms, 3),
            "tokens_saved_est": 0,
            "cost_usd_saved": 0.0,
            "detail": {
                "mode": mode,
                "passed": passed,
                "violations_blocked": violations_blocked,
            },
        }
        rows = [
            {**base, "event_id": uuid.uuid4().hex, "event_type": "invoked", "state": "invoked"},
            {**base, "event_id": uuid.uuid4().hex, "event_type": "effective", "state": "effective"},
        ]
        with (ops_dir / "capability_ledger.jsonl").open("a", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    except OSError:
        return


def _is_rs_test_or_entry(rel_path: str) -> bool:
    norm = _norm_path(rel_path)
    parts = [p.lower() for p in Path(norm).parts]
    if any(p in {"tests", "test", "benches", "examples", "target", "fixtures"} for p in parts):
        return True
    if any(parts[i] == "src" and parts[i + 1] == "bin" for i in range(len(parts) - 1)):
        return True
    name = Path(norm).name.lower()
    return (
        name in {"main.rs", "lib.rs", "mod.rs", "build.rs", "tests.rs"}
        or name.startswith(("test_", "tests_"))
        or name.endswith(("_test.rs", "_tests.rs"))
    )


def _check_rs_file_wiring(root: Path, rel_path: str) -> dict[str, Any]:
    """Check whether a changed Rust production module is referenced by its crate."""
    norm = _norm_path(rel_path)
    file_path = root / norm
    stem = file_path.stem
    organ_id = f"rust:{norm}"
    if _is_rs_test_or_entry(norm):
        return {
            "organ_id": organ_id,
            "layer": "rust",
            "file": norm,
            "wired": True,
            "consumed": True,
            "exempt": True,
        }
    # Find enclosing Cargo.toml directory as crate root.
    crate_root = file_path.parent
    while crate_root != root and crate_root != crate_root.parent:
        if (crate_root / "Cargo.toml").is_file():
            break
        crate_root = crate_root.parent
    if not (crate_root / "Cargo.toml").is_file():
        crate_root = file_path.parent
    # Search sibling/crate .rs files for `mod <stem>;`, `pub mod <stem>`, or `::stem`.
    mod_re = re.compile(rf"\b(?:pub(?:\([^)]*\))?\s+)?mod\s+{re.escape(stem)}\b")
    use_re = re.compile(rf"\b(?:crate|super|self)::{re.escape(stem)}\b")
    wired = False
    consumed = False
    for rs_file in _iter_files_pruned(crate_root, suffix=".rs"):
        try:
            rs_rel = rs_file.relative_to(root).as_posix()
        except ValueError:
            continue
        if rs_rel == norm or _is_test_rel_path(rs_rel):
            continue
        try:
            src = rs_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if mod_re.search(src):
            wired = True
        if use_re.search(src) or re.search(rf"\b{re.escape(stem)}::", src):
            consumed = True
        if wired and consumed:
            break
    if wired and not consumed:
        # Check if parent module re-exports it via `pub mod <stem>`.
        pub_mod_re = re.compile(rf"\bpub\s+mod\s+{re.escape(stem)}\b")
        parent_mod = file_path.parent / "mod.rs"
        parent_lib = file_path.parent / "lib.rs"
        for candidate in (parent_mod, parent_lib):
            if candidate.is_file():
                try:
                    if pub_mod_re.search(candidate.read_text(encoding="utf-8", errors="ignore")):
                        consumed = True
                        break
                except OSError:
                    continue
    return {
        "organ_id": organ_id,
        "layer": "rust",
        "file": norm,
        "wired": wired,
        "consumed": consumed,
        "exempt": False,
    }


_BLOOD_COMMENT_OR_STR_RE = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*[\s\S]*?\*/')
_BLOOD_TOP_LEVEL_DEF_RE = re.compile(
    r"(?m)^(?:(pub|priv)\s+)?(?:fn|struct|enum|type|const)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)
_BLOOD_GENERIC_SYMBOLS = frozenset(
    {"main", "init", "new", "default", "clone", "drop", "from", "into", "get", "set"}
)
_BLOOD_MANIFEST_NAMES = frozenset({"package.blood", "workspace.blood"})


def _strip_blood_comments(src: str) -> str:
    """Strip Blood // and /* ... */ comments while preserving string literals."""

    def _repl(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok.startswith('"'):
            return tok
        newlines = tok.count("\n")
        return "\n" * newlines if newlines else " "

    return _BLOOD_COMMENT_OR_STR_RE.sub(_repl, src)


def _extract_blood_defined_symbols(src: str) -> tuple[set[str], set[str]]:
    """Return ``(pkg_symbols, pub_symbols)`` defined at top level in a .blood file."""
    cleaned = _strip_blood_comments(src)
    pkg_symbols: set[str] = set()
    pub_symbols: set[str] = set()
    for match in _BLOOD_TOP_LEVEL_DEF_RE.finditer(cleaned):
        vis = match.group(1) or ""
        sym = match.group(2)
        if len(sym) < 3 or sym in _BLOOD_GENERIC_SYMBOLS or sym.startswith("test_"):
            continue
        pkg_symbols.add(sym)
        if vis != "priv":
            pub_symbols.add(sym)
    return pkg_symbols, pub_symbols


def _find_blood_package_root(file_path: Path, root: Path) -> Path | None:
    """Locate the nearest enclosing directory containing ``package.blood`` up to ``root``."""
    cur = file_path.parent
    while True:
        if (cur / "package.blood").is_file():
            return cur
        if cur == root or cur == cur.parent:
            return None
        cur = cur.parent


def _is_within_dir(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
        return True
    except ValueError:
        return False


def _check_blood_file_wiring(root: Path, rel_path: str) -> dict[str, Any]:
    """Check whether a changed non-entry .blood file is referenced by another non-test .blood file."""
    norm = _norm_path(rel_path)
    file_path = root / norm
    stem = file_path.stem
    name = file_path.name.lower()
    organ_id = f"blood_file:{norm}"
    if name in {"main.blood", "lib.blood", "package.blood", "workspace.blood", "mod.blood"}:
        return {
            "organ_id": organ_id,
            "layer": "blood_native",
            "file": norm,
            "wired": True,
            "consumed": True,
            "exempt": True,
        }
    pkg_root = _find_blood_package_root(file_path, root)
    if norm.startswith("fractalpus-native/"):
        scan_root = root / "fractalpus-native"
    else:
        scan_root = pkg_root if pkg_root is not None else file_path.parent

    pkg_sym_pat: re.Pattern[str] | None = None
    pub_sym_pat: re.Pattern[str] | None = None
    if pkg_root is not None:
        try:
            self_src = file_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            self_src = ""
        pkg_symbols, pub_symbols = _extract_blood_defined_symbols(self_src)
        if pkg_symbols:
            pkg_sym_pat = re.compile(
                r"\b(?:" + "|".join(re.escape(s) for s in sorted(pkg_symbols)) + r")\b"
            )
        if pub_symbols:
            pub_sym_pat = re.compile(
                r"\b(?:" + "|".join(re.escape(s) for s in sorted(pub_symbols)) + r")\b"
            )

    pat = re.compile(rf"\b{re.escape(stem)}\b")
    wired = False
    for bfile in _iter_files_pruned(scan_root, suffix=".blood", excluded_dirs=_EXCLUDED_BLOOD_DIRS):
        try:
            brel = bfile.relative_to(root).as_posix()
        except ValueError:
            continue
        if brel == norm or _is_test_rel_path(brel):
            continue
        try:
            clean_src = _strip_blood_comments(bfile.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue
        if pat.search(clean_src):
            wired = True
            break
        if pkg_root is not None and bfile.name.lower() not in _BLOOD_MANIFEST_NAMES:
            if _is_within_dir(bfile, pkg_root):
                if pkg_sym_pat is not None and pkg_sym_pat.search(clean_src):
                    wired = True
                    break
            elif pub_sym_pat is not None and pub_sym_pat.search(clean_src):
                wired = True
                break
    return {
        "organ_id": organ_id,
        "layer": "blood_native",
        "file": norm,
        "wired": wired,
        "consumed": wired,
        "exempt": False,
    }


def _normalize_changed_files(root: Path, files: Sequence[str]) -> dict[str, str]:
    """Normalize explicit --changed-files paths to repo-relative POSIX paths."""
    result: dict[str, str] = {}
    for raw in files:
        if not raw or not raw.strip():
            continue
        cand = Path(raw.strip())
        if cand.is_absolute():
            try:
                rel = cand.resolve().relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
        else:
            rel = _norm_path(raw.strip())
        if rel:
            result[rel] = "M"
    return result


def audit_organ_wiring(
    repo_root: Path,
    *,
    diff_base: str | None = None,
    changed_files: Sequence[str] | None = None,
    full_audit: bool = False,
    today: date | None = None,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Run fail-closed Must-Be-Wired wiring audit (diff-scoped or full-repo)."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    today_date = today or datetime.now(timezone.utc).date()
    use_diff = (not full_audit) and (bool(diff_base) or changed_files is not None)
    mode = "diff_gate" if use_diff else "full_audit"

    changed_status: dict[str, str] = {}
    diff_error: str | None = None
    if mode == "diff_gate":
        if changed_files is not None:
            changed_status = _normalize_changed_files(root, changed_files)
        elif diff_base:
            changed_status, diff_error = _git_changed_files(root, diff_base)

    target_hint: set[str] | None = None
    full_ep_targets: set[str] = set()
    recheck_py_organs: set[str] = set()
    recheck_blood_dirs: set[str] = set()
    has_blood_changes = True
    if mode == "diff_gate":
        if diff_base and not diff_error:
            recheck_py_organs, recheck_blood_dirs = _discover_removed_wiring_targets(
                root, diff_base, changed_status
            )
        changed_py_organs = {
            _path_to_module_id(rel)
            for rel in changed_status
            if rel.startswith("fractalpus/")
            and rel.endswith(".py")
            and not _is_test_rel_path(rel)
            and _is_static_exempt_python(rel) is None
        }
        changed_py_organs.discard("")
        # Newly added organs ("A") run Rule 3 against all live entrypoints invoking them.
        full_ep_targets = {
            _path_to_module_id(rel)
            for rel, st in changed_status.items()
            if st == "A"
            and rel.startswith("fractalpus/")
            and rel.endswith(".py")
            and not _is_test_rel_path(rel)
            and _is_static_exempt_python(rel) is None
        }
        full_ep_targets.discard("")
        target_hint = changed_py_organs | recheck_py_organs
        has_blood_changes = bool(recheck_blood_dirs) or any(
            rel.startswith("fractalpus-native/") and not _is_test_rel_path(rel)
            for rel in changed_status
        )

    py_graph = (
        _build_python_graph(
            root,
            target_organs_hint=target_hint,
            compute_rule24=(mode == "full_audit"),
            full_entrypoints_for=full_ep_targets if mode == "diff_gate" else None,
        )
        if (target_hint is None or target_hint)
        else {
            "py_organs": {},
            "active_hooks": set(),
            "entrypoint_roots": set(),
            "reachable_from": {},
            "reverse_consumers": defaultdict(set),
            "bindings_by_consumer": {},
            "consumed_by_consumer": {},
            "consumed_symbols_by_consumer": {},
            "reexports_by_consumer": {},
            "registered_cells": set(),
            "trees": {},
            "rel_paths": {},
            "sources": {},
            "parse_errors": [],
            "rule24_findings": [],
            "rule24_computed": False,
        }
    )
    blood = (
        discover_blood_workspace(root)
        if has_blood_changes
        else {"crates": {}, "members": set(), "cli_closure": set(), "consumed_crates": set()}
    )
    invoked_counts = _read_invoked_counts(root) if (mode == "full_audit" or target_hint or has_blood_changes) else {}

    findings: list[dict[str, Any]] = []
    exemptions: list[dict[str, Any]] = []
    organs_report: list[dict[str, Any]] = []

    if diff_error:
        findings.append(
            {
                "rule": "diff_base_unavailable",
                "file": "",
                "line": 0,
                "message": f"Fail-closed: unable to compute git diff against {diff_base!r}: {diff_error}",
                "remediation": "Ensure git ref exists (e.g. git fetch origin main) or pass a valid --diff-base.",
            }
        )

    # Determine in-scope Python organs & scan files
    py_organs: dict[str, str] = py_graph["py_organs"]
    if mode == "diff_gate":
        target_py_organs = {
            mod_id: rel
            for mod_id, rel in py_organs.items()
            if rel in changed_status or mod_id in recheck_py_organs
        }
        rule24_files = [
            rel
            for rel in sorted(changed_status)
            if rel.endswith(".py")
            and not _is_test_rel_path(rel)
            and rel.startswith(("hooks/", "scripts/", "fractalpus/"))
        ]
        candidate_py_tests = [
            rel for rel in sorted(changed_status) if rel.startswith("tests/") and rel.endswith(".py")
        ]
        candidate_blood_tests = [
            rel
            for rel in sorted(changed_status)
            if rel.startswith("fractalpus-native/") and _is_test_rel_path(rel) and rel.endswith(".blood")
        ]
    else:
        target_py_organs = dict(py_organs)
        rule24_files = sorted(py_graph["rel_paths"].values())
        tests_dir = root / "tests"
        candidate_py_tests = [
            p.relative_to(root).as_posix()
            for p in _iter_files_pruned(tests_dir, suffix=".py")
        ]
        native_dir = root / "fractalpus-native"
        candidate_blood_tests = [
            p.relative_to(root).as_posix()
            for p in _iter_files_pruned(
                native_dir,
                suffix="_tests.blood",
                excluded_dirs=_EXCLUDED_BLOOD_DIRS,
            )
        ]

    # Evaluate Python organs (RULE 1 + Pillar 6 + RULE 3)
    for mod_id, rel in sorted(target_py_organs.items()):
        static_ex = _is_static_exempt_python(rel)
        if static_ex:
            exemptions.append({"organ_id": mod_id, "file": rel, "reason": static_ex})
            continue

        src = py_graph["sources"].get(mod_id, "")
        ex = parse_wiring_exemption(src, today_date)
        if ex:
            if ex["status"] == "valid":
                exemptions.append({"organ_id": mod_id, "file": rel, **ex})
                continue
            rule = "expired_wiring_exemption" if ex["status"] == "expired" else "malformed_wiring_exemption"
            findings.append(
                {
                    "rule": rule,
                    "file": rel,
                    "line": ex["line"],
                    "organ_id": mod_id,
                    "classification": "INTEGRATION_GAP",
                    "message": (
                        f"Expired # wiring-exempt (expiry={ex['expiry']} < {ex['today']})."
                        if ex["status"] == "expired"
                        else "Malformed # wiring-exempt comment; required format: # wiring-exempt: reason=<...> expiry=YYYY-MM-DD."
                    ),
                    "remediation": "Wire the organ into a default-ON live entrypoint with real downstream consumption.",
                }
            )
            continue

        entrypoints = py_graph["reachable_from"].get(mod_id, [])
        wired = bool(entrypoints)
        consumed = _has_real_downstream_consumption(mod_id, py_graph) if wired else False
        invoked = invoked_counts.get(mod_id, 0) + invoked_counts.get(f"organ:{Path(rel).stem}", 0)
        classification = (
            "ACTIVE"
            if invoked > 0
            else ("UNREALIZED_POTENTIAL" if wired else "INTEGRATION_GAP")
        )
        organs_report.append(
            {
                "organ_id": mod_id,
                "layer": "python",
                "file": rel,
                "wired": wired,
                "consumed": consumed,
                "reachable_from": entrypoints,
                "invoked": invoked,
                "classification": classification,
                "compost_eligible": False,
            }
        )

        if not wired:
            findings.append(
                {
                    "rule": "unwired_organ",
                    "file": rel,
                    "line": 1,
                    "organ_id": mod_id,
                    "classification": "INTEGRATION_GAP",
                    "message": (
                        f"Organ {mod_id!r} is not statically reachable from any live non-test entrypoint "
                        "(INTEGRATION_GAP — never compost/delete on invoked==0)."
                    ),
                    "remediation": "Wire into hooks.json, fractalpus/bus, fractalpus/cli+commands, mcp_server, autopilot, consolidation, or bootstrap.",
                }
            )
        elif not consumed:
            findings.append(
                {
                    "rule": "static_import_theater",
                    "file": rel,
                    "line": 1,
                    "organ_id": mod_id,
                    "classification": "INTEGRATION_GAP",
                    "message": (
                        f"Organ {mod_id!r} is statically imported from {entrypoints} but has no real "
                        "downstream consumption (unused import, TYPE_CHECKING-only, or discarded swallowed call)."
                    ),
                    "remediation": "Consume its return value or alter downstream state at a real live callsite.",
                }
            )
        elif mode == "diff_gate" and _is_cli_shelfware_candidate(rel):
            cli_ex = parse_cli_only_exemption(src, today_date)
            if cli_ex:
                if cli_ex["status"] == "valid":
                    exemptions.append({"organ_id": mod_id, "file": rel, "kind": "cli-only-intentional", **cli_ex})
                else:
                    msg = (
                        f"Expired # cli-only-intentional annotation on {mod_id!r} "
                        f"(expiry={cli_ex['expiry']} < {cli_ex['today']}). "
                        f"Wire into a live runtime seam ({', '.join(_SUGGESTED_LIVE_SEAMS)})."
                        if cli_ex["status"] == "expired"
                        else (
                            f"Malformed # cli-only-intentional annotation on {mod_id!r}; "
                            "required format: # cli-only-intentional: reason=<...> expiry=YYYY-MM-DD. "
                            f"Or wire into a live runtime seam ({', '.join(_SUGGESTED_LIVE_SEAMS)})."
                        )
                    )
                    findings.append(
                        {
                            "rule": "cli_only_autonomic_shelfware",
                            "file": rel,
                            "line": cli_ex["line"],
                            "organ_id": mod_id,
                            "classification": "INTEGRATION_GAP",
                            "message": msg,
                            "remediation": (
                                "Wire into a live runtime seam: "
                                + ", ".join(_SUGGESTED_LIVE_SEAMS)
                                + ", or fix the # cli-only-intentional: reason=... expiry=YYYY-MM-DD annotation."
                            ),
                        }
                    )
            else:
                runtime_roots = py_graph.get("runtime_reachable_no_cli", {}).get(mod_id, [])
                if not runtime_roots:
                    findings.append(
                        {
                            "rule": "cli_only_autonomic_shelfware",
                            "file": rel,
                            "line": 1,
                            "organ_id": mod_id,
                            "classification": "INTEGRATION_GAP",
                            "message": (
                                f"Autonomic runtime module {mod_id!r} only has CLI/test callers "
                                f"({entrypoints}) with zero live runtime seam callers. "
                                f"Wire into one of: {', '.join(_SUGGESTED_LIVE_SEAMS)}."
                            ),
                            "remediation": (
                                "Wire into a live runtime seam ("
                                + ", ".join(_SUGGESTED_LIVE_SEAMS)
                                + "), or add an explicit # cli-only-intentional: reason=... expiry=YYYY-MM-DD annotation."
                            ),
                        }
                    )

        # RULE 3: Newly added organs require a live-entrypoint behavioral test.
        if mode == "diff_gate" and changed_status.get(rel) == "A" and wired:
            consumers = py_graph["reverse_consumers"].get(mod_id, set())
            if not _check_python_live_entrypoint_test(
                root, mod_id, entrypoints, consumers, candidate_py_tests
            ):
                findings.append(
                    {
                        "rule": "missing_live_entrypoint_test",
                        "file": rel,
                        "line": 1,
                        "organ_id": mod_id,
                        "classification": "INTEGRATION_GAP",
                        "message": (
                            f"New organ {mod_id!r} has no diff-touched test under tests/ invoking its "
                            f"live entrypoint ({entrypoints}) with behavioral assertions."
                        ),
                        "remediation": "Add a test under tests/ that invokes the live entrypoint/consumer and asserts downstream behavior.",
                    }
                )

    # Evaluate Blood native crates (RULE 1 + Pillar 6 + RULE 3)
    crates = blood["crates"]
    live_py_sources: list[tuple[str, str]] | None = None
    for rel_dir, info in sorted(crates.items()):
        pkg_rel = info["rel_path"]
        prefix = "fractalpus-native/" if rel_dir == "." else f"fractalpus-native/{rel_dir}/"
        if mode == "diff_gate":
            touched_paths = [
                p
                for p in changed_status
                if p == pkg_rel or (rel_dir != "." and p.startswith(prefix) and not _is_test_rel_path(p))
            ]
            if not touched_paths and rel_dir not in recheck_blood_dirs:
                continue
            is_new_crate = changed_status.get(pkg_rel) == "A"
        else:
            is_new_crate = False

        is_formal_verify_wired = bool(info.get("is_formal_verify") and info["in_workspace"])
        workspace_cli_wired = bool(
            info["in_workspace"]
            and (rel_dir in blood["cli_closure"] or rel_dir == "." or is_formal_verify_wired)
        )
        is_cellular_python_wired = False
        if not workspace_cli_wired and rel_dir != ".":
            if live_py_sources is None:
                live_py_sources = _collect_live_python_runtime_sources(root, py_graph)
            is_cellular_python_wired = _is_cellular_python_wired_blood_crate(
                root, rel_dir, info["crate_name"], live_py_sources
            )
        wired = workspace_cli_wired or is_cellular_python_wired
        consumed = (
            (rel_dir in blood["consumed_crates"])
            or is_formal_verify_wired
            or is_cellular_python_wired
        )
        invoked = invoked_counts.get(info["organ_id"], 0) + invoked_counts.get(info["crate_name"], 0)
        classification = (
            "ACTIVE"
            if invoked > 0
            else ("UNREALIZED_POTENTIAL" if wired else "INTEGRATION_GAP")
        )
        organs_report.append(
            {
                "organ_id": info["organ_id"],
                "layer": "blood_native",
                "file": pkg_rel,
                "wired": wired,
                "consumed": consumed,
                "in_workspace": info["in_workspace"],
                "in_cli_closure": rel_dir in blood["cli_closure"],
                "cellular_python_wired": is_cellular_python_wired,
                "invoked": invoked,
                "classification": classification,
                "compost_eligible": False,
            }
        )
        if not wired:
            findings.append(
                {
                    "rule": "unwired_blood_crate",
                    "file": pkg_rel,
                    "line": 1,
                    "organ_id": info["organ_id"],
                    "classification": "INTEGRATION_GAP",
                    "message": (
                        f"Blood crate {info['crate_name']!r} is not wired in both "
                        "fractalpus-native/workspace.blood and cli/package.blood dependency closure."
                    ),
                    "remediation": "Add crate to workspace.blood members[] and depend/dispatch from cli/package.blood + cli/main.blood.",
                }
            )
        elif not consumed:
            findings.append(
                {
                    "rule": "static_import_theater",
                    "file": pkg_rel,
                    "line": 1,
                    "organ_id": info["organ_id"],
                    "classification": "INTEGRATION_GAP",
                    "message": (
                        f"Blood crate {info['crate_name']!r} is listed in package.blood deps "
                        "but never invoked in non-test consumer .blood source."
                    ),
                    "remediation": "Dispatch or invoke the crate from cli/main.blood or its consuming crate.",
                }
            )
        if is_new_crate and wired and not _check_blood_live_entrypoint_test(
            root, info["crate_name"], rel_dir, candidate_blood_tests
        ):
                findings.append(
                    {
                        "rule": "missing_live_entrypoint_test",
                        "file": pkg_rel,
                        "line": 1,
                        "organ_id": info["organ_id"],
                        "classification": "INTEGRATION_GAP",
                        "message": (
                            f"New Blood crate {info['crate_name']!r} has no diff-touched *_tests.blood "
                            "exercising it."
                        ),
                        "remediation": "Add a *_tests.blood test exercising the crate entrypoint/dispatch.",
                    }
                )

    # Per-file check for changed .rs and standalone .blood production modules in diff_gate mode.
    if mode == "diff_gate":
        for rel in sorted(changed_status):
            if rel.endswith(".rs") and not _is_test_rel_path(rel) and (root / rel).is_file():
                rs_res = _check_rs_file_wiring(root, rel)
                if rs_res["exempt"]:
                    exemptions.append({"organ_id": rs_res["organ_id"], "file": rel, "reason": "rust_entry_or_test"})
                    continue
                classification = "UNREALIZED_POTENTIAL" if rs_res["wired"] else "INTEGRATION_GAP"
                organs_report.append(
                    {
                        "organ_id": rs_res["organ_id"],
                        "layer": "rust",
                        "file": rel,
                        "wired": rs_res["wired"],
                        "consumed": rs_res["consumed"],
                        "invoked": 0,
                        "classification": classification,
                        "compost_eligible": False,
                    }
                )
                if not rs_res["wired"]:
                    findings.append(
                        {
                            "rule": "unwired_rust_module",
                            "file": rel,
                            "line": 1,
                            "organ_id": rs_res["organ_id"],
                            "classification": "INTEGRATION_GAP",
                            "message": f"Rust module {rel!r} is not declared via mod/pub mod in its crate.",
                            "remediation": "Declare `mod <name>;` / `pub mod <name>;` and consume it from crate lib.rs/main.rs.",
                        }
                    )
                elif not rs_res["consumed"]:
                    findings.append(
                        {
                            "rule": "static_import_theater",
                            "file": rel,
                            "line": 1,
                            "organ_id": rs_res["organ_id"],
                            "classification": "INTEGRATION_GAP",
                            "message": f"Rust module {rel!r} is declared but never used or re-exported in its crate.",
                            "remediation": "Use or `pub mod` re-export the module from its crate entrypoint.",
                        }
                    )
            elif (
                rel.endswith(".blood")
                and not _is_test_rel_path(rel)
                and (root / rel).is_file()
            ):
                b_res = _check_blood_file_wiring(root, rel)
                if b_res["exempt"]:
                    continue
                if not b_res["wired"]:
                    organs_report.append(
                        {
                            "organ_id": b_res["organ_id"],
                            "layer": "blood_native",
                            "file": rel,
                            "wired": False,
                            "consumed": False,
                            "invoked": 0,
                            "classification": "INTEGRATION_GAP",
                            "compost_eligible": False,
                        }
                    )
                    findings.append(
                        {
                            "rule": "unwired_blood_module",
                            "file": rel,
                            "line": 1,
                            "organ_id": b_res["organ_id"],
                            "classification": "INTEGRATION_GAP",
                            "message": f"Blood module {rel!r} is not referenced by any non-test .blood consumer.",
                            "remediation": "Import or dispatch this module from main.blood, lib.blood, or a live crate consumer.",
                        }
                    )

    # RULE 2 + RULE 4 across in-scope Python files
    extra_parse_errors: list[dict[str, str]] = []
    if py_graph.get("rule24_computed"):
        findings.extend(py_graph.get("rule24_findings", ()))
    else:
        sources_map = py_graph.get("sources", {})
        trees_map = py_graph.get("trees", {})
        rel_paths_map = py_graph.get("rel_paths", {})
        for rel in rule24_files:
            mod_id = _path_to_module_id(rel)
            cache_matches = rel_paths_map.get(mod_id) == rel
            src = sources_map.get(mod_id) if cache_matches else None
            cached_tree = trees_map.get(mod_id) if cache_matches else None
            if src is None:
                full = root / rel
                if not full.is_file():
                    continue
                try:
                    src = full.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    extra_parse_errors.append({"file": rel, "error": str(exc)})
                    continue
            try:
                if cached_tree is None:
                    cached_tree = ast.parse(src, filename=rel)
                findings.extend(scan_sys_modules_dead_wiring(src, rel, tree=cached_tree))
                findings.extend(scan_ledger_provenance(src, rel, tree=cached_tree))
            except (OSError, SyntaxError, UnicodeDecodeError) as exc:
                extra_parse_errors.append({"file": rel, "error": str(exc)})

    findings.sort(key=lambda item: (item["file"], item["line"], item["rule"]))
    parse_errors = (
        [e for e in py_graph["parse_errors"] if e["file"] in changed_status]
        if mode == "diff_gate"
        else list(py_graph["parse_errors"])
    )
    seen_parse_files = {e["file"] for e in parse_errors}
    for err in extra_parse_errors:
        if err["file"] not in seen_parse_files:
            parse_errors.append(err)
            seen_parse_files.add(err["file"])
    passed = not findings and not parse_errors
    latency_ms = (time.perf_counter() - t0) * 1000.0

    if emit_ledger:
        _emit_gate_ledger_receipt(
            root,
            passed=passed,
            violations_blocked=len(findings),
            mode=mode,
            latency_ms=latency_ms,
        )

    counts = {
        "organs_checked": len(organs_report),
        "wired_and_consumed": sum(1 for o in organs_report if o["wired"] and o["consumed"]),
        "integration_gaps": sum(1 for o in organs_report if o["classification"] == "INTEGRATION_GAP"),
        "unrealized_potential": sum(
            1 for o in organs_report if o["classification"] == "UNREALIZED_POTENTIAL"
        ),
        "active": sum(1 for o in organs_report if o["classification"] == "ACTIVE"),
        "exemptions": len(exemptions),
        "findings": len(findings),
        "parse_errors": len(parse_errors),
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "mode": mode,
        "diff_base": diff_base if mode == "diff_gate" else None,
        "repo_root": str(root),
        "passed": passed,
        "latency_ms": round(latency_ms, 2),
        "counts": counts,
        "findings": findings,
        "parse_errors": parse_errors,
        "exemptions": exemptions,
        "organs": organs_report,
    }


def audit_cli_shelfware(
    repo_root: Path,
    *,
    today: date | None = None,
) -> dict[str, Any]:
    """Scan the whole repo for CLI-only autonomic shelfware modules."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    today_date = today or datetime.now(timezone.utc).date()
    py_graph = _build_python_graph(root, compute_rule24=False, edges_only=True)
    runtime_reachable_no_cli = py_graph.get("runtime_reachable_no_cli", {})
    shelfware_modules: list[dict[str, Any]] = []
    for mod_id, rel in sorted(py_graph["py_organs"].items()):
        if not _is_cli_shelfware_candidate(rel):
            continue
        if _is_static_exempt_python(rel) is not None:
            continue
        src = py_graph["sources"].get(mod_id, "")
        w_ex = parse_wiring_exemption(src, today_date)
        if w_ex and w_ex["status"] == "valid":
            continue
        cli_ex = parse_cli_only_exemption(src, today_date)
        if cli_ex and cli_ex["status"] == "valid":
            continue
        entrypoints = py_graph["reachable_from"].get(mod_id, [])
        runtime_roots = runtime_reachable_no_cli.get(mod_id, [])
        if not runtime_roots:
            shelfware_modules.append(
                {
                    "organ_id": mod_id,
                    "file": rel,
                    "reachable_from": entrypoints,
                    "suggested_seams": list(_SUGGESTED_LIVE_SEAMS),
                }
            )
    latency_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "audit_cli_shelfware",
        "repo_root": str(root),
        "count": len(shelfware_modules),
        "latency_ms": round(latency_ms, 2),
        "shelfware_modules": shelfware_modules,
    }


def _is_entrypoint_reachability_root(rel_path: str) -> bool:
    """Return True for real CLI/MCP/autopilot/hook/script root entrypoints."""
    norm = _norm_path(rel_path)
    if norm.startswith("fractalpus/commands/"):
        return True
    if norm.startswith("fractalpus/cli") and norm.endswith(".py") and "/" not in norm[len("fractalpus/"):]:
        return True
    if norm.startswith("fractalpus/mcp_server/"):
        return True
    if norm.startswith("fractalpus/autopilot/subsystems/"):
        return True
    if norm.startswith("hooks/"):
        return True
    return bool(norm.startswith("scripts/"))


def _is_same_package_init_barrel_edge(
    src_mod: str,
    src_rel: str,
    dst_mod: str,
    dst_rel: str,
) -> bool:
    """Return True if ``src -> dst`` is a same-package ``__init__.py`` barrel re-export edge."""
    src_norm = _norm_path(src_rel)
    if not (src_norm == "__init__.py" or src_norm.endswith("/__init__.py")):
        return False
    dst_norm = _norm_path(dst_rel)
    src_dir = src_norm.rsplit("/", 1)[0] if "/" in src_norm else ""
    dst_dir = dst_norm.rsplit("/", 1)[0] if "/" in dst_norm else ""
    if not src_dir:
        return False
    return dst_dir == src_dir or dst_mod.startswith(src_mod + ".")


def check_entrypoint_reachability(
    repo_root: Path,
    *,
    today: date | None = None,
) -> dict[str, Any]:
    """Check BFS reachability from real entrypoints, excluding same-package ``__init__.py`` barrel edges."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    today_date = today or datetime.now(timezone.utc).date()

    all_nodes: dict[str, str] = {}
    sources: dict[str, str] = {}
    parse_errors: list[dict[str, str]] = []

    for base_name in ("fractalpus", "hooks", "scripts"):
        base_dir = root / base_name
        if not base_dir.is_dir():
            continue
        for py_path in _iter_files_pruned(base_dir, suffix=".py", excluded_dirs=_EXCLUDED_PYTHON_DIRS):
            rel = _norm_path(str(py_path.relative_to(root)))
            if _is_test_rel_path(rel):
                continue
            mod_id = _path_to_module_id(rel)
            if not mod_id:
                continue
            all_nodes[mod_id] = rel
            try:
                sources[mod_id] = py_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                parse_errors.append({"file": rel, "error": str(exc)})

    known_modules = set(all_nodes.keys())
    adj: dict[str, set[str]] = defaultdict(set)

    for mod_id, rel in all_nodes.items():
        src = sources.get(mod_id)
        if src is None:
            continue
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            parse_errors.append({"file": rel, "error": str(exc)})
            continue

        pkg = _module_package(rel, mod_id)
        targets: set[str] = set()
        for node in _iter_runtime_nodes(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    resolved = _resolve_target_module(alias.name, known_modules)
                    if resolved:
                        targets.add(resolved)
            elif isinstance(node, ast.ImportFrom):
                base = (
                    _resolve_relative_import(pkg, node.level, node.module)
                    if node.level > 0
                    else (node.module or "")
                )
                if base:
                    resolved_base = _resolve_target_module(base, known_modules)
                    if resolved_base:
                        targets.add(resolved_base)
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        sub = f"{base}.{alias.name}"
                        if sub in known_modules:
                            targets.add(sub)
            elif isinstance(node, ast.Call):
                dyn = _extract_dynamic_import_literal(node)
                if dyn:
                    resolved_dyn = _resolve_target_module(dyn, known_modules)
                    if resolved_dyn:
                        targets.add(resolved_dyn)

        for target in targets:
            if target == mod_id or target not in all_nodes:
                continue
            target_rel = all_nodes[target]
            if _is_same_package_init_barrel_edge(mod_id, rel, target, target_rel):
                continue
            adj[mod_id].add(target)

    roots = sorted(
        mod_id for mod_id, rel in all_nodes.items() if _is_entrypoint_reachability_root(rel)
    )
    visited: dict[str, str] = {}
    queue: deque[tuple[str, str]] = deque()
    for r in roots:
        visited[r] = all_nodes[r]
        queue.append((r, all_nodes[r]))

    while queue:
        cur, origin = queue.popleft()
        for nxt in sorted(adj.get(cur, ())):
            if nxt in visited:
                continue
            visited[nxt] = origin
            queue.append((nxt, origin))

    reachable_modules: list[str] = []
    unreachable_modules: list[str] = []
    findings: list[dict[str, Any]] = []

    for mod_id, rel in sorted(all_nodes.items()):
        if not rel.startswith("fractalpus/"):
            continue
        if _is_static_exempt_python(rel) is not None:
            continue
        if _is_entrypoint_reachability_root(rel):
            reachable_modules.append(rel)
            continue
        src = sources.get(mod_id, "")
        w_ex = parse_wiring_exemption(src, today_date)
        if w_ex and w_ex["status"] == "valid":
            continue
        if mod_id in visited:
            reachable_modules.append(rel)
        else:
            unreachable_modules.append(rel)
            findings.append(
                {
                    "rule": "unreachable_from_entrypoint",
                    "file": rel,
                    "line": 1,
                    "organ_id": mod_id,
                    "message": (
                        f"Module '{rel}' is unreachable from real entrypoints "
                        "(excluding same-package __init__.py barrel-only edges)."
                    ),
                }
            )

    latency_ms = (time.perf_counter() - t0) * 1000.0
    counts = {
        "roots": len(roots),
        "reachable": len(reachable_modules),
        "unreachable": len(unreachable_modules),
        "findings": len(findings),
        "parse_errors": len(parse_errors),
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "mode": "entrypoint_reachability",
        "repo_root": str(root),
        "passed": len(findings) == 0 and len(parse_errors) == 0,
        "latency_ms": round(latency_ms, 2),
        "counts": counts,
        "findings": findings,
        "parse_errors": parse_errors,
        "reachable_modules": reachable_modules,
        "unreachable_modules": unreachable_modules,
    }


def _format_entrypoint_reachability_text(report: dict[str, Any]) -> str:
    c = report["counts"]
    status = "OK" if report["passed"] else "FAIL"
    lines = [
        (
            f"{status} [entrypoint_reachability]: roots={c['roots']} "
            f"reachable={c['reachable']} unreachable={c['unreachable']} "
            f"findings={c['findings']} ({report['latency_ms']:.1f}ms)"
        )
    ]
    for item in report["findings"]:
        lines.append(f"  [{item['rule']}] {item['file']}:{item['line']} - {item['message']}")
    return "\n".join(lines)


def _format_cli_shelfware_text(report: dict[str, Any]) -> str:
    lines = [
        f"CLI-ONLY AUTONOMIC SHELFWARE AUDIT: count={report['count']} ({report['latency_ms']:.1f}ms)"
    ]
    for item in report["shelfware_modules"]:
        lines.append(
            f"  [cli_only_autonomic_shelfware] {item['file']} ({item['organ_id']}) "
            f"reachable_from={item['reachable_from']}"
        )
    return "\n".join(lines)


def _format_text(report: dict[str, Any]) -> str:
    c = report["counts"]
    status = "OK" if report["passed"] else "FAIL"
    lines = [
        (
            f"{status} [{report['mode']}]: checked={c['organs_checked']} "
            f"wired={c['wired_and_consumed']} gaps={c['integration_gaps']} "
            f"unrealized={c['unrealized_potential']} findings={c['findings']} "
            f"({report['latency_ms']:.1f}ms)"
        )
    ]
    for item in report["findings"]:
        lines.append(f"  [{item['rule']}] {item['file']}:{item['line']} - {item['message']}")
    for err in report["parse_errors"]:
        lines.append(f"  [parse_error] {err['file']} - {err['error']}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail-closed Must-Be-Wired CI gate & Blood-aware organ wiring auditor."
    )
    parser.add_argument("--repo-root", default=".", help="Repository root path.")
    parser.add_argument("--diff-base", "--base", default=None, help="Git ref for diff-scoped PR gate.")
    parser.add_argument(
        "--changed-files",
        nargs="*",
        default=None,
        help="Explicit list of changed repo-relative paths (.py/.blood/.rs) for fast per-file wiring gate.",
    )
    parser.add_argument("--full-audit", action="store_true", help="Run repo-wide organ wiring census.")
    parser.add_argument(
        "--audit-cli-shelfware",
        action="store_true",
        help="Scan the whole repo for CLI-only autonomic shelfware modules.",
    )
    parser.add_argument(
        "--check-entrypoint-reachability",
        action="store_true",
        help=(
            "Check BFS reachability from real entrypoints "
            "(excluding same-package __init__.py barrel-only edges)."
        ),
    )
    parser.add_argument("--strict", action="store_true", help="Exit 1 on any finding or parse error.")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Emit JSON output.")
    parser.add_argument("--format", choices=("text", "json"), default="text", help="Output format.")
    parser.add_argument("--today", default=None, help="Override UTC date (YYYY-MM-DD) for expiry tests.")
    parser.add_argument("--no-ledger", action="store_true", help="Skip emitting capability_ledger.jsonl receipt.")
    args = parser.parse_args(argv)

    today_val = date.fromisoformat(args.today) if args.today else None
    if args.check_entrypoint_reachability:
        reach_report = check_entrypoint_reachability(Path(args.repo_root), today=today_val)
        if args.as_json or args.format == "json":
            print(json.dumps(reach_report, indent=2))
        else:
            print(_format_entrypoint_reachability_text(reach_report))
        if args.strict and not reach_report["passed"]:
            return 1
        return 0
    if args.audit_cli_shelfware:
        shelfware_report = audit_cli_shelfware(Path(args.repo_root), today=today_val)
        if args.as_json or args.format == "json":
            print(json.dumps(shelfware_report, indent=2))
        else:
            print(_format_cli_shelfware_text(shelfware_report))
        if args.strict and shelfware_report["count"] > 0:
            return 1
        return 0
    report = audit_organ_wiring(
        Path(args.repo_root),
        diff_base=args.diff_base,
        changed_files=args.changed_files,
        full_audit=args.full_audit,
        today=today_val,
        emit_ledger=not args.no_ledger,
    )
    if args.as_json or args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        print(_format_text(report))
    if (args.strict or report.get("mode") == "diff_gate") and not report["passed"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
