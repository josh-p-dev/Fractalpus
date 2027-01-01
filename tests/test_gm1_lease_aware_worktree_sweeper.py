"""Behavioral tests for GM-1 (#9139) lease-aware stale & locked worktree sweeper."""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.autopilot.disk_worktree_watchdog import DiskWorktreeWatchdog
from fractalpus.autopilot.lease_aware_worktree_sweeper import (
    collect_lease_state,
    parse_worktree_porcelain,
    sweep_stale_and_locked_worktrees,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )


def _init_temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test Runner")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return repo


def _add_worktree(repo: Path, wt_path: Path, branch: str, *, commit_file: str | None = None, merge_to_main: bool = False) -> None:
    _git(repo, "worktree", "add", "-b", branch, str(wt_path), "main")
    if commit_file is not None:
        (wt_path / commit_file).write_text("data\n", encoding="utf-8")
        _git(wt_path, "add", commit_file)
        _git(wt_path, "commit", "-m", f"add {commit_file}")
    if merge_to_main:
        _git(repo, "merge", "--no-ff", branch, "-m", f"merge {branch}")


def _write_lease(lease_dir: Path, name: str, payload: dict[str, object]) -> Path:
    lease_dir.mkdir(parents=True, exist_ok=True)
    path = lease_dir / f"{name}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_parse_worktree_porcelain_variants(tmp_path: Path) -> None:
    main_dir = tmp_path / "main"
    main_dir.mkdir()
    porcelain = "\n".join(
        [
            f"worktree {main_dir}",
            "HEAD 1111111111111111111111111111111111111111",
            "branch refs/heads/main",
            "",
            f"worktree {tmp_path / 'wt-detached'}",
            "HEAD 2222222222222222222222222222222222222222",
            "detached",
            "",
            f"worktree {tmp_path / 'wt-locked'}",
            "HEAD 3333333333333333333333333333333333333333",
            "branch refs/heads/sniper/locked-one",
            "locked active shift",
            "",
            f"worktree {tmp_path / 'wt-prunable'}",
            "HEAD 4444444444444444444444444444444444444444",
            "branch refs/heads/pool/ghost",
            "prunable gitdir file points to non-existent location",
            "",
        ]
    )
    records = parse_worktree_porcelain(porcelain)
    assert len(records) == 4

    assert records[0].is_main is True
    assert records[0].branch == "main"
    assert records[0].exists is True

    assert records[1].is_main is False
    assert records[1].is_detached is True
    assert records[1].branch == ""

    assert records[2].is_locked is True
    assert records[2].lock_reason == "active shift"
    assert records[2].branch == "sniper/locked-one"

    assert records[3].is_prunable is True
    assert records[3].prunable_reason is not None
    assert records[3].exists is False


def test_active_lease_protects_locked_worktree_and_wins_over_expired(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path)
    wt = tmp_path / "wt-sniper-active"
    _add_worktree(repo, wt, "sniper/active-1", commit_file="a.txt", merge_to_main=True)
    _git(repo, "worktree", "lock", "--reason", "live worker", str(wt))

    bus_dir = repo / ".ops" / "bus"
    past_iso = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    future_iso = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    _write_lease(
        bus_dir,
        "expired",
        {"worktree_path": str(wt), "branch": "sniper/active-1", "expires_at": past_iso},
    )
    _write_lease(
        bus_dir,
        "active",
        {"worktree_path": str(wt), "branch": "sniper/active-1", "expires_at": future_iso},
    )

    state = collect_lease_state(repo, bus_dirs=[bus_dir])
    assert state.has_active_lease(str(wt), "sniper/active-1") is True
    assert state.has_expired_lease(str(wt), "sniper/active-1") is False

    receipt = sweep_stale_and_locked_worktrees(repo, base_ref="main", dry_run=False, bus_dirs=[bus_dir])
    assert wt.exists()
    assert str(wt) not in receipt.unlocked_worktrees
    assert str(wt) not in receipt.removed_worktrees
    assert any(
        os.path.normcase(os.path.realpath(k)) == os.path.normcase(os.path.realpath(str(wt)))
        and v == "active_lease"
        for k, v in receipt.skipped_worktrees.items()
    )


