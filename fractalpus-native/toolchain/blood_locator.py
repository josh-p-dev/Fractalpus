"""Standalone <5ms Blood and fractalpus-native locator script.

Usage:
    python -B fractalpus-native/toolchain/blood_locator.py [--json] [--tool blood|native|all]
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def _import_main():
    try:
        from fractalpus.native_cutover.blood_path import main as blood_path_main

        return blood_path_main
    except ImportError:
        module_name = "_fractalpus_blood_path"
        existing = sys.modules.get(module_name)
        if existing is not None:
            return existing.main
        repo_root = Path(__file__).resolve().parent.parent.parent
        blood_path_file = repo_root / "fractalpus" / "native_cutover" / "blood_path.py"
        spec = importlib.util.spec_from_file_location(module_name, blood_path_file)
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to load blood_path from {blood_path_file}") from None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod.main


def main(argv: list[str] | None = None) -> int:
    return int(_import_main()(argv))


if __name__ == "__main__":
    sys.exit(main())
