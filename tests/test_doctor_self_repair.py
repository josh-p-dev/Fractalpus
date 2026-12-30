"""Real fault-injection integration tests for ``fractalpus doctor --fix`` autonomous self-repair."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.cli import main as cli_main
from fractalpus.commands.cli_cells.doctor_fix_cell import cmd_doctor_fix, run_doctor_fix
from fractalpus.doctor_repair import run_self_repair


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}\n{proc.stdout}"
    return proc


def _init_temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    (repo / "app.py").write_text("print('untouched')\n", encoding="utf-8")
    _git(repo, "add", "README.md", "app.py")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _get_dead_pid() -> int:
    """Spawn a tiny Python process, wait for it to exit, and return its dead PID."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=10)
    return int(proc.pid)


def test_stale_pid_lock_healed_and_live_pid_protected(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path)
    ops = repo / ".ops"
    ops.mkdir()
    (ops / "CURRENT.md").write_text("# Current\n", encoding="utf-8")
    (ops / "fractalpus.lock.json").write_text(
        json.dumps({"schema_version": "1.0", "plugin_version": "6.4.0", "updated_at": "2026-01-01T00:00:00Z"}),
        encoding="utf-8",
    )

    dead_pid = _get_dead_pid()
    stale_lock = ops / "autopilot.pid"
    stale_lock.write_text(f"{dead_pid}\n", encoding="utf-8")

    live_lock = ops / "hook_daemon.lock"
    live_lock.write_text(json.dumps({"pid": os.getpid(), "service": "hook_daemon"}), encoding="utf-8")

    receipt = run_self_repair(repo, dry_run=False)
    assert receipt.healthy is True
    assert not stale_lock.exists(), "Stale dead-PID lockfile must be removed"
    assert live_lock.exists(), "Live-PID lockfile must NEVER be removed"

    repaired_paths = {r["path"] for r in receipt.repaired}
    skipped_paths = {s["path"] for s in receipt.skipped_safety}
    assert ".ops/autopilot.pid" in repaired_paths
    assert ".ops/hook_daemon.lock" in skipped_paths


def test_corrupt_shift_card_quarantined_and_leases_handled(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path)
    ops = repo / ".ops"
    (ops / "shifts").mkdir(parents=True)
    (ops / "bus" / "leases").mkdir(parents=True)
    (ops / "CURRENT.md").write_text("# Current\n", encoding="utf-8")
    (ops / "fractalpus.lock.json").write_text(
        json.dumps({"schema_version": "1.0", "plugin_version": "6.4.0", "updated_at": "2026-01-01T00:00:00Z"}),
        encoding="utf-8",
    )

    corrupt_card = ops / "shifts" / "broken_card.json"
    corrupt_payload = '{"shift_id": "s-42", "status": "active", '  # truncated JSON
    corrupt_card.write_text(corrupt_payload, encoding="utf-8")

    past = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat().replace("+00:00", "Z")

    expired_lease = ops / "bus" / "leases" / "expired.json"
    expired_lease.write_text(json.dumps({"holder": "old", "expires_at": past}), encoding="utf-8")

    active_lease = ops / "bus" / "leases" / "active.json"
    active_lease.write_text(
        json.dumps({"holder": "live", "pid": os.getpid(), "expires_at": future}),
        encoding="utf-8",
    )

    receipt = run_self_repair(repo, dry_run=False)
    assert receipt.healthy is True
    assert not corrupt_card.exists()
    assert not expired_lease.exists()
    assert active_lease.exists(), "Active lease must be preserved"

    # Verify quarantined backup exists with exact original bytes
    assert len(receipt.quarantined_paths) == 1
    q_entry = receipt.quarantined_paths[0]
    assert q_entry["original"] == ".ops/shifts/broken_card.json"
    q_file = repo / q_entry["quarantined"]
    assert q_file.is_file()
    assert q_file.read_text(encoding="utf-8") == corrupt_payload

    skipped_paths = {s["path"] for s in receipt.skipped_safety}
    assert ".ops/bus/leases/active.json" in skipped_paths


