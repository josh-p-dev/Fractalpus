"""Real behavioral tests for #4545: fail-closed zero-CI-checks guard, @cos yielding,
GPU-safe eval subprocesses, autopilot presets, resilient Windows worktree cleanup,
and bus-protected worktree pruning.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import os
from pathlib import Path
import subprocess
from typing import Any

from fractalpus.autopilot.daemon_supervisor import (
    AUTOPILOT_PRESETS,
    AutopilotDaemonSupervisor,
    resolve_preset_subsystems,
)
from fractalpus.autopilot.merge_train_v2 import (
    WINDOWS_WORKTREE_REMOVE_TIMEOUT_S,
    MergeTrainDaemonV2,
    build_eval_subprocess_env,
    detect_active_cos_agent,
    evaluate_pr_eligibility,
)
from fractalpus.bus.worktrees import audit_worktrees
from fractalpus.commands import autopilot_cmd
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _make_pr(
    number: int,
    *,
    head_sha: str = "a" * 40,
    checks: list[dict[str, Any]] | None = None,
    files: list[str] | None = None,
    head_ref: str | None = None,
    reviews: list[dict[str, Any]] | None = None,
    comments: list[dict[str, Any]] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    pr: dict[str, Any] = {
        "number": number,
        "title": f"PR #{number}",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [] if checks is None else checks,
        "headRefName": head_ref or f"feat/pr-{number}",
        "headRefOid": head_sha,
        "files": [{"path": p} for p in (files or [f"src/mod_{number}.py"])],
        "createdAt": "2026-12-29T10:00:00Z",
        "body": "",
        "reviews": reviews or [],
        "comments": comments or [],
    }
    if extra:
        pr.update(extra)
    return pr


def _ok(stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr=stderr)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}"
    return proc


def _init_temp_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("initial\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return repo


# ---------------------------------------------------------------------------
# Test 1: PR with 0 CI checks and no matching HEAD SHA receipt -> BLOCKED
# ---------------------------------------------------------------------------
def test_zero_ci_checks_without_receipt_is_blocked(tmp_path: Path) -> None:
    pr_empty = _make_pr(4501, checks=[])
    ev_empty = evaluate_pr_eligibility(pr_empty, repo_dir=tmp_path)
    assert ev_empty.eligible is False
    assert ev_empty.reason == "zero_required_checks_unverified"
    assert ev_empty.escalate is True

    # All-SKIPPED / NEUTRAL checks must also fail closed as zero executed checks
    pr_skipped = _make_pr(
        4502,
        checks=[
            {"name": "docs-only", "status": "COMPLETED", "conclusion": "SKIPPED"},
            {"name": "optional", "status": "COMPLETED", "conclusion": "NEUTRAL"},
        ],
    )
    ev_skipped = evaluate_pr_eligibility(pr_skipped, repo_dir=tmp_path)
    assert ev_skipped.eligible is False
    assert ev_skipped.reason == "zero_required_checks_unverified"
    assert ev_skipped.escalate is True

    # End-to-end daemon run_once blocks merge and records escalation
    commands_seen: list[list[str]] = []

    def fake_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        commands_seen.append(cmd_list)
        if cmd_list[:3] == ["gh", "pr", "list"]:
            return _ok(json.dumps([pr_empty]))
        return _ok()

    daemon = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=False, runner=fake_runner, emit_comms=False)
    cycle = daemon.run_once()
    assert cycle.merged_prs == []
    assert any(s["reason"] == "zero_required_checks_unverified" for s in cycle.skipped_prs)
    assert all(c[:3] != ["gh", "pr", "merge"] for c in commands_seen)


# ---------------------------------------------------------------------------
# Test 2: PR with 0 CI checks + valid exact-SHA receipt -> ALLOWED; stale SHA -> BLOCKED
# ---------------------------------------------------------------------------
def test_zero_ci_checks_exact_head_sha_receipt_allowed_and_stale_sha_blocked(tmp_path: Path) -> None:
    head_sha = "1234567890abcdef1234567890abcdef12345678"
    stale_sha = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef"

    # 2a. On-disk local verification receipt + peer-review ledger matching exact HEAD SHA
    local_dir = tmp_path / ".ops" / "local_verify_receipts"
    local_dir.mkdir(parents=True)
    (local_dir / "pr-4510.json").write_text(
        json.dumps({"pr_number": 4510, "head_sha": head_sha, "status": "passed"}),
        encoding="utf-8",
    )
    (tmp_path / ".ops" / "peer_review_ledger.jsonl").write_text(
        json.dumps({"pr_number": 4510, "head_sha": head_sha, "verdict": "pass"}) + "\n",
        encoding="utf-8",
    )

    pr_exact = _make_pr(4510, head_sha=head_sha, checks=[])
    ev_exact = evaluate_pr_eligibility(pr_exact, repo_dir=tmp_path)
    assert ev_exact.eligible is True
    assert ev_exact.reason == "eligible_local_verified_receipt"

    # 2b. Newer HEAD SHA (stale receipts on disk) -> BLOCKED
    pr_stale = _make_pr(4510, head_sha=stale_sha, checks=[])
    ev_stale = evaluate_pr_eligibility(pr_stale, repo_dir=tmp_path)
    assert ev_stale.eligible is False
    assert ev_stale.reason == "zero_required_checks_unverified"

    # 2c. Inline receipt with local_verified ONLY (missing peer review) -> BLOCKED
    pr_no_peer = _make_pr(
        4511,
        head_sha=head_sha,
        checks=[],
        extra={"local_verification_receipt": {"head_sha": head_sha, "passed": True}},
    )
    ev_no_peer = evaluate_pr_eligibility(pr_no_peer, repo_dir=tmp_path)
    assert ev_no_peer.eligible is False
    assert ev_no_peer.reason == "zero_required_checks_unverified"

    # 2d. Inline combined receipt matching exact HEAD SHA -> ALLOWED
    pr_combined = _make_pr(
        4512,
        head_sha=head_sha,
        checks=[],
        extra={
            "local_verification_receipt": {
                "head_sha": head_sha,
                "local_verified": True,
                "peer_review_passed": True,
            }
        },
    )
    ev_combined = evaluate_pr_eligibility(pr_combined, repo_dir=tmp_path)
    assert ev_combined.eligible is True


# ---------------------------------------------------------------------------
# Test 3: Active @cos-1 / chief_of_staff in bus directory -> merge_train_v2 YIELDS
# ---------------------------------------------------------------------------
def test_active_cos_in_bus_directory_causes_merge_train_to_yield(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "bus_directory.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "entries": {
                    "@cos-1": {
                        "role_key": "@cos-1",
                        "conversation_id": "cos-live-cid-001",
                        "slot": "l1_cos_merge_train",
                        "role": "chief_of_staff",
                        "level": "L1",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    active_cos = detect_active_cos_agent(tmp_path)
    assert active_cos is not None
    assert active_cos["role_key"] == "@cos-1"
    assert active_cos["conversation_id"] == "cos-live-cid-001"

    commands_seen: list[list[str]] = []

    def fake_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        commands_seen.append(cmd_list)
        if cmd_list[:3] == ["gh", "pr", "list"]:
            return _ok(
                json.dumps(
                    [
                        _make_pr(
                            4520,
                            checks=[{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}],
                        )
                    ]
                )
            )
        return _ok()

    daemon = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=False, runner=fake_runner, emit_comms=False)
    cycle = daemon.run_once()
    assert cycle.status == "yielded_to_cos"
    assert cycle.yielded_to_cos is not None
    assert cycle.yielded_to_cos["role_key"] == "@cos-1"
    assert cycle.merged_prs == []
    assert cycle.scanned_count == 0
    assert commands_seen == []
    assert not (tmp_path / ".ops" / "autopilot" / "pr_eval_worktrees").exists()

    # Explicit override --force-merge-train proceeds past @cos yielding
    forced = MergeTrainDaemonV2(
        repo_dir=tmp_path,
        dry_run=True,
        runner=fake_runner,
        emit_comms=False,
        force_merge_train=True,
    )
    forced_cycle = forced.run_once()
    assert forced_cycle.status == "completed"
    assert forced_cycle.yielded_to_cos is None
    assert forced_cycle.planned_prs == [4520]


# ---------------------------------------------------------------------------
# Test 4: Eval subprocess env defaults CUDA_VISIBLE_DEVICES="" unless config opts in
# ---------------------------------------------------------------------------
def test_eval_subprocess_env_hides_gpu_by_default_and_honors_config_opt_in(tmp_path: Path) -> None:
    base_env = {"PATH": os.environ.get("PATH", ""), "CUDA_VISIBLE_DEVICES": "0,1", "HIP_VISIBLE_DEVICES": "0"}

    # Default (no config): GPU is masked out
    env_default = build_eval_subprocess_env(tmp_path, base_env)
    assert env_default["CUDA_VISIBLE_DEVICES"] == ""
    assert env_default["HIP_VISIBLE_DEVICES"] == ""

    # Explicit config opt-in: autopilot.allow_gpu_in_eval_worktrees = true
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"autopilot": {"allow_gpu_in_eval_worktrees": True}}),
        encoding="utf-8",
    )
    env_opt_in = build_eval_subprocess_env(tmp_path, base_env)
    assert env_opt_in["CUDA_VISIBLE_DEVICES"] == "0,1"
    assert env_opt_in["HIP_VISIBLE_DEVICES"] == "0"


# ---------------------------------------------------------------------------
# Test 5: autopilot start --preset watchdog selects heartbeat,cerebellum cleanly
# ---------------------------------------------------------------------------
def test_autopilot_start_preset_watchdog_safe_full(tmp_path: Path, capsys: Any) -> None:
    assert AUTOPILOT_PRESETS["watchdog"] == ("heartbeat", "cerebellum")
    assert AUTOPILOT_PRESETS["safe"] == ("heartbeat", "cerebellum", "merge_train")
    assert AUTOPILOT_PRESETS["full"] is None

    assert resolve_preset_subsystems("watchdog") == ["heartbeat", "cerebellum"]
    assert resolve_preset_subsystems("safe") == ["heartbeat", "cerebellum", "merge_train"]
    assert resolve_preset_subsystems("full") is None

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    autopilot_cmd.register_parser(sub)

    args = parser.parse_args(
        [
            "autopilot",
            "start",
            "--foreground",
            "--dry-run",
            "--max-ticks",
            "1",
            "--preset",
            "watchdog",
            "--repo",
            str(tmp_path),
            "--json",
        ]
    )
    rc = autopilot_cmd.cmd_autopilot_start(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["preset"] == "watchdog"
    assert payload["active_subsystems"] == ["heartbeat", "cerebellum"]

    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=resolve_preset_subsystems("safe"),
    )
    assert sup.active_subsystems == ("heartbeat", "cerebellum", "merge_train")


# ---------------------------------------------------------------------------
# Test 6: Resilient Windows worktree cleanup uses 60s timeout + bounded retry
# ---------------------------------------------------------------------------
def test_pr_eval_worktree_remove_uses_60s_timeout_and_retries_on_timeout(tmp_path: Path) -> None:
    wt_dir = tmp_path / ".ops" / "autopilot" / "pr_eval_worktrees" / "pr-4530-temp"
    wt_dir.mkdir(parents=True)
    timeouts_seen: list[float] = []
    attempts = {"count": 0}

    def flaky_runner(
        cmd: Sequence[str], *, cwd: Path | str | None = None, timeout: float = 60.0
    ) -> subprocess.CompletedProcess[str]:
        cmd_list = list(cmd)
        if cmd_list[:3] == ["git", "worktree", "remove"]:
            timeouts_seen.append(timeout)
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise subprocess.TimeoutExpired(cmd=cmd_list, timeout=timeout)
            return _ok()
        return _ok()

    daemon = MergeTrainDaemonV2(repo_dir=tmp_path, dry_run=False, runner=flaky_runner, emit_comms=False)
    removed = daemon._remove_pr_eval_worktree(wt_dir, retry_delay_s=0.0)
    assert removed is True
    assert attempts["count"] == 2
    assert all(t >= WINDOWS_WORKTREE_REMOVE_TIMEOUT_S for t in timeouts_seen)
    assert WINDOWS_WORKTREE_REMOVE_TIMEOUT_S >= 60.0


# ---------------------------------------------------------------------------
# Test 7: Bus-protected audit_worktrees never prunes active shift-card or locked worktrees
# ---------------------------------------------------------------------------
def test_bus_audit_worktrees_protects_active_shift_card_and_locked_worktrees(tmp_path: Path) -> None:
    repo = _init_temp_git_repo(tmp_path)
    wt_active = tmp_path / "wt-active-agent"
    wt_locked = tmp_path / "wt-locked-agent"
    _git(repo, "worktree", "add", "-b", "feat/active-agent", str(wt_active), "main")
    _git(repo, "worktree", "add", "-b", "feat/locked-agent", str(wt_locked), "main")
    _git(repo, "worktree", "lock", str(wt_locked), "--reason", "active work")

    # Write an active non-retired shift card referencing wt_active
    shifts_dir = repo / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)
    (shifts_dir / "active-agent.json").write_text(
        json.dumps(
            {
                "conversation_id": "agent-cid-999",
                "status": "active",
                "worktree_path": str(wt_active),
                "branch": "feat/active-agent",
            }
        ),
        encoding="utf-8",
    )

    # Even with an empty manifest (which doesn't mention wt_active or wt_locked),
    # audit_worktrees --apply --prune must protect both!
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps({"children": []}), encoding="utf-8")

    report, rc = audit_worktrees(
        repo_root=repo,
        apply=True,
        prune=True,
        manifest=str(manifest_path),
    )
    assert rc == 0
    assert wt_active.exists()
    assert wt_locked.exists()
    assert report["removed"] == []
    active_paths = {os.path.normcase(os.path.realpath(w["path"])) for w in report["active"]}
    protected_paths = {os.path.normcase(os.path.realpath(w["path"])) for w in report["protected"]}
    assert os.path.normcase(os.path.realpath(str(wt_active))) in active_paths
    assert os.path.normcase(os.path.realpath(str(wt_locked))) in protected_paths