def test_expired_lease_locked_merged_unlock_remove_prune_and_dry_run(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path)
    wt_expired = tmp_path / "wt-sniper-expired"
    _add_worktree(repo, wt_expired, "sniper/expired-1", commit_file="exp.txt", merge_to_main=True)
    _git(repo, "worktree", "lock", "--reason", "old worker", str(wt_expired))

    wt_pool = tmp_path / "wt-pool-merged"
    _add_worktree(repo, wt_pool, "pool/merged-1", commit_file="pool.txt", merge_to_main=True)

    wt_dirty = tmp_path / "wt-sniper-dirty"
    _add_worktree(repo, wt_dirty, "sniper/dirty-1", commit_file="d.txt", merge_to_main=True)
    (wt_dirty / "uncommitted.py").write_text("x = 1\n", encoding="utf-8")

    wt_unmerged = tmp_path / "wt-pool-unmerged"
    _add_worktree(repo, wt_unmerged, "pool/unmerged-1", commit_file="wip.txt", merge_to_main=False)

    lease_dir = repo / ".ops" / "worktree_leases"
    past_iso = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    _write_lease(
        lease_dir,
        "expired_sniper",
        {"worktree_path": str(wt_expired), "branch": "sniper/expired-1", "expires_at": past_iso},
    )

    # Dry-run performs zero mutations.
    dry = sweep_stale_and_locked_worktrees(repo, base_ref="main", dry_run=True, bus_dirs=[lease_dir])
    assert dry.dry_run is True
    assert wt_expired.exists()
    assert wt_pool.exists()
    assert dry.unlocked_worktrees == []
    assert dry.removed_worktrees == []
    assert len(dry.planned_actions) == 2

    # Execute mode unlocks expired locked sniper worktree, removes both eligible, keeps dirty & unmerged.
    receipt_file = tmp_path / "sweep_receipt.json"
    res = sweep_stale_and_locked_worktrees(
        repo,
        base_ref="main",
        dry_run=False,
        bus_dirs=[lease_dir],
        receipt_path=receipt_file,
    )
    assert res.errors == []
    assert not wt_expired.exists()
    assert not wt_pool.exists()
    assert wt_dirty.exists()
    assert wt_unmerged.exists()
    assert len(res.unlocked_worktrees) == 1
    assert len(res.removed_worktrees) == 2
    assert res.pruned_metadata is True
    assert receipt_file.is_file()
    saved = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert saved["pruned_metadata"] is True


def test_absent_lease_dir_handled_gracefully(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path)
    missing_dir = tmp_path / "does-not-exist"
    receipt = sweep_stale_and_locked_worktrees(repo, base_ref="main", dry_run=True, bus_dirs=[missing_dir])
    assert receipt.errors == []
    assert receipt.total_worktrees == 1


def test_no_destructive_delete_primitives_in_sweeper() -> None:
    sweeper_path = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "autopilot"
        / "lease_aware_worktree_sweeper.py"
    )
    source = sweeper_path.read_text(encoding="utf-8")
    forbidden_rm = "rm" + " -rf"
    forbidden_rmtree = "shutil." + "rmtree"
    assert forbidden_rm not in source
    assert forbidden_rmtree not in source


def test_watchdog_integration_call_site(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path)
    wt = tmp_path / "wt-sniper-wd"
    _add_worktree(repo, wt, "sniper/wd-1", commit_file="w.txt", merge_to_main=True)
    _git(repo, "worktree", "lock", "--reason", "stale", str(wt))

    shifts_dir = repo / ".ops" / "shifts"
    past_iso = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    _write_lease(
        shifts_dir,
        "expired_wd",
        {"worktree_path": str(wt), "branch": "sniper/wd-1", "status": "retired", "expires_at": past_iso},
    )

    wd = DiskWorktreeWatchdog(repo, shifts_dir=shifts_dir, min_age_seconds=0.0)
    dry_receipt = wd.sweep_lease_aware(base_ref="main", dry_run=True)
    assert wt.exists()
    assert len(dry_receipt.planned_actions) == 1

    sweep_receipt = wd.sweep(dry_run=False, base_ref="main")
    assert not wt.exists()
    assert sweep_receipt.pruned_metadata is True
    assert any(
        os.path.normcase(os.path.realpath(p)) == os.path.normcase(os.path.realpath(str(wt)))
        for p in sweep_receipt.removed_worktrees
    )
