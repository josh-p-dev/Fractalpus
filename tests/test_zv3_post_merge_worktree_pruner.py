"""Real-git behavioral tests for ZV-3 (#7894) automatic safe post-merge worktree pruner."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from fractalpus.doctor_cells.worktrees_shifts import reap_stale_worktrees
from fractalpus.doctor_repair.worktrees import scan_and_repair_worktrees
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.worktree_ops import gc_worktrees


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Test User")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test User")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
        env=env,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}"
    return proc


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("root\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _add_merged_worktree(repo: Path, wt_path: Path, branch: str) -> Path:
    _git(repo, "checkout", "-b", branch)
    fname = branch.replace("/", "_") + ".txt"
    (repo / fname).write_text(f"done {branch}\n", encoding="utf-8")
    _git(repo, "add", fname)
    _git(repo, "commit", "-m", f"commit {branch}")
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", branch, "-m", f"merge {branch}")
    _git(repo, "worktree", "add", str(wt_path), branch)
    return wt_path


def _add_unmerged_worktree(repo: Path, wt_path: Path, branch: str) -> Path:
    _git(repo, "checkout", "-b", branch)
    fname = branch.replace("/", "_") + ".txt"
    (repo / fname).write_text(f"wip {branch}\n", encoding="utf-8")
    _git(repo, "add", fname)
    _git(repo, "commit", "-m", f"wip {branch}")
    _git(repo, "checkout", "main")
    _git(repo, "worktree", "add", str(wt_path), branch)
    return wt_path


def _norm(path: Path | str) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _list_worktree_paths(repo: Path) -> set[str]:
    proc = _git(repo, "worktree", "list", "--porcelain")
    return {
        _norm(line[len("worktree ") :].strip())
        for line in proc.stdout.splitlines()
        if line.startswith("worktree ")
    }


def _build_full_fixture(tmp_path: Path) -> dict[str, Path]:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wts"
    wt_root.mkdir()

    wt_clean_feat = _add_merged_worktree(repo, wt_root / "feat-merged", "feat/merged-clean")
    wt_dirty_mod = _add_merged_worktree(repo, wt_root / "feat-dirty-mod", "feat/dirty-mod")
    (wt_dirty_mod / "README.md").write_text("modified\n", encoding="utf-8")

    wt_dirty_untracked = _add_merged_worktree(
        repo, wt_root / "feat-dirty-untracked", "feat/dirty-untracked"
    )
    (wt_dirty_untracked / "untracked.txt").write_text("keep\n", encoding="utf-8")

    wt_unmerged = _add_unmerged_worktree(repo, wt_root / "feat-unmerged", "feat/unmerged-wip")

    wt_locked = _add_merged_worktree(repo, wt_root / "feat-locked", "feat/git-locked")
    _git(repo, "worktree", "lock", "--reason", "busy", str(wt_locked))

    wt_shift_path = _add_merged_worktree(repo, wt_root / "feat-shift-path", "feat/shift-path")
    wt_shift_branch = _add_merged_worktree(repo, wt_root / "feat-shift-branch", "feat/shift-branch")

    wt_dot_lock = _add_merged_worktree(repo, wt_root / "feat-dot-lock", "feat/dot-lock")
    (wt_dot_lock / ".worktree.lock").write_text("leased\n", encoding="utf-8")

    wt_owner_json = _add_merged_worktree(repo, wt_root / "feat-owner-json", "feat/owner-json")
    (wt_owner_json / "owner.json").write_text('{"owner":"active"}\n', encoding="utf-8")

    wt_ops_lock = _add_merged_worktree(repo, wt_root / "feat-ops-lock", "feat/ops-lock")
    (wt_ops_lock / ".ops" / "locks").mkdir(parents=True, exist_ok=True)
    (wt_ops_lock / ".ops" / "locks" / "lease.lock").write_text("held\n", encoding="utf-8")

    wt_prunable = _add_merged_worktree(repo, wt_root / "feat-prunable", "feat/prunable-missing")
    shutil.rmtree(wt_prunable)

    shifts_dir = repo / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    (shifts_dir / "active_card.json").write_text(
        json.dumps(
            {
                "status": "active",
                "worktree": str(wt_shift_path),
                "branch": "feat/shift-branch",
            }
        ),
        encoding="utf-8",
    )

    return {
        "repo": repo,
        "wt_clean_feat": wt_clean_feat,
        "wt_dirty_mod": wt_dirty_mod,
        "wt_dirty_untracked": wt_dirty_untracked,
        "wt_unmerged": wt_unmerged,
        "wt_locked": wt_locked,
        "wt_shift_path": wt_shift_path,
        "wt_shift_branch": wt_shift_branch,
        "wt_dot_lock": wt_dot_lock,
        "wt_owner_json": wt_owner_json,
        "wt_ops_lock": wt_ops_lock,
        "wt_prunable": wt_prunable,
    }


def _protected_keys() -> tuple[str, ...]:
    return (
        "wt_dirty_mod",
        "wt_dirty_untracked",
        "wt_unmerged",
        "wt_locked",
        "wt_shift_path",
        "wt_shift_branch",
        "wt_dot_lock",
        "wt_owner_json",
        "wt_ops_lock",
    )


def test_doctor_repair_prunes_clean_merged_feat_and_preserves_protected(tmp_path: Path) -> None:
    fx = _build_full_fixture(tmp_path)
    repo = fx["repo"]

    findings, repairs, skips = scan_and_repair_worktrees(repo, dry_run=False, base_ref="main")

    assert any(
        f.code == "stale_merged_worktree" and _norm(f.path) == _norm(fx["wt_clean_feat"])
        for f in findings
    )
    assert any(
        r.code == "stale_merged_worktree"
        and r.action == "git_worktree_remove"
        and r.applied is True
        and _norm(r.path) == _norm(fx["wt_clean_feat"])
        for r in repairs
    )
    assert any(
        r.code == "prunable_worktree_metadata"
        and r.action == "git_worktree_prune"
        and r.applied is True
        and _norm(r.path) == _norm(fx["wt_prunable"])
        for r in repairs
    )
    assert not fx["wt_clean_feat"].exists()
    remaining = _list_worktree_paths(repo)
    assert _norm(fx["wt_clean_feat"]) not in remaining
    assert _norm(fx["wt_prunable"]) not in remaining

    for key in _protected_keys():
        wt = fx[key]
        assert wt.exists(), f"{key} must be preserved"
        assert _norm(wt) in remaining, f"{key} must remain registered"
    assert skips


def test_reap_stale_worktrees_prunes_clean_merged_and_preserves_protected(tmp_path: Path) -> None:
    fx = _build_full_fixture(tmp_path)
    repo = fx["repo"]

    report = reap_stale_worktrees(repo, base_ref="main", cwd=tmp_path)

    assert report["errors"] == []
    assert report["pruned"] is True
    assert not fx["wt_clean_feat"].exists()
    remaining = _list_worktree_paths(repo)
    assert _norm(fx["wt_clean_feat"]) not in remaining
    assert _norm(fx["wt_prunable"]) not in remaining

    for key in _protected_keys():
        wt = fx[key]
        assert wt.exists(), f"{key} must be preserved"
        assert _norm(wt) in remaining, f"{key} must remain registered"

    reasons = {_norm(k): v for k, v in report["reasons"].items()}
    assert reasons[_norm(fx["wt_shift_path"])] == "active_shift_binding"
    assert reasons[_norm(fx["wt_shift_branch"])] == "active_shift_binding"
    assert reasons[_norm(fx["wt_dot_lock"])] == "active_owner_or_lock"
    assert reasons[_norm(fx["wt_owner_json"])] == "active_owner_or_lock"
    assert reasons[_norm(fx["wt_ops_lock"])] == "active_owner_or_lock"


def test_gc_worktrees_prunes_clean_merged_and_preserves_protected(tmp_path: Path) -> None:
    fx = _build_full_fixture(tmp_path)
    repo = fx["repo"]

    result = gc_worktrees(
        repo,
        base_ref="main",
        apply=True,
        prune=True,
        stale_hours=0,
        no_cooldown=True,
        skip_pid_probe=True,
        cwd=tmp_path,
    )

    assert result["pruned"] is True
    assert _norm(fx["wt_clean_feat"]) in {_norm(p) for p in result["removed"]}
    assert not fx["wt_clean_feat"].exists()

    remaining = _list_worktree_paths(repo)
    assert _norm(fx["wt_clean_feat"]) not in remaining
    assert _norm(fx["wt_prunable"]) not in remaining

    for key in _protected_keys():
        wt = fx[key]
        assert wt.exists(), f"{key} must be preserved"
        assert _norm(wt) in remaining, f"{key} must remain registered"


def test_multi_commit_squash_merged_worktree_is_pruned_across_all_engines(tmp_path: Path) -> None:
    """Multi-commit squash-merged branches are pruned while genuinely unmerged ones remain."""
    for engine in ("doctor_repair", "reap_stale_worktrees", "gc_worktrees"):
        case_dir = tmp_path / engine
        case_dir.mkdir()
        repo = _init_repo(case_dir)
        wt_root = case_dir / "wts"
        wt_root.mkdir()

        # Multi-commit feature branch squash-merged onto main
        _git(repo, "checkout", "-b", "feat/squash-merged")
        (repo / "part1.txt").write_text("one\n", encoding="utf-8")
        _git(repo, "add", "part1.txt")
        _git(repo, "commit", "-m", "squash part 1")
        (repo / "part2.txt").write_text("two\n", encoding="utf-8")
        _git(repo, "add", "part2.txt")
        _git(repo, "commit", "-m", "squash part 2")
        _git(repo, "checkout", "main")
        _git(repo, "merge", "--squash", "feat/squash-merged")
        _git(repo, "commit", "-m", "feat: squash merged (#999)")
        wt_squash = wt_root / "feat-squash-merged"
        _git(repo, "worktree", "add", str(wt_squash), "feat/squash-merged")

        # Genuinely unmerged worktree must stay preserved
        wt_unmerged = _add_unmerged_worktree(repo, wt_root / "feat-unmerged", "feat/still-unmerged")

        if engine == "doctor_repair":
            scan_and_repair_worktrees(repo, dry_run=False, base_ref="main")
        elif engine == "reap_stale_worktrees":
            report = reap_stale_worktrees(repo, base_ref="main", cwd=case_dir)
            assert report["errors"] == []
            assert report["pruned"] is True
        else:
            result = gc_worktrees(
                repo,
                base_ref="main",
                apply=True,
                prune=True,
                stale_hours=0,
                no_cooldown=True,
                skip_pid_probe=True,
                cwd=case_dir,
            )
            assert result["pruned"] is True

        remaining = _list_worktree_paths(repo)
        assert not wt_squash.exists(), f"{engine} must prune squash-merged worktree"
        assert _norm(wt_squash) not in remaining
        assert wt_unmerged.exists(), f"{engine} must preserve unmerged worktree"
        assert _norm(wt_unmerged) in remaining
