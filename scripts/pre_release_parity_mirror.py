#!/usr/bin/env python3
"""Standalone executable wrapper for the fast (<10s) pre-release parity mirror."""

from __future__ import annotations

import sys
from pathlib import Path


def _ensure_repo_on_sys_path() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    repo_str = str(repo_root)
    if repo_str not in sys.path:
        sys.path = [repo_str, *sys.path]


def main(argv: list[str] | None = None) -> int:
    _ensure_repo_on_sys_path()
    from fractalpus.release_parity_mirror import main as mirror_main

    return int(mirror_main(argv))


if __name__ == "__main__":
    raise SystemExit(main())
