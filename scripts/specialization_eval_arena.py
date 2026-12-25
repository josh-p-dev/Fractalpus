#!/usr/bin/env python3
"""Standalone CLI shim for ``fractalpus.arena.specialization_engine``."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

_REPO_ROOT = Path(__file__).resolve().parent.parent
_EVAL_CORE_PATH = _REPO_ROOT / "fractalpus" / "arena" / "eval_core.py"
_SKIP_ATTRS = frozenset(
    {
        "__builtins__",
        "__cached__",
        "__doc__",
        "__file__",
        "__loader__",
        "__name__",
        "__package__",
        "__spec__",
    }
)


def _load_engine_module() -> ModuleType:
    if _EVAL_CORE_PATH.is_file() and (
        _REPO_ROOT / "fractalpus" / "arena" / "specialization_engine.py"
    ).is_file():
        spec = importlib.util.spec_from_file_location(
            "_arena_eval_core_bootstrap", _EVAL_CORE_PATH
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load eval_core from {_EVAL_CORE_PATH}")
        eval_core = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(eval_core)
        return eval_core.load_local_arena_module("specialization_engine", _REPO_ROOT)
    from fractalpus.arena import specialization_engine

    return specialization_engine


_engine = _load_engine_module()
globals().update({k: v for k, v in vars(_engine).items() if k not in _SKIP_ATTRS})
main = _engine.main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
