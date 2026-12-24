"""Comprehensive tests for fractalpus.worktree_ops (fail-closed worktree GC)."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus import worktree_ops
from fractalpus.worktree_ops import (
    EXIT_BAD_ARGS,
    EXIT_OK,
    EXIT_SKIPPED,
    KILL_SWITCH_ENV,
    SCHEMA_VERSION,
    _is_disposable_cache_path,
    gc_worktrees,
    main,
    remove_worktree_safe,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def _add_worktree(repo: Path, wt_path: Path, branch: str, *, detached: bool = False) -> Path:
    if detached:
        _git(repo, "worktree", "add", "--detach", str(wt_path), "HEAD")
    else:
        _git(repo, "worktree", "add", "-b", branch, str(wt_path), "main")
    return wt_path


def _skip_reason_map(receipt: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for entry in receipt.get("skipped", []):
        out[Path(entry["path"]).name] = entry.get("reason_code", "")
    return out


# ---------------------------------------------------------------------------
# Default dry-run, apply, stale_hours, max_remove, negative args
# ---------------------------------------------------------------------------


def test_default_dry_run_is_non_mutating(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt = _add_worktree(repo, tmp_path / "wt_dry", "feat-dry")

    receipt = gc_worktrees(repo_root=repo, stale_hours=0)
    assert receipt["schema_version"] == SCHEMA_VERSION
    assert receipt["ok"] is True
    assert receipt["dry_run"] is True
    assert receipt["exit_code"] == EXIT_OK
    assert receipt["removed"] == []
    assert receipt["candidate_count"] == 1
    assert wt.exists()

    # No lock or cooldown files created in dry-run
    ops_dir = repo / ".ops"
    if ops_dir.exists():
        assert not list(ops_dir.glob("*lock*"))
        assert not list(ops_dir.glob("*cooldown*"))


def test_apply_removes_only_clean_merged_stale_unprotected(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wts"
    wt_root.mkdir()
    wt_clean = _add_worktree(repo, wt_root / "wt_clean", "feat-clean")
    wt_dirty = _add_worktree(repo, wt_root / "wt_dirty", "feat-dirty")
    (wt_dirty / "untracked.txt").write_text("hi\n", encoding="utf-8")

    receipt = gc_worktrees(
        repo_root=repo,
        worktree_root=wt_root,
        dry_run=False,
        stale_hours=0,
        no_cooldown=True,
    )
    assert receipt["ok"] is True
    assert receipt["dry_run"] is False
    assert receipt["removed_count"] == 1
    assert not wt_clean.exists()
    assert wt_dirty.exists()


def test_stale_hours_default_skips_fresh_worktree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt = _add_worktree(repo, tmp_path / "wt_fresh", "feat-fresh")

    receipt = gc_worktrees(repo_root=repo, dry_run=True)
    assert wt.exists()
    assert receipt["candidate_count"] == 0
    assert _skip_reason_map(receipt)["wt_fresh"] == "not_stale"


def test_max_remove_caps_and_negative_args_exit_2(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt1 = _add_worktree(repo, tmp_path / "wt_cap_1", "feat-cap-1")
    wt2 = _add_worktree(repo, tmp_path / "wt_cap_2", "feat-cap-2")

    r0 = gc_worktrees(
        repo_root=repo, dry_run=False, stale_hours=0, max_remove=0, no_cooldown=True
    )
    assert r0["removed_count"] == 0
    assert wt1.exists() and wt2.exists()
    r0_skips = _skip_reason_map(r0)
    assert r0_skips["wt_cap_1"] == "max_remove_cap"
    assert r0_skips["wt_cap_2"] == "max_remove_cap"

    r1 = gc_worktrees(
        repo_root=repo, dry_run=False, stale_hours=0, max_remove=1, no_cooldown=True
    )
    assert r1["removed_count"] == 1
    assert sum(p.exists() for p in (wt1, wt2)) == 1
    assert "max_remove_cap" in _skip_reason_map(r1).values()

    assert main(["--repo", str(repo), "--max-remove", "-1"]) == EXIT_BAD_ARGS
    assert main(["--repo", str(repo), "--stale-hours", "-1"]) == EXIT_BAD_ARGS
    assert main(["--repo", str(repo), "--cooldown-minutes", "-5"]) == EXIT_BAD_ARGS


# ---------------------------------------------------------------------------
# Lock contention, cooldown, kill switch
# ---------------------------------------------------------------------------


def test_lock_contention_and_stale_recovery(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _add_worktree(repo, tmp_path / "wt_lock", "feat-lock")

    lock_file = repo / ".git" / "fractalpus-worktree-gc.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.write_text(json.dumps({"pid": os.getpid(), "ts": time.time()}), encoding="utf-8")

    # Active live PID lock -> skipped exit 3
    r_locked = gc_worktrees(
        repo_root=repo, dry_run=False, stale_hours=0, no_cooldown=True
    )
    assert r_locked["lock_status"] == "skipped_locked"
    assert r_locked["exit_code"] == EXIT_SKIPPED

    # Dead PID lock -> recovered
    lock_file.write_text(json.dumps({"pid": 99999999, "ts": 0}), encoding="utf-8")
    r_recovered = gc_worktrees(
        repo_root=repo, dry_run=False, stale_hours=0, no_cooldown=True
    )
    assert r_recovered["lock_status"] == "stale_recovered"
    assert r_recovered["exit_code"] == EXIT_OK


def test_cooldown_skips_and_no_cooldown_bypasses(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _add_worktree(repo, tmp_path / "wt_cd_1", "feat-cd-1")

    r1 = gc_worktrees(
        repo_root=repo, dry_run=False, stale_hours=0, cooldown_minutes=60
    )
    assert r1["removed_count"] == 1

    wt2 = _add_worktree(repo, tmp_path / "wt_cd_2", "feat-cd-2")
    r2 = gc_worktrees(
        repo_root=repo, dry_run=False, stale_hours=0, cooldown_minutes=60
    )
    assert r2["cooldown_status"] == "skipped_cooldown"
    assert r2["exit_code"] == EXIT_SKIPPED
    assert wt2.exists()

    r3 = gc_worktrees(
        repo_root=repo, dry_run=False, stale_hours=0, cooldown_minutes=60, no_cooldown=True
    )
    assert r3["removed_count"] == 1
    assert not wt2.exists()


def test_kill_switch_forces_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo(tmp_path)
    wt = _add_worktree(repo, tmp_path / "wt_ks", "feat-ks")
    monkeypatch.setenv(KILL_SWITCH_ENV, "1")

    receipt = gc_worktrees(repo_root=repo, dry_run=False, stale_hours=0, no_cooldown=True)
    assert receipt["kill_switch_active"] is True
    assert receipt["dry_run"] is True
    assert receipt["removed"] == []
    assert wt.exists()


# ---------------------------------------------------------------------------
# Invariant 1: Dirty tree & disposable caches
# ---------------------------------------------------------------------------


def test_invariant1_dirty_tree_and_disposable_caches(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wts"
    wt_root.mkdir()

    # Staged
    wt_staged = _add_worktree(repo, wt_root / "wt_staged", "feat-staged")
    (wt_staged / "README.md").write_text("staged\n", encoding="utf-8")
    _git(wt_staged, "add", "README.md")

    # Unstaged
    wt_unstaged = _add_worktree(repo, wt_root / "wt_unstaged", "feat-unstaged")
    (wt_unstaged / "README.md").write_text("unstaged\n", encoding="utf-8")

    # Untracked
    wt_untracked = _add_worktree(repo, wt_root / "wt_untracked", "feat-untracked")
    (wt_untracked / "new.txt").write_text("new\n", encoding="utf-8")

    # Non-cache ignored file (.env)
    (repo / ".gitignore").write_text(".env\n__pycache__/\n*.pyc\n.pytest_cache/\n.mypy_cache/\n.ruff_cache/\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "add gitignore")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    wt_env = _add_worktree(repo, wt_root / "wt_env", "feat-env")
    (wt_env / ".env").write_text("SECRET=1\n", encoding="utf-8")

    # Disposable caches only -> eligible
    wt_cache = _add_worktree(repo, wt_root / "wt_cache", "feat-cache")
    for rel in [
        "__pycache__/foo.pyc",
        ".pytest_cache/x",
        ".mypy_cache/y",
        ".ruff_cache/z",
        "mod.pyc",
    ]:
        assert _is_disposable_cache_path(rel)
        p = wt_cache / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("cache", encoding="utf-8")

    receipt = gc_worktrees(repo_root=repo, worktree_root=wt_root, dry_run=True, stale_hours=0)
    skip_map = _skip_reason_map(receipt)
    assert skip_map["wt_staged"] == "dirty_tree"
    assert skip_map["wt_unstaged"] == "dirty_tree"
    assert skip_map["wt_untracked"] == "dirty_tree"
    assert skip_map["wt_env"] == "dirty_tree"
    assert "wt_cache" not in skip_map
    assert receipt["candidate_count"] == 1


def test_invariant1_git_status_failure_fails_closed(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt = _add_worktree(repo, tmp_path / "wt_status_fail", "feat-status-fail")

    from fractalpus.worktree_ops import _run_git as real_run_git

    def fail_status(cmd, *args, **kwargs):
        if "status" in cmd:
            return subprocess.CompletedProcess(["git"], 128, "", "fatal: corrupt index")
        return real_run_git(cmd, *args, **kwargs)

    with patch("fractalpus.worktree_ops._run_git", side_effect=fail_status):
        receipt = gc_worktrees(repo_root=repo, dry_run=True, stale_hours=0)

    assert _skip_reason_map(receipt)["wt_status_fail"] == "git_status_failed"
    assert wt.exists()


# ---------------------------------------------------------------------------
# Invariant 2: Unpushed commits, missing base_ref, unmerged branch
# ---------------------------------------------------------------------------


def test_invariant2_missing_base_ref_and_unmerged(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_unmerged = _add_worktree(repo, tmp_path / "wt_unmerged", "feat-unmerged")
    (wt_unmerged / "work.txt").write_text("work\n", encoding="utf-8")
    _git(wt_unmerged, "add", "work.txt")
    _git(wt_unmerged, "commit", "-m", "unmerged")

    r_missing = gc_worktrees(
        repo_root=repo, base_ref="refs/remotes/origin/nonexistent", dry_run=True, stale_hours=0
    )
    assert _skip_reason_map(r_missing)["wt_unmerged"] == "base_ref_missing"

    r_unmerged = gc_worktrees(repo_root=repo, dry_run=True, stale_hours=0)
    assert _skip_reason_map(r_unmerged)["wt_unmerged"] in ("unmerged", "unpushed_commits")


# ---------------------------------------------------------------------------
# Invariant 3: Detached HEAD
# ---------------------------------------------------------------------------


def test_invariant3_detached_head_unique_vs_merged(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_merged_det = _add_worktree(repo, tmp_path / "wt_det_ok", "unused", detached=True)
    wt_unique_det = _add_worktree(repo, tmp_path / "wt_det_uniq", "unused", detached=True)
    (wt_unique_det / "uniq.txt").write_text("uniq\n", encoding="utf-8")
    _git(wt_unique_det, "add", "uniq.txt")
    _git(wt_unique_det, "commit", "-m", "unique detached commit")

    receipt = gc_worktrees(repo_root=repo, dry_run=True, stale_hours=0)
    skip_map = _skip_reason_map(receipt)
    assert skip_map["wt_det_uniq"] == "detached_unique_sha"
    assert "wt_det_ok" not in skip_map
    assert wt_merged_det.exists() and wt_unique_det.exists()


# ---------------------------------------------------------------------------
# Invariant 4: Shift card binding, corrupt metadata, manifest, globs
# ---------------------------------------------------------------------------


def test_invariant4_shift_binding_and_protected_globs(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_root = tmp_path / "wts"
    wt_root.mkdir()
    wt_shift = _add_worktree(repo, wt_root / "wt_shift", "feat-shift")
    wt_rel = _add_worktree(repo, wt_root / "release-v1", "feat-rel")
    wt_race = _add_worktree(repo, wt_root / "wt-race-test", "feat-race")
    wt_custom = _add_worktree(repo, wt_root / "keep-me", "feat-keep")

    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    (shifts_dir / "shift_1.json").write_text(
        json.dumps({"worktree_path": str(wt_shift), "status": "active"}),
        encoding="utf-8",
    )

    receipt = gc_worktrees(
        repo_root=repo,
        worktree_root=wt_root,
        shifts_dirs=[shifts_dir],
        protect_globs=["keep-*"],
        dry_run=True,
        stale_hours=0,
    )
    skip_map = _skip_reason_map(receipt)
    assert skip_map["wt_shift"] == "active_shift_binding"
    assert skip_map["release-v1"] == "protected_glob"
    assert skip_map["wt-race-test"] == "protected_glob"
    assert skip_map["keep-me"] == "protected_glob"

    # Corrupt explicit manifest exits 2
    bad_manifest = tmp_path / "bad_manifest.json"
    bad_manifest.write_text("{not valid json", encoding="utf-8")
    assert main(["--repo", str(repo), "--manifest", str(bad_manifest)]) == EXIT_BAD_ARGS

    # Corrupt shift card fails closed during apply
    (shifts_dir / "corrupt.json").write_text("{broken", encoding="utf-8")
    wt_other = _add_worktree(repo, wt_root / "wt_other", "feat-other")
    r_corrupt = gc_worktrees(
        repo_root=repo,
        worktree_root=wt_root,
        shifts_dirs=[shifts_dir],
        dry_run=False,
        stale_hours=0,
        no_cooldown=True,
    )
    assert wt_other.exists()
    assert _skip_reason_map(r_corrupt)["wt_other"] == "corrupt_binding_metadata"


# ---------------------------------------------------------------------------
# Invariant 5: Live PID vs dead PID
# ---------------------------------------------------------------------------


def test_invariant5_live_pid_blocks_dead_pid_allows(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_live = _add_worktree(repo, tmp_path / "wt_live", "feat-live")
    (wt_live / ".ops").mkdir(parents=True, exist_ok=True)
    (wt_live / ".ops" / "worker.pid").write_text(str(os.getpid()), encoding="utf-8")

    wt_dead = _add_worktree(repo, tmp_path / "wt_dead", "feat-dead")
    (wt_dead / ".ops").mkdir(parents=True, exist_ok=True)
    (wt_dead / ".ops" / "worker.pid").write_text("99999999", encoding="utf-8")

    receipt = gc_worktrees(repo_root=repo, dry_run=True, stale_hours=0)
    skip_map = _skip_reason_map(receipt)
    assert skip_map["wt_live"] == "live_pid_active"
    assert skip_map.get("wt_dead") != "live_pid_active"


# ---------------------------------------------------------------------------
# Invariant 6: main, cwd, symlink, locked, unregistered
# ---------------------------------------------------------------------------


def test_invariant6_structural_protections(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt_cwd = _add_worktree(repo, tmp_path / "wt_cwd", "feat-cwd")
    wt_locked = _add_worktree(repo, tmp_path / "wt_locked", "feat-locked")
    _git(repo, "worktree", "lock", str(wt_locked))

    r = gc_worktrees(repo_root=repo, dry_run=True, stale_hours=0, cwd=wt_cwd)
    skip_map = _skip_reason_map(r)
    assert skip_map["wt_cwd"] == "protected_cwd"
    assert skip_map["wt_locked"] == "worktree_locked"

    r_main = remove_worktree_safe(repo, repo_root=repo, dry_run=False)
    assert r_main["reason_code"] == "protected_main"

    unreg = tmp_path / "unreg"
    unreg.mkdir()
    r_unreg = remove_worktree_safe(unreg, repo_root=repo, dry_run=False)
    assert r_unreg["reason_code"] == "unregistered_worktree"


# ---------------------------------------------------------------------------
# Invariant 7: Source / AST safety audit (no --force, shutil.rmtree, etc.)
# ---------------------------------------------------------------------------


def test_invariant7_source_and_ast_safety_audit() -> None:
    src_path = Path(worktree_ops.__file__).resolve()
    text = src_path.read_text(encoding="utf-8")

    for forbidden in ("--force", "shutil.rmtree", "rm -rf", "safe.directory"):
        assert forbidden not in text, f"Forbidden token {forbidden!r} found in {src_path}"

    tree = ast.parse(text, filename=str(src_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "shutil", "import shutil is forbidden in worktree_ops.py"
        elif isinstance(node, ast.ImportFrom):
            assert node.module != "shutil", "from shutil import ... is forbidden in worktree_ops.py"


def test_cli_isolated_help_and_bad_args(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    p_help = subprocess.run(
        [sys.executable, "-I", "fractalpus/worktree_ops.py", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_help.returncode == 0, p_help.stderr

    p_bad = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.worktree_ops", "--repo", str(repo), "--max-remove", "-1"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert p_bad.returncode == EXIT_BAD_ARGS, p_bad.stderr
