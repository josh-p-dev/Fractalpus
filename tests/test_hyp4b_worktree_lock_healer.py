"""Tests for PID-verified stale `.git/index.lock` & orphaned worktree admin healer."""

from __future__ import annotations

import os
import pathlib
import subprocess
import time

from fractalpus.bus_cells.worktree_lifecycle_cell import (
    heal_stale_worktree_locks as cell_heal_stale_worktree_locks,
)
from fractalpus.bus_cells.worktree_lock_healer import heal_stale_worktree_locks


def _init_temp_repo(tmp_path: pathlib.Path) -> pathlib.Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    return repo


def _age_file(path: pathlib.Path, seconds_ago: float) -> None:
    ts = time.time() - seconds_ago
    os.utime(path, (ts, ts))


def test_stale_index_lock_healed_and_worktree_add_succeeds(tmp_path: pathlib.Path) -> None:
    repo = _init_temp_repo(tmp_path)
    lock_path = repo / ".git" / "index.lock"
    lock_path.write_text("pid=99999999\n", encoding="utf-8")
    _age_file(lock_path, 300.0)

    receipt = cell_heal_stale_worktree_locks(repo, min_age_seconds=60.0, dry_run=False)
    assert receipt["dry_run"] is False
    assert len(receipt["healed_locks"]) == 1
    assert receipt["skipped_live_locks"] == []
    assert not lock_path.exists()

    wt_dir = tmp_path / "wt-after-heal"
    proc = subprocess.run(
        ["git", "worktree", "add", "-b", "feat/after-heal", str(wt_dir)],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert wt_dir.is_dir()


def test_fresh_lock_is_skipped(tmp_path: pathlib.Path) -> None:
    repo = _init_temp_repo(tmp_path)
    lock_path = repo / ".git" / "index.lock"
    lock_path.write_text("", encoding="utf-8")

    receipt = heal_stale_worktree_locks(repo, min_age_seconds=60.0, dry_run=False)
    assert receipt["healed_locks"] == []
    assert len(receipt["skipped_live_locks"]) == 1
    assert receipt["skipped_live_locks"][0]["reason"] == "younger_than_grace_window"
    assert lock_path.exists()


def test_live_pid_lock_is_strictly_skipped(tmp_path: pathlib.Path) -> None:
    repo = _init_temp_repo(tmp_path)
    lock_path = repo / ".git" / "index.lock"
    lock_path.write_text(f"pid={os.getpid()}\n", encoding="utf-8")
    _age_file(lock_path, 600.0)

    receipt = heal_stale_worktree_locks(repo, min_age_seconds=60.0, dry_run=False)
    assert receipt["healed_locks"] == []
    assert len(receipt["skipped_live_locks"]) == 1
    assert receipt["skipped_live_locks"][0]["reason"] == "owner_pid_alive"
    assert receipt["skipped_live_locks"][0]["pid"] == os.getpid()
    assert lock_path.exists()


def test_orphan_worktree_admin_entry_pruned(tmp_path: pathlib.Path) -> None:
    repo = _init_temp_repo(tmp_path)
    orphan_admin = repo / ".git" / "worktrees" / "dead-wt"
    orphan_admin.mkdir(parents=True)
    missing_wt = tmp_path / "does-not-exist-wt"
    (orphan_admin / "gitdir").write_text(f"{missing_wt / '.git'}\n", encoding="utf-8")
    (orphan_admin / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    receipt = heal_stale_worktree_locks(repo, min_age_seconds=60.0, dry_run=False)
    assert len(receipt["pruned_orphan_entries"]) == 1
    assert receipt["pruned_orphan_entries"][0]["name"] == "dead-wt"
    assert not orphan_admin.exists()


def test_dry_run_performs_zero_mutations(tmp_path: pathlib.Path) -> None:
    repo = _init_temp_repo(tmp_path)
    lock_path = repo / ".git" / "index.lock"
    lock_path.write_text("pid=99999999\n", encoding="utf-8")
    _age_file(lock_path, 300.0)

    orphan_admin = repo / ".git" / "worktrees" / "dead-wt-dry"
    orphan_admin.mkdir(parents=True)
    missing_wt = tmp_path / "missing-wt-dry"
    (orphan_admin / "gitdir").write_text(f"{missing_wt / '.git'}\n", encoding="utf-8")
    (orphan_admin / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    receipt = heal_stale_worktree_locks(repo, min_age_seconds=60.0, dry_run=True)
    assert receipt["dry_run"] is True
    assert len(receipt["healed_locks"]) == 1
    assert len(receipt["pruned_orphan_entries"]) == 1
    assert lock_path.exists()
    assert orphan_admin.exists()
