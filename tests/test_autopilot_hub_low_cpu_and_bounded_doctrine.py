"""Behavioral tests for Issue #4799 (Epic #4797).

Covers:
1. Bounded incremental ``doctrine_capture.py`` scanning (<50 MB RSS delta,
   <500 ms per tick, atomic cursor persistence, <50 ms incremental tick,
   truncation/rotation reset).
2. ``MultiRepoAutopilotHub`` adaptive scheduler backoff (2s -> 5s -> 15s),
   immediate reset on productive work, and fail-closed native bridge fallback.
3. Live start/stop child process cleanup in ``AutopilotDaemonSupervisor``
   (Windows ``BELOW_NORMAL_PRIORITY_CLASS`` + Job Object kill-on-close and
   0 orphaned child processes after ``_terminate_all_in_flight_processes``).
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

from fractalpus.autopilot.adaptive_scheduler import get_process_rss_mb
from fractalpus.autopilot.cross_os_proc import is_pid_alive
from fractalpus.autopilot.daemon_supervisor import (
    _CURRENT_IN_FLIGHT_STATE,
    AutopilotDaemonSupervisor,
)
from fractalpus.autopilot.multi_repo_hub import (
    MultiRepoAutopilotHub,
    _try_blood_s0_tick,
    enroll_repo,
)
from fractalpus.autopilot.subsystems.doctrine_capture import (
    load_byte_cursors,
    run_doctrine_capture_tick,
)


def _cursor_key(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def test_bounded_incremental_doctrine_capture(tmp_path: Path) -> None:
    """Verify bounded byte/time budget, RSS delta, incremental tick, and truncation reset."""
    # Build a ~6 MiB JSONL fixture with exact 64-byte lines so 1 MiB lands on a newline.
    line = b'{"ts":"2026-12-30T00:00:00Z","lvl":"INFO","msg":"doctrine_evt"}\n'
    assert len(line) == 64

    big_log = tmp_path / "big_session.jsonl"
    one_mib = 1 * 1024 * 1024
    total_lines_6mib = (6 * one_mib) // len(line)
    with big_log.open("wb") as fh:
        # Write in 64 KiB batches for fast fixture creation.
        batch = line * 1024
        for _ in range(total_lines_6mib // 1024):
            fh.write(batch)

    cursor_file = tmp_path / "cursors.json"

    rss_before = get_process_rss_mb()
    receipt1 = run_doctrine_capture_tick(
        tmp_path,
        config={
            "log_paths": [str(big_log)],
            "cursor_path": str(cursor_file),
            "max_bytes_per_tick": one_mib,
            "time_budget_ms": 400.0,
        },
    )
    rss_after = get_process_rss_mb()

    assert receipt1["elapsed_ms"] < 500.0
    assert 0 < receipt1["bytes_read"] <= one_mib
    assert receipt1["budget_hit"] is True

    if rss_before is not None and rss_after is not None:
        rss_delta = rss_after - rss_before
        assert rss_delta < 50.0, f"RSS delta exceeded 50 MiB: {rss_delta:.2f} MiB"

    assert cursor_file.is_file()
    cursors1 = load_byte_cursors(cursor_file)
    big_key = _cursor_key(big_log)
    assert big_key in cursors1
    assert cursors1[big_key]["offset"] == receipt1["bytes_read"]
    assert cursors1[big_key]["offset"] > 0

    # Incremental append test on a 200 KiB log file.
    inc_log = tmp_path / "incremental.jsonl"
    inc_cursor = tmp_path / "inc_cursors.json"
    initial_bytes = line * ((200 * 1024) // len(line))
    inc_log.write_bytes(initial_bytes)

    tick_a = run_doctrine_capture_tick(
        tmp_path,
        config={
            "log_paths": [str(inc_log)],
            "cursor_path": str(inc_cursor),
            "max_bytes_per_tick": one_mib,
            "time_budget_ms": 400.0,
        },
    )
    assert tick_a["bytes_read"] == len(initial_bytes)
    assert tick_a["budget_hit"] is False

    inc_key = _cursor_key(inc_log)
    assert load_byte_cursors(inc_cursor)[inc_key]["offset"] == len(initial_bytes)

    appended_bytes = line * 32  # 2 KiB
    with inc_log.open("ab") as fh:
        fh.write(appended_bytes)

    tick_b = run_doctrine_capture_tick(
        tmp_path,
        config={
            "log_paths": [str(inc_log)],
            "cursor_path": str(inc_cursor),
            "max_bytes_per_tick": one_mib,
            "time_budget_ms": 400.0,
        },
    )
    assert tick_b["bytes_read"] == len(appended_bytes)
    assert tick_b["elapsed_ms"] < 50.0
    assert load_byte_cursors(inc_cursor)[inc_key]["offset"] == len(initial_bytes) + len(
        appended_bytes
    )

    # Truncation / rotation reset test.
    fresh_bytes = line * 8  # 512 bytes < previous offset
    assert len(fresh_bytes) == 512
    inc_log.write_bytes(fresh_bytes)

    tick_c = run_doctrine_capture_tick(
        tmp_path,
        config={
            "log_paths": [str(inc_log)],
            "cursor_path": str(inc_cursor),
            "max_bytes_per_tick": one_mib,
            "time_budget_ms": 400.0,
        },
    )
    assert tick_c["files_reset"] >= 1
    assert tick_c["bytes_read"] == 512
    assert len(tick_c["file_results"]) == 1
    assert tick_c["file_results"][0]["truncated_or_rotated"] is True
    assert load_byte_cursors(inc_cursor)[inc_key]["offset"] == 512

    # Ensure cursor file is valid JSON.
    parsed_cursor = json.loads(inc_cursor.read_text(encoding="utf-8"))
    assert parsed_cursor["version"] == 1


def test_hub_adaptive_scheduler_backoff_and_native_fallback(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Verify 2s -> 5s -> 15s backoff, reset on work, and fail-closed native bridge."""
    hub_dir = tmp_path / "hub"
    hub = MultiRepoAutopilotHub(hub_dir=hub_dir)
    assert hub.poll_interval == 2.0
    assert hub.scheduler is not None
    assert hub.scheduler.current_interval == 2.0

    # Idle pass 1 -> 5.0s
    assert hub.run_once() == []
    assert hub.scheduler.current_interval == 5.0

    # Idle pass 2 -> 15.0s
    assert hub.run_once() == []
    assert hub.scheduler.current_interval == 15.0

    # Idle pass 3 -> stays at 15.0s
    assert hub.run_once() == []
    assert hub.scheduler.current_interval == 15.0

    # Enroll a repo with a fast stub tick_fn to simulate productive work.
    repo_dir = tmp_path / "repo_a"
    repo_dir.mkdir()
    enroll_repo(repo_dir, interval=0.05, hub_dir=hub_dir)

    hub._tick_fn = lambda _repo, _entry: {"status": "ok"}
    receipts = hub.run_once()
    assert len(receipts) == 1
    assert hub.scheduler.current_interval == 2.0
    assert hub.scheduler.idle_streak == 0

    # Verify _try_blood_s0_tick fails closed (returns None) when native binaries are absent.
    from fractalpus.autopilot import native_hub_bridge, native_tick_bridge

    monkeypatch.setattr(native_hub_bridge, "resolve_autopilot_hub_bin", lambda **_: None)
    monkeypatch.setattr(native_tick_bridge, "resolve_autopilot_native_bin", lambda **_: None)
    assert _try_blood_s0_tick(repo_dir, {"interval": 5.0, "dry_run": True}) is None


