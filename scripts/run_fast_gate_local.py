#!/usr/bin/env python3
"""Thin CLI entrypoint for fractalpus.ci_local."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def _load_main():
    try:
        from fractalpus.ci_local import main as _main

        return _main
    except ModuleNotFoundError:
        try:
            from scripts._sibling_loader import load_sibling_module as _load_sibling_module
        except ImportError:
            try:
                from _sibling_loader import load_sibling_module as _load_sibling_module  # type: ignore[no-redef]
            except ImportError:
                _sl_path = Path(__file__).resolve().parent / "_sibling_loader.py"
                _sl_spec = importlib.util.spec_from_file_location("scripts._sibling_loader", _sl_path)
                if _sl_spec is None or _sl_spec.loader is None:
                    raise RuntimeError(f"Unable to load {_sl_path}")
                _sl_mod = importlib.util.module_from_spec(_sl_spec)
                sys.modules.setdefault("scripts._sibling_loader", _sl_mod)
                _sl_spec.loader.exec_module(_sl_mod)
                _load_sibling_module = _sl_mod.load_sibling_module
        module = _load_sibling_module(
            "ci_local",
            base_dir=Path(__file__).resolve().parent.parent / "fractalpus",
            cache_name="fractalpus.ci_local",
        )
        return module.main


main = _load_main()

if __name__ == "__main__":
    raise SystemExit(main())
