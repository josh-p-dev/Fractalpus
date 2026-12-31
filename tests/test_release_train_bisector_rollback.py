"""Real behavioral tests for release-train regression bisector and rollback planner."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from fractalpus.release_train.regression_bisector import bisect_regression
from fractalpus.release_train.rollback_planner import (
    DestructivePlanError,
    RollbackStep,
    build_rollback_plan,
    find_destructive_violations,
    identify_affected_artifacts,
    inspect_commit_changed_files,
    render_rollback_checklist,
    validate_non_destructive_plan,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
        **windows_silent_subprocess_kwargs(),
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "config", "user.name", "Test User")
    return repo


def _commit_file(repo: Path, rel_path: str, content: str, message: str) -> str:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def test_bisect_finds_first_bad_commit_and_cleans_worktree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    good_sha = _commit_file(repo, "app.txt", "ok\n", "commit 1 good")
    _commit_file(repo, "app.txt", "ok\nstill ok\n", "commit 2 good")
    bad_sha = _commit_file(repo, "app.txt", "BROKEN\n", "commit 3 introduces bug")
    _commit_file(repo, "notes.md", "docs update\n", "commit 4 docs after bug")

    def predicate(worktree: Path) -> bool:
        return "BROKEN" not in (worktree / "app.txt").read_text(encoding="utf-8")

    witness = bisect_regression(repo, good_ref=good_sha, bad_ref="HEAD", predicate=predicate)
    assert witness.ok is True
    assert witness.found is True
    assert witness.first_bad_sha == bad_sha
    assert witness.first_bad_subject == "commit 3 introduces bug"
    assert witness.changed_files == ["app.txt"]
    assert witness.worktree_cleaned is True
    assert len(witness.tested_commits) >= 3
    assert witness.to_dict()["first_bad_sha"] == bad_sha


def test_bisect_fail_closed_on_invalid_refs_and_missing_repo(tmp_path: Path) -> None:
    missing = bisect_regression(
        tmp_path / "does-not-exist",
        good_ref="HEAD~1",
        bad_ref="HEAD",
        predicate=lambda _wt: True,
    )
    assert missing.ok is False
    assert missing.found is False
    assert missing.worktree_cleaned is True

    repo = _init_repo(tmp_path)
    sha = _commit_file(repo, "app.txt", "ok\n", "initial")

    empty_good = bisect_regression(repo, good_ref="", bad_ref=sha, predicate=lambda _wt: True)
    assert empty_good.ok is False
    assert "good_ref" in empty_good.error

    bad_ref = bisect_regression(repo, good_ref=sha, bad_ref="nonexistent-ref", predicate=lambda _wt: True)
    assert bad_ref.ok is False
    assert "bad_ref" in bad_ref.error


def test_bisect_fail_closed_on_equal_and_inverted_bounds(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    c1 = _commit_file(repo, "app.txt", "v1\n", "c1")
    c2 = _commit_file(repo, "app.txt", "v2\n", "c2")

    equal = bisect_regression(repo, good_ref=c1, bad_ref=c1, predicate=lambda _wt: True)
    assert equal.ok is False
    assert equal.found is False
    assert equal.worktree_cleaned is True
    assert "same commit" in equal.error

    inverted = bisect_regression(repo, good_ref=c2, bad_ref=c1, predicate=lambda _wt: True)
    assert inverted.ok is False
    assert inverted.found is False
    assert inverted.worktree_cleaned is True
    assert "ancestor" in inverted.error


def test_bisect_handles_passing_bad_failing_good_and_exception(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    c1 = _commit_file(repo, "app.txt", "v1\n", "c1")
    c2 = _commit_file(repo, "app.txt", "v2\n", "c2")

    passing_bad = bisect_regression(repo, good_ref=c1, bad_ref=c2, predicate=lambda _wt: True)
    assert passing_bad.ok is True
    assert passing_bad.found is False
    assert passing_bad.worktree_cleaned is True

    failing_good = bisect_regression(repo, good_ref=c1, bad_ref=c2, predicate=lambda _wt: False)
    assert failing_good.ok is False
    assert failing_good.found is False
    assert failing_good.worktree_cleaned is True

    def boom(_wt: Path) -> bool:
        raise RuntimeError("boom")

    errored = bisect_regression(repo, good_ref=c1, bad_ref=c2, predicate=boom)
    assert errored.ok is False
    assert errored.found is False
    assert "RuntimeError" in errored.error
    assert errored.worktree_cleaned is True


def test_inspect_commit_changed_files_and_deterministic_rollback_plan(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    _commit_file(repo, "README.md", "hello\n", "init")
    bad_sha = _commit_file(repo, "fractalpus/mod.py", "x = 1\n", "bad python change")

    changed = inspect_commit_changed_files(bad_sha, repo)
    assert changed == ["fractalpus/mod.py"]

    with pytest.raises(ValueError, match="Invalid commit SHA"):
        inspect_commit_changed_files("not-a-sha", repo)

    plan_a = build_rollback_plan(
        [bad_sha.upper(), bad_sha],
        release_tag="v0.4.2",
        downstream_workspaces=["ws-b", "ws-a", "ws-a"],
        inspect_git=True,
        repo_root=repo,
    )
    plan_b = build_rollback_plan(
        bad_sha,
        release_tag="v0.4.2",
        downstream_workspaces=["ws-a", "ws-b"],
        changed_files=["fractalpus/mod.py"],
    )
    assert plan_a.to_dict() == plan_b.to_dict()
    assert plan_a.next_release_tag == "v0.4.3"
    assert plan_a.affected.python_wheel is True
    assert plan_a.affected.native_blood_binary is False
    assert plan_a.affected.downstream_workspaces == ("ws-a", "ws-b")
    assert validate_non_destructive_plan(plan_a) is True

    checklist = render_rollback_checklist(plan_a)
    assert f"hotfix/revert-{bad_sha[:8]}" in checklist
    assert "v0.4.3" in checklist


def test_identify_affected_artifacts_and_destructive_validation() -> None:
    affected = identify_affected_artifacts(
        changed_files=["fractalpus-native/src/lib.rs", "fractalpus-native/Cargo.toml", "foo.blood"],
        downstream_workspaces=["z", "a"],
    )
    assert affected.python_wheel is False
    assert affected.native_blood_binary is True
    assert affected.downstream_workspaces == ("a", "z")

    plan = build_rollback_plan("abcdef1", release_tag="v1.0.0")
    bad_plan = type(plan)(
        bad_shas=plan.bad_shas,
        release_tag=plan.release_tag,
        next_release_tag=plan.next_release_tag,
        hotfix_branch="main",
        affected=plan.affected,
        steps=(
            RollbackStep(
                index=1,
                phase="danger",
                title="Bad step",
                command="git push --force origin main",
                rationale="should be blocked",
            ),
        ),
    )
    violations = find_destructive_violations(bad_plan)
    assert len(violations) >= 2
    with pytest.raises(DestructivePlanError):
        validate_non_destructive_plan(bad_plan)
