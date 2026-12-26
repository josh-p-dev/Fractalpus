"""Deterministic structural anti-sandbagging and learned-helplessness auditor.

Thin pure-Python 3.10+ stdlib compatibility facade over dynamically discovered
cells in ``fractalpus.auditor_cells``. Preserves public and private symbol
exports, CLI behavior, and zero-``PYTHONPATH`` execution with zero
``sys.path`` mutations.
"""
from __future__ import annotations

# ruff: noqa: F822

import importlib.util
import pathlib
import sys
from typing import Any

_THIS_DIR = pathlib.Path(__file__).resolve().parent
_SKIP_DUNDERS = frozenset(
    {
        "__name__",
        "__doc__",
        "__package__",
        "__loader__",
        "__spec__",
        "__file__",
        "__cached__",
        "__builtins__",
        "__all__",
    }
)


def _load_pkg_init(pkg_name: str, init_path: pathlib.Path) -> Any:
    """Load a ``fractalpus.*`` package by file path when ``PYTHONPATH=""``."""
    existing = sys.modules.get(pkg_name)
    if (
        existing is not None
        and pathlib.Path(getattr(existing, "__file__", "")).resolve()
        == init_path.resolve()
    ):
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


def _bootstrap_auditor_cells() -> Any:
    """Bootstrap ``fractalpus.auditor_cells`` with active facade binding."""
    fp_init = _THIS_DIR / "__init__.py"
    if fp_init.is_file() and "fractalpus" not in sys.modules:
        _load_pkg_init("fractalpus", fp_init)

    cells_init = _THIS_DIR / "auditor_cells" / "__init__.py"
    if cells_init.is_file():
        cells_mod = _load_pkg_init("fractalpus.auditor_cells", cells_init)
    else:
        import fractalpus.auditor_cells as cells_mod  # type: ignore[no-redef]
    cells_mod.set_facade_module(sys.modules.get(__name__))
    return cells_mod


_CELLS_MOD = _bootstrap_auditor_cells()

for _cell_stem in [
    s for s in _CELLS_MOD.discover_cell_names(include_private=True) if s.startswith("_")
] + _CELLS_MOD.discover_cell_names(include_private=False):
    _cell_mod = _CELLS_MOD.load_cell(_cell_stem)
    for _sym_name, _sym_val in vars(_cell_mod).items():
        if _sym_name in _SKIP_DUNDERS:
            continue
        globals().setdefault(_sym_name, _sym_val)


def __getattr__(name: str) -> Any:
    return _CELLS_MOD.resolve_symbol(name)


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(_CELLS_MOD.list_exported_symbols()))


__all__ = [s for s in _CELLS_MOD.list_exported_symbols() if not s.startswith("_")]

main = _CELLS_MOD.resolve_symbol("main")

if __name__ == "__main__":
    raise SystemExit(main())
