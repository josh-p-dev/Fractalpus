"""Dynamic discovery and PEP 562 symbol resolution for ``fractalpus.board_cells``.

Cells are discovered automatically from ``*.py`` files in this package
(excluding ``__init__.py`` and ``__main__.py``). A cached AST index maps top-level definitions
to the cell that owns them so symbols resolve cleanly without hardcoded
registries.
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
_LOADED_CELLS: dict[str, ModuleType] = {}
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
    """Bind the active ``scripts.gh_board`` facade module."""
    global _FACADE_MODULE
    _FACADE_MODULE = mod
    common_mod = sys.modules.get("fractalpus.board_cells._common")
    if common_mod is None:
        try:
            common_mod = importlib.import_module("fractalpus.board_cells._common")
        except ModuleNotFoundError:
            common_mod = load_cell("_common")
    if common_mod is not None and hasattr(common_mod, "set_facade_module"):
        common_mod.set_facade_module(mod)


def get_facade_module() -> ModuleType | None:
    """Return the bound facade module (or fall back to ``sys.modules``)."""
    if _FACADE_MODULE is not None:
        return _FACADE_MODULE
    return sys.modules.get("scripts.gh_board") or sys.modules.get("gh_board")


def discover_cell_names(*, include_private: bool = False) -> list[str]:
    """Return sorted module stems of cell files in this package."""
    stems: list[str] = []
    for path in sorted(_CELLS_DIR.glob("*.py")):
        if not path.is_file() or path.name in {"__init__.py", "__main__.py"}:
            continue
        if not include_private and path.name.startswith("_"):
            continue
        stems.append(path.stem)
    return stems


def _extract_top_level_symbols(path: pathlib.Path) -> list[str]:
    """Parse ``path`` with AST to find defined top-level names.

    Intentionally excludes ``ImportFrom`` aliases so cells importing helpers
    from ``._common`` do not pollute symbol ownership.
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
        # Index private helper modules first (e.g. _common), then public cells.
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
    """Import and cache ``fractalpus.board_cells.<stem>`` (works with ``PYTHONPATH=""``)."""
    cached = _LOADED_CELLS.get(stem)
    if cached is not None:
        return cached
    with _CELL_LOCK:
        cached = _LOADED_CELLS.get(stem)
        if cached is not None:
            return cached
        full_name = f"fractalpus.board_cells.{stem}"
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
    """Resolve a symbol by name from the discovered board cells."""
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
    raise AttributeError(f"module 'fractalpus.board_cells' has no attribute {name!r}")


def list_exported_symbols() -> list[str]:
    """Return sorted list of all discovered top-level symbol names across cells."""
    return sorted(_ensure_index().keys())


def __getattr__(name: str) -> Any:
    return resolve_symbol(name)


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(list_exported_symbols()))
