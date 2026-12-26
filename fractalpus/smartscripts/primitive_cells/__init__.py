"""Modular cell package for SmartScript primitives (Rev47-3A Strangler-Fig shatter)."""

from __future__ import annotations

from importlib import import_module
from types import ModuleType
from typing import Any

CELL_MODULES: tuple[str, ...] = (
    "common",
    "skill_models",
    "skill_compiler",
    "fsm_models",
    "fsm_compiler",
    "memo_guards",
    "trace_jit",
    "ablation",
)

__all__ = ["CELL_MODULES", *CELL_MODULES]


def _load_cell(module_name: str) -> ModuleType:
    return import_module(f"{__name__}.{module_name}")


def __getattr__(name: str) -> Any:
    if name in CELL_MODULES:
        return _load_cell(name)
    for cell_name in CELL_MODULES:
        mod = _load_cell(cell_name)
        if hasattr(mod, name):
            return getattr(mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    names = set(globals().keys()) | set(CELL_MODULES)
    return sorted(names)
