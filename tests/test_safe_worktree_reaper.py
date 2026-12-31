"""Tests for safe leak-proof worktree reaper (Issue #7101 / F5-2)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path

from fractalpus.autopilot.disk_worktree_watchdog import DiskWorktreeWatchdog
from fractalpus.commands.doctor_cmd import cmd_doctor, register_parser
from fractalpus.doctor_cells.worktrees_shifts import reap_stale_worktrees
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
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
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return repo


def _add_worktree(repo: Path, name: str, branch: str) -> Path:
    wt = repo.parent / name
    _git(repo, "worktree", "add", "-b", branch, str(wt), "main")
    return wt


def _norm(p: Path | str) -> str:
    return os.path.normcase(os.path.realpath(str(p)))


def _reason_for(report: dict[str, object], wt: Path) -> str | None:
    reasons = report["reasons"]
    assert isinstance(reasons, dict)
    target = _norm(wt)
    for k, v in reasons.items():
        if _norm(k) == target:
            return str(v)
    return None


def test_reaps_merged_clean_worktree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt = _add_worktree(repo, "wt-clean-merged", "feat/clean-merged")
    (wt / "feature.txt").write_text("done\n", encoding="utf-8")
    _git(wt, "add", "feature.txt")
    _git(wt, "commit", "-m", "add feature")
    _git(repo, "merge", "--ff-only", "feat/clean-merged")

    report = reap_stale_worktrees(repo, base_ref="main", cwd=tmp_path)

    assert report["errors"] == []
    assert _norm(wt) in {_norm(p) for p in report["reaped"]}
    assert _reason_for(report, wt) == "reaped"
    assert not wt.exists()
    assert report["pruned"] is True


def test_skips_merged_dirty_modified_worktree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt = _add_worktree(repo, "wt-dirty-mod", "feat/dirty-mod")
    (wt / "README.md").write_text("modified\n", encoding="utf-8")

    report = reap_stale_worktrees(repo, base_ref="main", cwd=tmp_path)

    assert report["errors"] == []
    assert wt.exists()
    assert _norm(wt) not in {_norm(p) for p in report["reaped"]}
    assert _reason_for(report, wt) == "dirty_worktree"


def test_skips_merged_dirty_untracked_worktree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt = _add_worktree(repo, "wt-dirty-untracked", "feat/dirty-untracked")
    (wt / "untracked.txt").write_text("keep me\n", encoding="utf-8")

    report = reap_stale_worktrees(repo, base_ref="main", cwd=tmp_path)

    assert report["errors"] == []
    assert wt.exists()
    assert _norm(wt) not in {_norm(p) for p in report["reaped"]}
    assert _reason_for(report, wt) == "dirty_worktree"


def test_skips_unmerged_clean_worktree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt = _add_worktree(repo, "wt-unmerged", "feat/unmerged")
    (wt / "wip.txt").write_text("wip\n", encoding="utf-8")
    _git(wt, "add", "wip.txt")
    _git(wt, "commit", "-m", "wip commit")

    report = reap_stale_worktrees(repo, base_ref="main", cwd=tmp_path)

    assert report["errors"] == []
    assert wt.exists()
    assert _norm(wt) not in {_norm(p) for p in report["reaped"]}
    assert _reason_for(report, wt) == "unmerged_worktree"


def test_never_reaps_primary_checkout(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)

    report = reap_stale_worktrees(repo, base_ref="main", cwd=tmp_path)

    assert report["errors"] == []
    assert repo.exists()
    assert report["reaped"] == []
    assert _reason_for(report, repo) == "primary_checkout"


def test_dry_run_reports_candidate_without_removing(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt = _add_worktree(repo, "wt-dry-run", "feat/dry-run")

    report = reap_stale_worktrees(repo, base_ref="main", dry_run=True, cwd=tmp_path)

    assert report["errors"] == []
    assert report["dry_run"] is True
    assert wt.exists()
    assert _norm(wt) in {_norm(p) for p in report["reaped"]}
    assert _reason_for(report, wt) == "would_reap"
    assert report["pruned"] is False


def test_doctor_cli_fix_worktrees_dry_run_and_apply(tmp_path: Path, capsys: object) -> None:
    repo = _init_repo(tmp_path)
    wt = _add_worktree(repo, "wt-cli", "feat/cli")

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    register_parser(sub)

    dry_args = parser.parse_args(
        ["doctor", "--repo", str(repo), "--fix-worktrees", "--dry-run", "--json"]
    )
    assert cmd_doctor(dry_args) == 0
    dry_out = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert dry_out["dry_run"] is True
    assert wt.exists()
    assert _norm(wt) in {_norm(p) for p in dry_out["reaped"]}

    real_args = parser.parse_args(
        ["doctor", "--repo", str(repo), "--fix-worktrees", "--json"]
    )
    assert cmd_doctor(real_args) == 0
    real_out = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert real_out["dry_run"] is False
    assert not wt.exists()
    assert _norm(wt) in {_norm(p) for p in real_out["reaped"]}


def test_watchdog_reap_via_safe_reaper(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    wt = _add_worktree(repo, "wt-watchdog", "feat/watchdog")

    watchdog = DiskWorktreeWatchdog(repo)
    report = watchdog.reap_via_safe_reaper(dry_run=True, base_ref="main")

    assert report["errors"] == []
    assert wt.exists()
    assert _norm(wt) in {_norm(p) for p in report["reaped"]}
