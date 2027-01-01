"""Behavioral tests for AA-2 Consumer Live Convergence & Dry-Run Diff Gate."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from fractalpus.commands import auto_upgrade_cmd
from fractalpus.upgrade_cells.consumer_live_convergence_gate import (
    DEFAULT_CRITICAL_THRESHOLD,
    DEFAULT_WARN_THRESHOLD,
    ROLLBACK_RECEIPT_SCHEMA_VERSION,
    SCHEMA_VERSION,
    check_lockfile_parity,
    compute_fleet_dry_run_diff,
    evaluate_context_thresholds,
    run_consumer_live_convergence_gate,
)


def _make_repo_with_lock(root: Path, name: str, content: bytes = b"lock-v1\n") -> tuple[Path, str]:
    repo = root / name
    lock_dir = repo / ".ops"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_file = lock_dir / "upgrade.lock.json"
    lock_file.write_bytes(content)
    return repo, hashlib.sha256(content).hexdigest()


def test_clean_dry_run_diff_and_convergence_pass(tmp_path: Path) -> None:
    repo_a, sha = _make_repo_with_lock(tmp_path, "consumer-a")
    repo_b, _ = _make_repo_with_lock(tmp_path, "consumer-b")

    th_ok = evaluate_context_thresholds(0.50)
    assert th_ok["status"] == "ok" and not th_ok["warn_75"] and not th_ok["critical_85"]

    th_warn = evaluate_context_thresholds(DEFAULT_WARN_THRESHOLD)
    assert th_warn["status"] == "warn" and th_warn["warn_75"] and not th_warn["critical_85"]

    th_crit = evaluate_context_thresholds(DEFAULT_CRITICAL_THRESHOLD)
    assert th_crit["status"] == "critical" and th_crit["critical_85"] and th_crit["blocked"]

    dry_res = run_consumer_live_convergence_gate(
        "v5.21.43",
        [repo_a, repo_b],
        dry_run=True,
        expected_lockfile_sha256=sha,
        context_used_ratios={str(repo_a): 0.76, str(repo_b): 0.40},
    )
    assert dry_res["schema_version"] == SCHEMA_VERSION
    assert dry_res["ok"] is True
    assert dry_res["status"] == "dry_run_ok"
    assert dry_res["applied_repos"] == []
    assert dry_res["dry_run_diff"]["warn_repos"] == [str(repo_a)]

    applied: list[str] = []
    live_res = run_consumer_live_convergence_gate(
        "v5.21.43",
        [repo_a, repo_b],
        dry_run=False,
        expected_lockfile_sha256=sha,
        apply_step=lambda p, v: applied.append(f"{p.name}:{v}") or {"ok": True},
    )
    assert live_res["ok"] is True
    assert live_res["status"] == "converged"
    assert live_res["rollback_triggered"] is False
    assert live_res["rollback_receipt"] is None
    assert applied == ["consumer-a:5.21.43", "consumer-b:5.21.43"]


def test_lockfile_mismatch_and_critical_breach_fail_closed(tmp_path: Path) -> None:
    repo_a, sha = _make_repo_with_lock(tmp_path, "consumer-a", b"good\n")
    repo_b, _ = _make_repo_with_lock(tmp_path, "consumer-b", b"drifted\n")

    mismatch = check_lockfile_parity(repo_b / ".ops" / "upgrade.lock.json", sha)
    assert mismatch["ok"] is False

    dry_blocked = compute_fleet_dry_run_diff(
        [repo_a, repo_b],
        target_version="5.21.43",
        expected_lockfile_sha256=sha,
        context_used_ratios={str(repo_a): 0.86},
    )
    assert dry_blocked["ok"] is False
    assert dry_blocked["status"] == "dry_run_blocked"
    assert str(repo_a) in dry_blocked["blocked_repos"]
    assert str(repo_b) in dry_blocked["blocked_repos"]

    called = False

    def _never_apply(repo: Path, version: str) -> dict[str, bool]:
        nonlocal called
        called = True
        return {"ok": True}

    live_blocked = run_consumer_live_convergence_gate(
        "5.21.43",
        [repo_a, repo_b],
        dry_run=False,
        expected_lockfile_sha256=sha,
        context_used_ratios={str(repo_a): 0.90},
        apply_step=_never_apply,
    )
    assert live_blocked["ok"] is False
    assert live_blocked["status"] == "blocked_precondition"
    assert live_blocked["rollback_triggered"] is False
    assert called is False


def test_partial_failure_triggers_lifo_atomic_rollback(tmp_path: Path) -> None:
    repo_1, sha = _make_repo_with_lock(tmp_path, "repo-1")
    repo_2, _ = _make_repo_with_lock(tmp_path, "repo-2")
    receipt_path = tmp_path / "receipts" / "rollback.json"

    state: dict[str, str] = {str(repo_1): "old", str(repo_2): "old"}
    rollback_order: list[str] = []

    def _apply(repo: Path, version: str) -> dict[str, object]:
        if repo == repo_2:
            raise RuntimeError("boom on repo-2")
        state[str(repo)] = version
        return {"ok": True}

    def _rollback(repo: Path, version: str) -> dict[str, object]:
        rollback_order.append(str(repo))
        state[str(repo)] = "old"
        return {"ok": True}

    res = run_consumer_live_convergence_gate(
        "5.21.43",
        [repo_1, repo_2],
        dry_run=False,
        expected_lockfile_sha256=sha,
        apply_step=_apply,
        rollback_step=_rollback,
        rollback_receipt_path=receipt_path,
    )
    assert res["ok"] is False
    assert res["rollback_triggered"] is True
    assert res["atomic"] is True
    assert res["status"] == "rolled_back"
    assert rollback_order == [str(repo_1)]
    assert state[str(repo_1)] == "old"

    assert receipt_path.is_file()
    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert persisted["schema_version"] == ROLLBACK_RECEIPT_SCHEMA_VERSION
    assert persisted["rollback_triggered"] is True
    assert persisted["atomic"] is True
    assert persisted["failed_repo"] == str(repo_2)
    assert persisted["rolled_back_repos"] == [str(repo_1)]


def test_auto_upgrade_cmd_wiring_dry_run_and_failure(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    repo, sha = _make_repo_with_lock(tmp_path, "consumer-cli")

    def _fake_downstream(**kwargs):
        return {
            "status": "up_to_date",
            "installed_version": "5.21.42",
            "latest_version": "5.21.43",
        }

    monkeypatch.setattr(auto_upgrade_cmd, "run_downstream_auto_upgrade", _fake_downstream)

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    auto_upgrade_cmd.register_parser(sub)

    args_ok = parser.parse_args(
        [
            "auto-upgrade",
            "run",
            "--repo",
            str(repo),
            "--convergence-repo",
            str(repo),
            "--expected-lockfile-sha256",
            sha,
            "--dry-run",
            "--json",
        ]
    )
    rc_ok = auto_upgrade_cmd.cmd_auto_upgrade_run(args_ok)
    out_ok = json.loads(capsys.readouterr().out)
    assert rc_ok == 0
    assert out_ok["convergence_gate"]["ok"] is True
    assert out_ok["convergence_gate"]["status"] == "dry_run_ok"

    args_fail = parser.parse_args(
        [
            "auto-upgrade",
            "run",
            "--repo",
            str(repo),
            "--convergence-repo",
            str(repo),
            "--expected-lockfile-sha256",
            "0" * 64,
            "--dry-run",
            "--json",
        ]
    )
    rc_fail = auto_upgrade_cmd.cmd_auto_upgrade_run(args_fail)
    out_fail = json.loads(capsys.readouterr().out)
    assert rc_fail == 1
    assert out_fail["status"] == "failed"
    assert out_fail["convergence_gate"]["ok"] is False
    assert out_fail["convergence_gate"]["status"] == "dry_run_blocked"