def test_supervisor_live_child_process_cleanup(tmp_path: Path) -> None:
    """Verify spawned child process gets BELOW_NORMAL priority and is reaped on stop."""
    supervisor = AutopilotDaemonSupervisor(repo_dir=tmp_path)
    state: dict[str, Any] = {
        "cancel_event": threading.Event(),
        "evicted": False,
        "process": None,
        "thread": None,
    }
    started = threading.Event()
    result_holder: list[dict[str, Any]] = []

    def _worker() -> None:
        _CURRENT_IN_FLIGHT_STATE.state = state
        try:
            started.set()
            res = supervisor._run_killable_subprocess(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                cwd=tmp_path,
            )
            result_holder.append(res)
        finally:
            _CURRENT_IN_FLIGHT_STATE.state = None

    thread = threading.Thread(target=_worker, daemon=True)
    state["thread"] = thread
    with supervisor._in_flight_lock:
        supervisor._in_flight["test_child"] = state

    thread.start()
    assert started.wait(timeout=5.0)

    # Wait briefly for subprocess handle to be registered in state.
    deadline = time.monotonic() + 5.0
    proc = None
    while time.monotonic() < deadline:
        with supervisor._in_flight_lock:
            proc = state.get("process")
        if proc is not None:
            break
        time.sleep(0.02)

    assert proc is not None, "Child process was not registered in _in_flight"
    child_pid = int(proc.pid)
    assert is_pid_alive(child_pid) is True

    if os.name == "nt":
        from fractalpus.runtime.host_smoothness_governor import (
            BELOW_NORMAL_PRIORITY_CLASS,
            get_process_priority_class,
        )

        priority = get_process_priority_class(child_pid)
        if priority is not None:
            assert priority == BELOW_NORMAL_PRIORITY_CLASS

    supervisor._terminate_all_in_flight_processes()
    thread.join(timeout=5.0)

    kill_deadline = time.monotonic() + 5.0
    while time.monotonic() < kill_deadline and is_pid_alive(child_pid):
        time.sleep(0.05)

    assert is_pid_alive(child_pid) is False, f"Orphaned child PID {child_pid} still alive"
