"""Behavioral tests for SING-32B (#9884) Host RAM & Exact-PID Orphan Watchdog."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import fractalpus.autopilot.stalled_worker_watchdog as watchdog_mod
from fractalpus.autopilot.rss_leak_watchdog import (
    HostMemoryPressure,
    detect_host_memory_bytes,
    evaluate_host_memory_pressure,
)
from fractalpus.autopilot.stalled_worker_watchdog import (
    collect_process_table,
    find_descendant_pids,
    is_pid_alive,
    load_shift_child_pids,
    reap_orphan_process_trees,
    record_shift_child_pids,
    scan_stalled_workers,
    terminate_exact_pid,
)
from fractalpus.supervisor.zombie_watchdog_telemetry import (
    RAM_PRESSURE_FILENAME,
    RAM_PRESSURE_SCHEMA_VERSION,
    build_ram_pressure_telemetry,
    emit_ram_pressure_telemetry,
)

_GIB = 1024**3


def _spawn_sleeper(seconds: float = 60.0) -> subprocess.Popen[bytes]:
    """Spawn a real lightweight Python sleeper subprocess."""
    return subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({seconds})"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _spawn_parent_with_child(child_pid_file: Path, seconds: float = 60.0) -> subprocess.Popen[bytes]:
    """Spawn a real parent process that spawns a real child sleeper and writes its PID."""
    script = (
        "import pathlib, subprocess, sys, time; "
        f"c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep({seconds})'], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid), encoding='utf-8'); "
        f"time.sleep({seconds})"
    )
    return subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _wait_for_pid_file(path: Path, timeout_s: float = 20.0) -> int:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.is_file():
            raw = path.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                return int(raw)
        time.sleep(0.05)
    raise AssertionError(f"Child PID file was not populated within {timeout_s}s: {path}")


def _write_card(active_dir: Path, name: str, payload: dict[str, Any]) -> Path:
    active_dir.mkdir(parents=True, exist_ok=True)
    path = active_dir / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _cleanup_proc(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.kill()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            pass


def test_real_orphan_process_tree_reaped_without_touching_unrelated_pid(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    active_dir = ops_dir / "shifts" / "active"
    child_pid_file = tmp_path / "orphan_child.pid"
    now_ts = 1_700_000_500.0

    orphan_parent: subprocess.Popen[bytes] | None = None
    unrelated_proc: subprocess.Popen[bytes] | None = None
    grandchild_pid: int | None = None

    try:
        orphan_parent = _spawn_parent_with_child(child_pid_file)
        grandchild_pid = _wait_for_pid_file(child_pid_file)
        unrelated_proc = _spawn_sleeper()

        assert is_pid_alive(orphan_parent.pid) is True
        assert is_pid_alive(grandchild_pid) is True
        assert is_pid_alive(unrelated_proc.pid) is True

        # Record exact numeric child PIDs for both shifts.
        record_shift_child_pids(ops_dir, "cid-retired-orphan", [orphan_parent.pid])
        record_shift_child_pids(ops_dir, "cid-healthy-active", [unrelated_proc.pid])
        assert load_shift_child_pids(ops_dir, "cid-retired-orphan") == [orphan_parent.pid]
        assert load_shift_child_pids(ops_dir, "cid-healthy-active") == [unrelated_proc.pid]

        _write_card(
            active_dir,
            "retired.json",
            {
                "conversation_id": "cid-retired-orphan",
                "parent_conversation_id": "cid-parent",
                "level": "l3",
                "status": "completed",
                "last_heartbeat_ts": now_ts - 600.0,
            },
        )
        _write_card(
            active_dir,
            "healthy.json",
            {
                "conversation_id": "cid-healthy-active",
                "parent_conversation_id": "cid-parent",
                "level": "l3",
                "last_heartbeat_ts": now_ts - 10.0,
            },
        )

        # Dry run identifies the real tree without terminating anything.
        dry_report = scan_stalled_workers(
            ops_dir,
            reap_orphans=True,
            dry_run=True,
            now_ts=now_ts,
        )
        dry_reap = dry_report["reap_report"]
        assert dry_reap["dry_run"] is True
        assert dry_reap["kill_method"] == "exact_numeric_pid"
        assert orphan_parent.pid in dry_reap["would_terminate_pids"]
        assert grandchild_pid in dry_reap["would_terminate_pids"]
        assert unrelated_proc.pid not in dry_reap["would_terminate_pids"]
        assert is_pid_alive(orphan_parent.pid) is True
        assert is_pid_alive(grandchild_pid) is True

        # Live reap terminates ONLY the orphan parent + grandchild tree.
        live_report = scan_stalled_workers(
            ops_dir,
            reap_orphans=True,
            dry_run=False,
            now_ts=now_ts,
        )
        reap = live_report["reap_report"]
        assert orphan_parent.pid in reap["terminated_pids"]
        assert grandchild_pid in reap["terminated_pids"]
        assert unrelated_proc.pid not in reap["terminated_pids"]
        assert reap["failed_pids"] == []

        # Re-check real OS liveness.
        assert is_pid_alive(orphan_parent.pid) is False
        assert is_pid_alive(grandchild_pid) is False
        assert is_pid_alive(unrelated_proc.pid) is True
    finally:
        if grandchild_pid is not None and is_pid_alive(grandchild_pid):
            terminate_exact_pid(grandchild_pid)
        _cleanup_proc(orphan_parent)
        _cleanup_proc(unrelated_proc)


def test_exact_pid_safety_protects_self_parent_and_active_lanes(tmp_path: Path) -> None:
    self_pid = os.getpid()
    parent_pid = os.getppid()
    fake_table = {1001: 1, 1002: 1001, 1003: 1002, 2001: 1}
    descendants = find_descendant_pids([self_pid, parent_pid, 1001], fake_table)
    assert self_pid not in descendants
    assert parent_pid not in descendants
    assert descendants == [1003, 1002, 1001]  # leaves-first order

    assert terminate_exact_pid(self_pid) is False
    assert terminate_exact_pid(parent_pid) is False

    # Protected PID overlapping a retired lane is skipped.
    ops_dir = tmp_path / ".ops"
    proc = _spawn_sleeper()
    try:
        reap = reap_orphan_process_trees(
            ops_dir,
            [
                {
                    "conversation_id": "cid-old",
                    "classification": "stale_orphan",
                    "child_pids": [proc.pid],
                }
            ],
            dry_run=False,
            protected_pids=[proc.pid],
        )
        assert proc.pid in reap["skipped_protected_pids"]
        assert proc.pid not in reap["terminated_pids"]
        assert is_pid_alive(proc.pid) is True
    finally:
        _cleanup_proc(proc)


def test_collect_process_table_includes_current_process() -> None:
    table = collect_process_table()
    assert isinstance(table, dict)
    assert os.getpid() in table


def test_posix_proc_enumeration_and_zombie_reaping_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise Linux /proc parsing and zombie-state reaping even on Windows."""
    fake_proc = tmp_path / "proc"
    fake_proc.mkdir()
    (fake_proc / "self").mkdir()  # non-numeric entry ignored

    def _write_stat(pid: int, comm: str, state: str, ppid: int) -> Path:
        pid_dir = fake_proc / str(pid)
        pid_dir.mkdir(exist_ok=True)
        stat_path = pid_dir / "stat"
        stat_path.write_text(f"{pid} ({comm}) {state} {ppid} 1 1 0 -1\n", encoding="utf-8")
        return stat_path

    parent_stat = _write_stat(4100, "py worker (1)", "S", 1)
    child_stat = _write_stat(4101, "child sleeper", "S", 4100)
    _write_stat(4102, "defunct", "Z", 4100)
    _write_stat(4103, "dead", "X", 1)

    real_path_cls = type(tmp_path)

    def _redirect_proc(arg: str | Path) -> Path:
        if str(arg) == "/proc":
            return fake_proc
        return real_path_cls(arg)

    signals_sent: list[tuple[int, int]] = []

    def _fake_posix_kill(pid: int, sig: int) -> None:
        signals_sent.append((pid, sig))
        if sig == 0:
            # Linux returns 0 for both live and zombie processes.
            return
        if sig == signal.SIGTERM:
            if pid == 4100:
                parent_stat.write_text("4100 (py worker (1)) Z 1 1 1 0 -1\n", encoding="utf-8")
            elif pid == 4101:
                child_stat.write_text("4101 (child sleeper) Z 4100 1 1 0 -1\n", encoding="utf-8")

    monkeypatch.setattr(watchdog_mod.os, "name", "posix")
    monkeypatch.setattr(watchdog_mod, "Path", _redirect_proc)
    monkeypatch.setattr(watchdog_mod.os, "kill", _fake_posix_kill)
    monkeypatch.setattr(watchdog_mod.signal, "SIGTERM", getattr(signal, "SIGTERM", 15))
    monkeypatch.setattr(
        watchdog_mod.signal,
        "SIGKILL",
        getattr(signal, "SIGKILL", 9),
        raising=False,
    )

    table = collect_process_table()
    assert table == {4100: 1, 4101: 4100, 4102: 4100, 4103: 1}

    assert is_pid_alive(4100) is True
    assert is_pid_alive(4101) is True
    assert is_pid_alive(4102) is False  # zombie Z is NOT alive
    assert is_pid_alive(4103) is False  # dead X is NOT alive

    ops_dir = tmp_path / ".ops"
    reap = reap_orphan_process_trees(
        ops_dir,
        [
            {
                "conversation_id": "cid-posix-orphan",
                "classification": "stale_orphan",
                "child_pids": [4100],
            }
        ],
        dry_run=False,
    )
    assert reap["terminated_pids"] == [4101, 4100]  # leaves-first order
    assert reap["already_exited_pids"] == [4102]  # pre-existing zombie skipped cleanly
    assert reap["failed_pids"] == []
    assert (4101, signal.SIGTERM) in signals_sent
    assert (4100, signal.SIGTERM) in signals_sent
    assert is_pid_alive(4100) is False
    assert is_pid_alive(4101) is False


