"""Modular cell packages for the Procedural Cerebellum subsystem.

Auto-discovers present subpackages (e.g. ``trajectory``, ``compiler``) using
:mod:`pkgutil` without eagerly importing them, and loads each subpackage on
demand via PEP 562 :func:`__getattr__`. This avoids circular imports when
sibling subpackages reference each other through their public facades, and
tolerates partial checkouts where optional subpackages are absent.
"""

from __future__ import annotations

import importlib
import pkgutil
from types import ModuleType

_SUBPACKAGES: tuple[str, ...] = tuple(
    sorted(
        info.name
        for info in pkgutil.iter_modules(__path__)
        if info.ispkg and not info.name.startswith("_")
    )
)

__all__: list[str] = list(_SUBPACKAGES)


def __getattr__(name: str) -> ModuleType:
    if name in _SUBPACKAGES:
        module = importlib.import_module(f"{__name__}.{name}")
        globals()[name] = module
        return module
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
