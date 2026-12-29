"""Regression tests for directory pruning in ast_conflict_cones."""

from __future__ import annotations

import os
import time
from pathlib import Path

from fractalpus.architect.ast_conflict_cones import (
    _EFFECTIVE_SKIP_DIRS,
    analyze_conflict_cones,
    build_symbol_graph,
)

REQUIRED_SKIP_DIRS = (
    ".worktrees",
    ".ops",
    ".worktree",
    "worktrees",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "target",
    "dist",
    "build",
    "node_modules",
    ".git",
    ".venv",
    "venv",
    "__pycache__",
)


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_required_skip_dirs_present() -> None:
    missing = [d for d in REQUIRED_SKIP_DIRS if d not in _EFFECTIVE_SKIP_DIRS]
    assert missing == []


def test_analyze_conflict_cones_skips_worktrees_and_ops_under_1s(
    tmp_path: Path,
) -> None:
    _write(tmp_path / "pkg" / "__init__.py", "")
    _write(tmp_path / "pkg" / "core.py", "def shared() -> int:\n    return 1\n")
    _write(
        tmp_path / "pkg" / "app.py",
        "from pkg.core import shared\n\ndef run() -> int:\n    return shared()\n",
    )

    # Seed decoy copies across every skipped directory (including nested).
    for skip_dir in REQUIRED_SKIP_DIRS:
        _write(
            tmp_path / skip_dir / "decoy_pkg" / "core.py",
            "def shared() -> int:\n    return 999\n",
        )
        _write(
            tmp_path / skip_dir / "decoy_pkg" / "app.py",
            "from decoy_pkg.core import shared\n\ndef run() -> int:\n    return shared()\n",
        )
    _write(
        tmp_path / "pkg" / ".worktrees" / "wt1" / "nested.py",
        "def nested_decoy() -> int:\n    return 0\n",
    )
    _write(
        tmp_path / "pkg" / ".ops" / "warm_pool" / "nested.py",
        "def nested_ops_decoy() -> int:\n    return 0\n",
    )

    t0 = time.perf_counter()
    report = analyze_conflict_cones(
        tmp_path,
        [
            {"lane": "core", "owned_globs": ["pkg/core.py"]},
            {"lane": "app", "owned_globs": ["pkg/app.py"]},
            {"lane": "worktree-leak", "owned_globs": [".worktrees/**", ".ops/**"]},
        ],
        emit_ledger=False,
    )
    elapsed = time.perf_counter() - t0

    assert elapsed < 1.0, f"analyze_conflict_cones took {elapsed:.3f}s (expected <1s)"
    assert report["files_indexed"] == 3
    wt_cone = next(c for c in report["cones"] if c["lane"] == "worktree-leak")
    assert wt_cone["matched_files"] == []
    assert report["safe_for_parallel_dispatch"] is False
    assert any(
        e["from_lane"] == "core"
        and e["to_lane"] == "app"
        and e["target_file"] == "pkg/core.py"
        and e["source_file"] == "pkg/app.py"
        for e in report["cross_lane_symbol_edges"]
    )


def test_os_walk_never_descends_into_skipped_dirs(
    tmp_path: Path,
    monkeypatch,
) -> None:
    _write(tmp_path / "real.py", "VALUE = 1\n")
    for skip_dir in (".worktrees", ".ops", ".worktree", "worktrees"):
        _write(tmp_path / skip_dir / "wt" / "should_never_visit.py", "X = 2\n")

    visited_dirs: list[Path] = []
    real_walk = os.walk

    def _recording_walk(top, *args, **kwargs):
        for dirpath, dirnames, filenames in real_walk(top, *args, **kwargs):
            visited_dirs.append(Path(dirpath))
            yield dirpath, dirnames, filenames

    monkeypatch.setattr(os, "walk", _recording_walk)

    graph = build_symbol_graph(tmp_path, emit_ledger=False)

    assert "real.py" in graph["files"]
    assert len(graph["files"]) == 1
    for visited in visited_dirs:
        rel_parts = visited.relative_to(tmp_path.resolve()).parts
        assert not any(
            part in {".worktrees", ".ops", ".worktree", "worktrees"}
            for part in rel_parts
        ), f"os.walk descended into skipped directory: {visited}"
