"""Behavioral tests for WN5-06 Autopilot RPC/CLI Health Bridge & Workspace Parity Verifier."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest

from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.supervisor.autopilot_rpc_verifier import (
    DEFAULT_STATE_MAX_AGE_S,
    NUDGE_THRESHOLD_S,
    PARENT_ALERT_THRESHOLD_S,
    PRODUCER_ID,
    build_decision_contract,
    build_decision_effect,
    check_pid_lock_liveness,
    check_worktree_parity,
    evaluate_child_alerts,
    format_verification_summary,
    verify_locks_only,
    verify_native_binary_parity,
    verify_state_files,
    verify_workspace_parity,
)


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _snapshot_tree(root: Path) -> dict[str, tuple[str, int, int]]:
    """Capture recursive exact directory entries, sizes, mtime_ns, and sha256 digests."""
    snap: dict[str, tuple[str, int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        dp = Path(dirpath)
        for dname in dirnames:
            rel = (dp / dname).relative_to(root).as_posix() + "/"
            snap[rel] = ("<DIR>", 0, 0)
        for fname in filenames:
            fp = dp / fname
            rel = fp.relative_to(root).as_posix()
            st = fp.stat()
            digest = hashlib.sha256(fp.read_bytes()).hexdigest()
            snap[rel] = (digest, st.st_size, st.st_mtime_ns)
    return snap


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "core.autocrlf=false", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init", "-b", "main")
    _run_git(repo, "config", "user.name", "Fractalpus Test")
    _run_git(repo, "config", "user.email", "test@fractalpus.local")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _run_git(repo, "add", "README.md")
    _run_git(repo, "commit", "-m", "initial commit")
    return _run_git(repo, "rev-parse", "HEAD").stdout.strip()


def _valid_autopilot_state(*, now_s: float, pid: int | None = None) -> dict[str, Any]:
    return {
        "pid": os.getpid() if pid is None else pid,
        "status": "running",
        "tick_count": 42,
        "last_tick_utc": _iso_utc(now_s - 5.0),
        "subsystems": {"heartbeat": {"ok": True, "duration_ms": 12.5}},
        "last_errors": [],
    }


def _valid_heartbeat_state(*, now_s: float) -> dict[str, Any]:
    return {
        "updated_at": _iso_utc(now_s - 4.0),
        "updated_ts": now_s - 4.0,
        "lanes": {
            "lane-a": {"nudged_at": now_s - 30.0, "rescued_at": now_s - 60.0},
        },
    }


def _make_native_binary(directory: Path, *, name: str = "fractalpus-native", content: bytes = b"native-bin-v1") -> tuple[Path, str]:
    directory.mkdir(parents=True, exist_ok=True)
    bin_path = directory / name
    bin_path.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()
    (directory / "SHA256SUMS.txt").write_text(f"{digest}  {name}\n", encoding="utf-8")
    return bin_path, digest


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    spec = get_command_spec("autopilot-verify")
    assert spec is not None, "autopilot-verify command spec must be discoverable"
    assert spec.register_parser is not None
    assert spec.handler is not None
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command")
    spec.register_parser(sub)
    args = parser.parse_args(argv)
    rc = int(spec.handler(args))
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


# ---------------------------------------------------------------------------
# 1. PID Lock Liveness & Strict Read-Only Invariant
# ---------------------------------------------------------------------------


def test_pid_lock_live_current_process(tmp_path: Path) -> None:
    lock_path = _write_json(
        tmp_path / "autopilot_daemon.pid",
        {
            "pid": os.getpid(),
            "started_utc": _iso_utc(1_700_000_000.0),
            "started_ts": 1_700_000_000.0,
            "repo_dir": str(tmp_path),
        },
    )
    res = check_pid_lock_liveness(lock_path)
    assert res["ok"] is True
    assert res["status"] == "alive"
    assert res["exists"] is True
    assert res["pid"] == os.getpid()
    assert res["alive"] is True
    assert res["repo_dir"] == str(tmp_path)
    assert res["issues"] == []


def test_pid_lock_stale_exited_subprocess(tmp_path: Path) -> None:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_pid = proc.pid
    proc.wait(timeout=10)
    assert proc.returncode == 0

    lock_path = _write_json(
        tmp_path / "autopilot_daemon.pid",
        {"pid": dead_pid, "started_utc": _iso_utc(1_700_000_000.0), "repo_dir": str(tmp_path)},
    )
    res = check_pid_lock_liveness(lock_path)
    assert res["ok"] is False
    assert res["status"] == "stale"
    assert res["exists"] is True
    assert res["pid"] == dead_pid
    assert res["alive"] is False
    assert res["issues"]


@pytest.mark.parametrize(
    "raw_text",
    [
        '{"pid": 123',
        "not json at all",
        "[1, 2, 3]",
        '{"pid": 123, "started_ts": NaN}',
    ],
)
def test_pid_lock_corrupt_and_truncated_json(tmp_path: Path, raw_text: str) -> None:
    lock_path = tmp_path / "autopilot_daemon.pid"
    lock_path.write_text(raw_text, encoding="utf-8")
    res = check_pid_lock_liveness(lock_path)
    assert res["ok"] is False
    assert res["status"] == "corrupt"
    assert res["exists"] is True
    assert res["issues"]


@pytest.mark.parametrize("bad_pid", [-1, 0, True, "123", None])
def test_pid_lock_invalid_pid_values(tmp_path: Path, bad_pid: Any) -> None:
    lock_path = _write_json(tmp_path / "autopilot_daemon.pid", {"pid": bad_pid})
    res = check_pid_lock_liveness(lock_path)
    assert res["ok"] is False
    assert res["status"] == "invalid_pid"
    assert res["exists"] is True
    assert res["alive"] is False
    assert res["issues"]


def test_pid_lock_missing_file(tmp_path: Path) -> None:
    missing = tmp_path / "nonexistent.pid"
    res = check_pid_lock_liveness(missing)
    assert res["ok"] is False
    assert res["status"] == "missing"
    assert res["exists"] is False
    assert res["pid"] is None
    assert res["alive"] is False
    assert res["issues"]


def test_verify_readonly_zero_mutation_on_stale_and_corrupt_workspace(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    ops = repo / ".ops"
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_pid = proc.pid
    proc.wait(timeout=10)

    lock_path = _write_json(ops / "autopilot_daemon.pid", {"pid": dead_pid, "repo_dir": str(repo)})
    status_path = ops / "autopilot_daemon.json"
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text('{"pid": 1, "status": "running"', encoding="utf-8")
    hb_path = ops / "autopilot" / "heartbeat_state.json"
    hb_path.parent.mkdir(parents=True, exist_ok=True)
    hb_path.write_text('{"updated_ts": NaN}', encoding="utf-8")
    shifts_dir = ops / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    (shifts_dir / "corrupt.json").write_text("{broken", encoding="utf-8")

    before = _snapshot_tree(tmp_path)

    lock_report = verify_locks_only(repo, autopilot_pid_path=lock_path)
    full_report = verify_workspace_parity(
        repo,
        shifts_dir=shifts_dir,
        autopilot_pid_path=lock_path,
        autopilot_status_path=status_path,
        heartbeat_state_path=hb_path,
        native_binary=repo / "missing-native",
        run_selftest=False,
        run_canary=False,
    )

    after = _snapshot_tree(tmp_path)
    assert after == before
    assert lock_report["read_only"] is True
    assert lock_report["ok"] is False
    assert full_report["read_only"] is True
    assert full_report["ok"] is False


# ---------------------------------------------------------------------------
# 2. Stale Child Alert Thresholds
# ---------------------------------------------------------------------------


def test_child_alert_below_nudge_threshold_is_healthy(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    shifts = tmp_path / "shifts"
    _write_json(
        shifts / "child-1.json",
        {"conversation_id": "cid-1", "status": "active", "last_heartbeat_ts": now_s - 119.9},
    )
    res = evaluate_child_alerts(
        shifts,
        now_s=now_s,
        nudge_threshold_s=NUDGE_THRESHOLD_S,
        parent_alert_threshold_s=PARENT_ALERT_THRESHOLD_S,
        bg_task_checker=lambda _cid, **_kw: (False, {}),
    )
    assert res["ok"] is True
    assert res["status"] == "healthy"
    assert res["evaluated_count"] == 1
    assert len(res["healthy"]) == 1
    assert res["nudges"] == []
    assert res["parent_alerts"] == []


def test_child_alert_exact_nudge_boundary(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    shifts = tmp_path / "shifts"
    _write_json(
        shifts / "child-nudge.json",
        {"conversation_id": "cid-nudge", "status": "active", "last_heartbeat_ts": now_s - 120.0},
    )
    res = evaluate_child_alerts(
        shifts,
        now_s=now_s,
        nudge_threshold_s=120.0,
        parent_alert_threshold_s=240.0,
        bg_task_checker=lambda _cid, **_kw: (False, {}),
    )
    assert res["ok"] is True
    assert res["status"] == "nudge"
    assert len(res["nudges"]) == 1
    assert res["parent_alerts"] == []


def test_child_alert_just_below_parent_alert_is_nudge(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    shifts = tmp_path / "shifts"
    _write_json(
        shifts / "child-near.json",
        {"conversation_id": "cid-near", "status": "active", "last_heartbeat_ts": now_s - 239.9},
    )
    res = evaluate_child_alerts(
        shifts,
        now_s=now_s,
        nudge_threshold_s=120.0,
        parent_alert_threshold_s=240.0,
        bg_task_checker=lambda _cid, **_kw: (False, {}),
    )
    assert res["ok"] is True
    assert res["status"] == "nudge"
    assert len(res["nudges"]) == 1
    assert res["parent_alerts"] == []


def test_child_alert_exact_parent_alert_boundary(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    shifts = tmp_path / "shifts"
    _write_json(
        shifts / "child-alert.json",
        {"conversation_id": "cid-alert", "status": "active", "last_heartbeat_ts": now_s - 240.0},
    )
    res = evaluate_child_alerts(
        shifts,
        now_s=now_s,
        nudge_threshold_s=120.0,
        parent_alert_threshold_s=240.0,
        bg_task_checker=lambda _cid, **_kw: (False, {}),
    )
    assert res["ok"] is False
    assert res["status"] == "parent_alert"
    assert len(res["parent_alerts"]) == 1
    assert res["nudges"] == []


def test_child_alert_excludes_retired_and_terminal_cards(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    shifts = tmp_path / "shifts"
    _write_json(shifts / "r1.json", {"conversation_id": "c1", "retired": True, "last_heartbeat_ts": now_s - 999.0})
    _write_json(shifts / "r2.json", {"conversation_id": "c2", "status": "completed", "last_heartbeat_ts": now_s - 999.0})
    _write_json(shifts / "r3.json", {"conversation_id": "c3", "status": "archived", "last_heartbeat_ts": now_s - 999.0})
    _write_json(shifts / "r4.json", {"conversation_id": "c4", "done": True, "last_heartbeat_ts": now_s - 999.0})
    _write_json(shifts / "live.json", {"conversation_id": "c5", "status": "active", "last_heartbeat_ts": now_s - 10.0})

    res = evaluate_child_alerts(
        shifts,
        now_s=now_s,
        bg_task_checker=lambda _cid, **_kw: (False, {}),
    )
    assert res["ok"] is True
    assert res["status"] == "healthy"
    assert res["excluded_retired_count"] == 4
    assert res["evaluated_count"] == 1
    assert len(res["healthy"]) == 1


def test_child_alert_active_bg_task_checker_and_real_brain_tasks_dir(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    shifts = tmp_path / "shifts"
    _write_json(
        shifts / "c-cb.json",
        {"conversation_id": "cid-callback", "status": "active", "last_heartbeat_ts": now_s - 600.0},
    )
    _write_json(
        shifts / "c-fs.json",
        {"conversation_id": "cid-brainfs", "status": "active", "last_heartbeat_ts": now_s - 600.0},
    )

    # First verify injectable checker protects >= 240s card.
    res_cb = evaluate_child_alerts(
        shifts,
        now_s=now_s,
        cards=[{"conversation_id": "cid-callback", "status": "active", "last_heartbeat_ts": now_s - 600.0}],
        bg_task_checker=lambda cid, **_kw: (cid == "cid-callback", {"reason": "active_task"}),
    )
    assert res_cb["ok"] is True
    assert res_cb["status"] == "healthy"
    assert len(res_cb["healthy"]) == 1
    assert res_cb["parent_alerts"] == []

    # Now verify real temp brain_roots/<cid>/.system_generated/tasks/ file mtime protects >= 240s card.
    brain_root = tmp_path / "brain_root"
    task_file = brain_root / "cid-brainfs" / ".system_generated" / "tasks" / "bg-1.log"
    task_file.parent.mkdir(parents=True, exist_ok=True)
    task_file.write_text("running build...\n", encoding="utf-8")
    os.utime(task_file, (now_s - 5.0, now_s - 5.0))

    res_fs = evaluate_child_alerts(
        shifts,
        now_s=now_s,
        cards=[{"conversation_id": "cid-brainfs", "status": "active", "last_heartbeat_ts": now_s - 600.0}],
        brain_roots=[brain_root],
    )
    assert res_fs["ok"] is True
    assert res_fs["status"] == "healthy"
    assert len(res_fs["healthy"]) == 1
    assert res_fs["parent_alerts"] == []


def test_child_alert_corrupt_card_json_and_invalid_timestamps(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    shifts = tmp_path / "shifts"
    shifts.mkdir(parents=True, exist_ok=True)
    (shifts / "corrupt.json").write_text('{"conversation_id": "x"', encoding="utf-8")
    (shifts / "nan_ts.json").write_text(
        '{"conversation_id": "cid-nan", "status": "active", "last_heartbeat_ts": NaN}',
        encoding="utf-8",
    )
    _write_json(
        shifts / "neg_ts.json",
        {"conversation_id": "cid-neg", "status": "active", "last_heartbeat_ts": -42.0},
    )

    res = evaluate_child_alerts(
        shifts,
        now_s=now_s,
        bg_task_checker=lambda _cid, **_kw: (False, {}),
    )
    assert res["ok"] is False
    assert res["corrupt_cards"]
    assert res["issues"]


# ---------------------------------------------------------------------------
# 3. State File Corruption, Truncation, Freshness & Telemetry
# ---------------------------------------------------------------------------


def test_state_files_valid_autopilot_and_heartbeat(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    ap_path = _write_json(tmp_path / ".ops" / "autopilot_daemon.json", _valid_autopilot_state(now_s=now_s))
    hb_path = _write_json(
        tmp_path / ".ops" / "autopilot" / "heartbeat_state.json",
        _valid_heartbeat_state(now_s=now_s),
    )
    res = verify_state_files(
        tmp_path,
        autopilot_status_path=ap_path,
        heartbeat_state_path=hb_path,
        now_s=now_s,
        max_age_s=DEFAULT_STATE_MAX_AGE_S,
    )
    assert res["ok"] is True
    assert res["issues"] == []
    assert res["now_s"] == now_s
    assert res["max_age_s"] == DEFAULT_STATE_MAX_AGE_S


def test_state_files_truncated_and_malformed_json(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    ap_path = tmp_path / "autopilot_daemon.json"
    hb_path = tmp_path / "heartbeat_state.json"
    ap_path.write_text('{"pid": 100, "status": "run', encoding="utf-8")
    hb_path.write_text("{corrupt!", encoding="utf-8")

    res = verify_state_files(
        tmp_path,
        autopilot_status_path=ap_path,
        heartbeat_state_path=hb_path,
        now_s=now_s,
    )
    assert res["ok"] is False
    assert len(res["issues"]) >= 2


def test_state_files_missing_required_autopilot_fields(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    ap_path = _write_json(tmp_path / "autopilot_daemon.json", {"pid": os.getpid(), "status": "running"})
    hb_path = _write_json(tmp_path / "heartbeat_state.json", _valid_heartbeat_state(now_s=now_s))

    res = verify_state_files(
        tmp_path,
        autopilot_status_path=ap_path,
        heartbeat_state_path=hb_path,
        now_s=now_s,
    )
    assert res["ok"] is False
    assert res["issues"]


@pytest.mark.parametrize(
    ("ap_raw", "hb_raw"),
    [
        (
            '{"pid": 1, "status": "running", "tick_count": -1, "last_tick_utc": "2023-11-14T22:29:55Z", "subsystems": {}, "last_errors": []}',
            '{"updated_ts": 1700000996.0, "lanes": {}}',
        ),
        (
            '{"pid": 1, "status": "running", "tick_count": 3, "last_tick_utc": "2023-11-14T22:29:55Z", "subsystems": {"a": {"duration_ms": Infinity}}, "last_errors": []}',
            '{"updated_ts": 1700000996.0, "lanes": {}}',
        ),
        (
            '{"pid": 1, "status": "running", "tick_count": 3, "last_tick_utc": "2023-11-14T22:29:55Z", "subsystems": {}, "last_errors": []}',
            '{"updated_ts": -5, "lanes": {"lane-a": {"nudged_at": NaN}}}',
        ),
    ],
)
def test_state_files_reject_nan_infinity_and_negative_numeric_fields(
    tmp_path: Path,
    ap_raw: str,
    hb_raw: str,
) -> None:
    now_s = 1_700_001_000.0
    ap_path = tmp_path / "autopilot_daemon.json"
    hb_path = tmp_path / "heartbeat_state.json"
    ap_path.write_text(ap_raw, encoding="utf-8")
    hb_path.write_text(hb_raw, encoding="utf-8")

    res = verify_state_files(
        tmp_path,
        autopilot_status_path=ap_path,
        heartbeat_state_path=hb_path,
        now_s=now_s,
    )
    assert res["ok"] is False
    assert res["issues"]


def test_state_files_stale_running_last_tick_utc(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    stale_ap = _valid_autopilot_state(now_s=now_s)
    stale_ap["last_tick_utc"] = _iso_utc(now_s - 600.0)
    ap_path = _write_json(tmp_path / "autopilot_daemon.json", stale_ap)
    hb_path = _write_json(tmp_path / "heartbeat_state.json", _valid_heartbeat_state(now_s=now_s))

    res = verify_state_files(
        tmp_path,
        autopilot_status_path=ap_path,
        heartbeat_state_path=hb_path,
        now_s=now_s,
        max_age_s=300.0,
    )
    assert res["ok"] is False
    assert res["issues"]


def test_state_files_non_empty_last_errors_surfaced(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    err_ap = _valid_autopilot_state(now_s=now_s)
    err_ap["last_errors"] = ["merge_train: transient timeout"]
    ap_path = _write_json(tmp_path / "autopilot_daemon.json", err_ap)
    hb_path = _write_json(tmp_path / "heartbeat_state.json", _valid_heartbeat_state(now_s=now_s))

    res = verify_state_files(
        tmp_path,
        autopilot_status_path=ap_path,
        heartbeat_state_path=hb_path,
        now_s=now_s,
    )
    combined = json.dumps(res)
    assert "merge_train: transient timeout" in combined or res["issues"] or res["warnings"]
    assert res["autopilot"].get("last_errors") == ["merge_train: transient timeout"] or not res["ok"]


# ---------------------------------------------------------------------------
# 4. Real Multi-Worktree Cleanliness (real git init + git worktree add)
# ---------------------------------------------------------------------------


def test_worktree_parity_clean_main_repo(tmp_path: Path) -> None:
    repo = tmp_path / "main-repo"
    _init_git_repo(repo)

    res = check_worktree_parity(repo)
    assert res["ok"] is True
    assert res["clean_count"] >= 1
    assert res["dirty_count"] == 0
    assert res["untracked_count"] == 0
    assert res["missing_count"] == 0


def test_worktree_parity_dirty_tracked_modification_in_linked_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "main-repo"
    _init_git_repo(repo)
    wt = tmp_path / "wt-dirty"
    _run_git(repo, "worktree", "add", str(wt), "-b", "feat/dirty")
    (wt / "README.md").write_text("modified\n", encoding="utf-8")

    res = check_worktree_parity(repo)
    assert res["ok"] is False
    assert res["total"] == 2
    assert res["dirty_count"] >= 1


def test_worktree_parity_untracked_only_in_linked_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "main-repo"
    _init_git_repo(repo)
    wt = tmp_path / "wt-untracked"
    _run_git(repo, "worktree", "add", str(wt), "-b", "feat/untracked")
    (wt / "scratch.tmp").write_text("untracked\n", encoding="utf-8")

    res = check_worktree_parity(repo)
    assert res["ok"] is False
    assert res["total"] == 2
    assert res["untracked_count"] >= 1


def test_worktree_parity_detached_clean_head(tmp_path: Path) -> None:
    repo = tmp_path / "main-repo"
    head_sha = _init_git_repo(repo)
    wt = tmp_path / "wt-detached"
    _run_git(repo, "worktree", "add", "--detach", str(wt), head_sha)

    res = check_worktree_parity(repo)
    assert res["total"] == 2
    assert res["detached_count"] >= 1
    assert res["dirty_count"] == 0
    assert res["untracked_count"] == 0
    assert res["missing_count"] == 0


def test_worktree_parity_missing_worktree_directory(tmp_path: Path) -> None:
    repo = tmp_path / "main-repo"
    _init_git_repo(repo)
    wt = tmp_path / "wt-missing"
    _run_git(repo, "worktree", "add", str(wt), "-b", "feat/missing")
    shutil.rmtree(wt)

    res = check_worktree_parity(repo)
    assert res["ok"] is False
    assert res["missing_count"] >= 1


# ---------------------------------------------------------------------------
# 5. Native Binary Parity
# ---------------------------------------------------------------------------


def test_native_binary_parity_matching_sha256_and_passing_checks(tmp_path: Path) -> None:
    bin_path, expected_sha = _make_native_binary(tmp_path / "bin")
    res = verify_native_binary_parity(
        tmp_path,
        native_binary=bin_path,
        plugin_root=tmp_path,
        selftest_runner=lambda _p: (0, "self-test ok", ""),
        canary_runner=lambda _p: {"ok": True, "pure_stdlib_ok": True, "issues": []},
        run_selftest=True,
        run_canary=True,
    )
    assert res["ok"] is True
    assert res["present"] is True
    assert res["verified"] is True
    assert res["sha256_match"] is True
    assert res["sha256_actual"] == expected_sha
    assert res["sha256_expected"] == expected_sha


def test_native_binary_parity_sha256_mismatch(tmp_path: Path) -> None:
    bin_path, _ = _make_native_binary(tmp_path / "bin", content=b"tampered-bytes")
    bad_digest = "0" * 64
    (bin_path.parent / "SHA256SUMS.txt").write_text(f"{bad_digest}  {bin_path.name}\n", encoding="utf-8")

    res = verify_native_binary_parity(
        tmp_path,
        native_binary=bin_path,
        selftest_runner=lambda _p: (0, "ok", ""),
        canary_runner=lambda _p: {"ok": True, "issues": []},
    )
    assert res["ok"] is False
    assert res["present"] is True
    assert res["sha256_match"] is False
    assert res["issues"]


def test_native_binary_parity_missing_binary(tmp_path: Path) -> None:
    res = verify_native_binary_parity(tmp_path, native_binary=tmp_path / "missing-native")
    assert res["ok"] is False
    assert res["present"] is False
    assert res["verified"] is False
    assert res["status"] == "missing"
    assert res["issues"]


def test_native_binary_parity_missing_sidecar_checksum_is_unverified(tmp_path: Path) -> None:
    bin_path = tmp_path / "bin" / "fractalpus-native"
    bin_path.parent.mkdir(parents=True, exist_ok=True)
    bin_path.write_bytes(b"real-bytes-without-sums")

    res = verify_native_binary_parity(
        tmp_path,
        native_binary=bin_path,
        selftest_runner=lambda _p: (0, "ok", ""),
        canary_runner=lambda _p: {"ok": True, "issues": []},
    )
    assert res["ok"] is False
    assert res["present"] is True
    assert res["sha256_match"] is None
    assert res["status"] == "unverified"
    assert res["warnings"]


def test_native_binary_parity_failing_selftest(tmp_path: Path) -> None:
    bin_path, _ = _make_native_binary(tmp_path / "bin")
    res = verify_native_binary_parity(
        tmp_path,
        native_binary=bin_path,
        selftest_runner=lambda _p: (1, "", "selftest boom"),
        canary_runner=lambda _p: {"ok": True, "issues": []},
    )
    assert res["ok"] is False
    assert res["sha256_match"] is True
    assert res["issues"]


def test_native_binary_parity_failing_hook_canary(tmp_path: Path) -> None:
    bin_path, _ = _make_native_binary(tmp_path / "bin")
    res = verify_native_binary_parity(
        tmp_path,
        native_binary=bin_path,
        plugin_root=tmp_path,
        selftest_runner=lambda _p: (0, "ok", ""),
        canary_runner=lambda _p: {"ok": False, "pure_stdlib_ok": False, "issues": ["non_stdlib_import"]},
    )
    assert res["ok"] is False
    assert res["sha256_match"] is True
    assert res["issues"]


# ---------------------------------------------------------------------------
# 6. Decision Contracts & CLI End-to-End
# ---------------------------------------------------------------------------


def test_decision_contract_and_effect_provenance_validation() -> None:
    contract = build_decision_contract()
    assert contract["schema_version"] == "DecisionContractV1"
    assert contract["producer_id"] == PRODUCER_ID
    assert contract["identified_consumer"]
    assert contract["default_on"] is True

    eff_ok = build_decision_effect(
        effective=True,
        before="unknown",
        after="healthy",
        receipt_id="rcpt-1",
        provenance="live_execution",
        crash_count=0,
    )
    assert eff_ok["schema_version"] == "DecisionEffectV1"
    assert eff_ok["claimed_state"] == "EFFECTIVE"
    assert eff_ok["provenance"] == "live_execution"
    assert eff_ok["behavioral_delta"]["changed"] is True
    assert eff_ok["behavioral_delta"]["receipt_id"] == "rcpt-1"

    eff_crash = build_decision_effect(
        effective=True,
        before="unknown",
        after="crashed",
        receipt_id="rcpt-2",
        provenance="synthetic_test",
        crash_count=2,
    )
    assert eff_crash["claimed_state"] == "INVOKED"
    assert eff_crash["crash_count"] == 2
    assert eff_crash["behavioral_delta"]["changed"] is False

    with pytest.raises(ValueError):
        build_decision_effect(
            effective=True,
            before="a",
            after="b",
            receipt_id="rcpt-bad",
            provenance="not_a_real_provenance",
        )


def test_cli_command_auto_discovery() -> None:
    registry = discover_commands()
    assert "autopilot-verify" in registry
    spec = get_command_spec("autopilot-verify")
    assert spec is not None
    assert spec.name == "autopilot-verify"
    assert spec.register_parser is not None
    assert spec.handler is not None


def _build_healthy_workspace(tmp_path: Path, *, now_s: float) -> dict[str, Path]:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    ops = tmp_path / "ops"
    pid_path = _write_json(
        ops / "autopilot_daemon.pid",
        {"pid": os.getpid(), "started_utc": _iso_utc(now_s - 30.0), "repo_dir": str(repo)},
    )
    status_path = _write_json(ops / "autopilot_daemon.json", _valid_autopilot_state(now_s=now_s))
    hb_path = _write_json(ops / "heartbeat_state.json", _valid_heartbeat_state(now_s=now_s))
    shifts_dir = ops / "shifts"
    _write_json(
        shifts_dir / "active.json",
        {"conversation_id": "cid-live", "status": "active", "last_heartbeat_ts": now_s - 10.0},
    )
    native_bin, _ = _make_native_binary(tmp_path / "native")
    return {
        "repo": repo,
        "pid_path": pid_path,
        "status_path": status_path,
        "hb_path": hb_path,
        "shifts_dir": shifts_dir,
        "native_bin": native_bin,
    }


def test_cli_locks_json_and_text_modes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    live_lock = _write_json(
        tmp_path / "live.pid",
        {"pid": os.getpid(), "started_utc": _iso_utc(1_700_000_000.0), "repo_dir": str(tmp_path)},
    )
    rc_json, out_json, _ = _run_cli(
        ["autopilot-verify", "locks", "--repo", str(tmp_path), "--pid-path", str(live_lock), "--json"],
        capsys,
    )
    assert rc_json == 0
    payload = json.loads(out_json)
    assert payload["ok"] is True
    assert payload["read_only"] is True
    assert payload["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert payload["decision_effect"]["schema_version"] == "DecisionEffectV1"

    rc_txt, out_txt, _ = _run_cli(
        ["autopilot-verify", "locks", "--repo", str(tmp_path), "--pid-path", str(live_lock)],
        capsys,
    )
    assert rc_txt == 0
    assert "alive" in out_txt.lower()

    rc_missing, out_missing, _ = _run_cli(
        ["autopilot-verify", "locks", "--repo", str(tmp_path), "--pid-path", str(tmp_path / "absent.pid"), "--json"],
        capsys,
    )
    assert rc_missing == 1
    assert json.loads(out_missing)["ok"] is False


def test_cli_check_and_summary_json_healthy_and_unhealthy_exit_codes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    now_s = 1_700_001_000.0
    ws = _build_healthy_workspace(tmp_path, now_s=now_s)
    common_args = [
        "--repo",
        str(ws["repo"]),
        "--shifts-dir",
        str(ws["shifts_dir"]),
        "--pid-path",
        str(ws["pid_path"]),
        "--status-path",
        str(ws["status_path"]),
        "--heartbeat-state-path",
        str(ws["hb_path"]),
        "--native-bin",
        str(ws["native_bin"]),
        "--skip-selftest",
        "--skip-canary",
        "--now-s",
        str(now_s),
        "--json",
    ]

    rc_check, out_check, _ = _run_cli(["autopilot-verify", "check", *common_args], capsys)
    check_payload = json.loads(out_check)
    assert rc_check == 0
    assert check_payload["ok"] is True
    assert check_payload["read_only"] is True
    assert check_payload["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert check_payload["decision_effect"]["schema_version"] == "DecisionEffectV1"

    rc_sum, out_sum, _ = _run_cli(["autopilot-verify", "summary", *common_args], capsys)
    sum_payload = json.loads(out_sum)
    assert rc_sum == 0
    assert sum_payload["ok"] is True
    assert "check_statuses" in sum_payload
    assert sum_payload["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert sum_payload["decision_effect"]["schema_version"] == "DecisionEffectV1"

    # Warning-only workspace: active child silenced 150.0s triggers nudge warning without hard issues.
    nudge_card = ws["shifts_dir"] / "active.json"
    _write_json(
        nudge_card,
        {"conversation_id": "cid-live", "status": "active", "last_heartbeat_ts": now_s - 150.0},
    )
    rc_warn, out_warn, _ = _run_cli(["autopilot-verify", "check", *common_args], capsys)
    warn_payload = json.loads(out_warn)
    assert rc_warn == 0
    assert warn_payload["ok"] is True
    assert warn_payload["issues"] == []
    assert any("child_nudges" in w for w in warn_payload["warnings"])

    rc_strict, out_strict, _ = _run_cli(
        ["autopilot-verify", "check", *common_args, "--strict"],
        capsys,
    )
    strict_payload = json.loads(out_strict)
    assert rc_strict == 1
    assert strict_payload["ok"] is False
    assert strict_payload["strict"] is True
    assert strict_payload["issues"] == []
    assert any("child_nudges" in w for w in strict_payload["warnings"])

    # Corrupt state flips non-strict exit code to 1 with hard issues.
    ws["status_path"].write_text('{"pid": 1', encoding="utf-8")
    rc_bad, out_bad, _ = _run_cli(["autopilot-verify", "check", *common_args], capsys)
    bad_payload = json.loads(out_bad)
    assert rc_bad == 1
    assert bad_payload["ok"] is False
    assert bad_payload["issues"]


def test_cli_check_and_summary_human_readable_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    now_s = 1_700_001_000.0
    ws = _build_healthy_workspace(tmp_path, now_s=now_s)
    args = [
        "--repo",
        str(ws["repo"]),
        "--shifts-dir",
        str(ws["shifts_dir"]),
        "--pid-path",
        str(ws["pid_path"]),
        "--status-path",
        str(ws["status_path"]),
        "--heartbeat-state-path",
        str(ws["hb_path"]),
        "--native-bin",
        str(ws["native_bin"]),
        "--skip-selftest",
        "--skip-canary",
        "--now-s",
        str(now_s),
    ]

    rc_check, out_check, _ = _run_cli(["autopilot-verify", "check", *args], capsys)
    assert rc_check == 0
    assert out_check.strip()
    assert not out_check.lstrip().startswith("{")

    rc_sum, out_sum, _ = _run_cli(["autopilot-verify", "summary", *args], capsys)
    assert rc_sum == 0
    assert out_sum.strip()
    assert not out_sum.lstrip().startswith("{")

    # Also verify direct formatter output is non-empty text.
    report = verify_workspace_parity(
        ws["repo"],
        shifts_dir=ws["shifts_dir"],
        autopilot_pid_path=ws["pid_path"],
        autopilot_status_path=ws["status_path"],
        heartbeat_state_path=ws["hb_path"],
        native_binary=ws["native_bin"],
        now_s=now_s,
        run_selftest=False,
        run_canary=False,
    )
    summary_text = format_verification_summary(report)
    assert isinstance(summary_text, str) and summary_text.strip()


def test_cli_invalid_repo_and_bad_thresholds_return_exit_code_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_repo = tmp_path / "does-not-exist"
    rc_missing, out_missing, _ = _run_cli(
        ["autopilot-verify", "check", "--repo", str(missing_repo), "--json"],
        capsys,
    )
    assert rc_missing == 2
    assert json.loads(out_missing)["ok"] is False

    rc_bad_thresh, out_bad_thresh, _ = _run_cli(
        [
            "autopilot-verify",
            "check",
            "--repo",
            str(tmp_path),
            "--nudge-sec",
            "300",
            "--parent-alert-sec",
            "100",
            "--json",
        ],
        capsys,
    )
    assert rc_bad_thresh == 2
    assert json.loads(out_bad_thresh)["ok"] is False


def test_huge_json_integers_rejected_without_overflow_error(tmp_path: Path) -> None:
    huge = 10**400
    now_s = 1_700_001_000.0

    # 1. PID lock started_ts
    lock_path = tmp_path / "huge.pid"
    lock_path.write_text(f'{{"pid": {os.getpid()}, "started_ts": {huge}}}', encoding="utf-8")
    lock_res = check_pid_lock_liveness(lock_path)
    assert lock_res["ok"] is False
    assert lock_res["status"] == "corrupt"
    assert lock_res["issues"]

    # 2. Autopilot state numeric field
    ap_path = tmp_path / "autopilot_daemon.json"
    ap_path.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "status": "running",
                "tick_count": 3,
                "last_tick_utc": _iso_utc(now_s - 5.0),
                "subsystems": {"a_ts": huge},
                "last_errors": [],
            }
        ),
        encoding="utf-8",
    )
    hb_path = _write_json(tmp_path / "heartbeat_state.json", _valid_heartbeat_state(now_s=now_s))
    state_res = verify_state_files(
        tmp_path,
        autopilot_status_path=ap_path,
        heartbeat_state_path=hb_path,
        now_s=now_s,
    )
    assert state_res["ok"] is False
    assert state_res["issues"]

    # 3. Shift card last_heartbeat_ts
    shifts = tmp_path / "shifts"
    shifts.mkdir(parents=True, exist_ok=True)
    (shifts / "huge_ts.json").write_text(
        f'{{"conversation_id": "cid-huge", "status": "active", "last_heartbeat_ts": {huge}}}',
        encoding="utf-8",
    )
    alert_res = evaluate_child_alerts(
        shifts,
        now_s=now_s,
        bg_task_checker=lambda _cid, **_kw: (False, {}),
    )
    assert alert_res["ok"] is False
    assert alert_res["issues"]


def test_pid_lock_overflow_pid_does_not_alias_current_process(tmp_path: Path) -> None:
    overflow_pid = (1 << 32) + os.getpid()
    for bad_pid in (overflow_pid, 4_295_365_796):
        lock_path = _write_json(tmp_path / f"overflow-{bad_pid}.pid", {"pid": bad_pid})
        res = check_pid_lock_liveness(lock_path)
        assert res["ok"] is False
        assert res["status"] == "invalid_pid"
        assert res["alive"] is False
        assert res["issues"]


def test_state_files_exponent_overflow_1e999_rejected(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    ap_path = tmp_path / "autopilot_overflow.json"
    ap_path.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "status": "running",
                "tick_count": 1,
                "last_tick_utc": _iso_utc(now_s - 5.0),
                "subsystems": {},
                "last_errors": [],
            }
        ).replace('"tick_count": 1', '"tick_count": 1e999'),
        encoding="utf-8",
    )
    hb_path = tmp_path / "heartbeat_overflow.json"
    hb_path.write_text('{"updated_at": 1e999, "lanes": {}}', encoding="utf-8")

    res = verify_state_files(
        tmp_path,
        autopilot_status_path=ap_path,
        heartbeat_state_path=hb_path,
        now_s=now_s,
    )
    assert res["ok"] is False
    assert len(res["issues"]) >= 2
    assert "Infinity" not in json.dumps(res)


def test_state_files_null_heartbeat_updated_fields_warn(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    ap_path = _write_json(tmp_path / "autopilot_daemon.json", _valid_autopilot_state(now_s=now_s))
    hb_path = _write_json(
        tmp_path / "heartbeat_state.json",
        {"updated_at": None, "updated_ts": None, "lanes": {}},
    )
    res = verify_state_files(
        tmp_path,
        autopilot_status_path=ap_path,
        heartbeat_state_path=hb_path,
        now_s=now_s,
    )
    assert "heartbeat_missing_updated_at" in res["warnings"]


def test_native_binary_sha256_mismatch_blocks_runner_execution(tmp_path: Path) -> None:
    bin_path, _ = _make_native_binary(tmp_path / "bin", content=b"tampered-native")
    (bin_path.parent / "SHA256SUMS.txt").write_text(f"{'0' * 64}  {bin_path.name}\n", encoding="utf-8")
    selftest_calls: list[Path] = []
    canary_calls: list[Path] = []

    def _selftest(p: Path) -> tuple[int, str, str]:
        selftest_calls.append(p)
        return (0, "ok", "")

    def _canary(p: Path) -> dict[str, Any]:
        canary_calls.append(p)
        return {"ok": True, "pure_stdlib_ok": True, "issues": []}

    res = verify_native_binary_parity(
        tmp_path,
        native_binary=bin_path,
        plugin_root=tmp_path,
        selftest_runner=_selftest,
        canary_runner=_canary,
        run_selftest=True,
        run_canary=True,
    )
    assert res["ok"] is False
    assert res["sha256_match"] is False
    assert selftest_calls == []
    assert canary_calls == []
    assert res["selftest"]["ran"] is False
    assert res["selftest"]["status"] == "skipped_sha256_mismatch"
    assert res["hook_canary"]["ran"] is False
    assert res["hook_canary"]["status"] == "skipped_sha256_mismatch"


def test_native_binary_skipped_probes_return_unverified(tmp_path: Path) -> None:
    bin_path, _ = _make_native_binary(tmp_path / "bin")
    res_no_st = verify_native_binary_parity(
        tmp_path,
        native_binary=bin_path,
        plugin_root=tmp_path,
        selftest_runner=lambda _p: (0, "ok", ""),
        canary_runner=lambda _p: {"ok": True, "pure_stdlib_ok": True, "issues": []},
        run_selftest=False,
        run_canary=True,
    )
    assert res_no_st["ok"] is False
    assert res_no_st["verified"] is False
    assert res_no_st["status"] == "unverified"
    assert res_no_st["selftest"]["status"] == "skipped_by_caller"
    assert "native_selftest_skipped" in res_no_st["warnings"]

    res_no_canary = verify_native_binary_parity(
        tmp_path,
        native_binary=bin_path,
        plugin_root=tmp_path,
        selftest_runner=lambda _p: (0, "ok", ""),
        canary_runner=lambda _p: {"ok": True, "pure_stdlib_ok": True, "issues": []},
        run_selftest=True,
        run_canary=False,
    )
    assert res_no_canary["ok"] is False
    assert res_no_canary["verified"] is False
    assert res_no_canary["status"] == "unverified"
    assert res_no_canary["hook_canary"]["status"] == "skipped_by_caller"
    assert "hook_canary_skipped" in res_no_canary["warnings"]

    now_s = 1_700_001_000.0
    ws = _build_healthy_workspace(tmp_path / "ws", now_s=now_s)
    rep_nonstrict = verify_workspace_parity(
        ws["repo"],
        shifts_dir=ws["shifts_dir"],
        autopilot_pid_path=ws["pid_path"],
        autopilot_status_path=ws["status_path"],
        heartbeat_state_path=ws["hb_path"],
        native_binary=ws["native_bin"],
        now_s=now_s,
        run_selftest=False,
        run_canary=False,
        strict=False,
    )
    assert rep_nonstrict["ok"] is True
    assert rep_nonstrict["status"] == "degraded"
    assert "native_selftest_skipped" in rep_nonstrict["warnings"]
    assert "hook_canary_skipped" in rep_nonstrict["warnings"]

    rep_strict = verify_workspace_parity(
        ws["repo"],
        shifts_dir=ws["shifts_dir"],
        autopilot_pid_path=ws["pid_path"],
        autopilot_status_path=ws["status_path"],
        heartbeat_state_path=ws["hb_path"],
        native_binary=ws["native_bin"],
        now_s=now_s,
        run_selftest=False,
        run_canary=False,
        strict=True,
    )
    assert rep_strict["ok"] is False
    assert rep_strict["status"] == "degraded"
    assert "native_selftest_skipped" in rep_strict["warnings"]
    assert "hook_canary_skipped" in rep_strict["warnings"]


def test_child_alert_missing_shifts_dir_warns_and_fails_strict(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    missing_shifts = tmp_path / "no-such-shifts"
    alert_res = evaluate_child_alerts(missing_shifts, now_s=now_s)
    assert "shifts_dir_missing" in alert_res["warnings"]

    ws = _build_healthy_workspace(tmp_path, now_s=now_s)
    report = verify_workspace_parity(
        ws["repo"],
        shifts_dir=missing_shifts,
        autopilot_pid_path=ws["pid_path"],
        autopilot_status_path=ws["status_path"],
        heartbeat_state_path=ws["hb_path"],
        native_binary=ws["native_bin"],
        plugin_root=tmp_path,
        selftest_runner=lambda _p: (0, "ok", ""),
        canary_runner=lambda _p: {"ok": True, "pure_stdlib_ok": True, "issues": []},
        now_s=now_s,
        strict=True,
    )
    assert report["ok"] is False
    assert "shifts_dir_missing" in report["warnings"]


def test_child_alert_fresh_transcript_mtime_prevents_false_parent_alert(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    tx_path = tmp_path / "transcript.jsonl"
    tx_path.write_text('{"event": "tick"}\n', encoding="utf-8")
    os.utime(tx_path, (now_s - 10.0, now_s - 10.0))

    shifts = tmp_path / "shifts"
    _write_json(
        shifts / "child-tx.json",
        {
            "conversation_id": "cid-tx",
            "status": "active",
            "last_heartbeat_ts": now_s - 600.0,
            "transcript_path": str(tx_path),
        },
    )
    res = evaluate_child_alerts(
        shifts,
        now_s=now_s,
        bg_task_checker=lambda _cid, **_kw: (False, {}),
    )
    assert res["ok"] is True
    assert res["status"] == "healthy"
    assert len(res["healthy"]) == 1
    assert res["parent_alerts"] == []


def test_worktree_parity_empty_porcelain_output(tmp_path: Path) -> None:
    repo = tmp_path / "empty-wt-repo"
    repo.mkdir(parents=True, exist_ok=True)
    res = check_worktree_parity(
        repo,
        worktree_list_fn=lambda _r: (0, "", ""),
    )
    assert res["ok"] is False
    assert res["status"] == "error"
    assert "worktree_list_empty" in res["issues"]


def test_worktree_parity_mixed_tracked_and_untracked_changes(tmp_path: Path) -> None:
    repo = tmp_path / "main-repo"
    _init_git_repo(repo)
    wt = tmp_path / "wt-mixed"
    _run_git(repo, "worktree", "add", str(wt), "-b", "feat/mixed")
    (wt / "README.md").write_text("tracked modification\n", encoding="utf-8")
    (wt / "extra.tmp").write_text("untracked file\n", encoding="utf-8")

    res = check_worktree_parity(repo)
    assert res["ok"] is False
    assert res["dirty_count"] >= 1
    assert res["untracked_count"] >= 1
    mixed = [entry for entry in res["worktrees"] if entry["has_tracked_changes"] and entry["has_untracked"]]
    assert len(mixed) == 1


def test_distinct_observations_produce_distinct_receipt_ids(tmp_path: Path) -> None:
    now_s = 1_700_001_000.0
    ws = _build_healthy_workspace(tmp_path, now_s=now_s)

    lock_a = verify_locks_only(ws["repo"], autopilot_pid_path=ws["pid_path"])
    lock_b = verify_locks_only(ws["repo"], autopilot_pid_path=ws["pid_path"])
    assert lock_a["decision_effect"]["behavioral_delta"]["receipt_id"] != (
        lock_b["decision_effect"]["behavioral_delta"]["receipt_id"]
    )

    rep_a = verify_workspace_parity(
        ws["repo"],
        shifts_dir=ws["shifts_dir"],
        autopilot_pid_path=ws["pid_path"],
        autopilot_status_path=ws["status_path"],
        heartbeat_state_path=ws["hb_path"],
        native_binary=ws["native_bin"],
        plugin_root=tmp_path,
        selftest_runner=lambda _p: (0, "ok", ""),
        canary_runner=lambda _p: {"ok": True, "pure_stdlib_ok": True, "issues": []},
        now_s=now_s,
    )
    rep_b = verify_workspace_parity(
        ws["repo"],
        shifts_dir=ws["shifts_dir"],
        autopilot_pid_path=ws["pid_path"],
        autopilot_status_path=ws["status_path"],
        heartbeat_state_path=ws["hb_path"],
        native_binary=ws["native_bin"],
        plugin_root=tmp_path,
        selftest_runner=lambda _p: (0, "ok", ""),
        canary_runner=lambda _p: {"ok": True, "pure_stdlib_ok": True, "issues": []},
        now_s=now_s,
    )
    assert rep_a["decision_effect"]["behavioral_delta"]["receipt_id"] != (
        rep_b["decision_effect"]["behavioral_delta"]["receipt_id"]
    )
