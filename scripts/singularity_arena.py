#!/usr/bin/env python3
"""Standalone CLI shim for Fractalpus SingularityArena."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

_REPO_ROOT = Path(__file__).resolve().parent.parent
_EVAL_CORE_PATH = _REPO_ROOT / "fractalpus" / "arena" / "eval_core.py"


def _load_eval_core(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("_arena_eval_core_bootstrap", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load eval_core from {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


if _EVAL_CORE_PATH.is_file() and (
    _REPO_ROOT / "fractalpus" / "arena" / "singularity_arena.py"
).is_file():
    main = _load_eval_core(_EVAL_CORE_PATH).load_local_arena_module(
        "singularity_arena", _REPO_ROOT
    ).main
else:
    from fractalpus.arena.singularity_arena import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
