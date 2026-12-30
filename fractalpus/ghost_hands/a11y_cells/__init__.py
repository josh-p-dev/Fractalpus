"""Self-registering drop-in OS Accessibility Extractor Cells package."""

from __future__ import annotations

import importlib
import inspect
import pkgutil
import sys

from .atspi_linux import LinuxATSPIExtractorCell
from .ax_macos import MacOSAXExtractorCell
from .base import (
    A11yExtractorCell,
    A11yNode,
    A11yTreeSnapshot,
    score_a11y_node,
)
from .uia_windows import WindowsUIAExtractorCell

_CELL_REGISTRY: dict[str, A11yExtractorCell] = {}
_DISCOVERED: bool = False


def register_a11y_cell(cell: A11yExtractorCell) -> A11yExtractorCell:
    """Register an accessibility extractor cell instance by its class name."""
    key = f"{cell.__class__.__module__}.{cell.__class__.__qualname__}"
    _CELL_REGISTRY[key] = cell
    return cell


def discover_a11y_cells(force_refresh: bool = False) -> list[A11yExtractorCell]:
    """Dynamically discover and instantiate all drop-in A11yExtractorCell subclasses."""
    global _DISCOVERED
    if force_refresh:
        _CELL_REGISTRY.clear()
        _DISCOVERED = False

    if not _DISCOVERED:
        _DISCOVERED = True
        for module_info in pkgutil.iter_modules(__path__):
            name = module_info.name
            if name.startswith("_") or name == "base":
                continue
            mod = importlib.import_module(f"{__name__}.{name}")
            for _, obj in inspect.getmembers(mod, inspect.isclass):
                if (
                    issubclass(obj, A11yExtractorCell)
                    and obj is not A11yExtractorCell
                    and not inspect.isabstract(obj)
                    and obj.__module__ == mod.__name__
                ):
                    register_a11y_cell(obj())

    cells = list(_CELL_REGISTRY.values())
    cells.sort(key=lambda c: (c.priority, c.platform_key, c.__class__.__name__))
    return cells


def get_active_a11y_cell(platform_key: str | None = None) -> A11yExtractorCell | None:
    """Return the highest-priority available cell for ``platform_key`` (or current OS)."""
    cells = discover_a11y_cells()
    target = (platform_key or sys.platform).lower()
    for cell in cells:
        ckey = cell.platform_key.lower()
        if (ckey == target or target.startswith(ckey)) and cell.is_available():
            return cell
    for cell in cells:
        if cell.is_available():
            return cell
    return None


__all__ = [
    "A11yExtractorCell",
    "A11yNode",
    "A11yTreeSnapshot",
    "LinuxATSPIExtractorCell",
    "MacOSAXExtractorCell",
    "WindowsUIAExtractorCell",
    "discover_a11y_cells",
    "get_active_a11y_cell",
    "register_a11y_cell",
    "score_a11y_node",
]
