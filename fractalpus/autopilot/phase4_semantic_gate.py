"""Thin dynamic compatibility facade for ``fractalpus.autopilot.phase4_semantic_gate``.

Pure Python 3.10+ stdlib-first (``python -I`` and ``PYTHONPATH=""`` compatible,
zero ``sys.path`` mutations). All implementation lives in sibling cells under
``fractalpus/autopilot/phase4_cells/``. Symbols are discovered dynamically with
no hardcoded registries or symbol lists.
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

_CELLS_PKG_NAME = "fractalpus.autopilot.phase4_cells"
_CELLS_DIR = Path(__file__).resolve().parent / "phase4_cells"
_CELLS_INIT = _CELLS_DIR / "__init__.py"

_SKIP_ATTRS: frozenset[str] = frozenset({
    "__name__",
    "__doc__",
    "__package__",
    "__loader__",
    "__spec__",
    "__file__",
    "__cached__",
    "__builtins__",
    "__all__",
})


def _bootstrap_cells_package() -> ModuleType:
    """Load and return the ``fractalpus.autopilot.phase4_cells`` package."""
    existing = sys.modules.get(_CELLS_PKG_NAME)
    if existing is not None:
        return existing
    try:
        return importlib.import_module(_CELLS_PKG_NAME)
    except ModuleNotFoundError:
        if not _CELLS_INIT.is_file():
            raise
        spec = importlib.util.spec_from_file_location(
            _CELLS_PKG_NAME,
            str(_CELLS_INIT),
            submodule_search_locations=[str(_CELLS_DIR)],
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not create module spec for {_CELLS_INIT}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[_CELLS_PKG_NAME] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            sys.modules.pop(_CELLS_PKG_NAME, None)
            raise
        return mod


_CELLS_MOD = _bootstrap_cells_package()
_CELLS_MOD.set_facade_module(sys.modules.get(__name__))


def _bind_cell_symbols() -> None:
    """Load all sibling cells (private first) and bind non-dunder symbols."""
    all_stems = _CELLS_MOD.discover_cell_names(include_private=True)
    ordered_stems = [s for s in all_stems if s.startswith("_")] + [
        s for s in all_stems if not s.startswith("_")
    ]
    g = globals()
    for _stem in ordered_stems:
        _cell = _CELLS_MOD.load_cell(_stem)
        for _attr, _val in vars(_cell).items():
            if _attr in _SKIP_ATTRS or (_attr.startswith("__") and _attr.endswith("__")):
                continue
            g.setdefault(_attr, _val)


_bind_cell_symbols()

# Preserve the monolith's wildcard surface, excluding new cell/bootstrap helpers.
__all__: list[str] = [
    name
    for name in sorted(globals())
    if not name.startswith("_")
    and name not in {"ModuleType", "get_facade_module", "importlib"}
]


def __getattr__(name: str) -> Any:
    """PEP 562 dynamic attribute resolution delegated to ``phase4_cells``."""
    return _CELLS_MOD.resolve_symbol(name)


def __dir__() -> list[str]:
    """Return sorted module globals combined with dynamically exported symbols."""
    return sorted(set(globals().keys()) | set(_CELLS_MOD.list_exported_symbols()))
