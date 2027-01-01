"""Real-git behavioral tests for ZK2 merged branch and release worktree pruning.

Covers:
1. ``DiskWorktreeWatchdog.prune_merged_branches_and_release_worktrees``
   (``dry_run=True`` and ``dry_run=False``).
2. ``doctor_repair.worktrees.scan_and_repair_worktrees``
   (``dry_run=True`` and ``dry_run=False``).

Uses temporary ``git init`` repositories via ``subprocess.run`` with zero mocks.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from fractalpus.autopilot.disk_worktree_watchdog import (
    DiskWorktreeWatchdog,
    PruneReceipt,
)
from fractalpus.doctor_repair.worktrees import scan_and_repair_worktrees


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Test User")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test User")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=check,
        env=env,
    )


def _list_local_branches(repo: Path) -> set[str]:
    proc = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    return {line.strip() for line in proc.stdout.splitlines() if line.strip()}


def _list_worktree_paths(repo: Path) -> set[str]:
    proc = _git(repo, "worktree", "list", "--porcelain")
    paths: set[str] = set()
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            paths.add(os.path.normcase(os.path.realpath(line[len("worktree ") :].strip())))
    return paths


def _norm(path: Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _build_fixture_repo(tmp_path: Path) -> dict[str, Path]:
    """Create a real git repo with merged/unmerged branches, release worktrees, and active shift cards."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    # Initial commit on main
    (repo / "README.md").write_text("root\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")

    # 1. Merged local feature branch (no worktree)
    _git(repo, "checkout", "-b", "feat/merged-done")
    (repo / "feat_merged.txt").write_text("done\n", encoding="utf-8")
    _git(repo, "add", "feat_merged.txt")
    _git(repo, "commit", "-m", "feat merged")
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "feat/merged-done", "-m", "merge feat/merged-done")

    # 2. Merged local release branch (no worktree)
    _git(repo, "checkout", "-b", "release/1.0-merged")
    (repo / "rel_merged.txt").write_text("v1.0\n", encoding="utf-8")
    _git(repo, "add", "rel_merged.txt")
    _git(repo, "commit", "-m", "release 1.0")
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "release/1.0-merged", "-m", "merge release/1.0-merged")

    # 3. Unmerged local feature branch (no worktree)
    _git(repo, "checkout", "-b", "feat/unmerged-wip")
    (repo / "feat_wip.txt").write_text("wip\n", encoding="utf-8")
    _git(repo, "add", "feat_wip.txt")
    _git(repo, "commit", "-m", "feat wip")
    _git(repo, "checkout", "main")

    # 4. Merged branch referenced by an active shift card (must be preserved)
    _git(repo, "checkout", "-b", "feat/shift-active-branch")
    (repo / "shift_branch.txt").write_text("active\n", encoding="utf-8")
    _git(repo, "add", "shift_branch.txt")
    _git(repo, "commit", "-m", "shift branch")
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "feat/shift-active-branch", "-m", "merge feat/shift-active-branch")

    # Linked worktrees directory
    wt_root = tmp_path / "worktrees"
    wt_root.mkdir()

    # 5. Clean, merged, stale linked release worktree (SHOULD be pruned)
    _git(repo, "checkout", "-b", "release/2.0-stale")
    (repo / "rel_stale.txt").write_text("v2.0\n", encoding="utf-8")
    _git(repo, "add", "rel_stale.txt")
    _git(repo, "commit", "-m", "release 2.0")
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "release/2.0-stale", "-m", "merge release/2.0-stale")
    wt_clean_merged = wt_root / "release-2.0-stale"
    _git(repo, "worktree", "add", str(wt_clean_merged), "release/2.0-stale")

    # 6. Dirty merged release worktree (MUST be preserved)
    _git(repo, "checkout", "-b", "release/3.0-dirty")
    (repo / "rel_dirty.txt").write_text("v3.0\n", encoding="utf-8")
    _git(repo, "add", "rel_dirty.txt")
    _git(repo, "commit", "-m", "release 3.0")
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "release/3.0-dirty", "-m", "merge release/3.0-dirty")
    wt_dirty = wt_root / "release-3.0-dirty"
    _git(repo, "worktree", "add", str(wt_dirty), "release/3.0-dirty")
    (wt_dirty / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")

    # 7. Unmerged clean release worktree (MUST be preserved)
    _git(repo, "checkout", "-b", "release/4.0-unmerged")
    (repo / "rel_unmerged.txt").write_text("v4.0-wip\n", encoding="utf-8")
    _git(repo, "add", "rel_unmerged.txt")
    _git(repo, "commit", "-m", "release 4.0 wip")
    _git(repo, "checkout", "main")
    wt_unmerged = wt_root / "release-4.0-unmerged"
    _git(repo, "worktree", "add", str(wt_unmerged), "release/4.0-unmerged")

    # 8. Locked merged release worktree (MUST be preserved)
    _git(repo, "checkout", "-b", "release/5.0-locked")
    (repo / "rel_locked.txt").write_text("v5.0\n", encoding="utf-8")
    _git(repo, "add", "rel_locked.txt")
    _git(repo, "commit", "-m", "release 5.0")
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "release/5.0-locked", "-m", "merge release/5.0-locked")
    wt_locked = wt_root / "release-5.0-locked"
    _git(repo, "worktree", "add", str(wt_locked), "release/5.0-locked")
    _git(repo, "worktree", "lock", "--reason", "in-use-release", str(wt_locked))

    # 9. Clean merged release worktree referenced by an active shift card (MUST be preserved)
    _git(repo, "checkout", "-b", "release/6.0-shift")
    (repo / "rel_shift.txt").write_text("v6.0\n", encoding="utf-8")
    _git(repo, "add", "rel_shift.txt")
    _git(repo, "commit", "-m", "release 6.0")
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "release/6.0-shift", "-m", "merge release/6.0-shift")
    wt_shift = wt_root / "release-6.0-shift"
    _git(repo, "worktree", "add", str(wt_shift), "release/6.0-shift")

    # Write active shift card referencing wt_shift and feat/shift-active-branch
    shifts_dir = repo / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    active_card = {
        "status": "active",
        "worktree": str(wt_shift),
        "branch": "feat/shift-active-branch",
    }
    (shifts_dir / "active_card.json").write_text(
        json.dumps(active_card, indent=2), encoding="utf-8"
    )

    return {
        "repo": repo,
        "wt_clean_merged": wt_clean_merged,
        "wt_dirty": wt_dirty,
        "wt_unmerged": wt_unmerged,
        "wt_locked": wt_locked,
        "wt_shift": wt_shift,
    }


