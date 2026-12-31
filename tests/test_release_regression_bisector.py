"""Tests for detached-worktree git regression bisection and CI gate integration."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from fractalpus.release_train.ci_gate import (
    CIStatus,
    bisect_ci_regression,
    check_ci_status,
)
from fractalpus.release_train.regression_bisector import bisect_regression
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


def _worktree_count(repo: Path) -> int:
    out = _git(repo, "worktree", "list", "--porcelain")
    return sum(1 for line in out.splitlines() if line.startswith("worktree "))


def _build_regression_repo(tmp_path: Path) -> tuple[Path, list[str]]:
    """Create a 6-commit git repo where commit #4 (index 3) introduces a regression."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "bisect-test@example.com")
    _git(repo, "config", "user.name", "Bisect Test")

    shas: list[str] = []
    specs = [
        ("app.py", "def compute(x: int) -> int:\n    return x * 2\n", "commit 1: initial app"),
        ("README.md", "# Demo\n", "commit 2: add readme"),
        ("helper.py", "VALUE = 1\n", "commit 3: add helper"),
        ("app.py", "def compute(x: int) -> int:\n    return x * 3\n", "commit 4: regress compute"),
        ("helper.py", "VALUE = 2\n", "commit 5: bump helper"),
        ("README.md", "# Demo v2\n", "commit 6: update readme"),
    ]
    for filename, content, message in specs:
        (repo / filename).write_text(content, encoding="utf-8")
        _git(repo, "add", filename)
        _git(repo, "commit", "-m", message)
        shas.append(_git(repo, "rev-parse", "HEAD"))

    return repo, shas


def _callable_predicate(wt: Path) -> bool:
    return "return x * 2" in (wt / "app.py").read_text(encoding="utf-8")


def test_bisect_regression_callable_pinpoints_exact_commit(tmp_path: Path) -> None:
    repo, shas = _build_regression_repo(tmp_path)
    head_before = _git(repo, "rev-parse", "HEAD")

    witness = bisect_regression(
        repo,
        good_ref=shas[0],
        bad_ref="HEAD",
        predicate=_callable_predicate,
    )

    assert witness.ok is True
    assert witness.found is True
    assert witness.first_bad_sha == shas[3]
    assert witness.first_bad_subject == "commit 4: regress compute"
    assert witness.changed_files == ["app.py"]
    assert witness.worktree_cleaned is True
    assert witness.error == ""
    assert witness.timestamp_utc
    assert len(witness.tested_commits) >= 3
    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert _worktree_count(repo) == 1


def test_bisect_regression_command_predicate_pinpoints_exact_commit(tmp_path: Path) -> None:
    repo, shas = _build_regression_repo(tmp_path)
    cmd = [
        sys.executable,
        "-B",
        "-c",
        "import app, sys; sys.exit(0 if app.compute(5) == 10 else 1)",
    ]

    witness = bisect_regression(
        repo,
        good_ref=shas[0],
        bad_ref=shas[-1],
        predicate=cmd,
    )

    assert witness.ok is True
    assert witness.found is True
    assert witness.first_bad_sha == shas[3]
    assert witness.changed_files == ["app.py"]
    assert witness.worktree_cleaned is True
    assert _worktree_count(repo) == 1


def test_bisect_regression_error_and_cleanup_paths(tmp_path: Path) -> None:
    repo, shas = _build_regression_repo(tmp_path)

    invalid_ref = bisect_regression(
        repo,
        good_ref="nonexistent-ref-xyz",
        bad_ref="HEAD",
        predicate=_callable_predicate,
    )
    assert invalid_ref.ok is False
    assert invalid_ref.found is False
    assert invalid_ref.worktree_cleaned is True
    assert "good_ref" in invalid_ref.error
    assert _worktree_count(repo) == 1

    def _boom(_wt: Path) -> bool:
        raise RuntimeError("boom during verification")

    raised = bisect_regression(
        repo,
        good_ref=shas[0],
        bad_ref="HEAD",
        predicate=_boom,
    )
    assert raised.ok is False
    assert raised.found is False
    assert raised.worktree_cleaned is True
    assert "RuntimeError" in raised.error
    assert _worktree_count(repo) == 1

    already_passing = bisect_regression(
        repo,
        good_ref=shas[0],
        bad_ref="HEAD",
        predicate=lambda _wt: True,
    )
    assert already_passing.ok is True
    assert already_passing.found is False
    assert already_passing.worktree_cleaned is True
    assert "bad_ref passed" in already_passing.error
    assert _worktree_count(repo) == 1


def test_ci_gate_check_ci_status_attaches_bisect_witness(tmp_path: Path) -> None:
    repo, shas = _build_regression_repo(tmp_path)

    def _failing_provider(_root: Path, head_sha: str) -> CIStatus:
        return CIStatus(
            green=False,
            state="failure",
            head_sha=head_sha,
            checks_total=1,
            checks_failed=1,
            detail="unit tests failed",
            source="test-provider",
        )

    status = check_ci_status(
        repo,
        branch="HEAD",
        provider=_failing_provider,
        bisect_good_ref=shas[0],
        bisect_predicate=_callable_predicate,
    )
    assert status.green is False
    assert status.state == "failure"
    assert status.bisect_witness is not None
    assert status.bisect_witness["ok"] is True
    assert status.bisect_witness["found"] is True
    assert status.bisect_witness["first_bad_sha"] == shas[3]
    assert status.bisect_witness["worktree_cleaned"] is True

    direct = bisect_ci_regression(
        repo,
        good_ref=shas[0],
        bad_ref="HEAD",
        predicate=_callable_predicate,
    )
    assert direct.ok is True
    assert direct.found is True
    assert direct.first_bad_sha == shas[3]
    assert _worktree_count(repo) == 1
