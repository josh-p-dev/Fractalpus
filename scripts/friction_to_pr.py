#!/usr/bin/env python3
"""Pure-stdlib CLI entrypoint for the Fractalpus friction-to-PR pipeline."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
import sys


def _ensure_repo_root_on_path() -> None:
    repo_root = str(Path(__file__).resolve().parent.parent)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)


def main(argv: Sequence[str] | None = None) -> int:
    """Invoke ``fractalpus.arena.friction_to_pr.main`` and return its exit code."""
    _ensure_repo_root_on_path()
    from fractalpus.arena.friction_to_pr import main as arena_main

    return arena_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
