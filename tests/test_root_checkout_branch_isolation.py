"""Behavioral tests for check_root_checkout_branch_isolation."""
from __future__ import annotations

import pathlib
import subprocess

from fractalpus.bus.worktrees import check_root_checkout_branch_isolation


def _git(repo: pathlib.Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_repo(repo: pathlib.Path, default_branch: str = "main") -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", default_branch)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD")


def test_primary_root_on_default_branch_ok(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, "main")

    res = check_root_checkout_branch_isolation(repo)
    assert res["ok"] is True
    assert res["is_primary_root"] is True
    assert res["branch"] == "main"
    assert res["reason"] == "primary_root_on_default_branch"


def test_primary_root_on_feature_branch_blocked(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, "main")
    _git(repo, "checkout", "-b", "feat/example")

    res = check_root_checkout_branch_isolation(repo)
    assert res["ok"] is False
    assert res["is_primary_root"] is True
    assert res["branch"] == "feat/example"
    assert res["reason"] == "primary_root_non_default_branch"


def test_linked_worktree_on_feature_branch_ok(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, "main")
    wt = tmp_path / "wt-feature"
    _git(repo, "worktree", "add", "-b", "feat/linked-wt", str(wt), "main")

    res = check_root_checkout_branch_isolation(wt)
    assert res["ok"] is True
    assert res["is_primary_root"] is False
    assert res["branch"] == "feat/linked-wt"
    assert res["reason"] == "linked_worktree"


def test_primary_root_detached_head_blocked(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo"
    commit = _init_repo(repo, "main")
    _git(repo, "checkout", "--detach", commit)

    res = check_root_checkout_branch_isolation(repo)
    assert res["ok"] is False
    assert res["is_primary_root"] is True
    assert res["branch"] == "HEAD"
    assert res["reason"] == "primary_root_detached_head"


def test_missing_non_git_and_git_error_fail_closed(tmp_path: pathlib.Path) -> None:
    missing = tmp_path / "does-not-exist"
    res_missing = check_root_checkout_branch_isolation(missing)
    assert res_missing["ok"] is False
    assert res_missing["is_primary_root"] is None
    assert res_missing["reason"] == "missing_repo_path"

    non_git = tmp_path / "plain-dir"
    non_git.mkdir()
    res_non_git = check_root_checkout_branch_isolation(non_git)
    assert res_non_git["ok"] is False
    assert res_non_git["is_primary_root"] is None
    assert res_non_git["reason"] == "not_a_git_repository"

    def _failing_runner(_cmd: list[str]) -> tuple[int, str, str]:
        return 128, "", "fatal: synthetic error"

    res_err = check_root_checkout_branch_isolation(non_git, run_cmd=_failing_runner)
    assert res_err["ok"] is False
    assert res_err["is_primary_root"] is None
    assert res_err["reason"] == "git_rev_parse_failed:rc=128"

    def _short_output_runner(_cmd: list[str]) -> tuple[int, str, str]:
        return 0, f"{non_git}\n.git\n", ""

    res_short = check_root_checkout_branch_isolation(non_git, run_cmd=_short_output_runner)
    assert res_short["ok"] is False
    assert res_short["is_primary_root"] is None
    assert res_short["reason"] == "ambiguous_git_rev_parse_output"
