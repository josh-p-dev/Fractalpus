"""Dynamic cell discovery and re-export for Procedural Cerebellum compiler cells."""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

_EXPORTS: list[str] = []
_EXPORTED_SET: set[str] = set()


def _discover_and_export() -> None:
    pkg_dir = Path(__file__).parent
    target_globals: dict[str, Any] = globals()
    for path in sorted(pkg_dir.glob("*.py")):
        stem = path.stem
        if stem.startswith("_"):
            continue
        mod = importlib.import_module(f"{__name__}.{stem}")
        mod_all = getattr(mod, "__all__", None)
        names = list(mod_all) if mod_all is not None else [n for n in dir(mod) if not n.startswith("_")]
        for name in names:
            target_globals[name] = getattr(mod, name)
            if name not in _EXPORTED_SET:
                _EXPORTED_SET.add(name)
                _EXPORTS.append(name)


_discover_and_export()

__all__ = list(_EXPORTS)
