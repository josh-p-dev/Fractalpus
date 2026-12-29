"""Behavioral proof tests for Wave-5 v1 Autonomic Activation (#4207 / Epic #4203).

Verifies that all 4 newly-wired Core organs fire on their live autonomic seams:
  1. ``fractalpus.autopilot.immortality`` via ``AutopilotDaemonSupervisor.tick()``
  2. ``fractalpus.autopilot.disk_worktree_watchdog`` via ``AutopilotDaemonSupervisor.tick()``
  3. ``fractalpus.autopilot.restart_reviver`` via ``AutopilotDaemonSupervisor.tick()``
  4. ``fractalpus.recover_intent.session_trigger`` via ``hooks/session_start.py``
And verifies that ``hooks/session_start.py`` remains 100% pure-stdlib under
``python -I -S -B`` isolation canary with fast latency.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

from fractalpus.autopilot.daemon_supervisor import (
    AutopilotDaemonSupervisor,
    DEFAULT_SUBSYSTEM_CADENCES,
    SUBSYSTEM_NAMES,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _init_temp_git_repo(repo_dir: Path) -> None:
    kwargs = windows_silent_subprocess_kwargs()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True, **kwargs)
    subprocess.run(["git", "config", "user.email", "test@fractalpus.local"], cwd=str(repo_dir), check=True, capture_output=True, **kwargs)
    subprocess.run(["git", "config", "user.name", "Fractalpus Test"], cwd=str(repo_dir), check=True, capture_output=True, **kwargs)
    (repo_dir / "README.md").write_text("# Temp Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True, **kwargs)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True, **kwargs)


def test_daemon_supervisor_registers_wave5_autonomic_subsystems() -> None:
    for name in ("immortality", "disk_worktree_watchdog", "restart_reviver"):
        assert name in SUBSYSTEM_NAMES
        assert name in DEFAULT_SUBSYSTEM_CADENCES
        assert DEFAULT_SUBSYSTEM_CADENCES[name] > 0.0


def test_daemon_supervisor_fires_immortality_disk_watchdog_and_restart_reviver(tmp_path: Path) -> None:
    _init_temp_git_repo(tmp_path)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    # Seed a live daemon state so immortality reports healthy=True for current PID.
    from datetime import datetime, timezone

    now_iso = datetime.now(timezone.utc).isoformat()
    (ops_dir / "autopilot_daemon.json").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "status": "running",
                "last_tick_utc": now_iso,
                "started_utc": now_iso,
            }
        ),
        encoding="utf-8",
    )

    # Seed a completed shift card so restart_reviver scans and classifies it.
    shift_dir = ops_dir / "shifts" / "shift-demo-1"
    shift_dir.mkdir(parents=True, exist_ok=True)
    (shift_dir / "card.json").write_text(
        json.dumps(
            {
                "cid": "cid-demo-1",
                "slot": "shift-demo-1",
                "status": "active",
                "has_done_json": True,
            }
        ),
        encoding="utf-8",
    )

    supervisor = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        shifts_dir=ops_dir / "shifts",
        subsystems=("immortality", "disk_worktree_watchdog", "restart_reviver"),
    )
    tick = supervisor.tick(dry_run=False, force_all=True)

    assert tick["status"] == "running"
    subsystems = tick["subsystems"]

    # 1. immortality
    imm = subsystems["immortality"]
    assert imm["ok"] is True
    assert imm["status"] == "ok"
    imm_summary = imm["summary"]
    assert imm_summary["schema_version"] == "DecisionEffectV1"
    assert imm_summary["organ"] == "immortality"
    assert imm_summary["invoked"] > 0
    assert imm_summary["healthy"] is True
    assert imm_summary["health"]["pid"] == os.getpid()

    # 2. disk_worktree_watchdog
    dww = subsystems["disk_worktree_watchdog"]
    assert dww["ok"] is True
    assert dww["status"] == "ok"
    dww_summary = dww["summary"]
    assert dww_summary["schema_version"] == "DecisionEffectV1"
    assert dww_summary["organ"] == "disk_worktree_watchdog"
    assert dww_summary["invoked"] > 0
    assert dww_summary["disk_status"] in {"green", "warn", "critical"}
    assert dww_summary["free_gb"] > 0.0
    assert dww_summary["receipt"]["total_worktrees"] >= 1

    # 3. restart_reviver
    rr = subsystems["restart_reviver"]
    assert rr["ok"] is True
    assert rr["status"] == "ok"
    rr_summary = rr["summary"]
    assert rr_summary["schema_version"] == "DecisionEffectV1"
    assert rr_summary["organ"] == "restart_reviver"
    assert rr_summary["invoked"] > 0
    assert rr_summary["scanned_shifts"] == 1
    assert rr_summary["retired_count"] == 1
    assert (ops_dir / "revival_ledger.json").is_file()


def test_session_start_fires_recover_intent_session_trigger(tmp_path: Path) -> None:
    import hooks.session_start as session_start

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "CURRENT.md").write_text("# Mission\nActive test mission.\n", encoding="utf-8")

    # Direct seam invocation on clean temp repo produces a real DecisionEffectV1 receipt.
    hint, detail = session_start._dispatch_recover_intent_session_trigger(
        tmp_path,
        ops_dir=ops_dir,
        budget_ms=10.0,
    )
    assert isinstance(detail, dict)
    assert detail["schema_version"] == "DecisionEffectV1"
    assert detail["organ"] == "recover_intent_session_trigger"
    assert detail["invoked"] > 0
    assert detail["receipt"]["schema_version"] == "RecoverIntentAutoTriggerReceiptV1"
    assert detail["receipt"]["ok"] is True
    assert hint == "" or hint.startswith("[RECOVER-INTENT]")

    # End-to-end SessionStart hook injection succeeds and remains fast.
    t0 = time.perf_counter()
    response = session_start.build_session_injection(
        {
            "cwd": str(tmp_path),
            "event_type": "SessionStart",
            "conversation_id": "test-cid-4207",
        }
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert isinstance(response, dict)
    assert elapsed_ms < 2000.0


def test_session_start_passes_python_isb_isolation_canary_with_fast_latency(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    hook_path = repo_root / "hooks" / "session_start.py"
    kwargs = windows_silent_subprocess_kwargs()

    # 1. Self-test under strict -I -S -B isolation
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(hook_path), "--self-test"],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
        **kwargs,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    assert "PASS: SessionStart envelope" in proc.stdout
    assert elapsed_ms < 5000.0

    # 2. Live stdin SessionStart payload under -I -S -B isolation
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".ops" / "CURRENT.md").write_text("# Isolated Canary\n", encoding="utf-8")
    payload = json.dumps({"cwd": str(tmp_path), "event_type": "SessionStart"})
    proc2 = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(hook_path)],
        input=payload.encode("utf-8"),
        capture_output=True,
        timeout=15.0,
        check=False,
        **kwargs,
    )
    assert proc2.returncode == 0, f"stderr={proc2.stderr!r} stdout={proc2.stdout!r}"
    try:
        stdout_text = proc2.stdout.decode("utf-8")
    except UnicodeDecodeError:
        stdout_text = proc2.stdout.decode("cp1252", errors="replace")
    parsed = json.loads(stdout_text)
    assert isinstance(parsed, dict)
