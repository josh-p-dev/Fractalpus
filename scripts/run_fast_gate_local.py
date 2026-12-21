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
        ci_local_path = Path(__file__).resolve().parent.parent / "fractalpus" / "ci_local.py"
        spec = importlib.util.spec_from_file_location("fractalpus.ci_local", ci_local_path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Unable to load {ci_local_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("fractalpus.ci_local", module)
        spec.loader.exec_module(module)
        return module.main


main = _load_main()

if __name__ == "__main__":
    raise SystemExit(main())
