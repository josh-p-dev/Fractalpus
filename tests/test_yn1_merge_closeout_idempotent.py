"""Regression tests for YN-1 (#7632): merge-closeout already-merged skip paths."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.smartscripts import fleet_ops

PR_HEAD_OID = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"


def _patch_common(
    monkeypatch: Any,
    tmp_path: Path,
    *,
    porcelain: str = "",
    branch: str = "main",
) -> None:
    monkeypatch.setattr(fleet_ops, "_validate_repo_root", lambda _p: (tmp_path, None))
    monkeypatch.setattr(
        fleet_ops,
        "_inspect_pr_ci_and_head",
        lambda _root, _pr, _expected, allow_merged=False: (
            None,
            PR_HEAD_OID,
            {"head_ref_name": "fix/example-branch", "already_merged": True},
        ),
    )
    monkeypatch.setattr(
        fleet_ops,
        "_find_linked_worktrees_for_branch",
        lambda _root, _branch: [],
    )
    monkeypatch.setattr(
        fleet_ops,
        "_remove_linked_worktrees_and_branch",
        lambda _root, _branch, _wts, expected_head_sha="": ([], []),
    )

    def fake_run_cmd(cmd: list[str], cwd: Path) -> tuple[int, str, str]:
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return (0, porcelain, "")
        if cmd[:4] == ["git", "rev-parse", "--abbrev-ref", "HEAD"]:
            return (0, f"{branch}\n", "")
        if cmd[:3] == ["git", "rev-parse", "HEAD"]:
            return (0, f"{PR_HEAD_OID}\n", "")
        raise AssertionError(f"Unexpected command: {cmd!r} (cwd={cwd})")

    monkeypatch.setattr(fleet_ops, "_run_cmd", fake_run_cmd)


def test_already_merged_skip_local_pull(monkeypatch: Any, tmp_path: Path) -> None:
    _patch_common(monkeypatch, tmp_path)

    res = fleet_ops._fleet_merge_squash_and_pull(
        repo_root=str(tmp_path),
        pr_number=7632,
        base_branch="main",
        skip_local_pull=True,
    )

    assert res["exit_code"] == 0
    assert res["already_merged"] is True
    assert res["local_pull_skipped"] is True
    assert res["local_pull_skipped_reason"] == "skip_local_pull_requested"
    assert res["merged_sha"] == PR_HEAD_OID


def test_already_merged_dirty_worktree(monkeypatch: Any, tmp_path: Path) -> None:
    _patch_common(monkeypatch, tmp_path, porcelain=" M fractalpus/example.py\n")

    res = fleet_ops._fleet_merge_squash_and_pull(
        repo_root=str(tmp_path),
        pr_number=7632,
        base_branch="main",
        skip_local_pull=False,
    )

    assert res["exit_code"] == 0
    assert res["already_merged"] is True
    assert res["local_pull_skipped"] is True
    assert res["local_pull_skipped_reason"] == "dirty_worktree"
    assert res["merged_sha"] == PR_HEAD_OID


def test_already_merged_non_main_branch(monkeypatch: Any, tmp_path: Path) -> None:
    _patch_common(monkeypatch, tmp_path, branch="feature/in-progress")

    res = fleet_ops._fleet_merge_squash_and_pull(
        repo_root=str(tmp_path),
        pr_number=7632,
        base_branch="main",
        skip_local_pull=False,
    )

    assert res["exit_code"] == 0
    assert res["already_merged"] is True
    assert res["local_pull_skipped"] is True
    assert res["local_pull_skipped_reason"] == "non_main_branch:feature/in-progress"
    assert res["merged_sha"] == PR_HEAD_OID
