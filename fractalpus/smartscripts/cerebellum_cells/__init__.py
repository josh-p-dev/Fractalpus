"""Modular cell packages for the Procedural Cerebellum subsystem.

Auto-discovers present subpackages (e.g. ``trajectory``, ``compiler``) using
:mod:`pkgutil` and :mod:`importlib` so partial checkouts or staged migrations
initialize cleanly when optional subpackages are absent.
"""

from __future__ import annotations

import importlib
import pkgutil
from typing import Any

__all__: list[str] = []


def _discover_subpackages() -> list[str]:
    """Import and expose available child subpackages dynamically."""
    discovered: list[str] = []
    for module_info in sorted(pkgutil.iter_modules(__path__), key=lambda info: info.name):
        name = module_info.name
        if not module_info.ispkg or name.startswith("_"):
            continue
        module: Any = importlib.import_module(f"{__name__}.{name}")
        globals()[name] = module
        discovered.append(name)
    return discovered


__all__ = _discover_subpackages()
