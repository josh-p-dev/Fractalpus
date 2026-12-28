"""Lazy compatibility shim delegating to ``benchmarks.smartscripts.scar_mutant_parity_bench``."""

from __future__ import annotations

import importlib
from types import ModuleType
from typing import Any

_TARGET_MODULE = "benchmarks.smartscripts.scar_mutant_parity_bench"
_cached_target: ModuleType | None = None


def _load_target() -> ModuleType:
    global _cached_target
    if _cached_target is None:
        _cached_target = importlib.import_module(_TARGET_MODULE)
    return _cached_target


def __getattr__(name: str) -> Any:
    return getattr(_load_target(), name)


def __dir__() -> list[str]:
    target = _load_target()
    return sorted(set(globals()) | set(dir(target)))