def test_host_ram_pressure_scales_smoothly_without_hardcoded_caps() -> None:
    total_64 = 64 * _GIB
    critical = evaluate_host_memory_pressure(
        available_ram_bytes=4 * _GIB, total_ram_bytes=total_64, cpu_count=16
    )
    high = evaluate_host_memory_pressure(
        available_ram_bytes=16 * _GIB, total_ram_bytes=total_64, cpu_count=16
    )
    moderate = evaluate_host_memory_pressure(
        available_ram_bytes=32 * _GIB, total_ram_bytes=total_64, cpu_count=16
    )
    low = evaluate_host_memory_pressure(
        available_ram_bytes=56 * _GIB, total_ram_bytes=total_64, cpu_count=16
    )

    assert critical.pressure_level == "critical"
    assert high.pressure_level == "high"
    assert moderate.pressure_level == "moderate"
    assert low.pressure_level == "low"

    assert (
        critical.recommended_parallel_budget
        < high.recommended_parallel_budget
        < moderate.recommended_parallel_budget
        < low.recommended_parallel_budget
    )

    # Large host scales beyond any toy cap (no invented concurrency ceiling).
    huge = evaluate_host_memory_pressure(
        available_ram_bytes=240 * _GIB, total_ram_bytes=256 * _GIB, cpu_count=64
    )
    assert huge.pressure_level == "low"
    assert huge.recommended_parallel_budget > low.recommended_parallel_budget
    assert huge.recommended_parallel_budget > 100

    # Zero free RAM yields 0 budget; round-trip serialization matches.
    exhausted = evaluate_host_memory_pressure(
        available_ram_bytes=0, total_ram_bytes=total_64, cpu_count=16
    )
    assert exhausted.pressure_level == "critical"
    assert exhausted.recommended_parallel_budget == 0
    assert HostMemoryPressure.from_mapping(low.to_dict()) == low


