"""Graveyard Graph, Blackboard Compat & Prior-Art Recall for Fractalpus.

Thin compatibility facade over dynamically discovered pure-stdlib cells in
``fractalpus.graveyard_cells``. Preserves 100% of public and private symbol
exports, CLI behavior, and zero-``PYTHONPATH`` execution.
"""
from __future__ import annotations

# ruff: noqa: F822

import importlib.util
import pathlib
import sys
from typing import Any

_THIS_DIR = pathlib.Path(__file__).resolve().parent


def _unify_graveyard_module_aliases() -> None:
    """Keep ``scripts.graveyard_graph`` and ``graveyard_graph`` bound to one module object."""
    if __name__ not in ("scripts.graveyard_graph", "graveyard_graph"):
        return
    current_mod = sys.modules.get(__name__)
    if current_mod is None:
        return
    sys.modules.setdefault("scripts.graveyard_graph", current_mod)
    sys.modules.setdefault("graveyard_graph", current_mod)
    scripts_pkg = sys.modules.get("scripts")
    if scripts_pkg is not None and not hasattr(scripts_pkg, "graveyard_graph"):
        setattr(scripts_pkg, "graveyard_graph", current_mod)


_unify_graveyard_module_aliases()


def _load_pkg_init(pkg_name: str, init_path: pathlib.Path) -> Any:
    """Load a ``fractalpus.*`` package by file path when ``PYTHONPATH=""``."""
    existing = sys.modules.get(pkg_name)
    if existing is not None and pathlib.Path(getattr(existing, "__file__", "")).resolve() == init_path.resolve():
        return existing
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        str(init_path),
        submodule_search_locations=[str(init_path.parent)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {init_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(pkg_name, None)
        raise
    return mod


def _bootstrap_graveyard_cells() -> Any:
    """Bootstrap ``fractalpus.graveyard_cells`` with active facade binding."""
    repo_root = _THIS_DIR.parent
    fp_init = repo_root / "fractalpus" / "__init__.py"
    if fp_init.is_file() and "fractalpus" not in sys.modules:
        _load_pkg_init("fractalpus", fp_init)

    cells_init = repo_root / "fractalpus" / "graveyard_cells" / "__init__.py"
    if cells_init.is_file():
        cells_mod = _load_pkg_init("fractalpus.graveyard_cells", cells_init)
    else:
        import fractalpus.graveyard_cells as cells_mod  # type: ignore[no-redef]
    cells_mod.set_facade_module(sys.modules.get(__name__))
    return cells_mod


_CELLS_MOD = _bootstrap_graveyard_cells()

# Re-export all cell symbols onto the facade namespace so direct attribute access,
# ``from graveyard_graph import ...``, ``dir(graveyard_graph)``, and monkeypatching
# behave identically to the pre-split monolith.
for _cell_stem in [
    s for s in _CELLS_MOD.discover_cell_names(include_private=True) if s.startswith("_")
] + _CELLS_MOD.discover_cell_names(include_private=False):
    _cell_mod = _CELLS_MOD.load_cell(_cell_stem)
    for _sym_name, _sym_val in vars(_cell_mod).items():
        if _sym_name in ("__name__", "__doc__", "__package__", "__loader__", "__spec__", "__file__", "__cached__", "__builtins__", "__all__"):
            continue
        globals().setdefault(_sym_name, _sym_val)


def __getattr__(name: str) -> Any:
    return _CELLS_MOD.resolve_symbol(name)


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(_CELLS_MOD.list_exported_symbols()))


__all__ = [
    "BLACKBOARD_TYPED_SCHEMAS",
    "DEFAULT_FRICTION_CANDIDATES_RELPATH",
    "DEFAULT_GH_LIMIT",
    "DEFAULT_GH_TIMEOUT_S",
    "DEFAULT_GRAVEYARD_RELPATH",
    "DEFAULT_MAX_ACTIVE_SCARS",
    "DEFAULT_MAX_CHARS",
    "DEFAULT_MAX_INJECTED_CHARS",
    "DEFAULT_MAX_INJECTED_SCARS",
    "DEFAULT_MAX_ITEMS",
    "DEFAULT_MAX_MATCHES",
    "DEFAULT_RSI_EVENTS_RELPATH",
    "GRAVEYARD_INDEX_RELPATH",
    "GRAVEYARD_INDEX_SCHEMA_VERSION",
    "GRAVEYARD_JSONL_RELPATH",
    "GRAVEYARD_SCHEMA_VERSION",
    "GhRunner",
    "LEGACY_BLACKBOARD_KINDS",
    "MAX_ANTIBODY_ADVICE_CHARS",
    "MIGRATORS",
    "SEVERITY_WEIGHTS",
    "TYPED_BLACKBOARD_KINDS",
    "VALID_ANTIBODY_STATES",
    "VALID_BLACKBOARD_KINDS",
    "VALID_BLACKBOARD_STATUSES",
    "VALID_GRAVEYARD_EVENTS",
    "VALID_GRAVEYARD_SOURCES",
    "VALID_GRAVEYARD_TRUST_TIERS",
    "VALID_SEVERITIES",
    "blackboard_clear",
    "blackboard_post",
    "blackboard_read",
    "blackboard_supersede",
    "build_consult_parser",
    "build_parser",
    "build_recall_parser",
    "check_self_corpus_tolerance",
    "classify_graveyard_entry",
    "cmd_board_clear",
    "cmd_board_post",
    "cmd_board_read",
    "compact_graveyard",
    "compile_graveyard_index",
    "compute_ast_hash",
    "compute_scar_fingerprint",
    "consult_main",
    "consult_prior_art",
    "derive_scar_id",
    "discover_graveyard_paths",
    "expire_graveyard_scar",
    "format_scars_for_launch",
    "harden_scar",
    "load_astra_scars",
    "load_graveyard_entries",
    "main",
    "migrate_graveyard",
    "normalize_keywords",
    "promote_candidates",
    "quarantine_graveyard_scar",
    "query_active_scars",
    "query_graveyard_recall",
    "recall_main",
    "record_graveyard_scar",
    "record_scar_hit",
    "record_scar_prevented",
    "render_graveyard_recall",
    "resolve_blackboard_dir",
    "resolve_graveyard_index_path",
    "resolve_graveyard_path",
    "search_github",
    "search_graveyard",
    "seed_graveyard_entry",
    "supersede_graveyard_scar",
    "update_guard_e_value",
]


main = _CELLS_MOD.resolve_symbol("main")

if __name__ == "__main__":
    raise SystemExit(main())
