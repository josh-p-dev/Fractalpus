"""Pure-stdlib relative-path cell loader for ``hooks/session_start.py``.

Works under ``python -I -S -B`` with zero ``PYTHONPATH`` and zero eager
``fractalpus.*`` imports.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import ModuleType

_CELLS_DIR = Path(__file__).resolve().parent


def load_cell(cell_name: str) -> ModuleType:
    """Load a sibling cell module by stem name via ``spec_from_file_location``."""
    full_name = f"hooks.session_start_cells.{cell_name}"
    existing = sys.modules.get(full_name)
    if existing is not None:
        return existing

    cell_path = _CELLS_DIR / f"{cell_name}.py"
    spec = importlib.util.spec_from_file_location(full_name, str(cell_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load session_start cell: {cell_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = mod
    spec.loader.exec_module(mod)
    return mod