def test_rss_pressure_elevates_level_and_reduces_budget() -> None:
    total = 64 * _GIB
    calm = evaluate_host_memory_pressure(
        available_ram_bytes=32 * _GIB,
        total_ram_bytes=total,
        cpu_count=16,
        rss_pressure_bytes=1 * _GIB,
    )
    leaking = evaluate_host_memory_pressure(
        available_ram_bytes=32 * _GIB,
        total_ram_bytes=total,
        cpu_count=16,
        rss_pressure_bytes=58 * _GIB,
    )
    assert calm.pressure_level == "moderate"
    assert leaking.pressure_level == "critical"
    assert leaking.recommended_parallel_budget < calm.recommended_parallel_budget


def test_detect_host_memory_bytes_live_probe() -> None:
    total, avail = detect_host_memory_bytes()
    assert isinstance(total, int) and total > 0
    assert isinstance(avail, int) and 0 <= avail <= total


def test_ram_pressure_telemetry_persists_valid_schema_and_fails_open(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    pressure = evaluate_host_memory_pressure(
        available_ram_bytes=12 * _GIB,
        total_ram_bytes=64 * _GIB,
        cpu_count=16,
        rss_pressure_bytes=20 * _GIB,
    )
    payload = build_ram_pressure_telemetry(
        pressure,
        orphan_reap_report={
            "dry_run": False,
            "kill_method": "exact_numeric_pid",
            "terminated_pids": [111, 222],
            "would_terminate_pids": [],
            "skipped_protected_pids": [333],
            "failed_pids": [],
        },
        now_s=1_700_000_000.0,
    )

    captured: list[dict[str, Any]] = []

    def _recording_emitter(**kwargs: Any) -> None:
        captured.append(kwargs)

    receipt = emit_ram_pressure_telemetry(
        payload,
        ops_dir=ops_dir,
        emitter=_recording_emitter,
    )
    assert receipt["emitted"] is True
    assert receipt["error"] is None
    assert len(captured) == 1
    assert captured[0]["effective"] is True  # high pressure triggers effective=True

    out_path = ops_dir / RAM_PRESSURE_FILENAME
    assert out_path.is_file()
    disk = json.loads(out_path.read_text(encoding="utf-8"))
    assert disk["schema_version"] == RAM_PRESSURE_SCHEMA_VERSION
    assert disk["pressure_level"] == "high"
    assert disk["available_ram_gb"] == pytest.approx(12.0)
    assert disk["recommended_parallel_budget"] == pressure.recommended_parallel_budget
    assert disk["orphan_reap_summary"] == {
        "dry_run": False,
        "kill_method": "exact_numeric_pid",
        "terminated_count": 2,
        "would_terminate_count": 0,
        "skipped_protected_count": 1,
        "failed_count": 0,
    }

    def _boom(**_kwargs: Any) -> None:
        raise RuntimeError("telemetry offline")

    fail_receipt = emit_ram_pressure_telemetry(payload, emitter=_boom)
    assert fail_receipt["emitted"] is False
    assert "RuntimeError:telemetry offline" in str(fail_receipt["error"])


def test_zero_name_based_kills_and_no_invented_caps_in_source() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    watchdog_src = (
        repo_root / "fractalpus" / "autopilot" / "stalled_worker_watchdog.py"
    ).read_text(encoding="utf-8")
    for banned in ("taskkill /IM", "pkill", "killall"):
        assert banned not in watchdog_src

    rss_src = (
        repo_root / "fractalpus" / "autopilot" / "rss_leak_watchdog.py"
    ).read_text(encoding="utf-8")
    for banned in ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS", "clamp_"):
        assert banned not in rss_src