def test_watchdog_prune_dry_run_preserves_everything(tmp_path: Path) -> None:
    fx = _build_fixture_repo(tmp_path)
    repo = fx["repo"]
    branches_before = _list_local_branches(repo)
    worktrees_before = _list_worktree_paths(repo)

    watchdog = DiskWorktreeWatchdog(repo_root=repo)
    receipt = watchdog.prune_merged_branches_and_release_worktrees(
        dry_run=True,
        base_ref="main",
    )

    assert isinstance(receipt, PruneReceipt)
    assert receipt.dry_run is True
    assert receipt.base_ref == "main"
    assert isinstance(receipt.to_dict(), dict)

    # Nothing actually deleted in dry_run
    assert _list_local_branches(repo) == branches_before
    assert _list_worktree_paths(repo) == worktrees_before
    assert fx["wt_clean_merged"].exists()

    # Dry-run still reports planned prunes and skips
    assert "feat/merged-done" in receipt.pruned_branches
    assert "release/1.0-merged" in receipt.pruned_branches
    assert any(_norm(Path(p)) == _norm(fx["wt_clean_merged"]) for p in receipt.pruned_release_worktrees)

    assert "main" in receipt.skipped_branches
    assert "feat/unmerged-wip" in receipt.skipped_branches
    assert "feat/shift-active-branch" in receipt.skipped_branches
    assert "release/3.0-dirty" in receipt.skipped_branches
    assert "release/4.0-unmerged" in receipt.skipped_branches
    assert "release/5.0-locked" in receipt.skipped_branches
    assert "release/6.0-shift" in receipt.skipped_branches

    skipped_wt_norms = {_norm(Path(p)) for p in receipt.skipped_worktrees}
    assert _norm(fx["wt_dirty"]) in skipped_wt_norms
    assert _norm(fx["wt_unmerged"]) in skipped_wt_norms
    assert _norm(fx["wt_locked"]) in skipped_wt_norms
    assert _norm(fx["wt_shift"]) in skipped_wt_norms


