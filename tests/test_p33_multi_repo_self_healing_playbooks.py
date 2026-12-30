"""Behavioral tests for P33 multi-repo self-healing playbooks and live hub wiring."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.autopilot.multi_repo_hub import (
    MultiRepoAutopilotHub,
    enroll_repo,
    run_hub_fleet_playbooks,
)
from fractalpus.autopilot.multi_repo_playbooks import (
    FleetConcurrencyGovernor,
    converge_repo_upgrade,
    heal_repo_stale_locks,
    recover_repo_ci,
    run_fleet_playbooks,
    triage_repo_prs,
)
from fractalpus.federation_v2.hub import run_federated_fleet_playbooks


def _write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _make_repo(base: Path, name: str) -> Path:
    repo = base / name
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    return repo


def test_triage_repo_prs_categorizes_deterministically(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "repo-pr")
    now = datetime.now(timezone.utc)
    stale_ts = (now - timedelta(hours=72)).isoformat().replace("+00:00", "Z")
    fresh_ts = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")

    _write_json(
        repo / ".ops" / "pr_state.json",
        {
            "prs": [
                {
                    "number": 101,
                    "title": "Merge-ready PR",
                    "checks_status": "success",
                    "mergeable": True,
                    "draft": False,
                    "updated_at": fresh_ts,
                },
                {
                    "number": 102,
                    "title": "Failing CI PR",
                    "checks_status": "failure",
                    "mergeable": True,
                    "draft": False,
                    "updated_at": fresh_ts,
                },
                {
                    "number": 103,
                    "title": "Stale PR",
                    "checks_status": "pending",
                    "mergeable": True,
                    "draft": False,
                    "updated_at": stale_ts,
                },
                {
                    "number": 104,
                    "title": "Draft WIP PR",
                    "checks_status": "pending",
                    "mergeable": True,
                    "draft": True,
                    "updated_at": fresh_ts,
                },
            ]
        },
    )

    result = triage_repo_prs(repo, stale_hours=24.0)
    assert result["playbook"] == "pr_triage"
    assert result["ok"] is True
    assert result["total_prs"] == 4
    assert len(result["merge_ready"]) >= 1
    assert len(result["failing"]) >= 1
    assert len(result["stale"]) >= 1
    assert len(result["draft"]) >= 1
    assert isinstance(result["actions"], list)


def test_recover_repo_ci_distinguishes_transient_and_deterministic(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "repo-ci")
    _write_json(
        repo / ".ops" / "ci_state.json",
        [
            {
                "run_id": "run-503",
                "status": "failure",
                "attempt": 1,
                "error": "HTTP 503 Service Unavailable after timeout",
            },
            {
                "run_id": "run-exhausted",
                "status": "failure",
                "attempt": 3,
                "error": "transient connection reset by peer",
            },
            {
                "run_id": "run-syntax",
                "status": "failure",
                "attempt": 1,
                "error": "SyntaxError: invalid syntax in parser.py",
            },
        ],
    )

    result = recover_repo_ci(repo, max_retry_attempts=3)
    assert result["playbook"] == "ci_recovery"
    assert result["ok"] is True
    assert len(result["transient_failures"]) == 2
    assert len(result["deterministic_failures"]) == 1
    assert len(result["remediation_plan"]) == 1
    assert len(result["escalations"]) >= 1


def test_converge_repo_upgrade_sha256_match_and_rollback(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "repo-upgrade")
    wheel_path = tmp_path / "fractalpus-1.2.3-py3-none-any.whl"
    wheel_bytes = b"fake-wheel-binary-content-for-sha256-verification"
    wheel_path.write_bytes(wheel_bytes)
    real_sha = hashlib.sha256(wheel_bytes).hexdigest()

    _write_json(
        repo / ".ops" / "upgrade_state.json",
        {
            "previous_version": "1.2.2",
            "current_version": "1.2.3",
            "target_version": "1.2.3",
        },
    )

    converged = converge_repo_upgrade(
        repo,
        target_version="1.2.3",
        expected_sha256=real_sha,
        wheel_path=wheel_path,
    )
    assert converged["playbook"] == "upgrade_convergence"
    assert converged["status"] == "converged"
    assert converged["sha256_verified"] is True
    assert converged["actual_sha256"] == real_sha
    assert converged["rollback_safe"] is True

    wrong_sha = "0" * 64
    mismatch = converge_repo_upgrade(
        repo,
        target_version="1.2.3",
        expected_sha256=wrong_sha,
        wheel_path=wheel_path,
    )
    assert mismatch["playbook"] == "upgrade_convergence"
    assert mismatch["status"] == "rollback_required"
    assert mismatch["sha256_verified"] is False
    assert mismatch["rollback_safe"] is True


def test_heal_repo_stale_locks_preserves_live_pid_and_worktrees(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, "repo-locks")
    ops_dir = repo / ".ops"

    dead_lock = _write_json(ops_dir / "stale_worker.pid", {"pid": 999999, "name": "dead"})
    live_lock = _write_json(ops_dir / "live_worker.pid", {"pid": os.getpid(), "name": "live"})

    wt_dir = repo / "worktrees" / "active-wt"
    git_wt_dir = repo / ".git" / "worktrees" / "active-wt"
    wt_dir.mkdir(parents=True, exist_ok=True)
    git_wt_dir.mkdir(parents=True, exist_ok=True)
    (wt_dir / "README.md").write_text("active worktree", encoding="utf-8")

    result = heal_repo_stale_locks(repo, dry_run=False)
    assert result["playbook"] == "stale_lock_healing"
    assert result["ok"] is True
    assert not dead_lock.exists()
    assert live_lock.exists()
    assert wt_dir.is_dir()
    assert git_wt_dir.is_dir()
    assert len(result["preserved_locks"]) >= 1
    assert len(result["preserved_worktrees"]) >= 1


def test_fleet_concurrency_governor_scales_and_backpressures(tmp_path: Path) -> None:
    now = [100.0]

    def clock() -> float:
        return now[0]

    high_headroom = FleetConcurrencyGovernor(
        ram_per_worker_mb=128.0,
        min_free_ram_mb=256.0,
        cpu_high_watermark_pct=85.0,
        ram_probe=lambda: 8192.0,
        cpu_probe=lambda: 15.0,
        clock=clock,
    )
    assert high_headroom.compute_concurrency(12) == 12
    assert high_headroom.compute_concurrency(0) == 0

    low_ram = FleetConcurrencyGovernor(
        ram_per_worker_mb=128.0,
        min_free_ram_mb=256.0,
        cpu_high_watermark_pct=85.0,
        ram_probe=lambda: 128.0,
        cpu_probe=lambda: 10.0,
        clock=clock,
    )
    assert low_ram.compute_concurrency(6) == 1

    high_cpu = FleetConcurrencyGovernor(
        ram_per_worker_mb=128.0,
        min_free_ram_mb=256.0,
        cpu_high_watermark_pct=85.0,
        ram_probe=lambda: 8192.0,
        cpu_probe=lambda: 95.0,
        clock=clock,
    )
    assert high_cpu.compute_concurrency(6) == 1

    high_headroom.record_rate_limit(1.5)
    assert high_headroom.retry_after_remaining() > 0.0

    slept: list[float] = []
    repos = [_make_repo(tmp_path, f"fleet-r{i}") for i in range(3)]
    report = run_fleet_playbooks(
        repos,
        playbooks=("stale_lock_healing",),
        dry_run=True,
        governor=high_headroom,
        sleep_fn=lambda s: slept.append(float(s)),
    )
    assert report["ok"] is True
    assert report["repo_count"] == 3
    assert report["rate_limit_wait_sec"] > 0.0
    assert len(slept) == 1
    assert slept[0] > 0.0
    assert len(report["results"]) == 3


def test_live_runtime_seam_hub_and_federation_dispatch(tmp_path: Path) -> None:
    hub_dir = tmp_path / "autopilot-hub"
    fed_hub_dir = tmp_path / "federation-hub"
    repo_a = _make_repo(tmp_path, "enrolled-a")
    repo_b = _make_repo(tmp_path, "enrolled-b")

    enroll_repo(repo_a, hub_dir=hub_dir, dry_run=True)
    enroll_repo(repo_b, hub_dir=hub_dir, dry_run=True)

    hub = MultiRepoAutopilotHub(hub_dir=hub_dir)
    pass_report = hub.run_fleet_playbooks_pass(
        playbooks=("pr_triage", "stale_lock_healing"),
        dry_run=True,
        federation_hub_dir=fed_hub_dir,
        airgap=True,
    )
    assert pass_report["ok"] is True
    assert pass_report["repo_count"] == 2
    assert len(pass_report["results"]) == 2
    assert isinstance(pass_report["federation_hub"], dict)

    module_report = run_hub_fleet_playbooks(
        hub_dir=hub_dir,
        playbooks=("ci_recovery",),
        dry_run=True,
        federation_hub_dir=fed_hub_dir,
        airgap=True,
    )
    assert module_report["ok"] is True
    assert module_report["repo_count"] == 2

    fed_report = run_federated_fleet_playbooks(
        [repo_a, repo_b],
        playbooks=("stale_lock_healing",),
        dry_run=True,
        hub_dir=fed_hub_dir,
        airgap=True,
    )
    assert fed_report["ok"] is True
    assert fed_report["repo_count"] == 2
    assert isinstance(fed_report["federation_hub"], dict)
