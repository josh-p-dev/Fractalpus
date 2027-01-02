"""Dynamic discovery and PEP 562 symbol resolution for ``fractalpus.bus_cells``.

Cells are discovered automatically from ``*.py`` files in this package
(excluding ``_*.py`` helpers). No cell-name lists or symbol registries are
hardcoded: a cached AST index maps top-level definitions to the cell that
owns them so cells (including ``self_test_cell``) load lazily on demand.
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

_SHARED_EXPORTS: frozenset[str] = frozenset({"get_org_bus", "set_org_bus_module"})
_CELLS_DIR = pathlib.Path(__file__).resolve().parent
_CELL_LOCK = threading.RLock()
_LOADED_CELLS: dict[str, ModuleType] = {}
_SYMBOL_INDEX: dict[str, str] | None = None
_SHARED_SYMBOLS: set[str] | None = None
_REGISTER_CELLS: list[str] | None = None


def _get_shared_module() -> ModuleType:
    """Lazily import ``fractalpus.bus_cells._shared`` without top-level package cycles."""
    mod = sys.modules.get(f"{__name__}._shared")
    if mod is not None:
        return mod
    return importlib.import_module("._shared", package=__name__)

__all__ = [
    "discover_cell_names",
    "get_org_bus",
    "list_exported_symbols",
    "load_cell",
    "register_all_bus_cell_commands",
    "resolve_symbol",
    "set_org_bus_module",
]


def discover_cell_names() -> list[str]:
    """Return sorted module stems of all non-private cell files in this package."""
    return sorted(
        p.stem
        for p in _CELLS_DIR.glob("*.py")
        if p.is_file() and not p.name.startswith("_")
    )


def _extract_top_level_symbols(path: pathlib.Path) -> tuple[list[str], bool]:
    """Parse ``path`` with AST to find defined top-level names and ``register_subparser``."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    except (OSError, SyntaxError):
        return [], False
    names: list[str] = []
    has_register = False
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
            if node.name == "register_subparser":
                has_register = True
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.append(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.append(node.target.id)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    names.append(alias.asname or alias.name)
    return names, has_register


def _ensure_index() -> dict[str, str]:
    """Build the lazy ``symbol_name -> cell_stem`` index once per process."""
    global _SYMBOL_INDEX, _REGISTER_CELLS
    if _SYMBOL_INDEX is not None:
        return _SYMBOL_INDEX
    with _CELL_LOCK:
        if _SYMBOL_INDEX is not None:
            return _SYMBOL_INDEX
        index: dict[str, str] = {}
        reg_cells: list[str] = []
        for stem in discover_cell_names():
            cell_path = _CELLS_DIR / f"{stem}.py"
            names, has_register = _extract_top_level_symbols(cell_path)
            for name in names:
                if name != "register_subparser":
                    index.setdefault(name, stem)
            if has_register:
                reg_cells.append(stem)
        _REGISTER_CELLS = reg_cells
        _SYMBOL_INDEX = index
        return _SYMBOL_INDEX


def _ensure_shared_symbols() -> set[str]:
    global _SHARED_SYMBOLS
    if _SHARED_SYMBOLS is not None:
        return _SHARED_SYMBOLS
    with _CELL_LOCK:
        if _SHARED_SYMBOLS is None:
            from . import _shared

            _SHARED_SYMBOLS = set(dir(_shared))
        return _SHARED_SYMBOLS


def load_cell(stem: str) -> ModuleType:
    """Import and cache ``fractalpus.bus_cells.<stem>`` (works with ``PYTHONPATH=""``)."""
    cached = _LOADED_CELLS.get(stem)
    if cached is not None:
        return cached
    with _CELL_LOCK:
        cached = _LOADED_CELLS.get(stem)
        if cached is not None:
            return cached
        full_name = f"fractalpus.bus_cells.{stem}"
        existing = sys.modules.get(full_name)
        if existing is not None:
            _LOADED_CELLS[stem] = existing
            return existing
        cell_path = _CELLS_DIR / f"{stem}.py"
        if not cell_path.is_file():
            raise ImportError(f"Bus cell not found: {cell_path}")
        try:
            mod = importlib.import_module(f".{stem}", package=__name__)
        except Exception:  # noqa: BLE001 — fallback to direct file spec loader
            spec = importlib.util.spec_from_file_location(full_name, str(cell_path))
            if spec is None or spec.loader is None:
                raise ImportError(f"Cannot load bus cell {full_name} from {cell_path}")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[full_name] = mod
            try:
                spec.loader.exec_module(mod)
            except BaseException:
                sys.modules.pop(full_name, None)
                raise
        _LOADED_CELLS[stem] = mod
        return mod


def register_all_bus_cell_commands(subparsers: Any, org_bus_mod: Any = None) -> list[str]:
    """Call ``register_subparser(subparsers, org_bus_mod)`` on every cell that defines it."""
    shared = _get_shared_module()
    with _CELL_LOCK:
        if org_bus_mod is not None:
            shared.set_org_bus_module(org_bus_mod)
        _ensure_index()
        stems = list(_REGISTER_CELLS or [])
    registered: list[str] = []
    for stem in stems:
        mod = load_cell(stem)
        fn = getattr(mod, "register_subparser", None)
        if callable(fn):
            fn(subparsers, org_bus_mod if org_bus_mod is not None else shared.get_org_bus())
            registered.append(stem)
    return registered


def resolve_symbol(name: str) -> Any:
    """Resolve ``name`` from ``_shared`` or the owning cell via the lazy AST index."""
    if name in _ensure_shared_symbols():
        shared = _get_shared_module()
        if hasattr(shared, name):
            return getattr(shared, name)
    index = _ensure_index()
    stem = index.get(name)
    if stem is not None:
        mod = load_cell(stem)
        if hasattr(mod, name):
            return getattr(mod, name)
    raise AttributeError(f"module 'fractalpus.bus_cells' has no attribute {name!r}")


def list_exported_symbols() -> list[str]:
    """Return sorted list of symbols resolvable through ``resolve_symbol``."""
    names = set(_ensure_index().keys())
    names.update(_ensure_shared_symbols())
    return sorted(names)


def __getattr__(name: str) -> Any:
    if name in _SHARED_EXPORTS:
        return getattr(_get_shared_module(), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
