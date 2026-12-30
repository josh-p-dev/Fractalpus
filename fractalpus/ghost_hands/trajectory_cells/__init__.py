"""Self-registering drop-in cell package for Trajectory-to-SmartScript v2 compilation."""

from __future__ import annotations

import importlib
import pkgutil

from fractalpus.ghost_hands.trajectory_cells.base import (
    CellContext,
    CellRegistry,
    TrajectoryCell,
    get_cell,
    get_default_registry,
    list_cells,
    register_cell,
    register_trajectory_cell,
)


def discover_cells() -> list[str]:
    """Dynamically discover and import sibling cell modules in this package.

    Skips ``base`` and private modules prefixed with ``_``.
    """
    discovered: list[str] = []
    for module_info in pkgutil.iter_modules(__path__):
        name = module_info.name
        if name == "base" or name.startswith("_"):
            continue
        importlib.import_module(f"{__name__}.{name}")
        discovered.append(name)
    discovered.sort()
    return discovered


discover_cells()

__all__ = [
    "CellContext",
    "CellRegistry",
    "TrajectoryCell",
    "discover_cells",
    "get_cell",
    "get_default_registry",
    "list_cells",
    "register_cell",
    "register_trajectory_cell",
]
