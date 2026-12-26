"""Facade bridge helpers for ``fractalpus.smartscripts.cerebellum_cells.trajectory``."""

from __future__ import annotations

import sys
from typing import Any

_FACADE_MODULE_NAMES: tuple[str, ...] = (
    "fractalpus.smartscripts.trajectory_cerebellum",
)


def _facade_attr(name: str, default: Any) -> Any:
    """Resolve a monkeypatchable attribute from the ``trajectory_cerebellum`` facade.

    Checks ``sys.modules`` for ``fractalpus.smartscripts.trajectory_cerebellum``.
    If that loaded module defines ``name`` with an object distinct from
    ``default``, returns that object; otherwise returns ``default``.
    """
    for mod_name in _FACADE_MODULE_NAMES:
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, name):
            val = getattr(mod, name)
            if val is not default:
                return val
    return default