def test_worktrees_locked_and_dirty_preserved_while_prunable_healed(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path)
    ops = repo / ".ops"
    ops.mkdir()
    (ops / "CURRENT.md").write_text("# Current\n", encoding="utf-8")
    (ops / "fractalpus.lock.json").write_text(
        json.dumps({"schema_version": "1.0", "plugin_version": "6.4.0", "updated_at": "2026-01-01T00:00:00Z"}),
        encoding="utf-8",
    )

    wt_locked = tmp_path / "wt-locked"
    wt_dirty = tmp_path / "wt-dirty"
    wt_prunable = tmp_path / "wt-prunable"

    _git(repo, "worktree", "add", "-b", "branch-locked", str(wt_locked))
    _git(repo, "worktree", "lock", str(wt_locked), "--reason", "pinned-by-user")

    _git(repo, "worktree", "add", "-b", "branch-dirty", str(wt_dirty))
    (wt_dirty / "uncommitted.txt").write_text("user work\n", encoding="utf-8")

    _git(repo, "worktree", "add", "-b", "branch-prunable", str(wt_prunable))
    shutil.rmtree(wt_prunable)

    receipt = run_self_repair(repo, dry_run=False)
    assert receipt.healthy is True
    assert wt_locked.is_dir(), "Locked worktree must be preserved"
    assert wt_dirty.is_dir(), "Dirty worktree must be preserved"
    assert (wt_dirty / "uncommitted.txt").read_text(encoding="utf-8") == "user work\n"

    repaired_codes = {r["code"] for r in receipt.repaired}
    skipped_codes = {s["code"] for s in receipt.skipped_safety}
    assert "prunable_worktree_metadata" in repaired_codes
    assert "worktree_locked_protected" in skipped_codes
    assert "worktree_dirty_protected" in skipped_codes

    # Verify git worktree list no longer shows the pruned worktree
    wt_list = _git(repo, "worktree", "list", "--porcelain").stdout
    assert "wt-prunable" not in wt_list
    assert "wt-locked" in wt_list
    assert "wt-dirty" in wt_list


def test_ops_state_drift_repaired_and_user_source_untouched(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path)
    ops = repo / ".ops"
    ops.mkdir()
    (ops / "fractalpus.lock.json").write_text("{broken json", encoding="utf-8")
    (ops / "CURRENT.md").write_text("   \n", encoding="utf-8")

    receipt = run_self_repair(repo, dry_run=False)
    assert receipt.healthy is True
    assert (repo / "app.py").read_text(encoding="utf-8") == "print('untouched')\n"

    lock_data = json.loads((ops / "fractalpus.lock.json").read_text(encoding="utf-8"))
    assert lock_data["schema_version"] == "1.0"
    assert lock_data["plugin_version"]
    assert lock_data["updated_at"]

    current_text = (ops / "CURRENT.md").read_text(encoding="utf-8")
    assert current_text.startswith("# ")

    # Both corrupt files were quarantined before rebuild
    quarantined_originals = {q["original"] for q in receipt.quarantined_paths}
    assert ".ops/fractalpus.lock.json" in quarantined_originals
    assert ".ops/CURRENT.md" in quarantined_originals


def test_dry_run_zero_mutations_and_idempotency(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path)
    ops = repo / ".ops"
    (ops / "shifts").mkdir(parents=True)
    dead_pid = _get_dead_pid()
    stale_lock = ops / "mcp_server.pid"
    stale_lock.write_text(str(dead_pid), encoding="utf-8")
    corrupt_card = ops / "shifts" / "bad.json"
    corrupt_card.write_text("{truncated", encoding="utf-8")

    # 1. Dry-run previews repairs without mutating disk
    dry = run_self_repair(repo, dry_run=True)
    assert dry.dry_run is True
    assert dry.before_fault_count >= 4  # stale lock, corrupt card, missing lock.json, missing CURRENT.md
    assert len(dry.repaired) == dry.before_fault_count
    assert all(r["applied"] is False for r in dry.repaired)
    assert stale_lock.exists()
    assert corrupt_card.exists()
    assert not (ops / "quarantine").exists()

    # 2. Real fix heals all faults
    fixed = run_self_repair(repo, dry_run=False)
    assert fixed.dry_run is False
    assert fixed.healthy is True
    assert fixed.after_fault_count == 0
    assert all(r["applied"] is True for r in fixed.repaired)

    # 3. Second run is 100% idempotent (0 new repairs, healthy)
    second = run_self_repair(repo, dry_run=False)
    assert second.healthy is True
    assert second.before_fault_count == 0
    assert second.after_fault_count == 0
    assert len(second.repaired) == 0


def test_cli_doctor_fix_json_end_to_end(tmp_path: Path, capsys: object) -> None:
    repo = _init_temp_repo(tmp_path)
    ops = repo / ".ops"
    ops.mkdir()
    dead_pid = _get_dead_pid()
    (ops / "autopilot.pid").write_text(str(dead_pid), encoding="utf-8")

    # Dry-run via live CLI entrypoint (fractalpus.cli:main)
    cli_main(["doctor", "--fix", "--dry-run", "--json", "--repo", str(repo)])
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert captured.out.strip(), f"Expected JSON output; stderr={captured.err}"
    dry_payload = json.loads(captured.out)
    assert "self_repair" in dry_payload
    assert dry_payload["self_repair"]["dry_run"] is True
    assert (ops / "autopilot.pid").exists(), "--dry-run must not delete files"

    # Standalone doctor-fix cell handler
    fix_receipt = run_doctor_fix(repo, dry_run=False)
    assert fix_receipt["healthy"] is True
    assert not (ops / "autopilot.pid").exists()

    # Verify idempotent second run via doctor-fix cell
    import argparse

    rc = cmd_doctor_fix(argparse.Namespace(repo=str(repo), dry_run=False, yes=True, json=True))
    assert rc == 0
