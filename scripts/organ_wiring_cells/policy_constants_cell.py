"""Layer 0 cell: constants, regexes, autonomic policy predicates, and helper re-exports."""

from __future__ import annotations

import os
import re
import sys
from collections import defaultdict
from pathlib import Path

_REPO_ROOT_PATH = Path(__file__).resolve().parents[2]
_REPO_ROOT_STR = str(_REPO_ROOT_PATH)
if _REPO_ROOT_STR not in sys.path:
    sys.path.insert(0, _REPO_ROOT_STR)

try:
    from fractalpus.strangler_cells import check_organ_wiring_helpers as _wiring_helpers
except ImportError:
    import importlib.util as _importlib_util

    _helper_file = (
        _REPO_ROOT_PATH / "fractalpus" / "strangler_cells" / "check_organ_wiring_helpers.py"
    )
    _helper_spec = _importlib_util.spec_from_file_location(
        "fractalpus.strangler_cells.check_organ_wiring_helpers", _helper_file
    )
    assert _helper_spec is not None and _helper_spec.loader is not None
    _wiring_helpers = _importlib_util.module_from_spec(_helper_spec)
    _helper_spec.loader.exec_module(_wiring_helpers)

_collect_binding_refs = _wiring_helpers._collect_binding_refs
_collect_loaded_names = _wiring_helpers._collect_loaded_names
_collect_loaded_names_single = _wiring_helpers._collect_loaded_names_single
_declares_cell_registration = _wiring_helpers._declares_cell_registration
_extract_all_literal_names = _wiring_helpers._extract_all_literal_names
_extract_dynamic_hook_edges = _wiring_helpers._extract_dynamic_hook_edges
_extract_dynamic_import_literal = _wiring_helpers._extract_dynamic_import_literal
_extract_excluded_module_names = _wiring_helpers._extract_excluded_module_names
_extract_facade_getter_call_attrs = _wiring_helpers._extract_facade_getter_call_attrs
_extract_facade_getters = _wiring_helpers._extract_facade_getters
_extract_reexport_map = _wiring_helpers._extract_reexport_map
_extract_runtime_import_bindings = _wiring_helpers._extract_runtime_import_bindings
_is_all_assignment = _wiring_helpers._is_all_assignment
_is_silent_except_handler = _wiring_helpers._is_silent_except_handler
_is_test_rel_path = _wiring_helpers._is_test_rel_path
_is_type_checking_if = _wiring_helpers._is_type_checking_if
_iter_module_level_runtime_stmts = _wiring_helpers._iter_module_level_runtime_stmts
_iter_runtime_nodes = _wiring_helpers._iter_runtime_nodes
_node_references_binding = _wiring_helpers._node_references_binding
_norm_path = _wiring_helpers._norm_path
_path_to_module_id = _wiring_helpers._path_to_module_id
_refs_match_binding = _wiring_helpers._refs_match_binding
_resolve_relative_import = _wiring_helpers._resolve_relative_import
_resolve_target_module = _wiring_helpers._resolve_target_module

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




def _module_package(rel_path: str, module_id: str) -> str:
    if rel_path.endswith("/__init__.py") or rel_path == "__init__.py":
        return module_id
    return module_id.rsplit(".", 1)[0] if "." in module_id else ""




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
