#!/usr/bin/env python3
"""Thin CLI wrapper for fractalpus.cul.auto_pr_visual_reflex."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys


def _ensure_local_package(repo_root: Path) -> None:
    """Load the checkout's ``fractalpus`` package without mutating ``sys.path``."""
    local_fp = (repo_root / "fractalpus").resolve()
    existing = sys.modules.get("fractalpus")
    if existing is not None:
        existing_file = getattr(existing, "__file__", None)
        if existing_file is not None and Path(existing_file).resolve().is_relative_to(local_fp):
            return
        for key in [k for k in list(sys.modules) if k == "fractalpus" or k.startswith("fractalpus.")]:
            sys.modules.pop(key, None)

    init_path = local_fp / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        "fractalpus",
        str(init_path),
        submodule_search_locations=[str(local_fp)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load fractalpus from {init_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["fractalpus"] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop("fractalpus", None)
        raise


def _load_main():
    try:
        from fractalpus.cul.auto_pr_visual_reflex import main as _main

        return _main
    except ImportError:
        repo_root = Path(__file__).resolve().parent.parent
        _ensure_local_package(repo_root)
        from fractalpus.cul.auto_pr_visual_reflex import main as _main

        return _main


if __name__ == "__main__":
    raise SystemExit(_load_main()())
