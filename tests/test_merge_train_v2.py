"""Real behavioral tests for Merge-Train v2 daemon and Never-Freeze Branch-Cut Releases."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
from typing import Any, Sequence

import pytest

from fractalpus.autopilot import (
    MergeTrainDaemonV2,
    NeverFreezeBranchCutRelease,
    evaluate_pr_eligibility,
    extract_linked_issues,
    match_worktree_for_branch,
    normalize_release_version,
    order_disjoint_prs,
)
from fractalpus.commands import autopilot_cmd


def _make_pr(
    number: int,
    *,
    is_draft: bool = False,
    mergeable: str = "MERGEABLE",
    merge_state: str = "CLEAN",
    checks: list[dict[str, Any]] | None = None,
    files: list[str] | None = None,
    head_ref: str | None = None,
    head_sha: str | None = None,
    created_at: str = "2026-12-25T10:00:00Z",
    body: str = "",
) -> dict[str, Any]:
    return {
        "number": number,
        "title": f"PR #{number}",
        "isDraft": is_draft,
        "mergeable": mergeable,
        "mergeStateStatus": merge_state,
        "statusCheckRollup": checks
        if checks is not None
        else [{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        "headRefName": head_ref or f"feat/pr-{number}",
        "headRefOid": f"{number:040x}" if head_sha is None else head_sha,
        "files": [{"path": p} for p in (files or [f"src/mod_{number}.py"])],
        "createdAt": created_at,
        "body": body,
    }


def _ok(stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr=stderr)


def test_pr_eligibility_filters_green_draft_conflict_pending_failed_and_safety_rails() -> None:
    green_clean = evaluate_pr_eligibility(_make_pr(1, merge_state="CLEAN"))
    assert green_clean.eligible is True
    assert green_clean.escalate is False

    green_hooks = evaluate_pr_eligibility(
        _make_pr(
            2,
            merge_state="HAS_HOOKS",
            checks=[
                {"name": "unit", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"name": "optional", "status": "COMPLETED", "conclusion": "SKIPPED"},
            ],
        )
    )
    assert green_hooks.eligible is True

    draft = evaluate_pr_eligibility(_make_pr(3, is_draft=True))
    assert draft.eligible is False
    assert draft.reason == "draft"
    assert draft.escalate is False

    conflict = evaluate_pr_eligibility(_make_pr(4, mergeable="CONFLICTING", merge_state="DIRTY"))
    assert conflict.eligible is False
    assert conflict.reason == "merge_conflict"
    assert conflict.escalate is True

    pending = evaluate_pr_eligibility(
        _make_pr(5, checks=[{"name": "ci", "status": "IN_PROGRESS", "conclusion": ""}])
    )
    assert pending.eligible is False
    assert pending.reason.startswith("checks_pending:")
    assert pending.escalate is False

    failed = evaluate_pr_eligibility(
        _make_pr(6, checks=[{"name": "ci", "status": "COMPLETED", "conclusion": "FAILURE"}])
    )
    assert failed.eligible is False
    assert failed.reason.startswith("checks_failed:")
    assert failed.escalate is True

    secret_pr = evaluate_pr_eligibility(_make_pr(7, files=[".env.production"]))
    assert secret_pr.eligible is False
    assert secret_pr.reason == "safety_rail_violation"
    assert secret_pr.escalate is True

    capture_pr = evaluate_pr_eligibility(_make_pr(8, files=["docs/demo.cul-capture.png"]))
    assert capture_pr.eligible is False
    assert capture_pr.reason == "safety_rail_violation"
    assert capture_pr.escalate is True

    hygiene_fail = evaluate_pr_eligibility(
        _make_pr(
            9,
            checks=[{"name": "anti_theater_guard", "status": "COMPLETED", "conclusion": "FAILURE"}],
        )
    )
    assert hygiene_fail.eligible is False
    assert hygiene_fail.reason == "safety_rail_violation"
    assert hygiene_fail.escalate is True


def test_order_disjoint_prs_prioritizes_oldest_and_defers_overlap() -> None:
    pr_newer = evaluate_pr_eligibility(
        _make_pr(20, files=["a.py", "b.py"], created_at="2026-12-25T11:00:00Z")
    )
    pr_oldest = evaluate_pr_eligibility(
        _make_pr(10, files=["a.py"], created_at="2026-12-25T09:00:00Z")
    )
    pr_disjoint = evaluate_pr_eligibility(
        _make_pr(15, files=["c.py"], created_at="2026-12-25T10:00:00Z")
    )

    selected, deferred = order_disjoint_prs([pr_newer, pr_oldest, pr_disjoint])
    assert [p.pr_number for p in selected] == [10, 15]
    assert len(deferred) == 1
    assert deferred[0][0].pr_number == 20
    assert deferred[0][1] == ["a.py"]


def test_match_worktree_for_branch_excludes_repo_root(tmp_path: Path) -> None:
    main_root = tmp_path / "repo"
    wt_a = tmp_path / "wt-a"
    wt_b = tmp_path / "wt-b"
    porcelain = "\n".join(
        [
            f"worktree {main_root}",
            "HEAD 1111111",
            "branch refs/heads/feat/target",
            "",
            f"worktree {wt_a}",
            "HEAD 2222222",
            "branch refs/heads/feat/target",
            "",
            f"worktree {wt_b}",
            "HEAD 3333333",
            "branch refs/heads/feat/other",
            "",
        ]
    )
    matched = match_worktree_for_branch(porcelain, "feat/target", repo_root=main_root)
    assert matched == [wt_a]


def test_merge_train_daemon_executes_merge_cleanup_issue_close_and_receipts(tmp_path: Path) -> None:
    wt_to_remove = tmp_path / "wt-pr-101"
    prs = [
        _make_pr(101, files=["alpha.py"], head_ref="feat/alpha", body="Closes #2122"),
        _make_pr(102, files=["beta.py"], mergeable="CONFLICTING", merge_state="DIRTY"),
    ]
    commands_seen: list[list[str]] = []

    def fake_runner(cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        commands_seen.append(cmd_list)
        if cmd_list[:3] == ["gh", "pr", "list"]:
            return _ok(json.dumps(prs))
        if cmd_list[:3] == ["gh", "pr", "view"]:
            target_num = int(cmd_list[3])
            matched = next((p for p in prs if int(p["number"]) == target_num), prs[0])
            return _ok(json.dumps(matched))
        if cmd_list[:3] == ["git", "worktree", "list"]:
            return _ok(f"worktree {wt_to_remove}\nHEAD abc\nbranch refs/heads/feat/alpha\n")
        if cmd_list[:3] == ["gh", "issue", "view"]:
            return _ok(json.dumps({"state": "OPEN"}))
        return _ok()

    daemon = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=False, runner=fake_runner)
    res = daemon.run_once()

    assert res.scanned_count == 2
    assert res.merged_prs == [101]
    assert res.worktrees_removed == [str(wt_to_remove)]
    assert res.issues_closed == [2122]
    assert len(res.escalations) == 1
    assert res.escalations[0]["pr_number"] == 102
    assert res.escalations[0]["reason"] == "merge_conflict"

    assert [
        "gh",
        "pr",
        "merge",
        "101",
        "--squash",
        "--delete-branch",
        "--match-head-commit",
        f"{101:040x}",
    ] in commands_seen
    assert ["git", "pull", "--ff-only", "origin", "main"] in commands_seen
    assert ["git", "worktree", "remove", str(wt_to_remove)] in commands_seen
    assert ["gh", "issue", "close", "2122"] in commands_seen

    audit_lines = (tmp_path / ".ops" / "autopilot" / "merge_train_v2.jsonl").read_text(encoding="utf-8").splitlines()
    esc_lines = (tmp_path / ".ops" / "autopilot" / "escalations.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(audit_lines) == 1
    assert len(esc_lines) == 1
    assert json.loads(audit_lines[0])["merged_prs"] == [101]
    assert json.loads(esc_lines[0])["pr_number"] == 102


def test_merge_train_daemon_dry_run_does_not_mutate(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir()
    (tmp_path / ".ops" / "fractalpus.json").write_text(
        json.dumps({"merge_train": {"high_risk_globs": ["src/**"]}}), encoding="utf-8"
    )
    prs = [
        _make_pr(201, files=["src/gamma.py", "README.md"]),
        _make_pr(202, files=["src/gamma.py", "src/deferred.py"]),
    ]
    commands_seen: list[list[str]] = []

    def fake_runner(cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        commands_seen.append(cmd_list)
        if cmd_list[:3] == ["gh", "pr", "list"]:
            return _ok(json.dumps(prs))
        return _ok()

    daemon = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=True, runner=fake_runner)
    res = daemon.run_once()

    assert res.dry_run is True
    assert res.planned_prs == [201]
    assert res.high_risk_files == ["src/gamma.py"]
    assert res.merged_prs == []
    assert all(c[:3] != ["gh", "pr", "merge"] for c in commands_seen)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_never_freeze_branch_cut_release_real_git_repo_does_not_block_main(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test Bot")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")

    wt_base = tmp_path / "release-wts"
    engine = NeverFreezeBranchCutRelease(repo_dir=repo)

    # 1. Dry-run creates no branch or worktree
    dry = engine.execute("v9.9.9", dry_run=True, push=False, worktree_base=wt_base)
    assert dry.dry_run is True
    assert dry.branch_name == "release/v9.9.9"
    assert not Path(dry.worktree_path).exists()

    # 2. Real branch-cut creates isolated worktree + annotated tag without freezing main
    live = engine.execute("v9.9.9", dry_run=False, push=False, worktree_base=wt_base)
    assert live.errors == []
    assert live.tag_created is True
    assert Path(live.worktree_path).is_dir()
    assert _git(repo, "tag", "-l", "v9.9.9") == "v9.9.9"

    # 3. Prove main remains completely unlocked and accepts new commits concurrently!
    (repo / "main_feature.txt").write_text("merged during release\n", encoding="utf-8")
    _git(repo, "add", "main_feature.txt")
    _git(repo, "commit", "-m", "feat: merge to main while release branch is active")
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert not (Path(live.worktree_path) / "main_feature.txt").exists()

    # Clean up worktree via git worktree remove
    _git(repo, "worktree", "remove", "--force", live.worktree_path)


def test_autopilot_cli_cell_registers_subcommands(tmp_path: Path) -> None:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    autopilot_cmd.register_parser(subparsers)

    args_rel = parser.parse_args(
        ["autopilot", "release-cut", "--version", "v9.9.9", "--dry-run", "--repo", str(tmp_path), "--json"]
    )
    assert args_rel.func is autopilot_cmd.cmd_autopilot
    assert args_rel.autopilot_func is autopilot_cmd.cmd_autopilot_release_cut
    assert normalize_release_version("9.9.9") == ("v9.9.9", "9.9.9")
    assert extract_linked_issues("Closes #2122 and fixes #2119") == [2122, 2119]
    with pytest.raises(ValueError):
        normalize_release_version("not-a-semver")


def test_pr_eval_worktree_teardown_retries_transient_lock_and_prunes_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr("fractalpus.autopilot.merge_train_v2.time.sleep", lambda _s: None)

    # Case 1: Transient Windows lock fails twice then succeeds on 3rd attempt (no prune needed)
    calls_retry: list[list[str]] = []
    rm_attempts = 0
    last_wt_retry = ""

    def runner_transient(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        nonlocal rm_attempts, last_wt_retry
        cmd_list = list(cmd)
        calls_retry.append(cmd_list)
        if cmd_list[:3] == ["git", "worktree", "add"]:
            last_wt_retry = cmd_list[4]
            Path(last_wt_retry).mkdir(parents=True, exist_ok=True)
            return _ok()
        if cmd_list[:3] == ["git", "worktree", "list"]:
            return _ok(f"worktree {last_wt_retry}\nHEAD abc1234\ndetached\n")
        if cmd_list[:3] == ["git", "worktree", "remove"]:
            rm_attempts += 1
            if rm_attempts < 3:
                return subprocess.CompletedProcess(
                    args=cmd_list, returncode=1, stdout="", stderr="Permission denied"
                )
            return _ok()
        return _ok()

    daemon_retry = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=False, runner=runner_transient)
    ev = evaluate_pr_eligibility({**_make_pr(3691), "headRefOid": "abc1234"})
    assert daemon_retry._evaluate_pr_in_isolated_worktree(ev, eval_fn=lambda p: p.exists()) is True
    assert rm_attempts == 3
    assert not any(c[:3] == ["git", "worktree", "prune"] for c in calls_retry)

    # Case 2: All 3 remove attempts fail on a registered worktree -> fail closed (no rmtree, no prune)
    calls_fallback: list[list[str]] = []
    last_wt_fail = ""

    def runner_persistent_fail(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        nonlocal last_wt_fail
        cmd_list = list(cmd)
        calls_fallback.append(cmd_list)
        if cmd_list[:3] == ["git", "worktree", "add"]:
            last_wt_fail = cmd_list[4]
            Path(last_wt_fail).mkdir(parents=True, exist_ok=True)
            return _ok()
        if cmd_list[:3] == ["git", "worktree", "list"]:
            return _ok(f"worktree {last_wt_fail}\nHEAD abc1234\ndetached\n")
        if cmd_list[:3] == ["git", "worktree", "remove"]:
            return subprocess.CompletedProcess(
                args=cmd_list, returncode=1, stdout="", stderr="Device or resource busy"
            )
        return _ok()

    daemon_fallback = MergeTrainDaemonV2(
        repo_dir=tmp_path, dry_run=False, runner=runner_persistent_fail
    )
    assert daemon_fallback._evaluate_pr_in_isolated_worktree(ev, eval_fn=lambda p: p.exists()) is True
    remove_cmds = [c for c in calls_fallback if c[:3] == ["git", "worktree", "remove"]]
    prune_cmds = [c for c in calls_fallback if c[:3] == ["git", "worktree", "prune"]]
    assert len(remove_cmds) == 3
    assert len(prune_cmds) == 0
    assert Path(last_wt_fail).exists()


def test_reap_stale_pr_eval_worktrees_cleans_closed_and_expired_without_touching_active_or_main(
    tmp_path: Path,
) -> None:
    import os
    import time

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test Bot")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    head_sha = _git(repo, "rev-parse", "HEAD")

    # External worktree outside pr_eval_worktrees must never be touched
    external_wt = tmp_path / "external-wt"
    _git(repo, "worktree", "add", "--detach", str(external_wt), head_sha)

    wt_parent = repo / ".ops" / "autopilot" / "pr_eval_worktrees"
    wt_parent.mkdir(parents=True, exist_ok=True)

    closed_wt = wt_parent / "pr-3630-closed"
    expired_wt = wt_parent / "pr-3700-expired"
    active_wt = wt_parent / "pr-3700-active"
    for wt in (closed_wt, expired_wt, active_wt):
        _git(repo, "worktree", "add", "--detach", str(wt), head_sha)

    # Age expired_wt past TTL
    old_ts = time.time() - 7200.0
    os.utime(expired_wt, (old_ts, old_ts))

    daemon = MergeTrainDaemonV2(repo_dir=repo, dry_run=False)
    reaped = daemon._reap_stale_pr_eval_worktrees(open_pr_numbers={3700}, max_age_seconds=1800.0)

    reaped_resolved = {Path(p).resolve() for p in reaped}
    assert closed_wt.resolve() in reaped_resolved
    assert expired_wt.resolve() in reaped_resolved
    assert active_wt.resolve() not in reaped_resolved
    assert external_wt.resolve() not in reaped_resolved

    assert not closed_wt.exists()
    assert not expired_wt.exists()
    assert active_wt.exists()
    assert external_wt.exists()

    porcelain = _git(repo, "worktree", "list", "--porcelain")
    assert "pr-3630-closed" not in porcelain
    assert "pr-3700-expired" not in porcelain
    assert "pr-3700-active" in porcelain
    assert "external-wt" in porcelain

    # Clean up remaining test worktrees
    _git(repo, "worktree", "remove", "--force", str(active_wt))
    _git(repo, "worktree", "remove", "--force", str(external_wt))

