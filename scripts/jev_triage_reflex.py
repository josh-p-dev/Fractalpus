#!/usr/bin/env python3
"""Thin CLI wrapper for the Jev System-1 pre-PR triage reflex.

Pure Python 3.10+ standard library; performs zero sys.path mutations.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Any


def _load_triage_main() -> Any:
    """Load worktree-local fractalpus/jev_triage_reflex.py without mutating sys.path."""
    mod_name = "_worktree_jev_triage_reflex"
    local_path = (
        Path(__file__).resolve().parent.parent / "fractalpus" / "jev_triage_reflex.py"
    ).resolve()

    if local_path.is_file():
        existing = sys.modules.get(mod_name)
        if existing is not None:
            existing_file = getattr(existing, "__file__", None)
            if existing_file:
                try:
                    if Path(existing_file).resolve() == local_path:
                        return existing.main
                except OSError:
                    pass
        spec = importlib.util.spec_from_file_location(mod_name, str(local_path))
        if spec is not None and spec.loader is not None:
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            try:
                spec.loader.exec_module(module)
            except Exception:
                sys.modules.pop(mod_name, None)
                raise
            return module.main

    from fractalpus.jev_triage_reflex import main as pkg_main

    return pkg_main


def main(argv: list[str] | None = None) -> int:
    return int(_load_triage_main()(argv))


if __name__ == "__main__":
    raise SystemExit(main())
