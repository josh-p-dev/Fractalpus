"""Regression tests for TR-1 (#6679, P0): post-commit upgrade hang under stale worktrees."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from fractalpus.commands.cli_cells.upgrade_github_cell import (
    _run_with_wall_clock_timeout,
)
from fractalpus.upgrade_cells.canary_rollback import _count_files
from fractalpus.upgrade_cells.fleet_upgrade_convergence import scan_nul_corrupted_files
from fractalpus.upgrade_cells.upgrade_chaos_crucible import (
    compute_directory_digest,
    count_nul_filled_files,
)


def _populate_pruned_dirs(base: Path) -> None:
    """Create nested worktree and cache directories containing NUL-filled files."""
    for name in ("worktrees", ".worktrees", ".git", "__pycache__", "node_modules"):
        nested = base / name / "stale_wt_001"
        nested.mkdir(parents=True, exist_ok=True)
        (nested / "corrupt.json").write_bytes(b"\x00" * 16)


def test_scan_nul_corrupted_files_prunes_worktrees_and_caches(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    _populate_pruned_dirs(ops)
    real_corrupt = ops / "broken.json"
    real_corrupt.write_bytes(b'{"a": "\x00"}')
    healthy = ops / "healthy.json"
    healthy.write_text('{"ok": true}\n', encoding="utf-8")

    corrupted = scan_nul_corrupted_files(tmp_path)
    assert corrupted == [".ops/broken.json"]


def test_chaos_crucible_walkers_prune_worktrees(tmp_path: Path) -> None:
    (tmp_path / "keep.txt").write_text("hello", encoding="utf-8")
    digest_clean = compute_directory_digest(tmp_path)
    assert count_nul_filled_files(tmp_path) == 0

    _populate_pruned_dirs(tmp_path)
    assert compute_directory_digest(tmp_path) == digest_clean
    assert count_nul_filled_files(tmp_path) == 0


def test_canary_rollback_count_files_prunes_worktrees(tmp_path: Path) -> None:
    (tmp_path / "plugin.json").write_text("{}", encoding="utf-8")
    _populate_pruned_dirs(tmp_path)
    assert _count_files(tmp_path) == 1


def test_run_with_wall_clock_timeout_enforces_finite_deadline() -> None:
    gate = threading.Event()
    t0 = time.monotonic()
    ok, result, err = _run_with_wall_clock_timeout(
        lambda: gate.wait(timeout=10.0),
        timeout_seconds=0.1,
        label="hung_cleanup",
    )
    elapsed = time.monotonic() - t0
    gate.set()

    assert ok is False
    assert result is None
    assert "hung_cleanup_timed_out_after_" in err
    assert elapsed < 2.0


def test_run_with_wall_clock_timeout_returns_normal_result() -> None:
    ok, result, err = _run_with_wall_clock_timeout(
        lambda: 42,
        timeout_seconds=2.0,
        label="fast_cleanup",
    )
    assert ok is True
    assert result == 42
    assert err == ""
