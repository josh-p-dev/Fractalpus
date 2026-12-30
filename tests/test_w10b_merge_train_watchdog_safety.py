"""Deterministic regression tests for w10b merge-train & watchdog safety (B2-03..B2-09)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.disk_worktree_watchdog import (
    DiskWorktreeWatchdog,
    collect_active_shift_worktree_info,
)
from fractalpus.autopilot.merge_train_v2 import (
    MergeTrainDaemonV2,
    detect_active_cos_agent,
    evaluate_pr_eligibility,
)

SHA_A = "a" * 40
SHA_B = "b" * 40


def _ok(stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr=stderr)


def _fail(stderr: str = "error", returncode: int = 1) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout="", stderr=stderr)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test Bot")
    (path / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "init")
    return _git(path, "rev-parse", "HEAD")


def _make_merged_stale_worktree(
    repo: Path,
    wt_path: Path,
    *,
    branch: str = "feat/merged",
    age_seconds: float = 3600.0,
) -> str:
    """Create a clean, unlocked feature worktree whose commit is strictly behind main."""
    _git(repo, "checkout", "-b", branch)
    (wt_path.parent).mkdir(parents=True, exist_ok=True)
    feat_file = repo / f"{branch.replace('/', '_')}.txt"
    feat_file.write_text("feature work\n", encoding="utf-8")
    _git(repo, "add", feat_file.name)
    _git(repo, "commit", "-m", f"feat: {branch}")
    feat_sha = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", branch, "-m", f"merge {branch}")
    _git(repo, "worktree", "add", str(wt_path), branch)

    old_ts = time.time() - age_seconds
    os.utime(wt_path, (old_ts, old_ts))
    dot_git = wt_path / ".git"
    if dot_git.exists():
        os.utime(dot_git, (old_ts, old_ts))
    return feat_sha


def _make_pr(
    number: int = 101,
    *,
    head_sha: str | None = SHA_A,
    head_ref: str = "feat/pr-101",
    is_draft: bool = False,
    mergeable: str = "MERGEABLE",
    merge_state: str = "CLEAN",
    checks: list[dict[str, Any]] | None = None,
    files: list[str] | None = None,
    created_at: str = "2026-12-25T10:00:00Z",
    body: str = "",
) -> dict[str, Any]:
    pr: dict[str, Any] = {
        "number": number,
        "title": f"PR #{number}",
        "isDraft": is_draft,
        "mergeable": mergeable,
        "mergeStateStatus": merge_state,
        "statusCheckRollup": checks
        if checks is not None
        else [{"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        "headRefName": head_ref,
        "files": [{"path": p} for p in (files or [f"src/mod_{number}.py"])],
        "createdAt": created_at,
        "body": body,
    }
    if head_sha is not None:
        pr["headRefOid"] = head_sha
    return pr


def _write_card(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# B2-03 — Merge dispatch uses obsolete CI state
# ---------------------------------------------------------------------------


def test_b2_03_pre_merge_recheck_skips_when_new_check_pending(tmp_path: Path) -> None:
    initial_pr = _make_pr(101, head_sha=SHA_A)
    refreshed_pr = _make_pr(
        101,
        head_sha=SHA_A,
        checks=[
            {"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "test", "status": "IN_PROGRESS", "conclusion": ""},
        ],
    )
    commands_seen: list[list[str]] = []

    def fake_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        commands_seen.append(cmd_list)
        if cmd_list[:3] == ["gh", "pr", "list"]:
            return _ok(json.dumps([initial_pr]))
        if cmd_list[:3] == ["gh", "pr", "view"]:
            return _ok(json.dumps(refreshed_pr))
        return _ok()

    daemon = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=False, runner=fake_runner)
    res = daemon.run_once()

    assert res.merged_prs == []
    assert not any(c[:3] == ["gh", "pr", "merge"] for c in commands_seen)
    assert any(
        s.get("pr_number") == 101
        and s.get("reason") == "pre_merge_recheck_failed:checks_pending:test"
        for s in res.skipped_prs
    )


def test_b2_03_pre_merge_recheck_skips_when_head_changed(tmp_path: Path) -> None:
    initial_pr = _make_pr(101, head_sha=SHA_A)
    refreshed_pr = _make_pr(101, head_sha=SHA_B)
    commands_seen: list[list[str]] = []

    def fake_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        commands_seen.append(cmd_list)
        if cmd_list[:3] == ["gh", "pr", "list"]:
            return _ok(json.dumps([initial_pr]))
        if cmd_list[:3] == ["gh", "pr", "view"]:
            return _ok(json.dumps(refreshed_pr))
        return _ok()

    daemon = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=False, runner=fake_runner)
    res = daemon.run_once()

    assert res.merged_prs == []
    assert not any(c[:3] == ["gh", "pr", "merge"] for c in commands_seen)
    assert any(
        s.get("pr_number") == 101 and "head_changed_since_poll" in str(s.get("reason") or "")
        for s in res.skipped_prs
    )


def test_b2_03_pre_merge_recheck_fails_closed_on_gh_view_error(tmp_path: Path) -> None:
    initial_pr = _make_pr(101, head_sha=SHA_A)
    commands_seen: list[list[str]] = []

    def fake_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        commands_seen.append(cmd_list)
        if cmd_list[:3] == ["gh", "pr", "list"]:
            return _ok(json.dumps([initial_pr]))
        if cmd_list[:3] == ["gh", "pr", "view"]:
            return _fail("HTTP 503: upstream unavailable")
        return _ok()

    daemon = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=False, runner=fake_runner)
    res = daemon.run_once()

    assert res.merged_prs == []
    assert not any(c[:3] == ["gh", "pr", "merge"] for c in commands_seen)
    assert res.errors or res.escalations or res.skipped_prs


def test_b2_03_pre_merge_recheck_merges_with_match_head_commit_when_still_eligible(
    tmp_path: Path,
) -> None:
    initial_pr = _make_pr(101, head_sha=SHA_A)
    refreshed_pr = _make_pr(101, head_sha=SHA_A)
    commands_seen: list[list[str]] = []

    def fake_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        commands_seen.append(cmd_list)
        if cmd_list[:3] == ["gh", "pr", "list"]:
            return _ok(json.dumps([initial_pr]))
        if cmd_list[:3] == ["gh", "pr", "view"]:
            return _ok(json.dumps(refreshed_pr))
        return _ok()

    daemon = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=False, runner=fake_runner)
    res = daemon.run_once()

    assert res.merged_prs == [101]
    merge_cmds = [c for c in commands_seen if c[:3] == ["gh", "pr", "merge"]]
    assert len(merge_cmds) == 1
    assert "--match-head-commit" in merge_cmds[0]
    sha_idx = merge_cmds[0].index("--match-head-commit") + 1
    assert merge_cmds[0][sha_idx] == SHA_A


# ---------------------------------------------------------------------------
# B2-04 — Missing HEAD permits an unpinned merge request
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("head_sha", [None, "", "   "])
def test_b2_04_evaluate_pr_eligibility_rejects_missing_head_sha(head_sha: str | None) -> None:
    ev = evaluate_pr_eligibility(_make_pr(1, head_sha=head_sha))
    assert ev.eligible is False
    assert ev.reason == "missing_head_sha"


def test_b2_04_daemon_never_merges_pr_with_missing_head_sha(tmp_path: Path) -> None:
    pr = _make_pr(1, head_sha=None)
    commands_seen: list[list[str]] = []

    def fake_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        commands_seen.append(cmd_list)
        if cmd_list[:3] == ["gh", "pr", "list"]:
            return _ok(json.dumps([pr]))
        return _ok()

    daemon = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=False, runner=fake_runner)
    res = daemon.run_once()

    assert res.merged_prs == []
    assert not any(c[:3] == ["gh", "pr", "merge"] for c in commands_seen)


def test_b2_04_daemon_refuses_unpinned_merge_if_recheck_lacks_head_sha(tmp_path: Path) -> None:
    initial_pr = _make_pr(101, head_sha=SHA_A)
    refreshed_pr = _make_pr(101, head_sha="")
    commands_seen: list[list[str]] = []

    def fake_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        commands_seen.append(cmd_list)
        if cmd_list[:3] == ["gh", "pr", "list"]:
            return _ok(json.dumps([initial_pr]))
        if cmd_list[:3] == ["gh", "pr", "view"]:
            return _ok(json.dumps(refreshed_pr))
        return _ok()

    daemon = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=False, runner=fake_runner)
    res = daemon.run_once()

    assert res.merged_prs == []
    assert not any(c[:3] == ["gh", "pr", "merge"] for c in commands_seen)


# ---------------------------------------------------------------------------
# B2-05 — Watchdog misses canonical shifts/active/ cards
# ---------------------------------------------------------------------------


def test_b2_05_watchdog_protects_canonical_active_shift_card(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    wt = tmp_path / "wt-active-canonical"
    _make_merged_stale_worktree(repo, wt, branch="feat/canonical-active", age_seconds=3600.0)

    _write_card(
        repo / ".ops" / "shifts" / "active" / "cid-canonical-1.json",
        {
            "conversation_id": "cid-canonical-1",
            "status": "active",
            "worktree_path": str(wt),
            "branch": "feat/canonical-active",
        },
    )

    try:
        watchdog = DiskWorktreeWatchdog(repo, min_age_seconds=1800.0)
        records = watchdog.list_worktrees(base_ref="HEAD")
        target = next(r for r in records if Path(r.path).resolve() == wt.resolve())
        assert target.protected_reason == "active_worktree"

        receipt = watchdog.sweep(dry_run=False, base_ref="HEAD")
        assert str(wt) not in receipt.removed_worktrees
        assert wt.exists()
    finally:
        if wt.exists():
            _git(repo, "worktree", "remove", "--force", str(wt))


def test_b2_05_watchdog_protects_external_ops_dir_active_shift_card(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ext_ops = tmp_path / "external-ops"
    _init_repo(repo)
    wt = tmp_path / "wt-active-external"
    _make_merged_stale_worktree(repo, wt, branch="feat/external-active", age_seconds=3600.0)

    _write_card(
        repo / ".ops" / "fractalpus.json",
        {"paths": {"ops_runtime_dir": str(ext_ops)}},
    )
    _write_card(
        ext_ops / "shifts" / "active" / "cid-ext-1.json",
        {
            "conversation_id": "cid-ext-1",
            "status": "active",
            "worktree_path": str(wt),
            "branch": "feat/external-active",
        },
    )

    try:
        watchdog = DiskWorktreeWatchdog(repo, min_age_seconds=1800.0)
        records = watchdog.list_worktrees(base_ref="HEAD")
        target = next(r for r in records if Path(r.path).resolve() == wt.resolve())
        assert target.protected_reason == "active_worktree"

        receipt = watchdog.sweep(dry_run=False, base_ref="HEAD")
        assert str(wt) not in receipt.removed_worktrees
        assert wt.exists()

        # Also confirm explicit shifts_dir pointing at external shifts/ works.
        active_paths, active_branches = collect_active_shift_worktree_info(
            repo, shifts_dir=ext_ops / "shifts"
        )
        assert "feat/external-active" in active_branches
        assert os.path.normcase(os.path.realpath(str(wt))) in active_paths
    finally:
        if wt.exists():
            _git(repo, "worktree", "remove", "--force", str(wt))


# ---------------------------------------------------------------------------
# B2-06 — Watchdog removes newly claimed worktrees (TOCTOU)
# ---------------------------------------------------------------------------


def test_b2_06_watchdog_revalidates_before_removal_and_skips_newly_claimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    wt = tmp_path / "wt-toctou"
    _make_merged_stale_worktree(repo, wt, branch="feat/toctou", age_seconds=3600.0)

    watchdog = DiskWorktreeWatchdog(repo, min_age_seconds=1800.0)
    # Confirm initially eligible before the race window.
    initial = watchdog.list_worktrees(base_ref="HEAD")
    initial_target = next(r for r in initial if Path(r.path).resolve() == wt.resolve())
    assert initial_target.protected_reason is None

    orig_list_worktrees = watchdog.list_worktrees
    orig_run_git = watchdog._run_git
    remove_cmds: list[list[str]] = []
    injected = False

    def racing_list_worktrees(*, base_ref: str = "HEAD") -> list[Any]:
        nonlocal injected
        recs = orig_list_worktrees(base_ref=base_ref)
        if not injected:
            injected = True
            _write_card(
                repo / ".ops" / "shifts" / "active" / "cid-race-claim.json",
                {
                    "conversation_id": "cid-race-claim",
                    "status": "active",
                    "worktree_path": str(wt),
                    "branch": "feat/toctou",
                },
            )
        return recs

    def spying_run_git(
        args: list[str], *, cwd: Path | None = None, timeout: float = 30.0
    ) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["worktree", "remove"]:
            remove_cmds.append(list(args))
        return orig_run_git(args, cwd=cwd, timeout=timeout)

    monkeypatch.setattr(watchdog, "list_worktrees", racing_list_worktrees)
    monkeypatch.setattr(watchdog, "_run_git", spying_run_git)

    try:
        receipt = watchdog.sweep(dry_run=False, base_ref="HEAD")
        assert remove_cmds == []
        assert wt.exists()
        assert str(wt) not in receipt.removed_worktrees
        assert any(
            Path(p).resolve() == wt.resolve() for p in receipt.skipped_protected
        )
    finally:
        if wt.exists():
            _git(repo, "worktree", "remove", "--force", str(wt))


# ---------------------------------------------------------------------------
# B2-07 — Locked evaluation worktree receives recursive deletion
# ---------------------------------------------------------------------------


def test_b2_07_reap_skips_locked_pr_eval_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    head_sha = _init_repo(repo)
    wt_parent = repo / ".ops" / "autopilot" / "pr_eval_worktrees"
    wt_parent.mkdir(parents=True, exist_ok=True)
    locked_wt = wt_parent / "pr-42-abc"
    _git(repo, "worktree", "add", "--detach", str(locked_wt), head_sha)
    _git(repo, "worktree", "lock", "--reason", "inspection", str(locked_wt))
    old_ts = time.time() - 7200.0
    os.utime(locked_wt, (old_ts, old_ts))

    rmtree_calls: list[Path] = []
    orig_rmtree = shutil.rmtree

    def spy_rmtree(path: Any, *args: Any, **kwargs: Any) -> Any:
        rmtree_calls.append(Path(path).resolve())
        return orig_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", spy_rmtree)

    commands_seen: list[list[str]] = []

    def spying_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        commands_seen.append(cmd_list)
        return subprocess.run(
            cmd_list,
            cwd=str(cwd or repo),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    try:
        daemon = MergeTrainDaemonV2(repo_dir=repo, dry_run=False, runner=spying_runner)
        reaped = daemon._reap_stale_pr_eval_worktrees(open_pr_numbers=set(), max_age_seconds=1800.0)
        assert all(Path(p).resolve() != locked_wt.resolve() for p in reaped)
        assert locked_wt.exists()
        assert locked_wt.resolve() not in rmtree_calls
        assert not any(
            c[:3] == ["git", "worktree", "remove"]
            and any(Path(arg).resolve() == locked_wt.resolve() for arg in c[3:] if arg != "--force")
            for c in commands_seen
        )
    finally:
        if locked_wt.exists():
            _git(repo, "worktree", "unlock", str(locked_wt))
            _git(repo, "worktree", "remove", "--force", str(locked_wt))


def test_b2_07_remove_pr_eval_worktree_no_rmtree_fallback_when_git_remove_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    head_sha = _init_repo(repo)
    wt_parent = repo / ".ops" / "autopilot" / "pr_eval_worktrees"
    wt_parent.mkdir(parents=True, exist_ok=True)
    eval_wt = wt_parent / "pr-99-unlocked"
    _git(repo, "worktree", "add", "--detach", str(eval_wt), head_sha)
    old_ts = time.time() - 7200.0
    os.utime(eval_wt, (old_ts, old_ts))

    rmtree_calls: list[Path] = []
    orig_rmtree = shutil.rmtree

    def spy_rmtree(path: Any, *args: Any, **kwargs: Any) -> Any:
        rmtree_calls.append(Path(path).resolve())
        return orig_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", spy_rmtree)
    monkeypatch.setattr("fractalpus.autopilot.merge_train_v2.time.sleep", lambda _s: None)

    remove_attempts = 0

    def failing_remove_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        nonlocal remove_attempts
        cmd_list = list(cmd)
        if cmd_list[:3] == ["git", "worktree", "remove"]:
            remove_attempts += 1
            return _fail("Permission denied")
        return subprocess.run(
            cmd_list,
            cwd=str(cwd or repo),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    try:
        daemon = MergeTrainDaemonV2(repo_dir=repo, dry_run=False, runner=failing_remove_runner)
        assert daemon._remove_pr_eval_worktree(eval_wt) is False
        assert remove_attempts == 3
        assert eval_wt.resolve() not in rmtree_calls
        assert eval_wt.exists()

        reaped = daemon._reap_stale_pr_eval_worktrees(open_pr_numbers=set(), max_age_seconds=1800.0)
        assert all(Path(p).resolve() != eval_wt.resolve() for p in reaped)
        assert eval_wt.resolve() not in rmtree_calls
        assert eval_wt.exists()
    finally:
        if eval_wt.exists():
            _git(repo, "worktree", "remove", "--force", str(eval_wt))


# ---------------------------------------------------------------------------
# B2-08 — Standalone merge train misses external CoS
# ---------------------------------------------------------------------------


def test_b2_08_standalone_merge_train_yields_to_external_cos_active_dir(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ext_ops = tmp_path / "external-ops"
    repo.mkdir()
    _write_card(repo / ".ops" / "fractalpus.json", {"paths": {"ops_runtime_dir": str(ext_ops)}})
    _write_card(
        ext_ops / "shifts" / "active" / "cos-ext-1.json",
        {
            "conversation_id": "cos-ext-1",
            "role": "chief_of_staff",
            "status": "active",
            "slot": "cos-1",
        },
    )

    commands_seen: list[list[str]] = []

    def fake_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        commands_seen.append(list(cmd))
        return _ok("[]")

    daemon = MergeTrainDaemonV2(repo_dir=repo, dry_run=False, runner=fake_runner)
    res = daemon.run_once()

    assert res.status == "yielded_to_cos"
    assert res.yielded_to_cos is not None
    assert res.yielded_to_cos.get("conversation_id") == "cos-ext-1"
    assert not any(c[:3] == ["gh", "pr", "list"] for c in commands_seen)


def test_b2_08_detect_active_cos_agent_finds_external_active_and_flat_cards(tmp_path: Path) -> None:
    repo_active = tmp_path / "repo-active"
    ext_active = tmp_path / "ext-active"
    repo_active.mkdir()
    _write_card(repo_active / ".ops" / "fractalpus.json", {"paths": {"ops_runtime_dir": str(ext_active)}})
    _write_card(
        ext_active / "shifts" / "active" / "cos-active.json",
        {
            "conversation_id": "cos-active",
            "role": "chief_of_staff",
            "status": "active",
        },
    )
    found_active = detect_active_cos_agent(repo_active)
    assert found_active is not None
    assert found_active["conversation_id"] == "cos-active"

    repo_flat = tmp_path / "repo-flat"
    ext_flat = tmp_path / "ext-flat"
    repo_flat.mkdir()
    _write_card(repo_flat / ".ops" / "fractalpus.json", {"paths": {"ops_runtime_dir": str(ext_flat)}})
    _write_card(
        ext_flat / "shifts" / "cos-flat.json",
        {
            "conversation_id": "cos-flat",
            "role": "chief_of_staff",
            "status": "active",
        },
    )
    found_flat = detect_active_cos_agent(repo_flat)
    assert found_flat is not None
    assert found_flat["conversation_id"] == "cos-flat"


# ---------------------------------------------------------------------------
# B2-09 — Post-merge cleanup discards active branch ownership
# ---------------------------------------------------------------------------


def test_b2_09_cleanup_worktrees_protects_active_branch_outside_slot(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside_wt = tmp_path / "outside-docs-wt"
    outside_wt.mkdir()

    _write_card(
        repo / ".ops" / "shifts" / "active" / "cid-docs.json",
        {
            "conversation_id": "cid-docs",
            "status": "active",
            "branch": "docs",
            "slot": "slot1",
        },
    )

    commands_seen: list[list[str]] = []

    def fake_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        commands_seen.append(cmd_list)
        if cmd_list[:3] == ["git", "worktree", "list"]:
            return _ok(
                "\n".join(
                    [
                        f"worktree {repo}",
                        "HEAD 1111111",
                        "branch refs/heads/main",
                        "",
                        f"worktree {outside_wt}",
                        "HEAD 2222222",
                        "branch refs/heads/docs",
                        "",
                    ]
                )
            )
        if cmd_list[:2] == ["git", "status"]:
            return _ok("")
        return _ok()

    daemon = MergeTrainDaemonV2(repo_dir=repo, dry_run=False, runner=fake_runner)
    removed = daemon._cleanup_worktrees_for_branch("docs")

    assert removed == []
    assert not any(c[:3] == ["git", "worktree", "remove"] for c in commands_seen)


def test_b2_09_cleanup_worktrees_fails_closed_when_ownership_discovery_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    other_wt = tmp_path / "feat-wt"
    other_wt.mkdir()

    def boom(*args: Any, **kwargs: Any) -> tuple[set[str], set[str]]:
        raise RuntimeError("ownership discovery failed")

    monkeypatch.setattr(
        "fractalpus.autopilot.disk_worktree_watchdog.collect_active_shift_worktree_info",
        boom,
    )

    commands_seen: list[list[str]] = []

    def fake_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        commands_seen.append(cmd_list)
        if cmd_list[:3] == ["git", "worktree", "list"]:
            return _ok(
                "\n".join(
                    [
                        f"worktree {repo}",
                        "HEAD 1111111",
                        "branch refs/heads/main",
                        "",
                        f"worktree {other_wt}",
                        "HEAD 2222222",
                        "branch refs/heads/feat/foo",
                        "",
                    ]
                )
            )
        if cmd_list[:2] == ["git", "status"]:
            return _ok("")
        return _ok()

    daemon = MergeTrainDaemonV2(repo_dir=repo, dry_run=False, runner=fake_runner)
    removed = daemon._cleanup_worktrees_for_branch("feat/foo")

    assert removed == []
    assert not any(c[:3] == ["git", "worktree", "remove"] for c in commands_seen)


def test_b2_09_watchdog_protects_active_branch_outside_slot(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    outside_wt = tmp_path / "outside-docs-wt"
    _make_merged_stale_worktree(repo, outside_wt, branch="docs", age_seconds=3600.0)

    _write_card(
        repo / ".ops" / "shifts" / "active" / "cid-docs.json",
        {
            "conversation_id": "cid-docs",
            "status": "active",
            "branch": "docs",
            "slot": "slot1",
        },
    )

    try:
        watchdog = DiskWorktreeWatchdog(repo, min_age_seconds=0.0)
        records = watchdog.list_worktrees(base_ref="HEAD")
        target = next(r for r in records if Path(r.path).resolve() == outside_wt.resolve())
        assert target.protected_reason == "active_worktree"
    finally:
        if outside_wt.exists():
            _git(repo, "worktree", "remove", "--force", str(outside_wt))
