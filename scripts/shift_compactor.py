#!/usr/bin/env python3
"""Standalone CLI wrapper for fractalpus.consolidation.shift_compactor."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Any


def _load_main_fallback() -> Any:
    """Load shift_compactor.main via spec_from_file_location without sys.path edits."""
    mod_name = "fractalpus_consolidation_shift_compactor"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing.main
    module_path = (
        Path(__file__).resolve().parent.parent
        / "fractalpus"
        / "consolidation"
        / "shift_compactor.py"
    )
    spec = importlib.util.spec_from_file_location(mod_name, str(module_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load shift_compactor from {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    return module.main


try:
    from fractalpus.consolidation.shift_compactor import main
except ImportError:
    main = _load_main_fallback()


if __name__ == "__main__":
    sys.exit(main())
