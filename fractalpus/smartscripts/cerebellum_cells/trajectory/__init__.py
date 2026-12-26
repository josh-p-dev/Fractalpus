"""Dynamic package aggregator for ``fractalpus.smartscripts.cerebellum_cells.trajectory``.

Auto-discovers sibling cell modules via :mod:`pkgutil` and :mod:`importlib`,
re-exports their public API in ``__all__``, and exposes
:func:`collect_all_exports` so the backward-compatible facade can bind both
public symbols and internal seam helpers without duplicating symbol lists.
"""

from __future__ import annotations

import importlib
import pkgutil
from types import ModuleType
from typing import Any

_LAYER_PRIORITY: dict[str, int] = {
    "constants": 0,
    "redact": 1,
    "validation": 1,
    "anchors": 2,
    "dhash": 3,
    "anchor_ring_match": 3,
    "normalization": 3,
    "playbook": 4,
    "drift_models": 4,
    "drift_resolvers": 4,
    "engine": 5,
}


def _discover_cell_modules() -> list[ModuleType]:
    """Discover and import all non-private sibling cell modules."""
    module_names = [
        info.name
        for info in pkgutil.iter_modules(__path__)
        if not info.ispkg and not info.name.startswith("_")
    ]
    module_names.sort(key=lambda name: (_LAYER_PRIORITY.get(name, 50), name))
    return [importlib.import_module(f"{__name__}.{name}") for name in module_names]


_CELL_MODULES: tuple[ModuleType, ...] = tuple(_discover_cell_modules())


def _is_module_export(mod: ModuleType, name: str, value: Any) -> bool:
    if name.startswith("__") and name.endswith("__"):
        return False
    if isinstance(value, ModuleType):
        return False
    declared = getattr(mod, "__all__", None)
    if declared is not None and name in declared:
        return True
    if name.startswith("_"):
        val_mod = getattr(value, "__module__", None)
        return val_mod == mod.__name__ or (
            name in {"_load_png_rgb", "_MASK_64"} and mod.__name__.endswith(".dhash")
        )
    return getattr(value, "__module__", None) == mod.__name__


def collect_all_exports() -> dict[str, Any]:
    """Return mapping of all public and internal symbols exported by cell modules."""
    exports: dict[str, Any] = {}
    for mod in _CELL_MODULES:
        declared = getattr(mod, "__all__", None)
        if declared is not None:
            for name in declared:
                if hasattr(mod, name):
                    exports[name] = getattr(mod, name)
        for name, value in vars(mod).items():
            if name in exports:
                continue
            if _is_module_export(mod, name, value):
                exports[name] = value
    return exports


def _build_public_all(exports: dict[str, Any]) -> list[str]:
    """Build deduplicated public ``__all__`` from discovered cell exports."""
    seen: set[str] = set()
    public: list[str] = []
    for name in exports:
        if name.startswith("_") or name in seen:
            continue
        seen.add(name)
        public.append(name)
    return public


_ALL_EXPORTS: dict[str, Any] = collect_all_exports()
globals().update(_ALL_EXPORTS)
__all__: list[str] = _build_public_all(_ALL_EXPORTS)
