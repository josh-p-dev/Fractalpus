"""Tests for Windows onboarding: unborn-main detection, BOM-free UTF-8, and non-mutating _run_git."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.quick_onboard import quick_onboard_repo
from fractalpus.worktree_ops import _run_git


def _init_empty_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )


def test_quick_onboard_unborn_head_warns_without_bootstrap(tmp_path: Path) -> None:
    repo_dir = tmp_path / "unborn-repo"
    repo_dir.mkdir()
    _init_empty_git_repo(repo_dir)

    result = quick_onboard_repo(repo_dir, bootstrap_main=False)

    assert result["ok"] is True
    assert result["head_unborn"] is True
    assert result["bootstrapped_main"] is False
    assert any(
        "WARN" in w and 'git commit --allow-empty -m "chore: initial baseline"' in w
        for w in result["warnings"]
    )

    for rel_path in (".ops/fractalpus.json", ".ops/MISSION.json"):
        raw = (repo_dir / rel_path).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf")


def test_quick_onboard_bootstrap_main_creates_initial_commit(tmp_path: Path) -> None:
    repo_dir = tmp_path / "bootstrap-repo"
    repo_dir.mkdir()
    _init_empty_git_repo(repo_dir)

    result = quick_onboard_repo(repo_dir, bootstrap_main=True)

    assert result["ok"] is True
    assert result["bootstrapped_main"] is True
    assert result["head_unborn"] is False

    head_proc = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert head_proc.returncode == 0
    assert head_proc.stdout.strip()


def test_run_git_does_not_mutate_global_safe_directory_on_dubious_ownership(
    tmp_path: Path,
) -> None:
    target = tmp_path / "dubious-repo"
    target.mkdir()
    calls: list[list[str]] = []

    def fake_subprocess_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(
            cmd,
            128,
            stdout="",
            stderr="fatal: detected dubious ownership in repository",
        )

    with patch("fractalpus.worktree_ops.subprocess.run", side_effect=fake_subprocess_run):
        res = _run_git(["status"], cwd=target)

    assert res.returncode == 128
    assert not any(c[:3] == ["git", "config", "--global"] for c in calls)
    assert calls == [["git", "status"]]