def test_watchdog_prune_apply_removes_only_safe_targets(tmp_path: Path) -> None:
    fx = _build_fixture_repo(tmp_path)
    repo = fx["repo"]

    watchdog = DiskWorktreeWatchdog(repo_root=repo)
    receipt = watchdog.prune_merged_branches_and_release_worktrees(
        dry_run=False,
        base_ref="main",
    )

    assert receipt.dry_run is False
    assert not receipt.errors

    # Clean merged release worktree was removed
    assert not fx["wt_clean_merged"].exists()
    assert any(_norm(Path(p)) == _norm(fx["wt_clean_merged"]) for p in receipt.pruned_release_worktrees)

    # Merged local feature & release branches (plus the now-detached release/2.0-stale) were pruned
    assert "feat/merged-done" in receipt.pruned_branches
    assert "release/1.0-merged" in receipt.pruned_branches

    remaining_branches = _list_local_branches(repo)
    assert "feat/merged-done" not in remaining_branches
    assert "release/1.0-merged" not in remaining_branches
    assert "release/2.0-stale" not in remaining_branches

    # Protected / unmerged / active-shift branches preserved
    for preserved_branch in (
        "main",
        "feat/unmerged-wip",
        "feat/shift-active-branch",
        "release/3.0-dirty",
        "release/4.0-unmerged",
        "release/5.0-locked",
        "release/6.0-shift",
    ):
        assert preserved_branch in remaining_branches
        assert preserved_branch in receipt.skipped_branches

    # Unsafe / locked / active-shift worktrees preserved
    remaining_wts = _list_worktree_paths(repo)
    for preserved_wt_key in ("wt_dirty", "wt_unmerged", "wt_locked", "wt_shift"):
        wt_path = fx[preserved_wt_key]
        assert wt_path.exists()
        assert _norm(wt_path) in remaining_wts
        assert any(_norm(Path(p)) == _norm(wt_path) for p in receipt.skipped_worktrees)


def test_doctor_repair_worktrees_dry_run_and_apply(tmp_path: Path) -> None:
    fx = _build_fixture_repo(tmp_path)
    repo = fx["repo"]
    branches_before = _list_local_branches(repo)
    worktrees_before = _list_worktree_paths(repo)

    # Dry run first
    dry_result = scan_and_repair_worktrees(repo, dry_run=True, base_ref="main")
    dry_findings = dry_result[0] if isinstance(dry_result, tuple) else dry_result.findings
    dry_repairs = dry_result[1] if isinstance(dry_result, tuple) else dry_result.repairs

    assert any(
        f.code == "stale_merged_release_worktree" and _norm(Path(f.path)) == _norm(fx["wt_clean_merged"])
        for f in dry_findings
    )
    assert any(
        f.code == "merged_local_branch" and f.path == "feat/merged-done"
        for f in dry_findings
    )
    assert any(
        f.code == "merged_local_branch" and f.path == "release/1.0-merged"
        for f in dry_findings
    )
    assert any(
        r.code == "stale_merged_release_worktree"
        and r.action == "git_worktree_remove"
        and r.applied is False
        for r in dry_repairs
    )
    assert any(
        r.code == "merged_local_branch"
        and r.action == "git_branch_delete"
        and r.applied is False
        for r in dry_repairs
    )

    # Nothing mutated in dry_run
    assert _list_local_branches(repo) == branches_before
    assert _list_worktree_paths(repo) == worktrees_before
    assert fx["wt_clean_merged"].exists()

    # Apply run
    apply_result = scan_and_repair_worktrees(repo, dry_run=False, base_ref="main")
    apply_repairs = apply_result[1] if isinstance(apply_result, tuple) else apply_result.repairs

    assert any(
        r.code == "stale_merged_release_worktree"
        and r.action == "git_worktree_remove"
        and r.applied is True
        and _norm(Path(r.path)) == _norm(fx["wt_clean_merged"])
        for r in apply_repairs
    )
    assert any(
        r.code == "merged_local_branch"
        and r.action == "git_branch_delete"
        and r.applied is True
        and r.path == "feat/merged-done"
        for r in apply_repairs
    )
    assert any(
        r.code == "merged_local_branch"
        and r.action == "git_branch_delete"
        and r.applied is True
        and r.path == "release/1.0-merged"
        for r in apply_repairs
    )

    # Clean merged release worktree removed, unsafe ones preserved
    assert not fx["wt_clean_merged"].exists()
    remaining_wts = _list_worktree_paths(repo)
    for preserved_wt_key in ("wt_dirty", "wt_unmerged", "wt_locked", "wt_shift"):
        assert fx[preserved_wt_key].exists()
        assert _norm(fx[preserved_wt_key]) in remaining_wts

    # Merged local branches deleted, protected/checked-out/active-shift branches preserved
    remaining_branches = _list_local_branches(repo)
    assert "feat/merged-done" not in remaining_branches
    assert "release/1.0-merged" not in remaining_branches
    for preserved_branch in (
        "main",
        "feat/unmerged-wip",
        "feat/shift-active-branch",
        "release/3.0-dirty",
        "release/4.0-unmerged",
        "release/5.0-locked",
        "release/6.0-shift",
    ):
        assert preserved_branch in remaining_branches
