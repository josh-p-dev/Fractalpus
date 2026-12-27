"""Dynamic discovery and PEP 562 symbol resolution for ``fractalpus.consolidation.sleep_engine_cells``.

Cells are discovered automatically from ``*.py`` files in this package
(excluding ``__init__.py``). Static imports seed the module cache for built-in
cells. A cached AST index maps symbols to their owners across all discovered cells.
"""
from __future__ import annotations

import ast
import importlib
import importlib.util
import pathlib
import sys
import threading
from types import ModuleType
from typing import Any

_CELLS_DIR = pathlib.Path(__file__).resolve().parent
_CELL_LOCK = threading.RLock()
_SYMBOL_INDEX: dict[str, str] | None = None
_FACADE_MODULE: ModuleType | None = None

__all__ = [
    "discover_cell_names",
    "get_facade_module",
    "list_exported_symbols",
    "load_cell",
    "resolve_symbol",
    "set_facade_module",
]


def set_facade_module(mod: ModuleType | None) -> None:
    """Bind the active ``fractalpus.consolidation.sleep_engine`` facade module."""
    global _FACADE_MODULE
    with _CELL_LOCK:
        _FACADE_MODULE = mod


def get_facade_module() -> ModuleType | None:
    """Return the bound facade module (or fall back to ``sys.modules``)."""
    with _CELL_LOCK:
        mod = _FACADE_MODULE
    if mod is not None:
        return mod
    return sys.modules.get("fractalpus.consolidation.sleep_engine")


def _load_builtin_cells() -> dict[str, ModuleType]:
    # _common imports get_facade_module, so bind that helper before loading cells.
    from . import (
        _common,
        entrypoint,
        evolution_steps,
        glob_lanes,
        post_wave_orchestrator,
        post_wave_stage1,
        post_wave_stage2_3,
        post_wave_stage4_autophagy,
        sleep_orchestrator,
        wave_planner,
    )

    return {
        "_common": _common,
        "entrypoint": entrypoint,
        "evolution_steps": evolution_steps,
        "glob_lanes": glob_lanes,
        "post_wave_orchestrator": post_wave_orchestrator,
        "post_wave_stage1": post_wave_stage1,
        "post_wave_stage2_3": post_wave_stage2_3,
        "post_wave_stage4_autophagy": post_wave_stage4_autophagy,
        "sleep_orchestrator": sleep_orchestrator,
        "wave_planner": wave_planner,
    }


_LOADED_CELLS = _load_builtin_cells()


def discover_cell_names(*, include_private: bool = False) -> list[str]:
    """Return sorted module stems of cell files in this package."""
    stems: list[str] = []
    for path in sorted(_CELLS_DIR.glob("*.py")):
        if not path.is_file() or path.name == "__init__.py":
            continue
        if not include_private and path.name.startswith("_"):
            continue
        stems.append(path.stem)
    return stems


def _extract_top_level_symbols(path: pathlib.Path) -> list[str]:
    """Parse ``path`` with AST to find defined top-level names.

    Only ``FunctionDef``, ``AsyncFunctionDef``, ``ClassDef``, ``Assign``, and
    ``AnnAssign`` are indexed so stdlib and cross-cell imports stay excluded.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    except (OSError, SyntaxError):
        return []
    names: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.append(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.append(node.target.id)
    return names


def _ensure_index() -> dict[str, str]:
    """Build the lazy ``symbol_name -> cell_stem`` index once per process."""
    global _SYMBOL_INDEX
    if _SYMBOL_INDEX is not None:
        return _SYMBOL_INDEX
    with _CELL_LOCK:
        if _SYMBOL_INDEX is not None:
            return _SYMBOL_INDEX
        index: dict[str, str] = {}
        # Index private helper modules first, then public cells.
        ordered_stems = [
            s for s in discover_cell_names(include_private=True) if s.startswith("_")
        ] + discover_cell_names(include_private=False)
        for stem in ordered_stems:
            cell_path = _CELLS_DIR / f"{stem}.py"
            for name in _extract_top_level_symbols(cell_path):
                index.setdefault(name, stem)
        _SYMBOL_INDEX = index
        return _SYMBOL_INDEX


def load_cell(stem: str) -> ModuleType:
    """Import and cache ``fractalpus.consolidation.sleep_engine_cells.<stem>``."""
    cached = _LOADED_CELLS.get(stem)
    if cached is not None:
        return cached
    with _CELL_LOCK:
        cached = _LOADED_CELLS.get(stem)
        if cached is not None:
            return cached
        full_name = f"fractalpus.consolidation.sleep_engine_cells.{stem}"
        existing = sys.modules.get(full_name)
        if existing is not None:
            _LOADED_CELLS[stem] = existing
            return existing
        try:
            mod = importlib.import_module(full_name)
        except ModuleNotFoundError:
            cell_path = _CELLS_DIR / f"{stem}.py"
            if not cell_path.is_file():
                raise
            spec = importlib.util.spec_from_file_location(full_name, str(cell_path))
            if spec is None or spec.loader is None:
                raise ImportError(f"Could not create module spec for {cell_path}")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[full_name] = mod
            try:
                spec.loader.exec_module(mod)
            except BaseException:
                sys.modules.pop(full_name, None)
                raise
        _LOADED_CELLS[stem] = mod
        return mod


def resolve_symbol(name: str) -> Any:
    """Resolve a public or private symbol by name from the discovered cells."""
    index = _ensure_index()
    stem = index.get(name)
    if stem is not None:
        mod = load_cell(stem)
        if hasattr(mod, name):
            return getattr(mod, name)
    for stem in discover_cell_names(include_private=True):
        mod = load_cell(stem)
        if hasattr(mod, name):
            return getattr(mod, name)
    raise AttributeError(
        f"module 'fractalpus.consolidation.sleep_engine_cells' has no attribute {name!r}"
    )


def list_exported_symbols() -> list[str]:
    """Return sorted list of all discovered top-level symbol names across cells."""
    return sorted(_ensure_index().keys())


def __getattr__(name: str) -> Any:
    return resolve_symbol(name)


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(list_exported_symbols()))
