"""Standalone <5ms Blood and fractalpus-native locator script.

Usage:
    python -B fractalpus-native/toolchain/blood_locator.py [--json] [--tool blood|native|all]
"""

from __future__ import annotations

import sys
from pathlib import Path


def _import_main():
    try:
        from fractalpus.native_cutover.blood_path import main as blood_path_main

        return blood_path_main
    except ImportError:
        repo_root = Path(__file__).resolve().parent.parent.parent
        repo_str = str(repo_root)
        if repo_str not in sys.path:
            sys.path.insert(0, repo_str)
        from fractalpus.native_cutover.blood_path import main as blood_path_main

        return blood_path_main


def main(argv: list[str] | None = None) -> int:
    return int(_import_main()(argv))


if __name__ == "__main__":
    sys.exit(main())
