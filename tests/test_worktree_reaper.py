"""Unit tests for scripts/worktree_reaper.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "worktree_reaper.py"


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"
    return proc


def _init_repo(tmp_path: Path) -> tuple[Path, Path]:
    """Create a main git repo with an initial commit and an origin/main ref."""
    repo = tmp_path / "repo"
    wt_dir = tmp_path / "wts"
    repo.mkdir()
    wt_dir.mkdir()

    _git(["init", "-b", "main"], cwd=repo)
    _git(["config", "user.email", "test@example.com"], cwd=repo)
    _git(["config", "user.name", "Test User"], cwd=repo)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(["add", "README.md"], cwd=repo)
    _git(["commit", "-m", "initial"], cwd=repo)
    # Set origin/main to current main HEAD so --base-ref origin/main works offline.
    _git(["update-ref", "refs/remotes/origin/main", "HEAD"], cwd=repo)
    return repo, wt_dir


def _run_reaper(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_dry_run_default_mutates_nothing(tmp_path: Path) -> None:
    repo, wt_dir = _init_repo(tmp_path)
    merged_wt = wt_dir / "merged-clean"
    _git(["worktree", "add", "-b", "feat/merged-clean", str(merged_wt), "main"], cwd=repo)

    proc = _run_reaper(["--repo-root", str(repo), "--json"])
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)

    assert report["mode"] == "dry-run"
    assert merged_wt.exists()
    assert len(report["would_remove"]) == 1
    assert len(report["removed"]) == 0
    assert Path(report["would_remove"][0]["path"]).resolve() == merged_wt.resolve()
    assert len(report["protected"]) == 1  # main repo root


def test_apply_removes_only_clean_merged_unprotected(tmp_path: Path) -> None:
    repo, wt_dir = _init_repo(tmp_path)

    # 1. Clean merged worktree -> should be removed under --apply
    merged_wt = wt_dir / "merged-clean"
    _git(["worktree", "add", "-b", "feat/merged-clean", str(merged_wt), "main"], cwd=repo)

    # 2. Dirty worktree -> should be skipped
    dirty_wt = wt_dir / "dirty-wt"
    _git(["worktree", "add", "-b", "feat/dirty", str(dirty_wt), "main"], cwd=repo)
    (dirty_wt / "untracked.txt").write_text("wip\n", encoding="utf-8")

    # 3. Unmerged worktree -> should be skipped
    unmerged_wt = wt_dir / "unmerged-wt"
    _git(["worktree", "add", "-b", "feat/unmerged", str(unmerged_wt), "main"], cwd=repo)
    (unmerged_wt / "feature.txt").write_text("new\n", encoding="utf-8")
    _git(["add", "feature.txt"], cwd=unmerged_wt)
    _git(["commit", "-m", "unmerged commit"], cwd=unmerged_wt)

    # 4. Protected: release-* branch
    release_wt = wt_dir / "release-v99"
    _git(["worktree", "add", "-b", "release-v99", str(release_wt), "main"], cwd=repo)

    # 5. Protected: *race* worktree
    race_wt = wt_dir / "active-race-1"
    _git(["worktree", "add", "-b", "feat/active-race-1", str(race_wt), "main"], cwd=repo)

    # 6. Protected: explicit --protect glob
    pinned_wt = wt_dir / "keep-me"
    _git(["worktree", "add", "-b", "feat/keep-me", str(pinned_wt), "main"], cwd=repo)

    # First verify --dry-run leaves everything intact
    dry_proc = _run_reaper(
        ["--repo-root", str(repo), "--dry-run", "--protect", "keep-*", "--json"]
    )
    assert dry_proc.returncode == 0, dry_proc.stderr
    dry_report = json.loads(dry_proc.stdout)
    assert dry_report["counts"]["would_remove"] == 1
    assert dry_report["counts"]["dirty_skipped"] == 1
    assert dry_report["counts"]["unmerged_skipped"] == 1
    assert dry_report["counts"]["protected"] == 4  # main + release-* + *race* + keep-*
    assert merged_wt.exists()

    # Now run --apply
    apply_proc = _run_reaper(
        ["--repo-root", str(repo), "--apply", "--protect", "keep-*", "--json"]
    )
    assert apply_proc.returncode == 0, apply_proc.stderr
    apply_report = json.loads(apply_proc.stdout)

    assert apply_report["mode"] == "apply"
    assert apply_report["counts"]["removed"] == 1
    assert apply_report["counts"]["failed"] == 0
    assert not merged_wt.exists()
    assert dirty_wt.exists()
    assert unmerged_wt.exists()
    assert release_wt.exists()
    assert race_wt.exists()
    assert pinned_wt.exists()


def test_apply_max_remove_zero(tmp_path: Path) -> None:
    repo, wt_dir = _init_repo(tmp_path)
    wt1 = wt_dir / "merged-1"
    wt2 = wt_dir / "merged-2"
    _git(["worktree", "add", "-b", "feat/merged-1", str(wt1), "main"], cwd=repo)
    _git(["worktree", "add", "-b", "feat/merged-2", str(wt2), "main"], cwd=repo)

    proc = _run_reaper(["--repo-root", str(repo), "--apply", "--max-remove", "0", "--json"])
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)

    assert report["mode"] == "apply"
    assert report["counts"]["would_remove"] == 2
    assert report["counts"]["removed"] == 0
    assert report["counts"]["capped_skipped"] == 2
    assert report["counts"]["failed"] == 0
    assert len(report["capped_skipped"]) == 2
    assert wt1.exists()
    assert wt2.exists()


def test_apply_max_remove_one_caps_remaining(tmp_path: Path) -> None:
    repo, wt_dir = _init_repo(tmp_path)
    wt1 = wt_dir / "merged-1"
    wt2 = wt_dir / "merged-2"
    _git(["worktree", "add", "-b", "feat/merged-1", str(wt1), "main"], cwd=repo)
    _git(["worktree", "add", "-b", "feat/merged-2", str(wt2), "main"], cwd=repo)

    proc = _run_reaper(["--repo-root", str(repo), "--apply", "--max-remove", "1", "--json"])
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)

    assert report["mode"] == "apply"
    assert report["counts"]["would_remove"] == 2
    assert report["counts"]["removed"] == 1
    assert report["counts"]["capped_skipped"] == 1
    assert report["counts"]["failed"] == 0
    assert len(report["removed"]) == 1
    assert len(report["capped_skipped"]) == 1
    remaining = sum(1 for p in (wt1, wt2) if p.exists())
    assert remaining == 1

    # Also verify human-readable text summary reports capped_skipped.
    text_proc = _run_reaper(["--repo-root", str(repo), "--apply", "--max-remove", "0"])
    assert text_proc.returncode == 0, text_proc.stderr
    assert "capped_skipped=1" in text_proc.stdout
    assert "[capped_skipped] (1)" in text_proc.stdout


def test_max_remove_rejects_negative(tmp_path: Path) -> None:
    repo, _ = _init_repo(tmp_path)
    proc = _run_reaper(["--repo-root", str(repo), "--apply", "--max-remove", "-1"])
    assert proc.returncode != 0
    assert "non-negative" in proc.stderr.lower()


def test_protects_current_linked_worktree_and_cwd(tmp_path: Path) -> None:
    repo, wt_dir = _init_repo(tmp_path)
    active_wt = wt_dir / "active-self"
    stale_wt = wt_dir / "stale-merged"
    _git(["worktree", "add", "-b", "feat/active-self", str(active_wt), "main"], cwd=repo)
    _git(["worktree", "add", "-b", "feat/stale-merged", str(stale_wt), "main"], cwd=repo)

    # Invoke from inside the linked worktree without --repo-root
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--apply", "--json"],
        cwd=str(active_wt),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)

    assert active_wt.exists()
    assert not stale_wt.exists()
    assert report["counts"]["removed"] == 1
    protected_paths = {Path(item["path"]).resolve(): item["reason"] for item in report["protected"]}
    assert active_wt.resolve() in protected_paths
    assert protected_paths[active_wt.resolve()] == "current_repo_root"

    # Also verify protecting cwd when --repo-root points to the main repo
    sub_dir = active_wt / "nested"
    sub_dir.mkdir()
    proc_cwd = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--repo-root", str(repo), "--dry-run", "--json"],
        cwd=str(sub_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_cwd.returncode == 0, proc_cwd.stderr
    report_cwd = json.loads(proc_cwd.stdout)
    protected_cwd = {Path(item["path"]).resolve(): item["reason"] for item in report_cwd["protected"]}
    assert active_wt.resolve() in protected_cwd
    assert protected_cwd[active_wt.resolve()] == "current_working_directory"
