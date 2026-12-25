"""Lazy-loaded self-test runner for `hooks/fractal_topology_guard.py`.

Excluded from hot-path auto-discovery in `hooks/guards/__init__.py` and imported
only when `--self-test` is invoked.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any


def _run_self_test(ftg: Any = None) -> int:
    """Run all 18 `fractal_topology_guard` self-test checks."""
    if ftg is None:
        from hooks import fractal_topology_guard as ftg

    from ._self_test_part1 import run_part1
    from ._self_test_part2 import run_part2

    with tempfile.TemporaryDirectory() as td:
        repo = Path(td) / "demo_repo"
        repo.mkdir(parents=True)
        (repo / ".git").mkdir(exist_ok=True)
        cwd = str(repo)
        run_part1(ftg, td=td, repo=repo, cwd=cwd)
        run_part2(ftg, td=td, repo=repo, cwd=cwd)

    print("PASS: all 18 fractal_topology_guard checks verified.")
    return 0


__all__ = ["_run_self_test"]
