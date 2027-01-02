"""Behavioral tests for SING-43B (#10052): bounded jittered retry on git ref-lock contention."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.smartscripts.fleet_cells import execution_ops

PR_HEAD_OID = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
MERGED_MAIN_SHA = "f0e1d2c3b4a5968778695a4b3c2d1e0f98765432"


@pytest.mark.parametrize(
    "stderr",
    [
        "fatal: Unable to create '/repo/.git/refs/remotes/origin/main.lock': File exists.",
        "error: cannot lock ref 'refs/remotes/origin/main': Unable to create 'main.lock': File exists.",
        "fatal: Another git process seems to be running in this repository",
        "error: update failed: '.git/packed-refs.lock': File exists.",
        "fatal: Unable to create '/repo/.git/index.lock': File exists.",
    ],
)
def test_is_transient_git_lock_error_matches_lock_contention(stderr: str) -> None:
    assert execution_ops._is_transient_git_lock_error(stderr) is True


@pytest.mark.parametrize(
    "stderr",
    [
        "fatal: Not possible to fast-forward, aborting.",
        "fatal: Authentication failed for 'https://github.com/org/repo.git/'",
        "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
        "fatal: unable to access 'https://github.com/org/repo.git/': Could not resolve host: github.com",
        "fatal: couldn't find remote ref nonexistent-branch",
        "error: pathspec 'missing' did not match any file(s) known to git",
    ],
)
def test_is_transient_git_lock_error_rejects_non_lock_errors(stderr: str) -> None:
    assert execution_ops._is_transient_git_lock_error(stderr) is False


def test_retry_helper_succeeds_after_transient_lock_failures(tmp_path: Path) -> None:
    outcomes = [
        (1, "", "error: cannot lock ref 'refs/remotes/origin/main': File exists."),
        (128, "", "fatal: Unable to create '.git/refs/remotes/origin/main.lock': File exists."),
        (0, "Already up to date.\n", ""),
    ]
    calls = 0
    sleeps: list[float] = []
    jitter_bounds: list[tuple[float, float]] = []

    def fake_cmd(argv: list[str], cwd: Path) -> tuple[int, str, str]:
        nonlocal calls
        assert argv == ["git", "pull", "--ff-only", "origin", "main"]
        assert cwd == tmp_path
        result = outcomes[calls]
        calls += 1
        return result

    def fake_jitter(low: float, high: float) -> float:
        jitter_bounds.append((low, high))
        return low + (high - low) * 0.5

    rc, out, err, retries = execution_ops._run_git_ref_cmd_with_lock_retry(
        ["git", "pull", "--ff-only", "origin", "main"],
        cwd=tmp_path,
        run_cmd_fn=fake_cmd,
        max_retries=4,
        base_delay_s=0.2,
        max_delay_s=1.0,
        sleep_fn=sleeps.append,
        jitter_fn=fake_jitter,
    )

    assert rc == 0
    assert out == "Already up to date.\n"
    assert err == ""
    assert retries == 2
    assert calls == 3
    assert len(sleeps) == 2
    assert jitter_bounds[0] == pytest.approx((0.1, 0.2))
    assert jitter_bounds[1] == pytest.approx((0.2, 0.4))
    assert all(low <= delay <= high for (low, high), delay in zip(jitter_bounds, sleeps, strict=True))


@pytest.mark.parametrize(
    "error_msg",
    [
        "fatal: Not possible to fast-forward, aborting.",
        "fatal: Authentication failed for 'https://github.com/org/repo.git/'",
        "fatal: unable to access remote: connection reset by peer",
        "fatal: couldn't find remote ref bad-ref",
    ],
)
def test_retry_helper_fails_immediately_on_non_lock_error(tmp_path: Path, error_msg: str) -> None:
    calls = 0
    sleeps: list[float] = []

    def fake_cmd(_argv: list[str], cwd: Path) -> tuple[int, str, str]:
        nonlocal calls
        assert cwd == tmp_path
        calls += 1
        return (128, "", error_msg)

    rc, _out, err, retries = execution_ops._run_git_ref_cmd_with_lock_retry(
        ["git", "pull", "--ff-only", "origin", "main"],
        cwd=tmp_path,
        run_cmd_fn=fake_cmd,
        max_retries=5,
        sleep_fn=sleeps.append,
    )

    assert rc == 128
    assert err == error_msg
    assert retries == 0
    assert calls == 1
    assert sleeps == []


def test_retry_helper_fails_closed_when_lock_retries_exhausted(tmp_path: Path) -> None:
    calls = 0
    sleeps: list[float] = []
    lock_err = "fatal: Another git process seems to be running in this repository"

    def fake_cmd(_argv: list[str], cwd: Path) -> tuple[int, str, str]:
        nonlocal calls
        assert cwd == tmp_path
        calls += 1
        return (128, "", lock_err)

    rc, _out, err, retries = execution_ops._run_git_ref_cmd_with_lock_retry(
        ["git", "pull", "--ff-only", "origin", "main"],
        cwd=tmp_path,
        run_cmd_fn=fake_cmd,
        max_retries=3,
        base_delay_s=0.1,
        max_delay_s=0.25,
        sleep_fn=sleeps.append,
        jitter_fn=lambda _low, high: high,
    )

    assert rc == 128
    assert err == lock_err
    assert retries == 3
    assert calls == 4
    assert sleeps == pytest.approx([0.1, 0.2, 0.25])


def test_merge_squash_and_pull_retries_transient_origin_main_lock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(execution_ops.time, "sleep", lambda _s: None)
    monkeypatch.setattr(execution_ops.random, "uniform", lambda low, _high: low)

    pull_attempts = 0

    def fake_run_cmd(argv: list[str], cwd: Path) -> tuple[int, str, str]:
        nonlocal pull_attempts
        assert cwd == tmp_path
        if argv[:3] == ["git", "status", "--porcelain"]:
            return (0, "", "")
        if argv[:4] == ["git", "rev-parse", "--abbrev-ref", "HEAD"]:
            return (0, "main\n", "")
        if argv[:3] == ["git", "checkout", "main"]:
            return (0, "Already on 'main'\n", "")
        if argv[:4] == ["git", "pull", "--ff-only", "origin"]:
            pull_attempts += 1
            if pull_attempts < 3:
                return (
                    1,
                    "",
                    "error: cannot lock ref 'refs/remotes/origin/main': Unable to create '.git/refs/remotes/origin/main.lock': File exists.",
                )
            return (0, "Fast-forward\n", "")
        if argv[:3] == ["git", "rev-parse", "HEAD"]:
            return (0, f"{MERGED_MAIN_SHA}\n", "")
        raise AssertionError(f"Unexpected command: {argv!r}")

    res = execution_ops._fleet_merge_squash_and_pull(
        repo_root=str(tmp_path),
        pr_number=10052,
        base_branch="main",
        run_cmd_fn=fake_run_cmd,
        validate_repo_root_fn=lambda _p: (tmp_path, None),
        inspect_pr_ci_and_head_fn=lambda _r, _pr, _exp, allow_merged=False: (
            None,
            PR_HEAD_OID,
            {"head_ref_name": "sniper/sing43b-10052", "already_merged": True},
        ),
        find_linked_worktrees_fn=lambda _r, _b: [],
        remove_linked_worktrees_fn=lambda _r, _b, _w, expected_head_sha="": ([], []),
    )

    assert res["exit_code"] == 0
    assert res["merged_sha"] == MERGED_MAIN_SHA
    assert res["git_lock_retries"] == 2
    assert pull_attempts == 3


def test_merge_squash_and_pull_accumulates_checkout_and_pull_lock_retries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(execution_ops.time, "sleep", lambda _s: None)
    monkeypatch.setattr(execution_ops.random, "uniform", lambda low, _high: low)

    checkout_attempts = 0
    pull_attempts = 0

    def fake_run_cmd(argv: list[str], cwd: Path) -> tuple[int, str, str]:
        nonlocal checkout_attempts, pull_attempts
        assert cwd == tmp_path
        if argv[:3] == ["git", "status", "--porcelain"]:
            return (0, "", "")
        if argv[:4] == ["git", "rev-parse", "--abbrev-ref", "HEAD"]:
            return (0, "main\n", "")
        if argv[:3] == ["git", "checkout", "main"]:
            checkout_attempts += 1
            if checkout_attempts == 1:
                return (128, "", "fatal: Unable to create '.git/index.lock': File exists.")
            return (0, "Already on 'main'\n", "")
        if argv[:4] == ["git", "pull", "--ff-only", "origin"]:
            pull_attempts += 1
            if pull_attempts == 1:
                return (1, "", "fatal: Another git process seems to be running in this repository")
            return (0, "Fast-forward\n", "")
        if argv[:3] == ["git", "rev-parse", "HEAD"]:
            return (0, f"{MERGED_MAIN_SHA}\n", "")
        raise AssertionError(f"Unexpected command: {argv!r}")

    res = execution_ops._fleet_merge_squash_and_pull(
        repo_root=str(tmp_path),
        pr_number=10052,
        base_branch="main",
        run_cmd_fn=fake_run_cmd,
        validate_repo_root_fn=lambda _p: (tmp_path, None),
        inspect_pr_ci_and_head_fn=lambda _r, _pr, _exp, allow_merged=False: (
            None,
            PR_HEAD_OID,
            {"head_ref_name": "sniper/sing43b-10052", "already_merged": True},
        ),
        find_linked_worktrees_fn=lambda _r, _b: [],
        remove_linked_worktrees_fn=lambda _r, _b, _w, expected_head_sha="": ([], []),
    )

    assert res["exit_code"] == 0
    assert res["git_lock_retries"] == 2
    assert checkout_attempts == 2
    assert pull_attempts == 2


def test_merge_squash_and_pull_does_not_retry_non_lock_pull_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(execution_ops.time, "sleep", sleeps.append)

    pull_attempts = 0

    def fake_run_cmd(argv: list[str], cwd: Path) -> tuple[int, str, str]:
        nonlocal pull_attempts
        assert cwd == tmp_path
        if argv[:3] == ["git", "status", "--porcelain"]:
            return (0, "", "")
        if argv[:4] == ["git", "rev-parse", "--abbrev-ref", "HEAD"]:
            return (0, "main\n", "")
        if argv[:3] == ["git", "checkout", "main"]:
            return (0, "Already on 'main'\n", "")
        if argv[:4] == ["git", "pull", "--ff-only", "origin"]:
            pull_attempts += 1
            return (128, "", "fatal: Not possible to fast-forward, aborting.")
        raise AssertionError(f"Unexpected command: {argv!r}")

    res = execution_ops._fleet_merge_squash_and_pull(
        repo_root=str(tmp_path),
        pr_number=10052,
        base_branch="main",
        run_cmd_fn=fake_run_cmd,
        validate_repo_root_fn=lambda _p: (tmp_path, None),
        inspect_pr_ci_and_head_fn=lambda _r, _pr, _exp, allow_merged=False: (
            None,
            PR_HEAD_OID,
            {"head_ref_name": "sniper/sing43b-10052", "already_merged": True},
        ),
        find_linked_worktrees_fn=lambda _r, _b: [],
        remove_linked_worktrees_fn=lambda _r, _b, _w, expected_head_sha="": ([], []),
    )

    assert res["exit_code"] == 128
    assert "Not possible to fast-forward" in res["error"]
    assert res["git_lock_retries"] == 0
    assert pull_attempts == 1
    assert sleeps == []


def test_merge_squash_and_pull_fails_closed_when_pull_lock_retries_exhausted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(execution_ops.time, "sleep", sleeps.append)
    monkeypatch.setattr(execution_ops.random, "uniform", lambda low, _high: low)

    pull_attempts = 0
    lock_err = "error: cannot lock ref 'refs/remotes/origin/main': Unable to create 'main.lock': File exists."

    def fake_run_cmd(argv: list[str], cwd: Path) -> tuple[int, str, str]:
        nonlocal pull_attempts
        assert cwd == tmp_path
        if argv[:3] == ["git", "status", "--porcelain"]:
            return (0, "", "")
        if argv[:4] == ["git", "rev-parse", "--abbrev-ref", "HEAD"]:
            return (0, "main\n", "")
        if argv[:3] == ["git", "checkout", "main"]:
            return (0, "Already on 'main'\n", "")
        if argv[:4] == ["git", "pull", "--ff-only", "origin"]:
            pull_attempts += 1
            return (1, "", lock_err)
        raise AssertionError(f"Unexpected command: {argv!r}")

    res = execution_ops._fleet_merge_squash_and_pull(
        repo_root=str(tmp_path),
        pr_number=10052,
        base_branch="main",
        run_cmd_fn=fake_run_cmd,
        validate_repo_root_fn=lambda _p: (tmp_path, None),
        inspect_pr_ci_and_head_fn=lambda _r, _pr, _exp, allow_merged=False: (
            None,
            PR_HEAD_OID,
            {"head_ref_name": "sniper/sing43b-10052", "already_merged": True},
        ),
        find_linked_worktrees_fn=lambda _r, _b: [],
        remove_linked_worktrees_fn=lambda _r, _b, _w, expected_head_sha="": ([], []),
    )

    expected_retries = execution_ops._GIT_LOCK_RETRY_DEFAULT_ATTEMPTS
    assert res["exit_code"] == 1
    assert res["error"] == lock_err
    assert res["git_lock_retries"] == expected_retries
    assert pull_attempts == expected_retries + 1
    assert len(sleeps) == expected_retries
